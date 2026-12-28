"""How the client turns Firestore's rejections into integration errors.

Every read shape (document, collection listing, query) carries the same bearer
token, so they must all answer a rejection the same way: a 401 is a
reauthentication, a 403 that names a denial is a decision the retry loop cannot
change, and a 403 from a throttle is an ordinary failure.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from custom_components.baby_daybook.api import (
    BabyDaybookApi,
    BabyDaybookApiError,
    BabyDaybookAuthError,
    BabyDaybookPermissionError,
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


# Every read the integration makes, as calls on the client. Built lazily so a
# parametrised run only creates the coroutine it actually awaits.
def _reads(api, session):
    return {
        "document": lambda: api.async_get_document(session, "babyData/babyUid_adam0001"),
        "collection": lambda: api.async_list_collection(session, "babyData/babyUid_adam0001/growth"),
        "query": lambda: api.async_run_query(session, "babyData/babyUid_adam0001", {}),
    }


@pytest.mark.parametrize("read", ["document", "collection", "query"])
async def test_a_rejected_token_asks_for_reauthentication_on_every_read(monkeypatch, read):
    api = _api(monkeypatch, BabyDaybookApiError("nope", status=401, code="401"))
    calls = _reads(api, _Session())

    with pytest.raises(BabyDaybookAuthError):
        await calls[read]()


@pytest.mark.parametrize("read", ["document", "collection", "query"])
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
    assert structured["orderBy"] == [{"field": {"fieldPath": "svt"}, "direction": "ASCENDING"}]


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
