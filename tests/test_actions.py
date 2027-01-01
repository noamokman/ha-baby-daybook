"""The write shapes: what a record is, and what each change touches.

Pure rules, plus the exact ``:commit`` body — the thing the backend actually
receives. The last group is the one that matters most: the writer here and the
reader in ``activities.py`` are two halves of one contract, and a record that did
not survive our own normalisation would be a row neither we nor the phone could
read.

No I/O in this module's subject: ``api.async_commit`` is where a body is sent, and
``test_api.py`` covers that.
"""

from __future__ import annotations

import pytest

from custom_components.baby_daybook.actions import (
    MAX_VOLUME_ML,
    RECORD_FIELDS,
    REV,
    UID_ALPHABET,
    ActionError,
    build_record,
    delete_changes,
    is_open,
    new_uid,
    pause_changes,
    resume_changes,
    retime_changes,
    stop_changes,
    switch_side_changes,
)
from custom_components.baby_daybook.activities import (
    is_running,
    normalize_activity,
    sleep_duration_minutes,
)
from custom_components.baby_daybook.const import (
    DOCUMENT_ROOT,
    TYPE_BOTTLE,
    TYPE_BREASTFEEDING,
    TYPE_DIAPER,
    TYPE_PUMP,
    TYPE_SLEEPING,
)
from custom_components.baby_daybook.firestore import commit_body, commit_write, native_flags

# A fixed instant in the past, so every number below is exact and every
# server-stamped `updatedMillis` is still after it.
START = 1_750_000_000_000
PATH = "babyData/babyUid_adam0001/dailyActions/deadbeefdeadbeefdeadbeefdeadbeef"


def record(**kwargs):
    """A record of the app's own shape, as this integration would write it."""
    kwargs.setdefault("activity_type", TYPE_SLEEPING)
    kwargs.setdefault("start_millis", START)
    return build_record(user_uid="user-1", baby_uid="adam0001", **kwargs)


def running(**kwargs):
    """A record with the timer still going: no end, ``inProgress`` set."""
    return record(in_progress=True, **kwargs)


def merged(base, changes):
    """The record as the server will hold it, with a change applied over it.

    A change names only the fields it moves — that is what makes the masked write
    safe — so the assertions below have to put it back on the record to say
    anything about the resulting row.
    """
    return {**base, **changes}


# ---------------------------------------------------------------------------
# The record
# ---------------------------------------------------------------------------


def test_a_new_record_carries_every_field_the_app_reads():
    """Completeness is the point: a field the app renders and does not find is a
    field it draws wrong."""
    built = record()

    assert tuple(built) == RECORD_FIELDS
    assert built["rev"] == REV


def test_every_record_gets_its_own_id():
    assert record()["uid"] != record()["uid"]


def test_the_apps_defaults_are_filled_in_rather_than_left_absent():
    built = record()

    # The strings the app shows, and the numbers it renders.
    assert built["notes"] == ""
    assert built["side"] == ""
    assert built["reaction"] == ""
    assert built["amountUnit"] == ""
    assert built["groupUid"] == ""
    assert built["volume"] == 0
    assert built["amount"] == 0
    assert built["temperature"] == 0
    # A record that was just created has not run, has no end and is not paused.
    assert built["inProgress"] is False
    assert built["endMillis"] == 0
    assert built["duration"] == 0
    assert built["pauseMillis"] == 0
    assert built["leftDuration"] == 0
    assert built["rightDuration"] == 0


def test_a_record_id_is_the_apps_own_format():
    uid = new_uid()

    assert len(uid) == 32
    assert set(uid) <= set(UID_ALPHABET)


def test_a_type_is_required():
    with pytest.raises(ActionError):
        build_record(activity_type="", user_uid="user-1", baby_uid="adam0001")


def test_a_volume_beyond_what_the_app_accepts_is_refused():
    assert record(activity_type=TYPE_BOTTLE, volume=MAX_VOLUME_ML)["volume"] == MAX_VOLUME_ML

    with pytest.raises(ActionError):
        record(activity_type=TYPE_BOTTLE, volume=MAX_VOLUME_ML + 1)


