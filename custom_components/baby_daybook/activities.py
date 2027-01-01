"""Normalising the app's ``dailyActions``/``activities`` rows.

The phone app stores every logged event in a ``dailyActions``-shaped record. The
fields that matter here:

``uid``, ``type``, ``startMillis``, ``endMillis``, ``duration``, ``amount``,
``amountUnit``, ``volume``, ``temperature``, ``notes``, ``groupUid``,
``pauseMillis``, ``inProgress``, ``pee``, ``poo``, ``deleted`` and the boolean
flags that the app encodes as ``0``/``1``.

Two traps this module exists for:

* a still-running timer is stored with ``inProgress: 1`` and ``endMillis: 0``
  (not a missing field), so a naive "no end means running" test is wrong;
* ``deleted`` arrives as ``0``/``1`` on some rows and as a real boolean on
  others, and a soft-deleted row must never resurface.

Normalised records keep the raw payload for diagnostics under ``raw``, and are
otherwise plain dicts in the shape ``sleep.predict_sleep_schedule`` expects
(``startMillis``/``endMillis``/``deleted``/``inProgress``).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from .const import FEEDING_TYPES, TIMED_TYPES, TYPE_DIAPER, TYPE_SLEEPING

__all__ = [
    "activity_end_millis",
    "activity_in_window",
    "activity_moment",
    "activity_window_minutes",
    "coerce_bool",
    "coerce_int",
    "day_bounds",
    "is_diaper",
    "is_feeding",
    "is_running",
    "is_sleep",
    "normalize_activities",
    "normalize_activity",
    "sleep_duration_minutes",
    "sleep_overlap_minutes",
]


def coerce_bool(value: Any) -> bool:
    """The app writes booleans as ``0``/``1``, ``"0"``/``"1"`` or real booleans."""
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes"}
    return bool(value)


def coerce_int(value: Any, default: int | None = None) -> int | None:
    """Firestore integers arrive as strings; some rows arrive as floats."""
    if value is None:
        return default
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def normalize_activity(record: Mapping[str, Any]) -> dict[str, Any]:
    """Turn one Firestore activity row into the integration's internal shape."""
    start = coerce_int(record.get("startMillis"))
    raw_end = coerce_int(record.get("endMillis"))
    pause = coerce_int(record.get("pauseMillis"), coerce_int(record.get("pausedMillis"), 0)) or 0

    # A running timer is (inProgress=1, endMillis=0) or a missing end. Both mean
    # "no end yet"; only a positive end after the start counts as finished.
    end: int | None = raw_end
    if end is not None and (end <= 0 or (start is not None and end < start)):
        end = None
    # "No usable end" only means "running" for the types the app runs a timer
    # for. An untimed entry — a bottle logged with a time and nothing else — has
    # no end either, but it is a finished record: treating it as running hides it
    # from last_feeding, feeds_today and the daily volume.
    #
    # The app's `inProgress` flag is consulted when the row carries one, and it is
    # NOT redundant: a *paused* timer has no end either, and pausing clears the
    # flag while setting `pauseMillis`. Reading "running" out of a missing end
    # alone reported every paused sleep as still running, and took the pause
    # *instant* for an elapsed amount further down. A row with no flag at all (an
    # older write, a hand-made fixture) keeps the inference.
    flagged = record.get("inProgress")
    in_progress = (
        end is None
        and str(record.get("type")) in TIMED_TYPES
        and (flagged is None or coerce_bool(flagged))
    )

    stored_duration = coerce_int(record.get("duration"))
    duration = stored_duration
    if end is not None and duration is None:
        duration = max(0, end - (start or end))
    if end is None:
        duration = None

    activity: dict[str, Any] = {
        "uid": record.get("uid"),
        "type": record.get("type"),
        "startMillis": start,
        "endMillis": end,
        "inProgress": in_progress,
        "deleted": coerce_bool(record.get("deleted")),
        "pauseMillis": pause,
        "duration": duration,
        # The app's own duration field, kept separately: for a finished activity
        # it is authoritative (pauses already removed), while `duration` above
        # falls back to the timestamp span.
        "storedDuration": stored_duration,
        "amount": record.get("amount"),
        "amountUnit": record.get("amountUnit"),
        "volume": record.get("volume"),
        "temperature": record.get("temperature"),
        "notes": record.get("notes") or record.get("note") or "",
        "groupUid": record.get("groupUid"),
        "pee": coerce_bool(record.get("pee")),
        "poo": coerce_bool(record.get("poo")),
        "raw": dict(record),
    }
    return activity


