"""The Firestore Listen client: target shape, response translation, reconnect."""

from __future__ import annotations

import pytest

from custom_components.baby_daybook import listen as listen_module
from custom_components.baby_daybook.api import (
    BabyDaybookAuthError,
    BabyDaybookConnectionError,
)
from custom_components.baby_daybook.listen import (
    ActivityStream,
    ActivityStreamError,
    ActivityStreamEvent,
)
from custom_components.baby_daybook.webchannel import WebChannelError

BABY = "sJLMBABY"
DOC = (
    "projects/baby-daybook-app/databases/(default)/documents/"
    f"babyData/babyUid_{BABY}/dailyActions/row1"
)


def make_stream() -> ActivityStream:
    return ActivityStream(object(), object(), object(), BABY)


def test_request_targets_the_babys_collection() -> None:
    request = make_stream().request()
    assert request["database"] == "projects/baby-daybook-app/databases/(default)"
    target = request["addTarget"]
    assert target["targetId"] == 2
    assert target["query"]["parent"].endswith(f"/documents/babyData/babyUid_{BABY}")
    assert target["query"]["structuredQuery"] == {
        "from": [{"collectionId": "dailyActions"}]
    }
    # No resume token before anything has been streamed.
    assert "resumeToken" not in target


def test_request_carries_the_resume_token_once_seen() -> None:
    stream = make_stream()
    stream._resume_token = "RESUME-1"
    assert stream.request()["addTarget"]["resumeToken"] == "RESUME-1"


def test_translate_records_the_resume_token_from_a_target_change() -> None:
    stream = make_stream()
    event = stream._translate(
        {"targetChange": {"targetChangeType": "CURRENT", "resumeToken": "T-9"}}
    )
    assert event is not None
    assert event.snapshot_complete is True
    assert event.resume_token == "T-9"
    assert stream._resume_token == "T-9"


def test_translate_raises_when_the_target_is_refused() -> None:
    stream = make_stream()
    with pytest.raises(ActivityStreamError):
        stream._translate(
            {
                "targetChange": {
                    "targetChangeType": "REMOVE",
                    "cause": {"message": "Invalid database"},
                }
            }
        )


def test_translate_turns_a_document_change_into_a_row() -> None:
    stream = make_stream()
    event = stream._translate(
        {
            "documentChange": {
                "document": {
                    "name": DOC,
                    "fields": {"type": {"stringValue": "bottle"}},
                }
            }
        }
    )
    assert event is not None
    assert event.rows == [{"type": "bottle"}]
    assert event.removed == []


def test_translate_treats_a_removed_document_change_as_a_removal() -> None:
    stream = make_stream()
    event = stream._translate(
        {"documentChange": {"document": {"name": DOC}, "removed": True}}
    )
    assert event is not None
    assert event.rows == []
    assert event.removed == [f"babyData/babyUid_{BABY}/dailyActions/row1"]


def test_translate_handles_a_real_document_delete() -> None:
    stream = make_stream()
    event = stream._translate({"documentDelete": {"document": DOC}})
    assert event is not None
    assert event.removed == [f"babyData/babyUid_{BABY}/dailyActions/row1"]


def test_translate_ignores_a_target_add() -> None:
    stream = make_stream()
    assert stream._translate({"targetChange": {"targetChangeType": "ADD"}}) is None


@pytest.mark.asyncio
async def test_stream_reconnects_after_a_drop(monkeypatch: pytest.MonkeyPatch) -> None:
    """A dropped stream is reopened, not abandoned: the acceptance criterion."""
    monkeypatch.setattr(listen_module, "RECONNECT_INITIAL_SECONDS", 0.0)
    monkeypatch.setattr(listen_module, "RECONNECT_JITTER", 0.0)

    sessions = {"count": 0}

    def fake_one_session(self):
        async def gen():
            sessions["count"] += 1
            yield ActivityStreamEvent(
                snapshot_complete=True, resume_token=f"T-{sessions['count']}"
            )
            raise WebChannelError("dropped")

        return gen()

    monkeypatch.setattr(ActivityStream, "_one_session", fake_one_session)

    stream = make_stream()
    events = []
    drops = 0
    iterator = stream.stream()
    async for event in iterator:
        if event.dropped:
            drops += 1
            continue
        events.append(event)
        if len(events) >= 3:
            break
    await iterator.aclose()

    assert len(events) == 3
    # Three sessions: the later two are reconnects after a drop, and each drop is
    # announced so the consumer can mark its reading held.
    assert sessions["count"] == 3
    assert drops == 2
    assert events[-1].resume_token == "T-3"