def test_a_side_must_be_one_the_app_knows():
    with pytest.raises(ActionError):
        record(activity_type=TYPE_BREASTFEEDING, side="middle")

    assert record(activity_type=TYPE_BREASTFEEDING, side="left")["side"] == "left"


# ---------------------------------------------------------------------------
# The wire shape
# ---------------------------------------------------------------------------


def test_the_flags_travel_as_the_native_integers_the_app_writes():
    """``inProgress``/``pee``/``poo``/``hairWash`` are 0/1 on the wire.

    The app's own client converts these four on the way in and out, and our
    decoder does the same, so a boolean here would be a value the phone reads as
    neither true nor false.
    """
    encoded = native_flags(record(pee=True))

    assert encoded["pee"] == 1
    assert encoded["poo"] == 0
    assert encoded["hairWash"] == 0
    assert encoded["inProgress"] == 0
    # Everything else is left exactly as it was.
    assert encoded["startMillis"] == START


def test_the_commit_names_the_apps_own_document_path():
    write = commit_write(PATH, record())

    assert write["update"]["name"] == f"{DOCUMENT_ROOT}/{PATH}"


def test_the_commit_stamps_svt_from_the_servers_clock():
    """``svt`` is the field our whole read path follows, and it is never sent.

    The write asks Firestore to set it, which is why a row written here comes
    back through the same door a phone's write does.
    """
    write = commit_write(PATH, record())

    assert "svt" not in write["update"]["fields"]
    assert write["updateTransforms"] == [
        {"fieldPath": "svt", "setToServerValue": "REQUEST_TIME"}
    ]


def test_the_commit_sends_the_apps_own_field_encodings():
    built = record(notes="fell asleep on the sofa", pee=True)
    fields = commit_write(PATH, built)["update"]["fields"]

    assert fields["notes"] == {"stringValue": "fell asleep on the sofa"}
    assert fields["startMillis"] == {"integerValue": str(START)}
    assert fields["pee"] == {"integerValue": "1"}
    assert fields["inProgress"] == {"integerValue": "0"}
    assert fields["rev"] == {"integerValue": str(REV)}


def test_a_write_is_masked_to_exactly_the_fields_it_carries():
    built = record()
    write = commit_write(PATH, built)

    assert write["updateMask"]["fieldPaths"] == list(built)
    assert list(write["update"]["fields"]) == list(built)


def test_a_field_left_out_of_a_change_is_left_alone_on_the_server():
    """A masked write touches what it names and nothing else.

    This is what keeps a write here from clobbering a field the phone set while we
    were not looking.
    """
    write = commit_write(PATH, {"notes": "kept", "reaction": None})

    assert write["updateMask"]["fieldPaths"] == ["notes"]
    assert "reaction" not in write["update"]["fields"]


def test_a_create_can_assert_that_it_is_one():
    """Without this a commit lands on top of whatever is already there."""
    write = commit_write(PATH, record(), exists=False)

    assert write["currentDocument"] == {"exists": False}
    assert "currentDocument" not in commit_write(PATH, record())


def test_the_request_body_holds_the_writes_in_order():
    first = commit_write(PATH, record())
    second = commit_write(PATH, record())

    assert commit_body(first, second) == {"writes": [first, second]}


# ---------------------------------------------------------------------------
# Stopping
# ---------------------------------------------------------------------------


def test_a_stop_fills_in_the_end_and_the_duration():
    changes = stop_changes(running(), end_millis=START + 5_400_000)

    assert changes["endMillis"] == START + 5_400_000
    assert changes["duration"] == 5_400_000
    assert changes["inProgress"] is False
    assert changes["updatedMillis"] >= START


def test_a_stop_does_not_touch_the_fields_it_has_no_opinion_about():
    """Including ``pauseMillis``: the app leaves it, and our reads prefer the
    stored duration for a finished row, so nothing is counted twice."""
    changes = stop_changes(running(), end_millis=START + 600_000)

    assert set(changes) == {"endMillis", "duration", "inProgress", "updatedMillis"}


