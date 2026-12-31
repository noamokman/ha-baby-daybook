"""The derived summary — the values entities actually show."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from custom_components.baby_daybook.summary import MAX_STATE_LENGTH, build_summary, note_preview

TZ = ZoneInfo("Asia/Jerusalem")
NOW = datetime(2026, 12, 26, 12, 30, tzinfo=TZ)

ADAM = {
    "uid": "adam0001",
    "name": "Adam",
    "birthdayMillis": int(datetime(2025, 8, 4, tzinfo=TZ).timestamp() * 1000),
    "isPremature": False,
    "sleepPredictionNapCount": 1,
}


def millis(moment: datetime) -> int:
    return int(moment.timestamp() * 1000)


def at(hour: int, minute: int = 0, day: int = 26) -> int:
    return millis(datetime(2026, 12, day, hour, minute, tzinfo=TZ))


def activity(kind: str, start: int, end: int | None = None, **extra) -> dict:
    record = {"uid": f"{kind}-{start}", "type": kind, "startMillis": start}
    if end is not None:
        record["endMillis"] = end
    record.update(extra)
    return record


def summary(**kwargs):
    return build_summary(ADAM, now=NOW, tz=TZ, **kwargs)


def test_age_in_months_and_days():
    result = summary()
    assert result.age_months == 16
    assert result.age_days == (datetime(2026, 12, 26, tzinfo=TZ) - datetime(2025, 8, 4, tzinfo=TZ)).days


def test_prediction_is_available_for_a_sixteen_month_old():
    result = summary()
    assert result.prediction_available is True
    assert result.prediction_error is None
    assert result.predicted_bedtime.strftime("%H:%M") == "19:00"
    assert result.predicted_morning_wake_up.strftime("%H:%M") == "06:45"
    assert result.next_nap_start.strftime("%H:%M") == "12:00"
    assert result.next_nap_end.strftime("%H:%M") == "14:45"


def test_sleeping_now_from_a_running_timer():
    result = summary(activities=[activity("sleeping", at(12, 5), inProgress=1, endMillis=0)])
    assert result.sleeping_now is True
    assert result.asleep_since.strftime("%H:%M") == "12:05"
    # The nap is in progress, so the wake-up sensor points at the projected end.
    assert result.next_nap_end.strftime("%H:%M") == "14:50"


def test_next_nap_wake_up_follows_the_recorded_nap():
    result = summary(
        activities=[activity("sleeping", at(12, 20), at(14, 10), )]
    )
    assert result.sleeping_now is False
    assert result.naps_today == 1
    assert result.last_sleep_started.strftime("%H:%M") == "12:20"
    assert result.last_sleep_duration_minutes == 110.0
    assert result.sleep_today_hours == round(110 / 60, 2)
    assert result.predicted_bedtime.strftime("%H:%M") == "18:25"


def test_sleep_kind_is_night_when_it_starts_at_bedtime():
    result = summary(activities=[activity("sleeping", at(19, 30), inProgress=1, endMillis=0)])
    assert result.sleep_kind == "night"


def test_sleep_kind_is_nap_during_the_day():
    result = summary(activities=[activity("sleeping", at(12, 5), inProgress=1, endMillis=0)])
    assert result.sleep_kind == "nap"


def test_overnight_timer_is_still_the_night_sleep_after_midnight():
    """After midnight the comparison must use the bedtime of the sleep's own day."""
    now = datetime(2026, 12, 27, 0, 30, tzinfo=TZ)
    started = millis(datetime(2026, 12, 26, 19, 30, tzinfo=TZ))
    result = build_summary(
        ADAM,
        activities=[activity("sleeping", started, inProgress=1, endMillis=0)],
        now=now,
        tz=TZ,
    )
    assert result.sleeping_now is True
    assert result.sleep_kind == "night"


def test_sleep_starting_after_midnight_is_the_night_sleep():
    result = summary(activities=[activity("sleeping", at(0, 30), inProgress=1, endMillis=0)])
    assert result.sleep_kind == "night"


