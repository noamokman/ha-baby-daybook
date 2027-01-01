"""Sleep-schedule prediction engine.

This is a faithful Python port of the sleep-prediction module of the unofficial
``@kamilio/baby-daybook-sdk`` (v0.1.28). The Baby Daybook app itself ships the
same tables and the same arithmetic; the SDK merely reverse-engineered them.

Nothing here is "improved" on purpose: the age buckets, the nearest-nap-count
tie break, the 5-minute rounding grid, and the wake-window shifting of the
remaining naps are all behaviour Noam sees in the app, and the golden tests
assert them field-for-field against the SDK.

Pure standard library, no Home Assistant imports, so the module is trivially
testable and the port can be diffed against the Node reference. Every function
that has to turn an epoch-millis value into a wall-clock date takes an explicit
``tz`` (HA's configured time zone); when it is omitted the host's local time
zone is used, which is what the app does on the phone.
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta, tzinfo
from datetime import date as date_cls
from pathlib import Path
from typing import Any

__all__ = [
    "PREDICTION_MAX_AGE_MONTHS",
    "PREDICTION_MIN_AGE_MONTHS",
    "SAMPLE_SCHEDULES_PATH",
    "SleepPredictionError",
    "baby_adjusted_age_months",
    "expand_sleep_schedules_for_age",
    "get_recorded_naps",
    "load_sample_schedules",
    "materialize_range",
    "materialize_sleep_schedule",
    "normalize_baby_age",
    "predict_sleep_schedule",
    "round_to_five_minutes",
    "schedule_age_for_baby_age",
    "select_sleep_schedule",
    "select_sleep_schedule_for_baby",
]

SAMPLE_SCHEDULES_PATH = Path(__file__).parent / "data" / "sample-schedules.json"

# The parsed table, filled once per process — see `load_sample_schedules`.
_SAMPLE_SCHEDULES: list[dict[str, Any]] | None = None

PREDICTION_MIN_AGE_MONTHS = 2
PREDICTION_MAX_AGE_MONTHS = 59

FIVE_MINUTES_MILLIS = 5 * 60 * 1000


class SleepPredictionError(ValueError):
    """Raised when the prediction cannot run (bad age, missing birthday, ...)."""


# ---------------------------------------------------------------------------
# time helpers — mirror the JS Date semantics used by the SDK
# ---------------------------------------------------------------------------
def _from_millis(millis: int, tz: tzinfo | None = None) -> datetime:
    """Epoch millis -> aware datetime.

    With an explicit ``tz`` the instant is shown in that zone; otherwise the
    host's local zone is used (``new Date(millis)`` in the SDK).
    """
    if tz is None:
        return datetime.fromtimestamp(millis / 1000).astimezone()
    return datetime.fromtimestamp(millis / 1000, tz=tz)


def _as_local(value: datetime, tz: tzinfo | None) -> datetime:
    if value.tzinfo is None:
        return _wall_from(value, tz)
    if tz is None:
        return value.astimezone()
    return value.astimezone(tz)


def _wall_from(
    value: datetime, tz: tzinfo | None, *, day_delta: int = 0
) -> datetime:
    """Build an aware datetime from a wall clock, mirroring ``new Date(y,m,d,h,mi)``."""
    wall = datetime(
        value.year, value.month, value.day, value.hour, value.minute
    ) + timedelta(days=day_delta)
    if tz is None:
        return wall.astimezone()
    return wall.replace(tzinfo=tz)


def _wall(
    day: date_cls, hour: int, minute: int, tz: tzinfo | None
) -> datetime:
    wall = datetime(day.year, day.month, day.day, hour, minute)
    if tz is None:
        return wall.astimezone()
    return wall.replace(tzinfo=tz)


def _to_millis(value: datetime | int | float) -> int:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value)
    return int(value.timestamp() * 1000)


def _local_date_start(millis: int, tz: tzinfo | None) -> datetime:
    """Local midnight of the day containing ``millis`` (``Date#setHours(0,0,0,0)``)."""
    local = _from_millis(millis, tz)
    return _wall(date_cls(local.year, local.month, local.day), 0, 0, tz)


def round_to_five_minutes(millis: int) -> int:
    """Snap an epoch-millis value to the app's 5-minute grid.

    ``Math.round`` semantics, not Python's banker's rounding: halves go up.
    """
    return ((int(millis) + FIVE_MINUTES_MILLIS // 2) // FIVE_MINUTES_MILLIS) * FIVE_MINUTES_MILLIS


# ---------------------------------------------------------------------------
# schedule table
# ---------------------------------------------------------------------------
def load_sample_schedules(path: Path | str | None = None) -> list[dict[str, Any]]:
    """Load the 42-entry sample sleep-schedule table — once.

    The table is read and parsed once and kept. Every prediction asks for it, and
    re-reading a file per prediction is both wasted work and a **blocking read on
    the event loop**, which Home Assistant flagged on the first live install. Setup
    warms it through an executor (``async_setup_entry``), so no call on the loop ever
    reads the file; a caller naming its own ``path`` — the tests do — is served
    directly and leaves the cache alone.
    """
    global _SAMPLE_SCHEDULES
    if path is not None:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    if _SAMPLE_SCHEDULES is None:
        with open(SAMPLE_SCHEDULES_PATH, encoding="utf-8") as handle:
            _SAMPLE_SCHEDULES = json.load(handle)
    return _SAMPLE_SCHEDULES


def normalize_baby_age(age_months: float) -> int:
    if not isinstance(age_months, (int, float)) or isinstance(age_months, bool):
        raise SleepPredictionError("ageMonths must be finite")
    if not math.isfinite(age_months):
        raise SleepPredictionError("ageMonths must be finite")
    age = math.floor(age_months)
    if age < PREDICTION_MIN_AGE_MONTHS or age > PREDICTION_MAX_AGE_MONTHS:
        raise SleepPredictionError(
            f"Sleep prediction supports ages {PREDICTION_MIN_AGE_MONTHS} "
            f"through {PREDICTION_MAX_AGE_MONTHS} months"
        )
    return age


def schedule_age_for_baby_age(age_months: float) -> int:
    """Map a real age onto a table age (monthly to 23 months, then 24/36/48)."""
    age = normalize_baby_age(age_months)
    if age <= 23:
        return age
    if age <= 35:
        return 24
    if age <= 47:
        return 36
    return 48


def _schedules_for_age(
    age_months: float, table: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    schedule_age = schedule_age_for_baby_age(age_months)
    return [dict(entry) for entry in table if entry["ageMonths"] == schedule_age]


def expand_sleep_schedules_for_age(
    age_months: float, table: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """Schedules for an age, widened by the neighbouring ages' nap counts.

    The app lets a parent keep an older/newer nap count around a bucket edge, so
    the selectable set is the age's own entries plus the last entry of each of
    the previous two ages and the first entry of each of the next two.
    """
    normalized = normalize_baby_age(age_months)
    schedules = list(_schedules_for_age(normalized, table))
    nap_counts = {schedule["napCount"] for schedule in schedules}
    for offset in (1, 2):
        if normalized - offset >= PREDICTION_MIN_AGE_MONTHS:
            previous = _schedules_for_age(normalized - offset, table)
            if previous:
                candidate = previous[-1]
                if candidate["napCount"] not in nap_counts:
                    schedules.insert(0, candidate)
                    nap_counts.add(candidate["napCount"])
        if normalized + offset <= PREDICTION_MAX_AGE_MONTHS:
            following = _schedules_for_age(normalized + offset, table)
            if following:
                candidate = following[0]
                if candidate["napCount"] not in nap_counts:
                    schedules.append(candidate)
                    nap_counts.add(candidate["napCount"])
    schedules.sort(key=lambda schedule: schedule["napCount"])
    return schedules


def select_sleep_schedule(
    age_months: float,
    nap_count: int,
    table: Sequence[Mapping[str, Any]],
    *,
    expanded: bool = True,
) -> dict[str, Any]:
    """Pick the schedule for an age, exact nap count first, else nearest (lower wins ties)."""
    if isinstance(nap_count, bool) or not isinstance(nap_count, int) or nap_count < 0:
        raise SleepPredictionError("napCount must be a non-negative integer")
    schedules = (
        expand_sleep_schedules_for_age(age_months, table)
        if expanded
        else _schedules_for_age(age_months, table)
    )
    if not schedules:
        raise SleepPredictionError(f"No sleep schedule is available for age {age_months}")
    for schedule in schedules:
        if schedule["napCount"] == nap_count:
            return schedule
    return sorted(
        schedules,
        key=lambda schedule: (abs(schedule["napCount"] - nap_count), schedule["napCount"]),
    )[0]


def baby_adjusted_age_months(
    baby: Mapping[str, Any], at: datetime | int, tz: tzinfo | None = None
) -> int:
    """Whole months of age, from the expected birthday for a premature baby."""
    birthday_millis = baby.get("birthdayMillis")
    expected = baby.get("expectedBirthdayMillis")
    if baby.get("isPremature") and expected and expected > 0:
        birthday_millis = expected
    if birthday_millis is None:
        raise SleepPredictionError("The baby must have a birthday")

    birthday = _from_millis(birthday_millis, tz)
    moment = _from_millis(at, tz) if isinstance(at, (int, float)) else _as_local(at, tz)
    months = (moment.year - birthday.year) * 12 + moment.month - birthday.month
    if moment.day < birthday.day:
        months -= 1
    return months


def select_sleep_schedule_for_baby(
    baby: Mapping[str, Any],
    at: datetime | int,
    nap_count: int | None = None,
    table: Sequence[Mapping[str, Any]] | None = None,
    tz: tzinfo | None = None,
) -> dict[str, Any]:
    if nap_count is None:
        nap_count = baby.get("sleepPredictionNapCount")
    if nap_count is None:
        raise SleepPredictionError("The baby must have a sleep prediction nap count")
    return select_sleep_schedule(
        baby_adjusted_age_months(baby, at, tz), nap_count, table or load_sample_schedules()
    )


# ---------------------------------------------------------------------------
# materialisation + prediction
# ---------------------------------------------------------------------------
def materialize_range(
    day: date_cls, range_: Mapping[str, Any], crosses_midnight: bool, tz: tzinfo | None = None
) -> dict[str, int]:
    start = _wall(day, range_["start"]["hour"], range_["start"]["minute"], tz)
    end = _wall(day, range_["end"]["hour"], range_["end"]["minute"], tz)
    if crosses_midnight and end <= start:
        end = _wall(
            day + timedelta(days=1), range_["end"]["hour"], range_["end"]["minute"], tz
        )
    return {"startMillis": _to_millis(start), "endMillis": _to_millis(end)}


def materialize_sleep_schedule(
    schedule: Mapping[str, Any], day: datetime | int, tz: tzinfo | None = None
) -> dict[str, Any]:
    """Place a schedule's wall-clock times onto the local date of ``day``."""
    moment = _from_millis(day, tz) if isinstance(day, (int, float)) else _as_local(day, tz)
    day_date = date_cls(moment.year, moment.month, moment.day)
    return {
        "naps": [materialize_range(day_date, nap, False, tz) for nap in schedule["naps"]],
        "nightSleep": materialize_range(day_date, schedule["nightSleep"], True, tz),
    }


def get_recorded_naps(
    activities: Iterable[Mapping[str, Any]],
    schedule: Mapping[str, Any],
    now_millis: int,
    tz: tzinfo | None = None,
) -> list[Mapping[str, Any]]:
    """Today's ``sleeping`` activities, oldest first.

    "Today" is bounded by local midnight and by the sample bedtime, and a nap
    only counts once it has started (``startMillis <= now``). Soft-deleted rows
    never count. Activities without a start are skipped rather than crashing.
    """
    day_start = _to_millis(_local_date_start(schedule["nightSleep"]["startMillis"], tz))
    bedtime = schedule["nightSleep"]["startMillis"]
    recorded = [
        activity
        for activity in activities
        if activity.get("type") == "sleeping"
        and not activity.get("deleted")
        and activity.get("startMillis") is not None
        and activity["startMillis"] >= day_start
        and activity["startMillis"] < bedtime
        and activity["startMillis"] <= now_millis
    ]
    recorded.sort(key=lambda activity: activity["startMillis"])
    return recorded


def _duration(range_: Mapping[str, int]) -> int:
    return range_["endMillis"] - range_["startMillis"]


def predict_sleep_schedule(
    baby: Mapping[str, Any],
    day: datetime | int,
    activities: Iterable[Mapping[str, Any]] | None = None,
    now: datetime | int | None = None,
    nap_count: int | None = None,
    table: Sequence[Mapping[str, Any]] | None = None,
    tz: tzinfo | None = None,
) -> dict[str, Any]:
    """Port of ``predictSleepSchedule`` — the app's full day forecast."""
    table = table if table is not None else load_sample_schedules()
    age_months = baby_adjusted_age_months(baby, day, tz)
    effective_nap_count = (
        nap_count if nap_count is not None else baby.get("sleepPredictionNapCount")
    )
    if effective_nap_count is None:
        raise SleepPredictionError("The baby must have a sleep prediction nap count")

    sample_schedule = select_sleep_schedule(age_months, effective_nap_count, table)
    dated = materialize_sleep_schedule(sample_schedule, day, tz)
    now_millis = _to_millis(now) if now is not None else _to_millis(_now())
    recorded_naps = get_recorded_naps(activities or [], dated, now_millis, tz)

    sleeps: list[dict[str, Any]] = []
    previous_end: int | None = None
    for index, sample_nap in enumerate(dated["naps"]):
        recorded = recorded_naps[index] if index < len(recorded_naps) else None
        if recorded is not None:
            end_millis = recorded.get("endMillis")
            if end_millis is None:
                end_millis = round_to_five_minutes(
                    recorded["startMillis"] + _duration(sample_nap)
                )
            status = (
                "inProgress"
                if recorded.get("endMillis") is None or recorded.get("inProgress")
                else "recorded"
            )
            sleeps.append(
                {
                    "kind": "nap",
                    "number": index + 1,
                    "status": status,
                    "startMillis": recorded["startMillis"],
                    "endMillis": end_millis,
                }
            )
            previous_end = end_millis
            continue

        sample_previous_end = dated["naps"][index - 1]["endMillis"] if index > 0 else None
        wake_window = (
            None
            if sample_previous_end is None
            else sample_nap["startMillis"] - sample_previous_end
        )
        if previous_end is None or wake_window is None:
            start_millis = sample_nap["startMillis"]
        else:
            start_millis = round_to_five_minutes(previous_end + wake_window)
        end_millis = round_to_five_minutes(start_millis + _duration(sample_nap))
        sleeps.append(
            {
                "kind": "nap",
                "number": index + 1,
                "status": "predicted",
                "startMillis": start_millis,
                "endMillis": end_millis,
            }
        )
        previous_end = end_millis

    final_sample_end = dated["naps"][-1]["endMillis"] if dated["naps"] else None
    final_wake_window = (
        0 if final_sample_end is None else dated["nightSleep"]["startMillis"] - final_sample_end
    )
    if previous_end is None:
        predicted_bedtime = dated["nightSleep"]["startMillis"]
    else:
        predicted_bedtime = round_to_five_minutes(previous_end + final_wake_window)
    night_duration = _duration(dated["nightSleep"])
    sleeps.append(
        {
            "kind": "nightSleep",
            "status": "predicted",
            "startMillis": predicted_bedtime,
            "endMillis": round_to_five_minutes(predicted_bedtime + night_duration),
        }
    )
    return {"ageMonths": age_months, "sampleSchedule": sample_schedule, "sleeps": sleeps}


def _now() -> datetime:
    return datetime.now(tz=UTC)