def test_a_record_stopped_while_paused_ends_when_the_pause_began():
    """A later clock reading must not lengthen a session that had stopped."""
    paused = {**running(), "pauseMillis": START + 3_600_000, "inProgress": False}

    changes = stop_changes(paused, end_millis=START + 7_200_000)

    assert changes["endMillis"] == START + 3_600_000
    assert changes["duration"] == 3_600_000


def test_a_stop_records_the_side_that_was_running():
    feeding = running(activity_type=TYPE_BREASTFEEDING, side="left")

    stored = merged(feeding, stop_changes(feeding, end_millis=START + 600_000))

    assert stored["leftDuration"] == 600_000
    assert stored["rightDuration"] == 0


def test_a_stop_after_a_side_switch_does_not_count_the_time_twice():
    """The two sides must add up to the session, not to twice it."""
    feeding = running(activity_type=TYPE_BREASTFEEDING, side="left")
    switched = merged(feeding, switch_side_changes(feeding, "right", at_millis=START + 600_000))

    stored = merged(switched, stop_changes(switched, end_millis=START + 900_000))

    assert stored["leftDuration"] == 600_000
    assert stored["rightDuration"] == 300_000
    assert stored["leftDuration"] + stored["rightDuration"] == stored["duration"]


def test_a_stop_of_a_both_side_pump_credits_both_sides():
    pumping = running(activity_type=TYPE_PUMP, side="both")

    stored = merged(pumping, stop_changes(pumping, end_millis=START + 600_000))

    assert stored["leftDuration"] == 600_000
    assert stored["rightDuration"] == 600_000


def test_a_stop_of_a_sleep_says_nothing_about_sides():
    changes = stop_changes(running(), end_millis=START + 600_000)

    assert "leftDuration" not in changes
    assert "rightDuration" not in changes


def test_an_activity_cannot_end_before_it_starts():
    with pytest.raises(ActionError):
        stop_changes(running(), end_millis=START - 1)


# ---------------------------------------------------------------------------
# Pausing and resuming
# ---------------------------------------------------------------------------


def test_a_pause_records_when_it_started_and_that_the_timer_stopped():
    changes = pause_changes(running(), pause_millis=START + 600_000)

    assert changes["pauseMillis"] == START + 600_000
    assert changes["inProgress"] is False


def test_only_a_running_record_can_be_paused():
    with pytest.raises(ActionError):
        pause_changes(record(), pause_millis=START + 600_000)


def test_a_resume_absorbs_the_pause_into_the_start():
    """The pause is recorded nowhere: it moves the start, so every reader that
    works a duration out of the span gets the active time."""
    paused = {**running(), "pauseMillis": START + 600_000, "inProgress": False}

    changes = resume_changes(paused, resume_millis=START + 1_800_000)

    assert changes["startMillis"] == START + 1_200_000  # forward by the 20 minutes
    assert changes["pauseMillis"] == 0
    assert changes["inProgress"] is True


def test_resuming_a_record_that_is_not_paused_is_refused():
    with pytest.raises(ActionError):
        resume_changes(running(), resume_millis=START + 600_000)


def test_a_resume_cannot_precede_the_pause():
    paused = {**running(), "pauseMillis": START + 600_000, "inProgress": False}

    with pytest.raises(ActionError):
        resume_changes(paused, resume_millis=START + 1)


# ---------------------------------------------------------------------------
# Switching sides
# ---------------------------------------------------------------------------


def test_switching_sides_credits_the_side_it_was_on():
    feeding = running(activity_type=TYPE_BREASTFEEDING, side="left")

    changes = switch_side_changes(feeding, "right", at_millis=START + 600_000)

    assert changes["side"] == "right"
    assert changes["leftDuration"] == 600_000


def test_switching_sides_accumulates_rather_than_replacing():
    feeding = {
        **running(activity_type=TYPE_BREASTFEEDING, side="right"),
        "leftDuration": 300_000,
        "rightDuration": 300_000,
    }

    stored = merged(feeding, switch_side_changes(feeding, "left", at_millis=START + 900_000))

    assert stored["leftDuration"] == 300_000  # the side being left is untouched
    assert stored["rightDuration"] == 600_000
    assert stored["side"] == "left"