def test_evening_sleep_before_the_predicted_bedtime_is_a_nap():
    """The prediction outranks the hour: an early evening sleep is still a nap."""
    result = summary(
        activities=[activity("sleeping", at(18, 0), inProgress=1, endMillis=0)],
        nap_count_override=2,  # a later bedtime (19:45): 18:00 is before it
    )
    assert result.predicted_bedtime.strftime("%H:%M") == "19:45"
    assert result.sleep_kind == "nap"


def test_a_sleep_that_crossed_midnight_is_night_without_a_prediction():
    """The date rule holds when there is no bedtime to compare against either."""
    baby = {**ADAM, "birthdayMillis": millis(datetime(2026, 11, 1, tzinfo=TZ))}
    result = build_summary(
        baby,
        activities=[
            activity("sleeping", millis(datetime(2026, 12, 26, 17, 30, tzinfo=TZ)),
                     inProgress=1, endMillis=0)
        ],
        now=datetime(2026, 12, 27, 0, 30, tzinfo=TZ),
        tz=TZ,
    )
    assert result.predicted_bedtime is None  # the fallback is what decides
    assert result.sleep_kind == "night"


def test_day_start_is_the_summarys_local_midnight():
    """Daily totals carry the day they were computed for, whatever the clock says."""
    result = build_summary(ADAM, now=datetime(2026, 12, 26, 23, 59, tzinfo=TZ), tz=TZ)
    assert result.day_start == datetime(2026, 12, 26, 0, 0, tzinfo=TZ)


def test_untimed_feed_still_counts_today():
    """A bottle with no end is a finished record, not a live timer."""
    result = summary(activities=[activity("bottle", at(9, 0), amount=120, amountUnit="ml")])
    assert result.feeds_today == 1
    assert result.bottle_volume_today_ml == 120.0
    assert result.last_feeding.strftime("%H:%M") == "09:00"


def test_note_preview_is_bounded_for_the_entity_state():
    assert note_preview(None) is None
    assert note_preview("") is None
    assert note_preview("short") == "short"
    long_note = "n" * 300
    preview = note_preview(long_note)
    assert len(preview) == MAX_STATE_LENGTH
    assert preview.endswith("…")
    assert long_note.startswith(preview[:-1])


def test_completed_sleeps_do_not_count_as_sleeping_now():
    result = summary(activities=[activity("sleeping", at(9, 0), at(10, 0))])
    assert result.sleeping_now is False
    assert result.asleep_since is None


def test_sleep_today_counts_a_running_timer_up_to_now():
    result = summary(activities=[activity("sleeping", at(12, 5), inProgress=1, endMillis=0)])
    assert result.sleep_today_hours == round(25 / 60, 2)


def test_yesterdays_sleep_does_not_count_towards_today():
    result = summary(activities=[activity("sleeping", at(12, 0, day=25), at(14, 0, day=25))])
    assert result.naps_today == 0
    assert result.sleep_today_hours == 0.0
    assert result.last_sleep_started.day == 25


def test_sleep_today_counts_the_part_of_last_night_that_is_today():
    """A night sleep that ran past midnight counts from 00:00, as the app does."""
    result = summary(
        activities=[
            activity("sleeping", at(20, 30, day=25), at(7, 0, day=26)),
            activity("sleeping", at(12, 5), at(14, 5)),
        ]
    )
    assert result.naps_today == 1
    assert result.sleep_today_hours == 9.0


def test_sleep_today_clips_a_running_night_at_now():
    result = summary(activities=[activity("sleeping", at(20, 46, day=25), inProgress=1, endMillis=0)])
    assert result.sleeping_now is True
    # 20:46 yesterday -> 12:30 now; only 00:00 -> 12:30 of that is today.
    assert result.sleep_today_hours == 12.5


def test_sleep_today_counts_tonights_night_up_to_now():
    result = build_summary(
        ADAM,
        activities=[
            activity("sleeping", at(12, 0), at(14, 0)),
            activity("sleeping", at(20, 30), inProgress=1, endMillis=0),
        ],
        now=datetime(2026, 12, 26, 23, 0, tzinfo=TZ),
        tz=TZ,
    )
    # The 2 h nap plus the 2.5 h the night has run so far.
    assert result.sleep_today_hours == 4.5