def test_a_token_from_a_partial_snapshot_is_not_resumed_from() -> None:
    """The server may send a token before the snapshot it belongs to completes."""
    stream = make_stream()

    stream._translate(
        {"targetChange": {"targetChangeType": "ADD", "resumeToken": "T-partial"}}
    )

    # Not committed: the coordinator may still discard this snapshot, and
    # resuming from its token would skip the rows it had already sent.
    assert stream._resume_token is None
    assert stream.request()["addTarget"].get("resumeToken") is None

    # The snapshot's own CURRENT is what makes its token resumable.
    stream._translate(
        {"targetChange": {"targetChangeType": "CURRENT", "resumeToken": "T-full"}}
    )
    assert stream._resume_token == "T-full"
    assert stream.request()["addTarget"]["resumeToken"] == "T-full"


def test_a_token_after_current_is_committed_at_once() -> None:
    """The resume point must advance with the live stream, not stall at CURRENT."""
    stream = make_stream()
    stream._translate(
        {"targetChange": {"targetChangeType": "CURRENT", "resumeToken": "T-1"}}
    )

    stream._translate(
        {"targetChange": {"targetChangeType": "NO_CHANGE", "resumeToken": "T-2"}}
    )

    # Held back, a reconnect would ask the server for changes the live stream
    # has already delivered.
    assert stream._resume_token == "T-2"
    assert stream.request()["addTarget"]["resumeToken"] == "T-2"


def test_a_new_session_holds_tokens_until_its_own_snapshot() -> None:
    stream = make_stream()
    stream._translate(
        {"targetChange": {"targetChangeType": "CURRENT", "resumeToken": "T-1"}}
    )
    stream._translate(
        {"targetChange": {"targetChangeType": "NO_CHANGE", "resumeToken": "T-2"}}
    )
    assert stream._resume_token == "T-2"

    stream._begin_session()
    stream._translate(
        {"targetChange": {"targetChangeType": "ADD", "resumeToken": "T-3"}}
    )

    # The new session's partial snapshot is discardable again, so its token is
    # only held: T-2 is the last state the coordinator keeps in full.
    assert stream._resume_token == "T-2"
    assert stream._pending_resume_token == "T-3"


def test_reset_clears_a_pending_token_too() -> None:
    stream = make_stream()
    stream._translate(
        {"targetChange": {"targetChangeType": "ADD", "resumeToken": "T-partial"}}
    )

    event = stream._translate({"targetChange": {"targetChangeType": "RESET"}})

    assert event is not None and event.reset is True
    assert stream._resume_token is None
    assert stream._pending_resume_token is None
    assert stream.request()["addTarget"].get("resumeToken") is None

    # The rebuilt snapshot's tokens are held again until its own CURRENT.
    stream._translate(
        {"targetChange": {"targetChangeType": "ADD", "resumeToken": "T-rebuilt"}}
    )
    assert stream._resume_token is None
    assert stream._pending_resume_token == "T-rebuilt"


def test_reset_after_a_completed_snapshot_reopens_the_phase() -> None:
    """RESET has to clear the phase of a session that had reached CURRENT."""
    stream = make_stream()
    stream._translate(
        {"targetChange": {"targetChangeType": "CURRENT", "resumeToken": "T-1"}}
    )
    stream._translate(
        {"targetChange": {"targetChangeType": "NO_CHANGE", "resumeToken": "T-2"}}
    )
    assert stream._snapshot_done is True

    event = stream._translate({"targetChange": {"targetChangeType": "RESET"}})

    assert event is not None and event.reset is True
    assert stream._snapshot_done is False
    assert stream._resume_token is None
    assert stream._pending_resume_token is None
    assert stream.request()["addTarget"].get("resumeToken") is None

    # The rebuilt snapshot is discardable again, so its tokens are only held.
    stream._translate(
        {"targetChange": {"targetChangeType": "ADD", "resumeToken": "T-rebuilt"}}
    )
    assert stream._resume_token is None
    assert stream._pending_resume_token == "T-rebuilt"


def test_translate_reset_rebuilds_the_snapshot() -> None:
    stream = make_stream()
    stream._resume_token = "stale"
    event = stream._translate({"targetChange": {"targetChangeType": "RESET"}})
    assert event is not None
    assert event.reset is True
    # The discarded state's token cannot be resumed from.
    assert stream._resume_token is None