def test_switching_the_side_of_an_activity_that_has_none_is_refused():
    with pytest.raises(ActionError):
        switch_side_changes(record(activity_type=TYPE_BOTTLE), "left", at_millis=START)

    with pytest.raises(ActionError):
        switch_side_changes(running(activity_type=TYPE_BREASTFEEDING), "middle", at_millis=START)


# ---------------------------------------------------------------------------
# Deleting and correcting
# ---------------------------------------------------------------------------


def test_a_delete_is_soft_like_the_apps() -> None:
    """The phone syncs both ways and hides tombstones; nothing is hard-deleted."""
    changes = delete_changes()

    assert changes["deleted"] is True
    assert changes["updatedMillis"] >= START
    assert "endMillis" not in changes


def test_a_delete_carries_the_apps_own_boolean() -> None:
    """``deleted`` is a **boolean** — the one field the app does not use ``0``/``1`` for.

    Measured against Adam's own collection: all 114 of the app's tombstones carry
    ``booleanValue`` for ``deleted``, while ``pee``/``poo``/``inProgress``/
    ``hairWash`` are integers. A row written here with an integer ``1`` was the only
    such document in the whole log, and it stopped **both** phones from syncing
    (2027-01-01) — the app's model cannot cast ``1`` to a bool.

    This goes through the real write body, not just the change mapping, because the
    coercion that turns the four flag fields into integers must not touch this one.
    """
    built = build_record(
        activity_type="diaper_change", user_uid="u", baby_uid="b", start_millis=START, pee=True
    )
    fields = commit_write(
        "babyData/babyUid_b/dailyActions/a-row", {**built, **delete_changes(now=START)}
    )["update"]["fields"]

    assert fields["deleted"] == {"booleanValue": True}
    # …and the flag fields stay the integers the app writes them as.
    assert fields["pee"] == {"integerValue": "1"}
    assert fields["poo"] == {"integerValue": "0"}
    assert fields["inProgress"] == {"integerValue": "0"}
    assert fields["hairWash"] == {"integerValue": "0"}


def test_a_correction_moves_the_start_and_matches_the_end():
    finished = {**record(), "endMillis": START + 3_600_000, "duration": 3_600_000}

    changes = retime_changes(finished, start_millis=START - 600_000)

    assert changes["startMillis"] == START - 600_000
    assert changes["duration"] == 4_200_000


def test_a_correction_of_a_running_record_only_moves_its_start():
    """It has no end to match, and inventing one would stop the timer."""
    changes = retime_changes(running(), start_millis=START - 600_000)

    assert changes["startMillis"] == START - 600_000
    assert "endMillis" not in changes
    assert "duration" not in changes
    assert "inProgress" not in changes


def test_a_correction_that_finishes_an_open_record_clears_the_flag():
    """The app's reader goes by the flag and ours by the end: a row with one but
    not the other reads as running to the phone and finished to us."""
    changes = retime_changes(running(), start_millis=START, end_millis=START + 1_800_000)

    assert changes["endMillis"] == START + 1_800_000
    assert changes["inProgress"] is False


def test_a_correction_keeps_the_sides_from_outlasting_the_session():
    feeding = {
        **record(activity_type=TYPE_BREASTFEEDING, side="right"),
        "endMillis": START + 3_600_000,
        "duration": 3_600_000,
        "leftDuration": 1_200_000,
        "rightDuration": 2_400_000,
    }

    stored = merged(feeding, retime_changes(feeding, start_millis=START, end_millis=START + 1_800_000))

    assert stored["duration"] == 1_800_000
    assert stored["rightDuration"] == 600_000  # the side last fed absorbs it
    assert stored["leftDuration"] == 1_200_000
    assert stored["leftDuration"] + stored["rightDuration"] == stored["duration"]


def test_a_correction_that_ends_before_it_starts_is_refused():
    with pytest.raises(ActionError):
        retime_changes(running(), start_millis=START, end_millis=START - 1)


