"""The coordinator's live activity streams: snapshots, holds, publishing."""

from __future__ import annotations

from datetime import timedelta

from homeassistant.util import dt as dt_util

from custom_components.baby_daybook.api import BabyDaybookAuthError, BabyDaybookSession
from custom_components.baby_daybook.coordinator import (
    BabyData,
    BabyDaybookCoordinator,
    BabyDaybookData,
    payload_held_since,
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


async def test_rows_are_held_and_published_when_the_snapshot_completes(hass) -> None:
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


async def test_a_fresh_snapshot_replaces_the_held_log(hass) -> None:
    """A row that left the collection sends no deletion, so a snapshot replaces."""
    coordinator = make_coordinator(hass)
    baby = with_baby(
        coordinator, activities=[{"uid": "gone", "startMillis": recent_millis()}]
    )

    coordinator._apply_stream_event(
        UID, ActivityStreamEvent(opening=True, replaces_snapshot=True)
    )
    coordinator._apply_stream_event(
        UID, ActivityStreamEvent(rows=[{"uid": "kept", "startMillis": recent_millis()}])
    )
    # The snapshot's rows are collected apart, not merged into what is held.
    assert [r["uid"] for r in baby.activities] == ["gone"]

    coordinator._apply_stream_event(UID, ActivityStreamEvent(snapshot_complete=True))

    assert [r["uid"] for r in baby.activities] == ["kept"]
    assert baby.stream_live is True


async def test_a_resumed_session_merges_into_the_held_log(hass) -> None:
    coordinator = make_coordinator(hass)
    baby = with_baby(
        coordinator,
        activities=[{"uid": "held", "startMillis": recent_millis()}],
        stream_live=True,
    )

    coordinator._apply_stream_event(
        UID, ActivityStreamEvent(opening=True, replaces_snapshot=False)
    )
    coordinator._apply_stream_event(
        UID, ActivityStreamEvent(rows=[{"uid": "new", "startMillis": recent_millis()}])
    )
    coordinator._apply_stream_event(UID, ActivityStreamEvent(snapshot_complete=True))

    assert {r["uid"] for r in baby.activities} == {"held", "new"}


async def test_a_reset_rebuilds_the_snapshot(hass) -> None:
    coordinator = make_coordinator(hass)
    baby = with_baby(
        coordinator,
        activities=[{"uid": "old", "startMillis": recent_millis()}],
        stream_live=True,
    )

    coordinator._apply_stream_event(UID, ActivityStreamEvent(reset=True))
    coordinator._apply_stream_event(
        UID, ActivityStreamEvent(rows=[{"uid": "fresh", "startMillis": recent_millis()}])
    )
    coordinator._apply_stream_event(UID, ActivityStreamEvent(snapshot_complete=True))

    assert [r["uid"] for r in baby.activities] == ["fresh"]
    assert baby.stream_live is True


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


async def test_a_drop_holds_the_reading_until_the_stream_recovers(hass) -> None:
    coordinator = make_coordinator(hass)
    baby = with_baby(coordinator, stream_live=True)

    coordinator._apply_stream_event(UID, ActivityStreamEvent(dropped=True))

    assert baby.stream_live is False
    held = payload_held_since(baby)
    assert held is not None

    # A reconcile that succeeds must not clear the stream's hold: only the stream
    # can prove nothing was missed while it was down.
    baby.stale_since = None
    assert payload_held_since(baby) == held

    # The stream's own recovery is what clears it.
    coordinator._apply_stream_event(
        UID, ActivityStreamEvent(opening=True, replaces_snapshot=True)
    )
    coordinator._apply_stream_event(UID, ActivityStreamEvent(snapshot_complete=True))
    assert baby.stream_live is True
    assert payload_held_since(baby) is None


async def test_a_stream_event_does_not_reschedule_the_reconcile(hass) -> None:
    """Publishing a change must not move the membership/metadata clock."""
    coordinator = make_coordinator(hass)
    with_baby(
        coordinator,
        activities=[{"uid": "r1", "startMillis": recent_millis()}],
        stream_live=True,
    )
    calls = {"set_updated": 0, "listeners": 0}
    coordinator.async_set_updated_data = (  # type: ignore[method-assign]
        lambda data: calls.__setitem__("set_updated", calls["set_updated"] + 1)
    )
    coordinator.async_update_listeners = (  # type: ignore[method-assign]
        lambda: calls.__setitem__("listeners", calls["listeners"] + 1)
    )

    coordinator._apply_stream_event(
        UID, ActivityStreamEvent(rows=[{"uid": "r2", "startMillis": recent_millis()}])
    )

    assert calls["listeners"] == 1
    assert calls["set_updated"] == 0


async def test_the_reconcile_trims_a_live_babys_log(hass) -> None:
    coordinator = make_coordinator(hass)
    expired = int((dt_util.now() - timedelta(days=20)).timestamp() * 1000)
    baby = with_baby(
        coordinator,
        activities=[{"uid": "old", "startMillis": expired}],
        stream_live=True,
    )

    followed = await coordinator._async_refresh_activities(baby, dt_util.now())

    assert followed is True
    assert baby.activities == []


async def test_preserving_a_live_log_still_applies_retention(hass) -> None:
    """Committing a reconcile must not put back a row the window has aged out."""
    coordinator = make_coordinator(hass)
    expired = int((dt_util.now() - timedelta(days=20)).timestamp() * 1000)
    with_baby(
        coordinator,
        activities=[{"uid": "old", "startMillis": expired}],
        stream_live=True,
    )
    fresh = BabyData(
        uid=UID,
        profile={"name": "Adam"},
        activities=[{"uid": "r1", "startMillis": recent_millis()}],
    )
    data = BabyDaybookData(babies={UID: fresh})

    coordinator._preserve_live_logs(data, dt_util.now())

    committed = data.babies[UID]
    assert committed.activities == []
    assert committed.stream_live is True


async def test_a_consumer_that_ends_marks_the_reading_held(hass) -> None:
    """An ended consumer must not keep the baby looking live and registered."""
    coordinator = make_coordinator(hass)
    baby = with_baby(coordinator, stream_live=True)

    class FailingStream:
        async def aclose(self) -> None:
            return None

        def stream(self):
            async def gen():
                raise BabyDaybookAuthError("the token is gone", code="401")
                yield  # pragma: no cover - makes this an async generator

            return gen()

    stream = FailingStream()
    coordinator._streams[UID] = stream

    await coordinator._async_consume(UID, stream)

    assert UID not in coordinator._streams
    assert baby.stream_live is False
    assert payload_held_since(baby) is not None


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


async def test_sync_streams_is_inert_once_shutdown_started(hass) -> None:
    coordinator = make_coordinator(hass)
    await coordinator.async_shutdown()

    coordinator._sync_streams({UID})

    assert coordinator._streams == {}
