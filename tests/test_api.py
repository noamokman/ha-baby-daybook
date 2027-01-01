"""How the client turns Firestore's rejections into integration errors.

Every read shape (document, collection listing, query) carries the same bearer
token, so they must all answer a rejection the same way: a 401 is a
reauthentication, a 403 that names a denial is a decision the retry loop cannot
change, and a 403 from a throttle is an ordinary failure.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from custom_components.baby_daybook.actions import build_record
from custom_components.baby_daybook.api import (
    ActionPosition,
    BabyDaybookApi,
    BabyDaybookApiError,
    BabyDaybookAuthError,
    BabyDaybookPermissionError,
    daily_action_path,
)
from custom_components.baby_daybook.const import (
    DOCUMENT_ROOT,
    FIRESTORE_URL,
    MAX_INCREMENT_PAGES,
    TYPE_DIAPER,
)


class _Session:
    """Just enough session for the client's headers."""

    id_token = "id-token"
    user_id = "user-123"
    needs_refresh = False


def _api(monkeypatch, error):
    api = BabyDaybookApi(None)

    async def _raise(*args, **kwargs):
        raise error

    async def _headers(session):
        return {}

    monkeypatch.setattr(api, "_request_json", _raise)
    monkeypatch.setattr(api, "_auth_headers", _headers)
    return api


# Every call the integration makes, as calls on the client. Built lazily so a
# parametrised run only creates the coroutine it actually awaits.
def _reads(api, session):
    return {
        "document": lambda: api.async_get_document(session, "babyData/babyUid_adam0001"),
        "collection": lambda: api.async_list_collection(session, "babyData/babyUid_adam0001/growth"),
        "query": lambda: api.async_run_query(session, "babyData/babyUid_adam0001", {}),
        # A write carries the same bearer token as a read, so it has to answer a
        # rejection the same way — this is the assertion that keeps the two paths
        # from drifting apart.
        "write": lambda: api.async_commit(
            session, "babyData/babyUid_adam0001/dailyActions/x", {"notes": "n"}
        ),
    }


@pytest.mark.parametrize("read", ["document", "collection", "query", "write"])
async def test_a_rejected_token_asks_for_reauthentication_on_every_call(monkeypatch, read):
    api = _api(monkeypatch, BabyDaybookApiError("nope", status=401, code="401"))
    calls = _reads(api, _Session())

    with pytest.raises(BabyDaybookAuthError):
        await calls[read]()


@pytest.mark.parametrize("read", ["document", "collection", "query", "write"])
async def test_a_denial_is_not_confused_with_a_throttle(monkeypatch, read):
    denial = _api(monkeypatch, BabyDaybookApiError("no", status=403, code="PERMISSION_DENIED"))
    throttle = _api(
        monkeypatch, BabyDaybookApiError("slow down", status=403, code="rateLimitExceeded")
    )

    with pytest.raises(BabyDaybookPermissionError):
        await _reads(denial, _Session())[read]()

    # A throttled caller is not a decision: it stays a plain, retryable error.
    with pytest.raises(BabyDaybookApiError) as err:
        await _reads(throttle, _Session())[read]()
    assert not isinstance(err.value, (BabyDaybookPermissionError, BabyDaybookAuthError))


async def test_an_absent_document_is_not_an_error(monkeypatch):
    api = _api(monkeypatch, BabyDaybookApiError("gone", status=404))

    assert await api.async_get_document(_Session(), "babyData/babyUid_adam0001") is None


def _answering_api(monkeypatch, responses):
    """An api whose HTTP layer answers with the given payloads, in order."""
    api = BabyDaybookApi(None)

    async def _json(*args, **kwargs):
        return responses.pop(0)

    async def _headers(session):
        return {}

    monkeypatch.setattr(api, "_request_json", _json)
    monkeypatch.setattr(api, "_auth_headers", _headers)
    return api