# ---------------------------------------------------------------------------
# What we write is what we read
# ---------------------------------------------------------------------------


def test_a_started_timer_reads_back_as_a_running_timer():
    """The writer and the reader are two halves of one contract.

    ``normalize_activity`` is handed the record as it comes back from Firestore —
    the flags as the app stores them — and has to agree that it is running.
    """
    built = running()
    stored = {**built, "inProgress": 1, "svt": START + 1_000}

    activity = normalize_activity(stored)

    assert is_running(activity) is True
    assert activity["endMillis"] is None
    # Ten minutes in, with no pause, a running timer is ten minutes long.
    assert sleep_duration_minutes(activity, now_millis=START + 600_000) == 10.0


def test_a_stopped_timer_reads_back_as_a_finished_activity():
    built = running()
    stopped = {**built, **stop_changes(built, end_millis=START + 3_600_000), "inProgress": 0}

    activity = normalize_activity(stopped)

    assert is_running(activity) is False
    assert activity["endMillis"] == START + 3_600_000
    assert sleep_duration_minutes(activity) == 60.0


def test_a_pause_that_was_resumed_does_not_shorten_the_session():
    """The app's trick, end to end: the start moved, so the span is active time."""
    built = running()
    paused = {**built, "pauseMillis": START + 600_000, "inProgress": 0}
    resumed = merged(paused, resume_changes(paused, resume_millis=START + 1_800_000))
    stopped = merged(resumed, stop_changes(resumed, end_millis=START + 2_400_000))

    activity = normalize_activity({**stopped, "inProgress": 0})

    # Ten minutes, a twenty-minute pause, then ten more: forty minutes on the
    # clock, twenty of them asleep.
    assert activity["endMillis"] - activity["startMillis"] == 1_200_000
    assert sleep_duration_minutes(activity) == 20.0


def test_a_point_activity_is_a_moment_and_not_a_timer():
    built = record(activity_type=TYPE_DIAPER, pee=True, poo=False)

    activity = normalize_activity({**built, "pee": 1, "poo": 0, "inProgress": 0})

    assert is_running(activity) is False
    assert activity["pee"] is True
    assert activity["poo"] is False
    assert sleep_duration_minutes(activity) is None


def test_a_deleted_record_is_marked_deleted_for_the_reader():
    """What the write path calls a delete, the read path calls gone."""
    built = record()

    assert is_open(built) is False
    assert normalize_activity({**built, **delete_changes()})["deleted"] is True


# ---------------------------------------------------------------------------
# The rules that keep a row consistent with itself
#
# Every one of these came out of a review: each is a sequence of two or three
# helpers that individually look right and together write a record that
# contradicts itself — a duration its sides do not account for, or an end before
# its own start.
# ---------------------------------------------------------------------------


def test_an_unset_flag_is_left_alone_rather_than_cleared():
    """``None`` means "no opinion", and it has to survive the flag conversion.

    Converted to ``0`` first, an unset flag would be named in the update mask and
    clear whatever the phone had set.
    """
    write = commit_write(PATH, {"notes": "kept", "pee": None, "poo": None})

    assert write["updateMask"]["fieldPaths"] == ["notes"]
    assert "pee" not in write["update"]["fields"]
    assert native_flags({"pee": None, "poo": True}) == {"pee": None, "poo": 1}


def test_a_finished_activity_cannot_be_stopped_again():
    """A second stop would extend the duration without the sides following."""
    built = running(activity_type=TYPE_BREASTFEEDING, side="left")
    stopped = merged(built, stop_changes(built, end_millis=START + 600_000))

    with pytest.raises(ActionError):
        stop_changes(stopped, end_millis=START + 1_200_000)


def test_a_record_stopped_while_paused_cannot_be_stopped_again():
    """It keeps ``pauseMillis``, so a flag-and-pause guard alone lets it through.

    The first stop clamps the end to the pause; a second stop can then move that
    end later, extending a session that had already finished.
    """
    built = running()
    paused = merged(built, pause_changes(built, pause_millis=START + 1_200_000))
    stopped = merged(paused, stop_changes(paused, end_millis=START + 600_000))
    assert stopped["endMillis"] == START + 600_000

    with pytest.raises(ActionError):
        stop_changes(stopped, end_millis=START + 2_400_000)