def test_translate_an_unauthenticated_removal_is_an_auth_failure() -> None:
    stream = make_stream()
    with pytest.raises(BabyDaybookAuthError):
        stream._translate(
            {"targetChange": {"targetChangeType": "REMOVE", "cause": {"code": 16}}}
        )


async def test_stream_reports_a_401_as_an_auth_failure(monkeypatch) -> None:
    def fake_one_session(self):
        async def gen():
            raise WebChannelError("unauthorized", status=401)
            yield  # pragma: no cover - makes this an async generator

        return gen()

    monkeypatch.setattr(ActivityStream, "_one_session", fake_one_session)

    with pytest.raises(BabyDaybookAuthError):
        async for _ in make_stream().stream():
            pass


async def test_stream_retries_a_temporary_api_failure(monkeypatch) -> None:
    monkeypatch.setattr(listen_module, "RECONNECT_INITIAL_SECONDS", 0.0)
    monkeypatch.setattr(listen_module, "RECONNECT_JITTER", 0.0)
    sessions = {"count": 0}

    def fake_one_session(self):
        async def gen():
            sessions["count"] += 1
            if sessions["count"] == 1:
                raise BabyDaybookConnectionError("the backend timed out")
            yield ActivityStreamEvent(snapshot_complete=True, resume_token="T")

        return gen()

    monkeypatch.setattr(ActivityStream, "_one_session", fake_one_session)

    events = []
    iterator = make_stream().stream()
    async for event in iterator:
        if event.dropped:
            continue
        events.append(event)
        break
    await iterator.aclose()

    assert sessions["count"] == 2
    assert events[0].snapshot_complete is True


async def test_a_refused_target_keeps_backing_off(monkeypatch) -> None:
    """A target refused every time must not retry at the initial delay forever."""
    delays: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        delays.append(seconds)

    monkeypatch.setattr(listen_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(listen_module, "RECONNECT_JITTER", 0.0)

    def fake_one_session(self):
        async def gen():
            yield ActivityStreamEvent(opening=True, replaces_snapshot=True)
            raise ActivityStreamError("the target was refused")

        return gen()

    monkeypatch.setattr(ActivityStream, "_one_session", fake_one_session)

    iterator = make_stream().stream()
    async for _event in iterator:
        if len(delays) >= 4:
            break
    await iterator.aclose()

    assert delays[:4] == [1.0, 2.0, 4.0, 8.0]


async def test_a_good_session_resets_the_backoff(monkeypatch) -> None:
    delays: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        delays.append(seconds)

    monkeypatch.setattr(listen_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(listen_module, "RECONNECT_JITTER", 0.0)
    sessions = {"count": 0}

    def fake_one_session(self):
        async def gen():
            sessions["count"] += 1
            if sessions["count"] == 1:
                # The first session never delivers a snapshot, so the backoff has
                # grown before the second one works.
                raise WebChannelError("down")
            yield ActivityStreamEvent(snapshot_complete=True, resume_token="T")
            raise WebChannelError("down again")

        return gen()

    monkeypatch.setattr(ActivityStream, "_one_session", fake_one_session)

    iterator = make_stream().stream()
    async for _event in iterator:
        if len(delays) >= 2:
            break
    await iterator.aclose()

    # 1 s for the failure that never got a snapshot, then 1 s again: the snapshot
    # that did arrive cleared the count.
    assert delays[:2] == [1.0, 1.0]


async def test_the_backoff_does_not_overflow_over_a_long_outage(monkeypatch) -> None:
    """``2 ** attempt`` raises well before the 60 s cap would apply."""
    monkeypatch.setattr(listen_module, "RECONNECT_INITIAL_SECONDS", 0.0)
    monkeypatch.setattr(listen_module, "RECONNECT_JITTER", 0.0)

    def fake_one_session(self):
        async def gen():
            raise WebChannelError("down")
            yield  # pragma: no cover - makes this an async generator

        return gen()

    monkeypatch.setattr(ActivityStream, "_one_session", fake_one_session)

    drops = 0
    iterator = make_stream().stream()
    async for event in iterator:
        if event.dropped:
            drops += 1
            if drops >= 1100:  # past ``2 ** 1024``
                break
    await iterator.aclose()

    assert drops == 1100
