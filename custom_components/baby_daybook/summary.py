"""Turn raw Baby Daybook rows into the values the entities expose.

Everything here is pure: given the decoded Firestore rows, "now" and a time
zone, it produces a :class:`BabySummary`. The coordinator does the I/O, the
entities read the summary, and the tests exercise this module directly.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any

from .activities import (
    coerce_bool,
    coerce_int,
    day_bounds,
    is_running,
    normalize_activities,
    sleep_duration_minutes,
    sleep_overlap_minutes,
)
from .const import (
    TYPE_BOTTLE,
    TYPE_DIAPER,
    TYPE_MEDICINE,
    TYPE_SLEEPING,
    TYPE_TEMPERATURE,
)
from .sleep import (
    SleepPredictionError,
    baby_adjusted_age_months,
    predict_sleep_schedule,
)

__all__ = ["MAX_STATE_LENGTH", "BabySummary", "birthday_millis", "build_summary", "note_preview"]

# A sleep that starts within this many minutes of the predicted bedtime is the
# night sleep rather than a late nap.
_NIGHT_KIND_SLACK_MINUTES = 90

# Home Assistant refuses to store a state longer than this and replaces it with
# "unknown"; long free text is shown as a preview, with the full value in an
# attribute.
MAX_STATE_LENGTH = 255


def note_preview(note: str | None, limit: int = MAX_STATE_LENGTH) -> str | None:
    """A note short enough to be an entity state, or ``None`` when there is none."""
    if not note:
        return None
    if len(note) <= limit:
        return note
    return f"{note[: limit - 1]}…"


def birthday_millis(baby: Mapping[str, Any]) -> int | None:
    """Birthday used for age maths (the expected one for a premature baby)."""
    expected = coerce_int(baby.get("expectedBirthdayMillis"))
    if coerce_bool(baby.get("isPremature")) and expected:
        return expected
    return coerce_int(baby.get("birthdayMillis"))


def _to_millis(value: datetime) -> int:
    return int(value.timestamp() * 1000)


def _from_millis(millis: int, tz: tzinfo) -> datetime:
    """A stored epoch-millis timestamp, expressed in the baby's time zone."""
    return datetime.fromtimestamp(millis / 1000, tz=tz)


@dataclass(slots=True)
class BabySummary:
    """Everything the entities need for one baby at one point in time."""

    uid: str
    name: str
    tz: tzinfo = UTC
    age_months: int | None = None
    age_days: int | None = None

    prediction: dict[str, Any] | None = None
    prediction_error: str | None = None
    prediction_available: bool = False

    sleeping_now: bool = False
    asleep_since: datetime | None = None
    sleep_kind: str | None = None
    # Local midnight of the day this summary describes. The daily values are
    # computed against it, so entities that describe a daily total must report it
    # as their reset time rather than re-reading the clock (a poll that runs
    # across midnight still publishes the previous day).
    day_start: datetime | None = None

    last_sleep_started: datetime | None = None
    last_sleep_duration_minutes: float | None = None
    sleep_today_hours: float | None = None
    naps_today: int = 0

    next_nap_start: datetime | None = None
    next_nap_end: datetime | None = None
    predicted_bedtime: datetime | None = None
    predicted_morning_wake_up: datetime | None = None

    feeds_today: int = 0
    last_feeding: datetime | None = None
    last_feeding_type: str | None = None
    bottle_volume_today_ml: float | None = None

    diapers_today_wet: int = 0
    diapers_today_dirty: int = 0
    last_diaper: datetime | None = None
    last_diaper_kind: str | None = None

    last_temperature: float | None = None
    last_temperature_time: datetime | None = None

    last_medication_time: datetime | None = None
    last_medication_name: str | None = None

    weight_kg: float | None = None
    weight_date: datetime | None = None
    height_cm: float | None = None
    height_date: datetime | None = None
    head_circumference_cm: float | None = None
    head_circumference_date: datetime | None = None

    teeth_erupted: int = 0

    last_daily_note: str | None = None
    last_daily_note_date: datetime | None = None

    sleep_schedule_attributes: dict[str, Any] = field(default_factory=dict)

    @property
    def sample_schedule(self) -> dict[str, Any] | None:
        if self.prediction is None:
            return None
        return self.prediction.get("sampleSchedule")