def test_a_both_side_session_is_not_read_as_twice_as_long_as_it_was():
    """Both sides of a ``both`` session are the *same* stretch, not two.

    Adding them says a 20-minute pump lasted 40, which would reject a perfectly
    valid stop.
    """
    pumping = {
        **running(activity_type=TYPE_PUMP, side="both"),
        "leftDuration": 1_200_000,
        "rightDuration": 1_200_000,
    }

    changes = stop_changes(pumping, end_millis=START + 1_200_000)

    assert changes["duration"] == 1_200_000
    assert changes["leftDuration"] == 1_200_000
    assert changes["rightDuration"] == 1_200_000


def test_a_both_side_stop_credits_the_remaining_stretch_to_each_side():
    pumping = {
        **running(activity_type=TYPE_PUMP, side="both"),
        "leftDuration": 300_000,
        "rightDuration": 300_000,
    }

    changes = stop_changes(pumping, end_millis=START + 900_000)

    # Each side ends up holding the whole session, which is what the phone shows.
    assert changes["leftDuration"] == 900_000
    assert changes["rightDuration"] == 900_000


def test_an_end_before_the_time_already_recorded_for_the_sides_is_refused():
    """The sides cannot account for more time than the session contains."""
    feeding = {**running(activity_type=TYPE_BREASTFEEDING, side="right"), "leftDuration": 1_200_000}

    with pytest.raises(ActionError):
        stop_changes(feeding, end_millis=START + 600_000)  # earlier than the sides


def test_a_pause_before_the_start_is_refused():
    """Left unchecked it lands in ``pauseMillis``, and the next stop clamps the
    end to it — recording an activity that finished before it began."""
    with pytest.raises(ActionError):
        pause_changes(running(), pause_millis=START - 60_000)


def test_a_finished_activity_cannot_be_resumed():
    """A stop leaves ``pauseMillis`` behind, so it cannot stand for "paused".

    Resuming such a record moves its start past the end it already has, and a
    reader that goes by the end sees a timer running with no time behind it.
    """
    built = running()
    paused = merged(built, pause_changes(built, pause_millis=START + 600_000))
    stopped = merged(paused, stop_changes(paused, end_millis=START + 900_000))

    with pytest.raises(ActionError):
        resume_changes(stopped, resume_millis=START + 1_800_000)


def test_a_paused_stretch_is_not_credited_to_a_side():
    """A pause is not time on a side, and the resume will shift the start past it."""
    feeding = running(activity_type=TYPE_BREASTFEEDING, side="left")
    paused = merged(feeding, pause_changes(feeding, pause_millis=START + 600_000))

    changes = switch_side_changes(paused, "right", at_millis=START + 1_200_000)

    assert changes["leftDuration"] == 600_000  # the ten minutes before the pause
    assert changes["side"] == "right"


def test_a_finished_activity_cannot_switch_sides():
    built = running(activity_type=TYPE_BREASTFEEDING, side="left")
    stopped = merged(built, stop_changes(built, end_millis=START + 600_000))

    with pytest.raises(ActionError):
        switch_side_changes(stopped, "right", at_millis=START + 1_200_000)


def test_switching_away_from_a_both_side_session_is_refused():
    """No rule says where a ``both`` stretch goes, and guessing loses it.

    The app's own client switches breastfeeding sides only, from one side to the
    other; a pump's ``both`` session is logged as a whole.
    """
    pumping = running(activity_type=TYPE_PUMP, side="both")

    with pytest.raises(ActionError):
        switch_side_changes(pumping, "right", at_millis=START + 600_000)
    with pytest.raises(ActionError):
        switch_side_changes(
            running(activity_type=TYPE_BREASTFEEDING, side="left"), "both", at_millis=START
        )


