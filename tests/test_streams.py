"""The coordinator's live activity streams: buffering, publishing, holds."""

from __future__ import annotations

from homeassistant.util import dt as dt_util

from custom_components.baby_daybook.api import BabyDaybookSession
from custom_components.baby_daybook.coordinator import (
    BabyData,
    BabyDaybookCoordinator,
    BabyDaybookData,
)
from custom_components.baby_daybook.listen import ActivityStreamEvent

UID = "baby1"


def recent_millis() -> int:
    return int(dt_util.now().timestamp() * 1000)


def make_coordinator(hass, *, stream_factory=None) -> BabyDaybookCoordinator:
    return BabyDaybookCoordinator(
        hass,
        api=object(),
        session=BabyDaybookSession("refresh", user_id="user1"),
        websession=object(),
        stream_factory=stream_factory,
    )


def with_baby(coordinator: BabyDaybookCoordinator, **kwargs) -> BabyData:
    baby = BabyData(uid=UID, profile={"name": "Adam"}, **kwargs)
    coordinator.data = BabyDaybookData(babies={UID: baby})
    return baby


async def test_snapshot_rows_are_buffered_until_the_snapshot_completes(hass) -> None:
    coordinator = make_coordinator(hass)
    baby = with_baby(coordinator)
    row = {"uid": "r1", "startMillis": recent_millis(), "type": "bottle"}

    coordinator._apply_stream_event(UID, ActivityStreamEvent(rows=[row]))

    # Applied to what is held, but not yet published: the snapshot is not complete.
    assert [r["uid"] for r in baby.activities] == ["r1"]
    assert baby.stream_live is False
    assert baby.summary is None

    coordinator._apply_stream_event(
        UID, ActivityStreamEvent(snapshot_complete=True, resume_token="T-1")
    )

    assert baby.stream_live is True
    assert baby.summary is not None


async def test_a_change_after_the_snapshot_is_published_at_once(hass) -> None:
    coordinator = make_coordinator(hass)
    baby = with_baby(
        coordinator,
        activities=[{"uid": "r1", "startMillis": recent_millis(), "type": "bottle"}],
        stream_live=True,
    )

    coordinator._apply_stream_event(
        UID,
        ActivityStreamEvent(
            rows=[{"uid": "r2", "startMillis": recent_millis(), "type": "diaper_change"}]
        ),
    )

    assert {r["uid"] for r in baby.activities} == {"r1", "r2"}
    assert baby.summary is not None
    assert baby.stream_live is True


async def test_a_removed_document_leaves_the_held_log(hass) -> None:
    coordinator = make_coordinator(hass)
    baby = with_baby(
        coordinator,
        activities=[{"uid": "r1", "startMillis": recent_millis()}],
        stream_live=True,
    )

    coordinator._apply_stream_event(
        UID,
        ActivityStreamEvent(removed=[f"babyData/babyUid_{UID}/dailyActions/r1"]),
    )

    assert baby.activities == []


async def test_a_soft_deleted_row_is_dropped(hass) -> None:
    coordinator = make_coordinator(hass)
    baby = with_baby(
        coordinator,
        activities=[{"uid": "r1", "startMillis": recent_millis()}],
        stream_live=True,
    )

    coordinator._apply_stream_event(
        UID,
        ActivityStreamEvent(
            rows=[{"uid": "r1", "startMillis": recent_millis(), "deleted": 1}]
        ),
    )

    assert baby.activities == []


async def test_a_drop_marks_the_reading_held(hass) -> None:
    coordinator = make_coordinator(hass)
    baby = with_baby(coordinator, stream_live=True)

    coordinator._apply_stream_event(UID, ActivityStreamEvent(dropped=True))

    assert baby.stream_live is False
    assert baby.stale_since is not None


async def test_sync_streams_starts_and_stops_one_per_baby(hass) -> None:
    created: list[str] = []

    class FakeStream:
        def __init__(self, http, api, session, uid):
            created.append(uid)

        async def aclose(self) -> None:
            return None

        async def stream(self):
            if False:  # pragma: no cover - async generator
                yield

    coordinator = make_coordinator(hass, stream_factory=FakeStream)
    coordinator._sync_streams({UID})
    await hass.async_block_till_done()
    assert created == [UID]
    assert UID in coordinator._streams

    # A second sync does not open a second stream for the same baby.
    coordinator._sync_streams({UID})
    assert created == [UID]

    # A baby that left the selection has its stream stopped.
    coordinator._sync_streams(set())
    assert UID not in coordinator._streams
    await coordinator.async_shutdown()