def _document(uid):
    return {
        "name": f"projects/p/databases/(default)/documents/userData/user-123"
        f"/createdBabies/babyUid_{uid}",
        "fields": {},
    }


async def test_a_page_that_cannot_be_read_is_not_a_complete_listing(monkeypatch):
    """A partial listing must not read as a complete one, or omission is removal."""
    api = _answering_api(
        monkeypatch,
        [{"documents": [_document("adam0001")], "nextPageToken": "more"}, "not a page"],
    )

    with pytest.raises(BabyDaybookApiError):
        await api.async_list_collection(_Session(), "userData/user-123/createdBabies")


async def test_a_page_with_no_token_is_a_complete_listing(monkeypatch):
    """The guard is for unreadable pages, not for a listing that simply ends."""
    api = _answering_api(monkeypatch, [{"documents": [_document("adam0001")]}])

    listed = await api.async_list_collection(_Session(), "userData/user-123/createdBabies")

    assert len(listed) == 1
    assert listed[0]["id"] == "babyUid_adam0001"


async def test_a_query_that_cannot_be_read_is_not_an_empty_result(monkeypatch):
    """An empty result set means nothing is left, so it must be a real one."""
    api = _answering_api(monkeypatch, ["not a result set"])

    with pytest.raises(BabyDaybookApiError):
        await api.async_run_query(_Session(), "babyData/babyUid_adam0001", {})


async def test_a_document_that_cannot_be_read_is_not_a_missing_document(monkeypatch):
    """A body that is not a document must not read as "gone from the account"."""
    api = _answering_api(monkeypatch, ["not a document"])

    with pytest.raises(BabyDaybookApiError):
        await api.async_get_document(_Session(), "babyData/babyUid_adam0001")


async def test_a_document_without_a_name_is_not_a_missing_document(monkeypatch):
    """The same for an object that carries no document in it."""
    api = _answering_api(monkeypatch, [{"error": "shaped like something else"}])

    with pytest.raises(BabyDaybookApiError):
        await api.async_get_document(_Session(), "babyData/babyUid_adam0001")


async def test_a_membership_link_is_read_as_the_bare_uid(monkeypatch):
    """The app names its link documents ``babyUid_<uid>`` and stores no uid field.

    Left prefixed, that uid matches no saved selection, and the account looks
    like it has none of its babies any more — which is what the coordinator
    compares membership against, so the whole poll comes out empty.
    """
    accepted = {
        "name": "projects/p/databases/(default)/documents/userData/user-123"
        "/acceptedInvites/babyUid_adam0001",
        "fields": {"acceptedMillis": {"integerValue": "1754998659691"}},
    }
    api = _answering_api(monkeypatch, [{"documents": []}, {"documents": [accepted]}])

    assert await api.async_list_baby_uids(_Session()) == ["adam0001"]


async def test_a_link_that_names_its_own_baby_uid_is_believed(monkeypatch):
    """A created-baby link carrying ``babyUid`` uses it, prefix or not."""
    created = {
        "name": "projects/p/databases/(default)/documents/userData/user-123"
        "/createdBabies/babyUid_adam0001",
        "fields": {"babyUid": {"stringValue": "adam0001"}},
    }
    api = _answering_api(monkeypatch, [{"documents": [created]}, {"documents": []}])

    assert await api.async_list_baby_uids(_Session()) == ["adam0001"]