def test_a_correction_that_finishes_a_sided_record_credits_its_side():
    """A supported way to finish an open record, so the sides have to follow."""
    feeding = running(activity_type=TYPE_BREASTFEEDING, side="left")

    stored = merged(feeding, retime_changes(feeding, start_millis=START, end_millis=START + 600_000))

    assert stored["duration"] == 600_000
    assert stored["leftDuration"] == 600_000
    assert stored["rightDuration"] == 0


def test_a_correction_shorter_than_the_other_side_shrinks_that_side_too():
    """Clamping only the last side cannot keep the sum equal to the duration."""
    feeding = {
        **record(activity_type=TYPE_BREASTFEEDING, side="right"),
        "endMillis": START + 3_600_000,
        "duration": 3_600_000,
        "leftDuration": 1_200_000,
        "rightDuration": 2_400_000,
    }

    stored = merged(feeding, retime_changes(feeding, start_millis=START, end_millis=START + 600_000))

    assert stored["duration"] == 600_000
    assert stored["rightDuration"] == 0  # the side being fed is exhausted first
    assert stored["leftDuration"] == 600_000
    assert stored["leftDuration"] + stored["rightDuration"] == stored["duration"]


def test_a_pause_before_the_time_already_fed_is_refused():
    """A pause earlier than what the sides already account for cannot be stopped.

    Start on the left, switch right after twenty minutes, then pause at ten: the
    record would hold twenty minutes fed against ten minutes of session, and the
    next stop — whose end is clamped to the pause — would refuse, because the sides
    account for more time than the record contains.
    """
    feeding = {
        **running(activity_type=TYPE_BREASTFEEDING, side="right"),
        "leftDuration": 1_200_000,
    }

    with pytest.raises(ActionError):
        pause_changes(feeding, pause_millis=START + 600_000)

    # At the credited time, and after it, pausing is still the ordinary case.
    changes = pause_changes(feeding, pause_millis=START + 1_200_000)
    assert changes["pauseMillis"] == START + 1_200_000


def test_a_paused_record_cannot_be_retimed_past_its_pause():
    """Its end is the pause instant, so a start after that ends before it begins."""
    paused = {**running(), "pauseMillis": START + 600_000, "inProgress": False}

    with pytest.raises(ActionError):
        retime_changes(paused, start_millis=START + 1_200_000)

    # Moving the start earlier only lengthens the stretch before the pause.
    changes = retime_changes(paused, start_millis=START - 600_000)
    assert changes["startMillis"] == START - 600_000


def test_retiming_a_both_session_moves_both_sides_with_it():
    """Each side holds the whole session, so shortening it shortens both.

    The partition rule is for sides fed one after the other; applied to a `both`
    session it would leave each side claiming half of a session that no longer runs
    that long.
    """
    stopped = {
        **record(activity_type=TYPE_PUMP, side="both"),
        "endMillis": START + 600_000,
        "duration": 600_000,
        "leftDuration": 600_000,
        "rightDuration": 600_000,
    }

    stored = merged(
        stopped, retime_changes(stopped, start_millis=START, end_millis=START + 300_000)
    )

    assert stored["duration"] == 300_000
    assert stored["leftDuration"] == 300_000
    assert stored["rightDuration"] == 300_000


def test_a_paused_record_cannot_be_retimed_to_leave_less_than_its_sides():
    """A pause freezes the span, so a start moved forward can shrink it too far.

    Start on the left, switch to the right after twenty minutes, pause at thirty,
    then move the start to fifteen: the pause check passes — the start is still
    before the pause — but the record now holds twenty minutes fed against a
    fifteen-minute session, and every stop refuses. The same trap as pausing too
    early, one step later.
    """
    feeding = {
        **running(activity_type=TYPE_BREASTFEEDING, side="right"),
        "pauseMillis": START + 1_800_000,
        "inProgress": False,
        "leftDuration": 1_200_000,
    }

    with pytest.raises(ActionError):
        retime_changes(feeding, start_millis=START + 900_000)  # 15 min of session

    # Twenty-five minutes before the pause still covers the twenty fed.
    changes = retime_changes(feeding, start_millis=START + 300_000)
    assert changes["startMillis"] == START + 300_000
