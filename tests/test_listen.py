"""The Firestore Listen client: target shape, response translation, reconnect."""

from __future__ import annotations

import pytest

from custom_components.baby_daybook import listen as listen_module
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