async def test_the_incremental_read_follows_the_write_timestamp(monkeypatch):
    """The log is followed by ``svt``: the only field the backend indexes there.

    A ``startMillis`` filter or sort is refused outright (400, "requires a
    COLLECTION_DESC index"), so the query may not mention it at all.
    """
    api = _answering_api(monkeypatch, [[]])
    captured: dict = {}
    real = api.async_run_query

    async def _capture(session, parent, query):
        captured["parent"] = parent
        captured["query"] = query
        return await real(session, parent, query)

    monkeypatch.setattr(api, "async_run_query", _capture)

    await api.async_list_actions_changed_since(
        _Session(), "adam0001", datetime(2026, 12, 28, 6, 0, tzinfo=UTC)
    )

    assert captured["parent"] == "babyData/babyUid_adam0001"
    structured = captured["query"]["structuredQuery"]
    assert structured["from"] == [{"collectionId": "dailyActions"}]
    assert structured["where"]["fieldFilter"] == {
        "field": {"fieldPath": "svt"},
        "op": "GREATER_THAN",
        "value": {"timestampValue": "2026-12-28T06:00:00Z"},
    }
    assert structured["orderBy"] == [
        {"field": {"fieldPath": "svt"}, "direction": "ASCENDING"},
        {"field": {"fieldPath": "__name__"}, "direction": "ASCENDING"},
    ]


async def test_the_log_listing_returns_the_rows_oldest_first(monkeypatch):
    """The listing is the whole ``dailyActions`` collection, ordered by start."""
    documents = [
        {"name": "projects/p/databases/(default)/documents/babyData/babyUid_adam0001"
                 "/dailyActions/b",
         "fields": {"uid": {"stringValue": "b"}, "startMillis": {"integerValue": "2000"}}},
        {"name": "projects/p/databases/(default)/documents/babyData/babyUid_adam0001"
                 "/dailyActions/a",
         "fields": {"uid": {"stringValue": "a"}, "startMillis": {"integerValue": "1000"}}},
    ]
    api = _answering_api(monkeypatch, [{"documents": documents}])

    listed = await api.async_list_actions(_Session(), "adam0001")

    assert [row["uid"] for row in listed] == ["a", "b"]


def _activity_document(uid: str, stamp: str | None) -> dict:
    """One ``dailyActions`` document, named the way Firestore names them."""
    fields = {"uid": {"stringValue": uid}}
    if stamp is not None:
        fields["svt"] = {"timestampValue": stamp}
    return {
        "name": f"{DOCUMENT_ROOT}/babyData/babyUid_adam0001/dailyActions/{uid}",
        "fields": fields,
    }


def _paging_api(monkeypatch, documents):
    """An api whose runQuery enforces the limit and pages off the cursor sent.

    The continuation is read out of the ``startAt`` values, so the client gets
    exactly what the backend would give a client that stopped at page one: that
    same page, for ever.
    """
    api = BabyDaybookApi(None)
    calls: list[dict] = []

    async def _json(method, url, **kwargs):
        # A client that pages for ever must fail here rather than hang the suite.
        assert len(calls) < MAX_INCREMENT_PAGES + 5, "the client kept asking"
        structured = kwargs["json_body"]["structuredQuery"]
        cursor = structured.get("startAt", {}).get("values")
        start = 0
        if cursor:
            named = cursor[-1]["referenceValue"].rsplit("/", 1)[-1]
            start = 1 + next(
                index
                for index, document in enumerate(documents)
                if document["name"].rsplit("/", 1)[-1] == named
            )
        calls.append(structured)
        page = documents[start : start + structured["limit"]]
        return [{"document": document} for document in page]

    async def _headers(session):
        return {}

    monkeypatch.setattr(api, "_request_json", _json)
    monkeypatch.setattr(api, "_auth_headers", _headers)
    return api, calls


SINCE = datetime(2026, 12, 28, 5, 0, tzinfo=UTC)


