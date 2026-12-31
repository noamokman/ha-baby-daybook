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
    # from last_feeding, feeds_today and the daily volume. The app's own
    # `inProgress` flag is redundant here (it is set exactly when a timed row has
    # no end yet) and is not consulted for the untimed types, where the SDK
    # ignores it too.
    in_progress = end is None and str(record.get("type")) in TIMED_TYPES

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


def sleep_duration_minutes(activity: Mapping[str, Any], now_millis: int | None = None) -> float | None:
    """Completed duration in minutes, or the elapsed time for a running timer.

    A finished activity uses the duration the app stored — the SDK prefers that
    field over the timestamp span, and it is the only one that accounts for
    pauses the app did not record in ``pauseMillis``. The span (minus
    ``pauseMillis``) is the fallback for rows that carry no duration. A stored
    ``0`` is a duration, not a missing value: the SDK's ``duration ?? span``
    keeps it, so this does too.
    """
    start = coerce_int(activity.get("startMillis"))
    if start is None:
        return None
    end = coerce_int(activity.get("endMillis"))
    if end is None:
        if now_millis is None:
            return None
        pause = coerce_int(activity.get("pauseMillis"), 0) or 0
        return max(0.0, (now_millis - start - pause) / 60000)
    stored = coerce_int(activity.get("storedDuration"))
    if stored is not None:
        return max(0.0, stored / 60000)
    pause = coerce_int(activity.get("pauseMillis"), 0) or 0
    return max(0.0, (end - start - pause) / 60000)


def sleep_overlap_minutes(
    activity: Mapping[str, Any],
    window_start: int,
    window_end: int,
    now_millis: int,
) -> float:
    """Minutes of this sleep that fall inside ``[window_start, window_end)``.

    ``window_start``/``window_end`` are a local day's bounds, so a sleep that
    runs past midnight is split across the two days instead of being credited to
    the day it started on — that is how the app's own "sleep today" card counts.
    A running timer stops at ``now``.

    A sleep that lies wholly inside the window keeps the duration the app stored
    (the only value that accounts for pauses it did not record in
    ``pauseMillis``); one that straddles an edge is clipped by its timestamps,
    because a pause cannot be attributed to either side of midnight.
    """
    start = coerce_int(activity.get("startMillis"))
    if start is None:
        return 0.0
    end = coerce_int(activity.get("endMillis"))
    if end is None:
        if not is_running(activity):
            return 0.0
        # A running timer stops at now; a finished sleep keeps the end the app
        # recorded, so its whole duration counts however late the poll runs.
        end = now_millis
    first = max(start, window_start)
    last = min(end, window_end)
    if last <= first:
        return 0.0
    if start >= window_start and end <= window_end:
        stored = sleep_duration_minutes(activity, now_millis)
        if stored is not None:
            return stored
    return (last - first) / 60000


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
    """
    start = coerce_int(activity.get("startMillis"))
    if start is None:
        return False
    end = coerce_int(activity.get("endMillis"))
    if end is None and is_running(activity):
        end = now_millis
    if end is None:
        return window_start <= start < window_end
    return start < window_end and end > window_start


def activity_window_minutes(
    activity: Mapping[str, Any],
    window_start: int,
    window_end: int,
    now_millis: int,
) -> float:
    """Minutes of this activity that fall inside the window, for any type.

    Sleep keeps its own rule (``sleep_overlap_minutes``: a stored duration when
    the whole sleep is inside, so pauses the app did not record stay excluded);
    anything else is clipped by its timestamps. A point-in-time row has no length
    and contributes nothing to a window — it is listed, not timed.
    """
    if is_sleep(activity):
        return sleep_overlap_minutes(activity, window_start, window_end, now_millis)
    start = coerce_int(activity.get("startMillis"))
    if start is None:
        return 0.0
    end = coerce_int(activity.get("endMillis"))
    if end is None:
        if not is_running(activity):
            return 0.0
        end = now_millis
    first = max(start, window_start)
    last = min(end, window_end)
    return max(0.0, (last - first) / 60000)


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