def build_summary(
    baby: Mapping[str, Any],
    *,
    activities: Sequence[Mapping[str, Any]] = (),
    growth: Sequence[Mapping[str, Any]] = (),
    teeth: Sequence[Mapping[str, Any]] = (),
    daily_notes: Sequence[Mapping[str, Any]] = (),
    now: datetime,
    tz: tzinfo,
    nap_count_override: int | None = None,
) -> BabySummary:
    """Assemble a :class:`BabySummary` for one baby."""
    uid = str(baby.get("uid") or "")
    name = str(baby.get("name") or "Baby")
    normalized = normalize_activities(activities)
    now_millis = _to_millis(now)
    today_start, today_end = day_bounds(now)
    birthday = birthday_millis(baby)

    summary = BabySummary(uid=uid, name=name, tz=tz)
    summary.day_start = _from_millis(today_start, tz)

    if birthday:
        summary.age_days = max(0, math_floor_days(birthday, now_millis))
        try:
            summary.age_months = baby_adjusted_age_months(baby, now, tz)
        except SleepPredictionError:
            summary.age_months = None

    _fill_prediction(summary, baby, normalized, now, tz, nap_count_override)
    _fill_sleep(summary, normalized, now_millis, today_start, today_end)
    _fill_feeding(summary, normalized, today_start, today_end)
    _fill_diapers(summary, normalized, today_start, today_end)
    _fill_health(summary, normalized)
    _fill_growth(summary, growth)
    _fill_teeth(summary, teeth)
    _fill_notes(summary, daily_notes)

    return summary