async def test_the_increment_is_drained_instead_of_stopping_at_one_page(monkeypatch):
    """A full page must not become the answer for ever.

    ``svt`` stamps a bulk rewrite of many rows within seconds of each other, so
    a page can be filled with rows the caller already holds. Reading only that
    page leaves the cursor exactly where it was and the rows behind it unseen
    until the next daily listing, which is what makes a successful poll report no
    progress at all.
    """
    documents = [
        _activity_document(f"r{index}", f"2026-12-28T06:{index:02d}:00Z") for index in range(7)
    ]
    api, calls = _paging_api(monkeypatch, documents)

    page = await api.async_list_actions_changed_since(_Session(), "adam0001", SINCE, limit=3)

    assert [row["uid"] for row in page.rows] == [f"r{index}" for index in range(7)]
    assert len(calls) == 3
    # The next page is asked for by cursor, never by position: an ``offset`` is
    # billed a read for every document it skips.
    assert "startAt" not in calls[0]
    assert "offset" not in calls[1]
    # The filter is what pins rows that share a write time to every poll: a walk
    # with a row to stand on asks by position only.
    assert "where" in calls[0] and "where" not in calls[1]
    assert calls[1]["startAt"] == {
        "values": [
            {"timestampValue": "2026-12-28T06:02:00Z"},
            {
                "referenceValue": f"{DOCUMENT_ROOT}/babyData"
                "/babyUid_adam0001/dailyActions/r2"
            },
        ],
        "before": False,
    }


async def test_rows_that_share_a_write_time_cross_a_page_by_name(monkeypatch):
    """One ``svt`` for several rows cannot be ordered by position alone, which is
    what the document name in the cursor is for."""
    documents = [_activity_document(f"t{index}", "2026-12-28T06:00:00Z") for index in range(4)]
    api, calls = _paging_api(monkeypatch, documents)

    page = await api.async_list_actions_changed_since(_Session(), "adam0001", SINCE, limit=3)

    assert [row["uid"] for row in page.rows] == ["t0", "t1", "t2", "t3"]
    assert len(calls) == 2
    assert calls[1]["startAt"]["values"][1]["referenceValue"].endswith("dailyActions/t2")


async def test_a_page_whose_last_row_has_no_write_time_is_not_continued(monkeypatch):
    """Nothing to order the next page by: what was read stands, and the next poll
    asks again from the cursor this read moves."""
    documents = [
        _activity_document("a0", "2026-12-28T06:00:00Z"),
        _activity_document("a1", "2026-12-28T06:01:00Z"),
        _activity_document("a2", "2026-12-28T06:02:00Z"),
        _activity_document("a3", "2026-12-28T06:03:00Z"),
        _activity_document("a4", "2026-12-28T06:04:00Z"),
        _activity_document("a5", None),
    ]
    api, calls = _paging_api(monkeypatch, documents)

    page = await api.async_list_actions_changed_since(_Session(), "adam0001", SINCE, limit=3)

    assert [row["uid"] for row in page.rows] == [f"a{index}" for index in range(6)]
    assert len(calls) == 2


async def test_a_backend_that_repeats_a_page_ends_the_drain(monkeypatch):
    """The drain is bounded: a backend that keeps answering with the same full
    page must not spin a poll, whatever it says about the cursor."""
    api = BabyDaybookApi(None)
    calls = 0

    async def _json(method, url, **kwargs):
        nonlocal calls
        # The same valve as the paging fake: a client that never stops fails.
        calls += 1
        assert calls < MAX_INCREMENT_PAGES + 5, "the client kept asking"
        page = [_activity_document(f"p{index}", "2026-12-28T06:00:00Z") for index in range(3)]
        return [{"document": document} for document in page]

    async def _headers(session):
        return {}

    monkeypatch.setattr(api, "_request_json", _json)
    monkeypatch.setattr(api, "_auth_headers", _headers)

    page = await api.async_list_actions_changed_since(_Session(), "adam0001", SINCE, limit=3)

    assert calls == MAX_INCREMENT_PAGES
    assert len(page.rows) == 3 * MAX_INCREMENT_PAGES
    # Stopping at the cap is not the end of the result, and the caller has to be
    # able to tell: what came back may be superseded by a row beyond the cap.
    assert page.exhausted is False


