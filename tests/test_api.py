"""How the client turns Firestore's rejections into integration errors.

Every read shape (document, collection listing, query) carries the same bearer
token, so they must all answer a rejection the same way: a 401 is a
reauthentication, a 403 that names a denial is a decision the retry loop cannot
change, and a 403 from a throttle is an ordinary failure.
"""

from __future__ import annotations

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