def test_feeding_diaper_temperature_and_medication():
    result = summary(
        activities=[
            activity("bottle", at(9, 0), at(9, 10), amount=120, amountUnit="ml"),
            activity("bottle", at(13, 0), at(13, 10), amount=90, amountUnit="ml"),
            activity("breastfeeding", at(7, 0), at(7, 20)),
            activity("diaper_change", at(8, 0), at(8, 1), pee=1, poo=0),
            activity("diaper_change", at(11, 0), at(11, 1), pee=1, poo=1),
            activity("temperature", at(10, 0), at(10, 1), temperature=37.4),
            activity("medicine", at(10, 30), at(10, 31), notes="Paracetamol"),
        ]
    )
    assert result.feeds_today == 3
    assert result.last_feeding_type == "bottle"
    assert result.bottle_volume_today_ml == 210.0
    assert result.diapers_today_wet == 2
    assert result.diapers_today_dirty == 1
    assert result.last_diaper_kind == "wet+dirty"
    assert result.last_temperature == 37.4
    assert result.last_medication_name == "Paracetamol"


def test_growth_uses_the_latest_measurement_per_metric():
    growth = [
        {"uid": "g1", "dateMillis": millis(datetime(2026, 10, 1, tzinfo=TZ)), "weight": 9.1, "height": 72.0},
        {"uid": "g2", "dateMillis": millis(datetime(2026, 12, 1, tzinfo=TZ)), "weight": 9.8, "headSize": 45.5},
        {"uid": "g3", "dateMillis": millis(datetime(2026, 11, 1, tzinfo=TZ)), "deleted": True, "weight": 99.0},
    ]
    result = summary(growth=growth)
    assert result.weight_kg == 9.8
    assert result.height_cm == 72.0
    assert result.head_circumference_cm == 45.5


def test_teeth_and_daily_note():
    teeth = [{"uid": "t1", "erupted": 1}, {"uid": "t2", "erupted": 0}, {"uid": "t3", "erupted": 1, "deleted": 1}]
    notes = [
        {"uid": "20261224", "note": "grumpy"},
        {"uid": "20261225", "note": "  "},
        {"uid": "20261223", "note": "slept well"},
    ]
    result = summary(teeth=teeth, daily_notes=notes)
    assert result.teeth_erupted == 1
    assert result.last_daily_note == "grumpy"
    assert result.last_daily_note_date.date().isoformat() == "2026-12-24"


def test_prediction_error_outside_the_supported_age_window():
    """Outside 2-59 months the prediction entities must be unavailable, with a reason."""
    baby = {**ADAM, "birthdayMillis": millis(datetime(2026, 11, 1, tzinfo=TZ))}
    result = build_summary(baby, now=NOW, tz=TZ)
    assert result.prediction_available is False
    assert result.prediction is None
    assert "2 through 59" in (result.prediction_error or "")
    assert result.predicted_bedtime is None


def test_nap_count_override_is_honoured():
    result = summary(nap_count_override=2)
    assert result.sample_schedule["napCount"] == 2


def test_soft_deleted_activity_never_surfaces():
    result = summary(activities=[activity("sleeping", at(9, 0), at(10, 0), deleted=True)])
    assert result.last_sleep_started is None
    assert result.naps_today == 0


def test_empty_state_is_all_none_not_crash():
    result = summary()
    assert result.sleeping_now is False
    assert result.last_feeding is None
    assert result.last_diaper is None
    assert result.teeth_erupted == 0
    assert result.last_daily_note is None
    assert result.feeds_today == 0


def test_timestamps_are_timezone_aware():
    result = summary(activities=[activity("sleeping", at(9, 0), at(10, 0))])
    assert result.last_sleep_started.tzinfo is not None
    assert result.predicted_bedtime.utcoffset() == timedelta(hours=2)