async def test_a_walk_with_a_row_to_stand_on_does_not_reread_its_ties(monkeypatch):
    """Standing on a row is what takes its ties out of the next read.

    A time anchor brings back every row that shares the newest write time — on
    every poll, for as long as nothing newer is written. The position returned
    with the rows is the exact place the walk stopped, so the next read asks for
    what comes after it and nothing else.
    """
    documents = [
        _activity_document(f"t{index}", "2026-12-28T06:00:00Z") for index in range(4)
    ]
    api, calls = _paging_api(monkeypatch, documents)

    first = await api.async_list_actions_changed_since(_Session(), "adam0001", SINCE, limit=4)

    assert [row["uid"] for row in first.rows] == ["t0", "t1", "t2", "t3"]
    assert first.position == ActionPosition(
        svt=datetime(2026, 12, 28, 6, 0, tzinfo=UTC),
        path="babyData/babyUid_adam0001/dailyActions/t3",
    )

    # Nothing was written since: standing on the last row reads nothing at all.
    again = await api.async_list_actions_changed_since(
        _Session(), "adam0001", position=first.position, limit=4
    )

    assert again.rows == []
    # A read that found nothing leaves the walk exactly where it was, which is
    # what makes a failed poll safe too.
    assert again.position == first.position
    assert "where" not in calls[-1]
    assert calls[-1]["startAt"]["values"][1]["referenceValue"].endswith("dailyActions/t3")


async def test_a_listing_sorts_times_that_arrive_as_strings(monkeypatch):
    """Numeric fields arrive as strings on some rows, and a key that mixes them
    raises TypeError — which nothing here reads as a failed read, so the poll
    would retry the same listing for ever. The listing sorts on the number."""
    documents = [
        {"name": f"{DOCUMENT_ROOT}/babyData/babyUid_adam0001/dailyActions/b",
         "fields": {"uid": {"stringValue": "b"}, "startMillis": {"stringValue": "2000"}}},
        {"name": f"{DOCUMENT_ROOT}/babyData/babyUid_adam0001/dailyActions/a",
         "fields": {"uid": {"stringValue": "a"}, "startMillis": {"stringValue": "1000"}}},
        {"name": f"{DOCUMENT_ROOT}/babyData/babyUid_adam0001/dailyActions/c",
         "fields": {"uid": {"stringValue": "c"}, "startMillis": {"integerValue": "1500"}}},
    ]
    api = _answering_api(monkeypatch, [{"documents": documents}])

    listed = await api.async_list_actions(_Session(), "adam0001")

    assert [row["uid"] for row in listed] == ["a", "c", "b"]


async def test_a_growth_listing_sorts_times_that_arrive_as_strings(monkeypatch):
    """The same for the growth readings, which sort newest first."""
    documents = [
        {"name": f"{DOCUMENT_ROOT}/babyData/babyUid_adam0001/growth/older",
         "fields": {"uid": {"stringValue": "older"}, "dateMillis": {"stringValue": "1000"}}},
        {"name": f"{DOCUMENT_ROOT}/babyData/babyUid_adam0001/growth/newer",
         "fields": {"uid": {"stringValue": "newer"}, "dateMillis": {"integerValue": "2000"}}},
    ]
    api = _answering_api(monkeypatch, [{"documents": documents}])

    listed = await api.async_list_growth(_Session(), "adam0001")

    assert [row["uid"] for row in listed] == ["newer", "older"]


# ---------------------------------------------------------------------------
# Writes
# ---------------------------------------------------------------------------


def _capturing_api(monkeypatch, response=None):
    """An api that records the request it was asked to make, and answers."""
    api = BabyDaybookApi(None)
    calls: list[dict] = []

    async def _json(method, url, *, headers=None, params=None, json_body=None):
        calls.append({"method": method, "url": url, "params": params, "json_body": json_body})
        if response is not None:
            return response
        return {"writeResults": [{"updateTime": "2026-12-31T07:00:00.000000Z"}]}

    async def _headers(session):
        return {}

    monkeypatch.setattr(api, "_request_json", _json)
    monkeypatch.setattr(api, "_auth_headers", _headers)
    return api, calls