def math_floor_days(birthday_millis: int, now_millis: int) -> int:
    return int((now_millis - birthday_millis) // 86_400_000)


# ---------------------------------------------------------------------------
# prediction
# ---------------------------------------------------------------------------
def _fill_prediction(
    summary: BabySummary,
    baby: Mapping[str, Any],
    activities: Sequence[Mapping[str, Any]],
    now: datetime,
    tz: tzinfo,
    nap_count_override: int | None,
) -> None:
    try:
        prediction = predict_sleep_schedule(
            baby,
            now,
            activities,
            now=now,
            nap_count=nap_count_override,
            tz=tz,
        )
    except SleepPredictionError as err:
        summary.prediction_error = str(err)
        summary.prediction_available = False
        return
    summary.prediction = prediction
    summary.prediction_available = True
    schedule = prediction["sampleSchedule"]
    summary.sleep_schedule_attributes = {
        "schedule_age_months": schedule["ageMonths"],
        "schedule_nap_count": schedule["napCount"],
        "wake_window_minutes": schedule["constraints"]["wakeWindow"],
    }

    now_millis = _to_millis(now)
    naps = [entry for entry in prediction["sleeps"] if entry["kind"] == "nap"]
    night = [entry for entry in prediction["sleeps"] if entry["kind"] == "nightSleep"]

    chosen: dict[str, Any] | None = None
    for entry in naps:
        if entry["status"] == "inProgress":
            chosen = entry
            break
    if chosen is None:
        for entry in naps:
            if entry["status"] == "predicted" and entry["endMillis"] >= now_millis:
                chosen = entry
                break
    summary.next_nap_start = _from_millis(chosen["startMillis"], tz) if chosen else None
    summary.next_nap_end = _from_millis(chosen["endMillis"], tz) if chosen else None

    if night:
        summary.predicted_bedtime = _from_millis(night[-1]["startMillis"], tz)
        summary.predicted_morning_wake_up = _from_millis(night[-1]["endMillis"], tz)


# ---------------------------------------------------------------------------
# sleep
# ---------------------------------------------------------------------------
def _fill_sleep(
    summary: BabySummary,
    activities: Sequence[Mapping[str, Any]],
    now_millis: int,
    today_start: int,
    today_end: int,
) -> None:
    sleeps = [item for item in activities if item.get("type") == TYPE_SLEEPING]
    running = [item for item in sleeps if is_running(item)]
    if running:
        current = running[-1]
        summary.sleeping_now = True
        start = coerce_int(current.get("startMillis"))
        summary.asleep_since = _from_millis(start, summary.tz) if start else None
        summary.sleep_kind = _classify_sleep_kind(
            summary, start, sleeps, _from_millis(now_millis, summary.tz)
        )

    if sleeps:
        last = sleeps[-1]
        start = coerce_int(last.get("startMillis"))
        summary.last_sleep_started = _from_millis(start, summary.tz) if start else None

    completed = [item for item in sleeps if not is_running(item)]
    if completed:
        summary.last_sleep_duration_minutes = sleep_duration_minutes(completed[-1])

    todays = [
        item
        for item in sleeps
        if (coerce_int(item.get("startMillis")) or 0) >= today_start
        and (coerce_int(item.get("startMillis")) or 0) < today_end
    ]
    summary.naps_today = len(todays)

    # "Sleep today" counts the part of each sleep that falls inside the local
    # day, the way the app's own card does: the stretch of last night's sleep
    # before midnight belongs to yesterday, the stretch after it to today. Adding
    # up whole sessions that *started* today read 0 h at 06:30 with the baby
    # asleep since 20:30, where the app showed 6 h 31 min.
    summary.sleep_today_hours = round(
        sum(
            sleep_overlap_minutes(item, today_start, today_end, now_millis)
            for item in sleeps
        )
        / 60,
        2,
    )


def _classify_sleep_kind(
    summary: BabySummary,
    start_millis: int | None,
    sleeps: Sequence[Mapping[str, Any]],
    now: datetime,
) -> str:
    """Nap or night sleep, using the app's own predicted bedtime when we have it."""
    if start_millis is None:
        return "nap"
    start_local = _from_millis(start_millis, summary.tz)
    # A sleep that started on an earlier local day has crossed midnight: it is
    # that night's sleep whatever hour it began — a 17:30 start that is still
    # running at 00:30 is not a nap.
    crossed_midnight = start_local.date() < now.astimezone(summary.tz).date()
    if summary.predicted_bedtime is not None:
        # The prediction covers the day containing "now". A sleep that started
        # before it — the night sleep that is still running after midnight —
        # must be compared against the bedtime of its own day, not today's.
        bedtime = summary.predicted_bedtime
        days_back = (bedtime.astimezone(summary.tz).date() - start_local.date()).days
        if days_back:
            bedtime = bedtime - timedelta(days=days_back)
        if start_millis >= _to_millis(bedtime) - _NIGHT_KIND_SLACK_MINUTES * 60_000:
            return "night"
        # Before that day's bedtime the prediction says nap, and it knows this
        # baby's schedule better than the hour does. Only two things it cannot
        # express override it: a sleep that already crossed midnight and the
        # small hours of the day it started on.
        return "night" if crossed_midnight or start_local.hour < 6 else "nap"
    return "night" if crossed_midnight or start_local.hour >= 18 or start_local.hour < 6 else "nap"


# ---------------------------------------------------------------------------
# the rest of the app
# ---------------------------------------------------------------------------
def _fill_feeding(
    summary: BabySummary,
    activities: Sequence[Mapping[str, Any]],
    today_start: int,
    today_end: int,
) -> None:
    feeds = [
        item
        for item in activities
        if item.get("type") in ("breastfeeding", "bottle", "food", "pump")
        and not is_running(item)
    ]
    if feeds:
        last = feeds[-1]
        start = coerce_int(last.get("startMillis"))
        summary.last_feeding = _from_millis(start, summary.tz) if start else None
        summary.last_feeding_type = str(last.get("type"))

    todays = [
        item
        for item in feeds
        if today_start <= (coerce_int(item.get("startMillis")) or 0) < today_end
    ]
    summary.feeds_today = len(todays)
    volume = 0.0
    for item in todays:
        if item.get("type") != TYPE_BOTTLE:
            continue
        amount = item.get("amount")
        if amount in (None, 0) or item.get("amountUnit") != "ml":
            continue
        volume += float(amount)
    summary.bottle_volume_today_ml = round(volume, 1) if todays else 0.0


def _fill_diapers(
    summary: BabySummary,
    activities: Sequence[Mapping[str, Any]],
    today_start: int,
    today_end: int,
) -> None:
    diapers = [item for item in activities if item.get("type") == TYPE_DIAPER]
    if diapers:
        last = diapers[-1]
        start = coerce_int(last.get("startMillis"))
        summary.last_diaper = _from_millis(start, summary.tz) if start else None
        kinds = []
        if coerce_bool(last.get("pee")):
            kinds.append("wet")
        if coerce_bool(last.get("poo")):
            kinds.append("dirty")
        summary.last_diaper_kind = "+".join(kinds) or "unknown"

    todays = [
        item
        for item in diapers
        if today_start <= (coerce_int(item.get("startMillis")) or 0) < today_end
    ]
    summary.diapers_today_wet = sum(1 for item in todays if coerce_bool(item.get("pee")))
    summary.diapers_today_dirty = sum(1 for item in todays if coerce_bool(item.get("poo")))


def _fill_health(summary: BabySummary, activities: Sequence[Mapping[str, Any]]) -> None:
    temperatures = [
        item
        for item in activities
        if item.get("type") == TYPE_TEMPERATURE and item.get("temperature") not in (None, 0)
    ]
    if temperatures:
        last = temperatures[-1]
        summary.last_temperature = float(last["temperature"])
        start = coerce_int(last.get("startMillis"))
        summary.last_temperature_time = _from_millis(start, summary.tz) if start else None

    medicines = [item for item in activities if item.get("type") == TYPE_MEDICINE]
    if medicines:
        last = medicines[-1]
        start = coerce_int(last.get("startMillis"))
        summary.last_medication_time = _from_millis(start, summary.tz) if start else None
        note = str(last.get("notes") or "").strip()
        summary.last_medication_name = note or None


def _fill_growth(summary: BabySummary, growth: Sequence[Mapping[str, Any]]) -> None:
    for row in sorted(growth, key=lambda item: coerce_int(item.get("dateMillis")) or 0, reverse=True):
        if coerce_bool(row.get("deleted")):
            continue
        measured = coerce_int(row.get("dateMillis"))
        when = _from_millis(measured, summary.tz) if measured else None
        if summary.weight_kg is None and coerce_float(row.get("weight")):
            summary.weight_kg = round(coerce_float(row.get("weight")), 3)
            summary.weight_date = when
        if summary.height_cm is None and coerce_float(row.get("height")):
            summary.height_cm = round(coerce_float(row.get("height")), 2)
            summary.height_date = when
        if summary.head_circumference_cm is None and coerce_float(row.get("headSize")):
            summary.head_circumference_cm = round(coerce_float(row.get("headSize")), 2)
            summary.head_circumference_date = when


def _fill_teeth(summary: BabySummary, teeth: Sequence[Mapping[str, Any]]) -> None:
    summary.teeth_erupted = sum(
        1
        for tooth in teeth
        if coerce_bool(tooth.get("erupted")) and not coerce_bool(tooth.get("deleted"))
    )


def _fill_notes(summary: BabySummary, daily_notes: Sequence[Mapping[str, Any]]) -> None:
    usable = [
        note
        for note in daily_notes
        if not coerce_bool(note.get("deleted")) and str(note.get("note") or "").strip()
    ]
    if not usable:
        return
    usable.sort(key=lambda note: str(note.get("uid") or ""), reverse=True)
    latest = usable[0]
    summary.last_daily_note = str(latest["note"]).strip()
    summary.last_daily_note_date = _note_datetime(str(latest.get("uid") or ""))


def _note_datetime(uid: str) -> datetime | None:
    """Daily notes are keyed by ``YYYYMMDD``."""
    if len(uid) != 8 or not uid.isdigit():
        return None
    try:
        return datetime(
            int(uid[0:4]), int(uid[4:6]), int(uid[6:8]), tzinfo=UTC
        )
    except ValueError:
        return None


def coerce_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result or None