def normalize_activities(records: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Normalise and drop soft-deleted rows, oldest first, de-duplicated by uid."""
    by_uid: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for index, record in enumerate(records):
        activity = normalize_activity(record)
        if activity["deleted"]:
            continue
        key = activity["uid"] or f"__index_{index}"
        if key not in by_uid:
            order.append(key)
        by_uid[key] = activity
    activities = [by_uid[key] for key in order]
    activities.sort(key=lambda item: (item["startMillis"] or 0, str(item["uid"])))
    return activities


def is_running(activity: Mapping[str, Any]) -> bool:
    """True while the app's timer for this activity has not been stopped."""
    return bool(activity.get("inProgress")) and activity.get("endMillis") is None


def activity_end_millis(activity: Mapping[str, Any], now_millis: int) -> int | None:
    """When this activity stopped, or the last instant it was still accruing.

    ``None`` means it has no length at all: a point-in-time row — a diaper, a
    bottle — never carries one.

    A **paused** timer stopped accruing when it was paused, and ``pauseMillis`` is
    that *instant*, not an amount of time: a window counts the stretch before the
    pause and nothing after it until the app resumes.
    """
    end = coerce_int(activity.get("endMillis"))
    if end is not None:
        return end
    pause = coerce_int(activity.get("pauseMillis"), 0) or 0
    if is_running(activity):
        return now_millis
    if pause and str(activity.get("type")) in TIMED_TYPES:
        return pause
    return None


def sleep_duration_minutes(activity: Mapping[str, Any], now_millis: int | None = None) -> float | None:
    """Completed duration in minutes, or the elapsed time for a running timer.

    A finished activity uses the duration the app stored — the SDK prefers that
    field over the timestamp span, and it is the only one that accounts for
    pauses the app did not record in ``pauseMillis``. The span is the fallback for
    rows that carry no duration. A stored ``0`` is a duration, not a missing
    value: the SDK's ``duration ?? span`` keeps it, so this does too.

    For a timer that has not finished, the elapsed time ends at ``now`` — or at the
    pause, for a paused one, whose ``pauseMillis`` used to be subtracted here as
    though it were an amount of time, which made every paused sleep zero minutes
    long.
    """
    start = coerce_int(activity.get("startMillis"))
    if start is None:
        return None
    end = coerce_int(activity.get("endMillis"))
    if end is None:
        if now_millis is None:
            return None
        stopped = activity_end_millis(activity, now_millis)
        if stopped is None:
            return None
        return max(0.0, (stopped - start) / 60000)
    stored = coerce_int(activity.get("storedDuration"))
    if stored is not None:
        return max(0.0, stored / 60000)
    # The plain span, with no pause subtracted: ``pauseMillis`` is when a pause
    # happened, not how long it lasted, and a record the app finished while paused
    # has its end at that same instant — subtracting it would take the whole
    # session out twice. (A finished record always carries the app's own
    # ``duration``, so this fallback is for rows that arrived without one.)
    return max(0.0, (end - start) / 60000)


def activity_window_minutes(
    activity: Mapping[str, Any],
    window_start: int,
    window_end: int,
    now_millis: int,
) -> float:
    """Minutes of this activity that fall inside ``[window_start, window_end)``.

    An activity that lies wholly inside the window keeps the duration the app
    stored — the only value that accounts for pauses it did not record in
    ``pauseMillis``, which is why a breastfeeding session paused for half an hour
    does not count the half hour. One that straddles an edge is clipped by its
    timestamps, because a pause cannot be attributed to either side of it. A
    running timer stops at ``now``; a point-in-time row (a diaper, a bottle) has
    no length and contributes nothing.
    """
    start = coerce_int(activity.get("startMillis"))
    if start is None:
        return 0.0
    # A running timer stops at now, a paused one at its pause, and a row with no
    # length at all has none — see ``activity_end_millis``.
    end = activity_end_millis(activity, now_millis)
    if end is None:
        return 0.0
    first = max(start, window_start)
    last = min(end, window_end)
    if last <= first:
        return 0.0
    if start >= window_start and end <= window_end:
        stored = sleep_duration_minutes(activity, now_millis)
        if stored is not None:
            return stored
    return (last - first) / 60000


def sleep_overlap_minutes(
    activity: Mapping[str, Any],
    window_start: int,
    window_end: int,
    now_millis: int,
) -> float:
    """Minutes of this sleep that fall inside ``[window_start, window_end)``.

    The daily totals and the prediction read this name; the rule is the one
    ``activity_window_minutes`` implements — a sleep that lies wholly inside the
    window keeps the stored duration (pauses excluded), one that straddles an edge
    is clipped by its timestamps, and a running timer stops at ``now``.
    """
    return activity_window_minutes(activity, window_start, window_end, now_millis)


def activity_in_window(
    activity: Mapping[str, Any],
    window_start: int,
    window_end: int,
    now_millis: int,
) -> bool:
    """Whether this activity falls inside ``[window_start, window_end)``.

    A timed row is tested by its span, so a sleep that began before the window
    and is still running inside it counts — the same reading the app's own "sleep
    today" card takes, and the reason this is not a test on ``startMillis``. A
    row that never carries an end (a diaper, a bottle) is its own moment, and
    counts when that moment is inside the window.

    The end is ``activity_end_millis`` — the same one ``activity_window_minutes``
    counts — so a row can never be kept and then count zero minutes, or dropped by
    one and counted by the other. That matters for a **paused** row above all: it
    has no ``endMillis`` and is not running, but its end is the instant it was
    paused, so a sleep that began before the window and was paused inside it still
    belongs to the window.
    """
    start = coerce_int(activity.get("startMillis"))
    if start is None:
        return False
    end = activity_end_millis(activity, now_millis)
    if end is None:
        return window_start <= start < window_end
    return start < window_end and end > window_start


def activity_moment(activity: Mapping[str, Any]) -> datetime | None:
    """The activity's start as an aware UTC datetime (for timestamp entities)."""
    start = coerce_int(activity.get("startMillis"))
    if start is None:
        return None
    return datetime.fromtimestamp(start / 1000, tz=UTC)


def day_bounds(now: datetime) -> tuple[int, int]:
    """Epoch-millis bounds of the local day containing ``now``."""
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return int(start.timestamp() * 1000), int((start + timedelta(days=1)).timestamp() * 1000)


def is_feeding(activity: Mapping[str, Any]) -> bool:
    return activity.get("type") in FEEDING_TYPES


def is_diaper(activity: Mapping[str, Any]) -> bool:
    return activity.get("type") == TYPE_DIAPER


def is_sleep(activity: Mapping[str, Any]) -> bool:
    return activity.get("type") == TYPE_SLEEPING