def _a_diaper(uid="deadbeefdeadbeefdeadbeefdeadbeef"):
    return build_record(
        activity_type=TYPE_DIAPER,
        user_uid="user-123",
        baby_uid="adam0001",
        start_millis=1_750_000_000_000,
        uid=uid,
        pee=True,
    )


async def test_a_write_commits_to_the_document_the_app_uses(monkeypatch):
    """One request, to ``:commit``, naming the record's own document path."""
    api, calls = _capturing_api(monkeypatch)
    built = _a_diaper()

    await api.async_commit(_Session(), daily_action_path("adam0001", built["uid"]), built)

    assert calls[0]["method"] == "POST"
    assert calls[0]["url"] == f"{FIRESTORE_URL}:commit"
    write = calls[0]["json_body"]["writes"][0]
    assert write["update"]["name"] == (
        f"{DOCUMENT_ROOT}/babyData/babyUid_adam0001/dailyActions/{built['uid']}"
    )


async def test_a_write_asks_the_server_to_stamp_svt(monkeypatch):
    """The whole read path follows ``svt``, so a write has to move it.

    Without the transform our own row would be invisible to our own incremental
    read and to the live stream, and only a full re-listing would ever show it.
    """
    api, calls = _capturing_api(monkeypatch)

    await api.async_commit(_Session(), "babyData/babyUid_adam0001/dailyActions/x", _a_diaper())

    write = calls[0]["json_body"]["writes"][0]
    assert write["updateTransforms"] == [
        {"fieldPath": "svt", "setToServerValue": "REQUEST_TIME"}
    ]
    assert "svt" not in write["update"]["fields"]


async def test_a_write_sends_the_apps_own_encoding(monkeypatch):
    """The flags as native 0/1, the millis as integers, the mask on every field."""
    api, calls = _capturing_api(monkeypatch)
    built = _a_diaper()

    await api.async_commit(_Session(), daily_action_path("adam0001", built["uid"]), built)

    write = calls[0]["json_body"]["writes"][0]
    fields = write["update"]["fields"]
    assert fields["pee"] == {"integerValue": "1"}
    assert fields["poo"] == {"integerValue": "0"}
    assert fields["startMillis"] == {"integerValue": "1750000000000"}
    assert write["updateMask"]["fieldPaths"] == list(built)


async def test_a_create_can_insist_on_being_a_create(monkeypatch):
    api, calls = _capturing_api(monkeypatch)

    await api.async_commit(
        _Session(), "babyData/babyUid_adam0001/dailyActions/x", _a_diaper(), exists=False
    )

    assert calls[0]["json_body"]["writes"][0]["currentDocument"] == {"exists": False}


async def test_a_commit_that_reports_a_refused_write_is_not_a_success(monkeypatch):
    """A commit answers 200 with a per-write status.

    A refusal that arrives this way must be raised, not returned as a write that
    happened — a caller that logged a diaper has to be able to know it did not.
    """
    api, _ = _capturing_api(
        monkeypatch,
        {"writeResults": [{"status": {"code": 9, "message": "FAILED_PRECONDITION"}}]},
    )

    with pytest.raises(BabyDaybookApiError) as err:
        await api.async_commit(_Session(), "babyData/babyUid_adam0001/dailyActions/x", _a_diaper())
    assert "FAILED_PRECONDITION" in str(err.value)


async def test_a_commit_that_is_not_an_object_is_not_a_write(monkeypatch):
    api, _ = _capturing_api(monkeypatch, "not a commit result")

    with pytest.raises(BabyDaybookApiError):
        await api.async_commit(_Session(), "babyData/babyUid_adam0001/dailyActions/x", _a_diaper())


def test_a_document_path_is_the_apps_own_layout():
    assert daily_action_path("adam0001", "x") == "babyData/babyUid_adam0001/dailyActions/x"
    # An already-prefixed uid is not prefixed twice.
    assert daily_action_path("babyUid_adam0001", "x") == "babyData/babyUid_adam0001/dailyActions/x"
