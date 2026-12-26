"""Normalising the app's activity rows."""

from __future__ import annotations

from custom_components.baby_daybook.activities import (
    coerce_bool,
    is_running,
    normalize_activities,
    normalize_activity,
    sleep_duration_minutes,
)


def test_coerce_bool_handles_the_apps_encodings():
    assert coerce_bool(1) is True
    assert coerce_bool("1") is True
    assert coerce_bool(True) is True
    assert coerce_bool(0) is False
    assert coerce_bool("0") is False
    assert coerce_bool(None) is False


def test_soft_deleted_rows_are_dropped():
    rows = [
        {"uid": "a", "type": "sleeping", "startMillis": 1000, "deleted": True},
        {"uid": "b", "type": "sleeping", "startMillis": 2000, "deleted": 0},
        {"uid": "c", "type": "bottle", "startMillis": 3000, "deleted": "1"},
    ]
    normalized = normalize_activities(rows)
    assert [activity["uid"] for activity in normalized] == ["b"]


def test_activities_are_sorted_oldest_first():
    rows = [
        {"uid": "b", "type": "bottle", "startMillis": 3000},
        {"uid": "a", "type": "sleeping", "startMillis": 1000},
    ]
    assert [activity["uid"] for activity in normalize_activities(rows)] == ["a", "b"]


def test_duplicate_uids_keep_the_last_version():
    rows = [
        {"uid": "a", "type": "sleeping", "startMillis": 1000},
        {"uid": "a", "type": "sleeping", "startMillis": 1000, "endMillis": 5000},
    ]
    normalized = normalize_activities(rows)
    assert len(normalized) == 1
    assert normalized[0]["endMillis"] == 5000


def test_running_timer_ending_at_zero_is_still_running():
    """The app stores a live timer as ``inProgress: 1, endMillis: 0``."""
    activity = normalize_activity(
        {"uid": "a", "type": "sleeping", "startMillis": 1000, "endMillis": 0, "inProgress": 1}
    )
    assert activity["endMillis"] is None
    assert activity["inProgress"] is True
    assert is_running(activity) is True


def test_running_timer_without_an_end_field():
    activity = normalize_activity({"uid": "a", "type": "sleeping", "startMillis": 1000})
    assert is_running(activity) is True


def test_untimed_entry_is_not_a_running_timer():
    """A bottle logged with just a time has no end either, but it is finished."""
    activity = normalize_activity({"uid": "a", "type": "bottle", "startMillis": 1000})
    assert activity["inProgress"] is False
    assert is_running(activity) is False


def test_running_flag_on_an_untimed_type_is_ignored():
    """The app's own hasDuration flag decides: a bottle never runs a timer."""
    activity = normalize_activity(
        {"uid": "a", "type": "bottle", "startMillis": 1000, "endMillis": 0, "inProgress": 1}
    )
    assert is_running(activity) is False


def test_completed_timer_is_not_running():
    activity = normalize_activity(
        {"uid": "a", "type": "sleeping", "startMillis": 1000, "endMillis": 5000}
    )
    assert activity["inProgress"] is False
    assert is_running(activity) is False
    assert activity["duration"] == 4000


def test_end_before_start_is_treated_as_running():
    activity = normalize_activity(
        {"uid": "a", "type": "sleeping", "startMillis": 5000, "endMillis": 1000}
    )
    assert activity["endMillis"] is None
    assert is_running(activity) is True


def test_stored_duration_wins_when_present():
    activity = normalize_activity(
        {"uid": "a", "type": "sleeping", "startMillis": 1000, "endMillis": 9000, "duration": 3000}
    )
    assert activity["duration"] == 3000


def test_stored_duration_beats_the_timestamp_span():
    """The app stores the real duration; the SDK prefers it over end - start."""
    activity = normalize_activity(
        {
            "uid": "a",
            "type": "sleeping",
            "startMillis": 0,
            "endMillis": 6_000_000,
            "duration": 3_000_000,
        }
    )
    assert activity["storedDuration"] == 3_000_000
    assert sleep_duration_minutes(activity) == 50.0


def test_a_stored_zero_duration_is_a_duration_not_a_missing_value():
    """`duration ?? span` keeps 0: only a *missing* duration falls back."""
    activity = normalize_activity(
        {
            "uid": "a",
            "type": "sleeping",
            "startMillis": 0,
            "endMillis": 6_000_000,
            "duration": 0,
        }
    )
    assert activity["storedDuration"] == 0
    assert activity["duration"] == 0
    assert sleep_duration_minutes(activity) == 0.0


def test_diaper_flags_are_booleans():
    activity = normalize_activity(
        {"uid": "a", "type": "diaper_change", "startMillis": 1000, "pee": 1, "poo": "1"}
    )
    assert activity["pee"] is True
    assert activity["poo"] is True


def test_sleep_duration_minutes_completed_and_running():
    completed = normalize_activity(
        {"uid": "a", "type": "sleeping", "startMillis": 0, "endMillis": 5_400_000}
    )
    assert sleep_duration_minutes(completed) == 90.0
    running = normalize_activity({"uid": "b", "type": "sleeping", "startMillis": 0})
    assert sleep_duration_minutes(running, now_millis=3_600_000) == 60.0
    assert sleep_duration_minutes(running) is None


def test_pause_millis_are_subtracted():
    activity = normalize_activity(
        {
            "uid": "a",
            "type": "breastfeeding",
            "startMillis": 0,
            "endMillis": 6_000_000,
            "pauseMillis": 600_000,
        }
    )
    assert sleep_duration_minutes(activity) == 90.0


def test_notes_and_paused_millis_alias_are_accepted():
    activity = normalize_activity(
        {"uid": "a", "type": "medicine", "startMillis": 0, "notes": "Paracetamol", "pausedMillis": 0}
    )
    assert activity["notes"] == "Paracetamol"
