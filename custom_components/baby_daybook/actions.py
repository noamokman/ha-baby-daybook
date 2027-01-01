"""The write side of the log: the record shape, and what each change touches.

Pure — no I/O, no Home Assistant, no coordinator. Everything the app guarantees
about *what to write* lives here, so the rules can be unit-tested without a
backend and so there is exactly one place in this integration where a
``dailyActions`` field name is written.

The shapes are the app's own, read off its published client: a new record carries
every field with the app's defaults (``""``, ``0``, false) because a field the
app renders but does not find is a field it draws wrong; the four flags travel as
the native ``0``/``1`` ``firestore.native_flags`` produces; and ``svt`` is never
sent, because the write itself stamps it from Google's clock — which is what our
whole read path follows.

A change is a *mapping of fields*, not a record: ``api.async_commit`` sends it
with a field mask, so a write here is last-writer-wins on the fields it names and
leaves everything else — ``rev``, ``groupUid``, whatever the phone set — alone.
"""

from __future__ import annotations

import secrets
from collections.abc import Mapping
from typing import Any, Final

from homeassistant.util import dt as dt_util

from .const import TYPE_BREASTFEEDING, TYPE_PUMP
from .firestore import native_flag

# The record revision the app writes on every new activity. It is not consulted
# by any read path we have, and the app's own client sets it on create.
REV: Final = 4

# Record ids are 32 characters of `[0-9A-Za-z]` — the app's own generator, with
# the app's own alphabet (`crypto.getRandomValues` over this string).
UID_LENGTH: Final = 32
UID_ALPHABET: Final = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"

# Every field a `dailyActions` record carries, in the app's order, so that a new
# record is provably complete rather than complete-by-accident. `svt` is absent
# on purpose: it is a server-stamped value, not one we ever send.
RECORD_FIELDS: Final = (
    "uid",
    "userUid",
    "babyUid",
    "type",
    "startMillis",
    "updatedMillis",
    "rev",
    "groupUid",
    "notes",
    "inProgress",
    "endMillis",
    "duration",
    "pauseMillis",
    "leftDuration",
    "rightDuration",
    "side",
    "reaction",
    "amount",
    "amountUnit",
    "temperature",
    "hairWash",
    "volume",
    "pee",
    "poo",
)

# The sides the app knows. `both` is a pump's side, not a breastfeeding one, and
# the app accepts it for either.
SIDES: Final = ("left", "right", "both")

# The app's own ceiling on a logged volume, in millilitres (its client validates
# `volume` against it before writing).
MAX_VOLUME_ML: Final = 5000

# A record's `type` values that carry a per-side duration. The app folds the
# elapsed stretch into whichever side was running when a timer stops or a side
# is switched, and only these types have sides at all.
SIDED_TYPES: Final = (TYPE_BREASTFEEDING, TYPE_PUMP)


class ActionError(ValueError):
    """An action that cannot be written as asked.

    The service layer turns this into a ``ServiceValidationError``; it exists as
    its own type so that a refusal is not confused with a bug in this module.
    """


def now_millis() -> int:
    """Epoch milliseconds, from Home Assistant's clock (freezable in tests)."""
    return int(dt_util.utcnow().timestamp() * 1000)


def new_uid() -> str:
    """A fresh record id in the app's own format."""
    return "".join(secrets.choice(UID_ALPHABET) for _ in range(UID_LENGTH))


def build_record(
    *,
    activity_type: str,
    user_uid: str,
    baby_uid: str,
    start_millis: int | None = None,
    uid: str | None = None,
    notes: str = "",
    group_uid: str = "",
    side: str = "",
    reaction: str = "",
    amount: int = 0,
    amount_unit: str = "",
    temperature: float = 0,
    volume: int = 0,
    pee: bool = False,
    poo: bool = False,
    hair_wash: bool = False,
    in_progress: bool = False,
    updated_millis: int | None = None,
) -> dict[str, Any]:
    """A new ``dailyActions`` record: every field present, as the app writes one.

    A running timer is not a special record — it is one of these with
    ``in_progress`` true and no end, and stopping it is what fills the end in.
    Values outside what the app accepts (a negative volume, an unknown side) are
    refused here rather than written and rendered oddly on the phone.
    """
    if not activity_type:
        raise ActionError("An activity needs a type")
    if volume < 0 or volume > MAX_VOLUME_ML:
        raise ActionError(f"A volume must be between 0 and {MAX_VOLUME_ML} ml")
    if amount < 0:
        raise ActionError("An amount must not be negative")
    if side and side not in SIDES:
        raise ActionError(f"A side must be one of {', '.join(SIDES)}")
    started = now_millis() if start_millis is None else int(start_millis)
    if started < 0:
        raise ActionError("An activity cannot start before 1970")

    return {
        "uid": uid or new_uid(),
        "userUid": user_uid,
        "babyUid": baby_uid,
        "type": activity_type,
        "startMillis": started,
        "updatedMillis": now_millis() if updated_millis is None else int(updated_millis),
        "rev": REV,
        "groupUid": group_uid,
        "notes": notes,
        "inProgress": in_progress,
        "endMillis": 0,
        "duration": 0,
        "pauseMillis": 0,
        "leftDuration": 0,
        "rightDuration": 0,
        "side": side,
        "reaction": reaction,
        "amount": amount,
        "amountUnit": amount_unit,
        "temperature": temperature,
        "hairWash": hair_wash,
        "volume": volume,
        "pee": pee,
        "poo": poo,
    }


def _millis(record: Mapping[str, Any], field: str, default: int = 0) -> int:
    """A millisecond field of a raw record, tolerating strings and floats."""
    value = record.get(field)
    if value is None:
        return default
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _end_millis(record: Mapping[str, Any]) -> int | None:
    """The record's end, or ``None`` while it has no usable one."""
    end = _millis(record, "endMillis") if record.get("endMillis") is not None else None
    if end is None or end <= 0:
        return None
    return end


def is_open(record: Mapping[str, Any]) -> bool:
    """True while the app's timer for this record is still running."""
    return native_flag(record.get("inProgress")) and _end_millis(record) is None


def _credited_to_sides(record: Mapping[str, Any]) -> int:
    """The time the side totals already account for.

    A ``both`` session credits the same stretch to each side, so the two numbers
    are not disjoint intervals and adding them would say the session is longer than
    it was: there, the larger of them is what has been credited. Otherwise they are
    disjoint and sum. One rule, because ``stop_changes`` and ``pause_changes`` both
    have to refuse a write that contradicts it.
    """
    left = _millis(record, "leftDuration")
    right = _millis(record, "rightDuration")
    if str(record.get("side") or "") == "both":
        return max(left, right)
    return left + right


def _credited_if_sided(record: Mapping[str, Any]) -> int | None:
    """What this record's side totals account for, or ``None`` if it has no sides.

    The three writes that can move a session's edges against that figure — a stop, a
    pause, and a correction — all have to refuse one that leaves the sides claiming
    more time than the session contains, so the question "is this record sided, and
    by how much" is asked in one place.
    """
    side = str(record.get("side") or "")
    if str(record.get("type")) not in SIDED_TYPES or side not in SIDES:
        return None
    return _credited_to_sides(record)


def stop_changes(
    record: Mapping[str, Any],
    *,
    end_millis: int | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """The fields a stop touches, following the app's own rules.

    ``duration`` is the span from the start, which already excludes a pause the
    app resumed from: resuming shifts ``startMillis`` forward by the paused
    stretch, so the span *is* the active time. A record stopped while it was
    paused ends when the pause began, and keeps ``pauseMillis`` — the app leaves
    it, and our reads prefer the stored duration for a finished row, so nothing
    is counted twice.

    Breastfeeding and pump additionally fold the elapsed stretch into the side
    that was running, which is what keeps ``leftDuration + rightDuration`` equal
    to the session for a record the app has been switching sides on.

    Only a running or paused record can be stopped. The app's own client hands
    back a finished record unchanged rather than stopping it twice; here a second
    stop is reported instead, because left to run it would extend the duration
    without the side totals following — a record claiming a longer session than
    its sides account for.

    "Finished" means *has an end*, not "the flag is clear": a record stopped while
    paused keeps ``pauseMillis``, so a guard that only looked at the flag and the
    pause would let a second stop through on exactly the record whose end was
    clamped to the pause the first time.
    """
    start = _millis(record, "startMillis")
    pause = _millis(record, "pauseMillis")
    running = native_flag(record.get("inProgress"))
    if _end_millis(record) is not None:
        raise ActionError("This activity is already finished")
    if not running and not pause:
        raise ActionError("This activity is not running")

    end = now_millis() if end_millis is None else int(end_millis)
    if end < start:
        raise ActionError("An activity cannot end before it starts")
    if not running and pause:
        # Stopped while paused: the session ended when it was paused, so a later
        # clock reading cannot lengthen it.
        end = min(end, pause)

    side = str(record.get("side") or "")
    left = _millis(record, "leftDuration")
    right = _millis(record, "rightDuration")
    credited = _credited_if_sided(record)
    if credited is not None and end - start < credited:
        # The end cannot fall before the time already credited to the sides: the
        # record would claim a session shorter than what it says was fed.
        raise ActionError("The end is before the time already recorded for the sides")

    changes: dict[str, Any] = {
        "endMillis": end,
        "duration": max(0, end - start),
        "inProgress": False,
        "updatedMillis": now_millis() if now is None else int(now),
    }

    if credited is not None:
        elapsed = max(0, end - start - credited)
        if side in ("left", "both"):
            changes["leftDuration"] = left + elapsed
        if side in ("right", "both"):
            changes["rightDuration"] = right + elapsed
    return changes


def pause_changes(
    record: Mapping[str, Any],
    *,
    pause_millis: int | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """The fields a pause touches: when it started, and that it is not running.

    The pause time is validated against the start. Left unchecked it lands in
    ``pauseMillis``, and the next stop clamps the end to it — writing an activity
    that finished before it began, which every reader then takes for a timer still
    running.

    It is also validated against the time already credited to the sides. Starting on
    the left, switching to the right after twenty minutes and then pausing at ten
    would otherwise be accepted, and the record would hold twenty minutes fed against
    ten minutes of session: the next stop clamps its end to the pause and then
    refuses, because the sides account for more time than the record contains — a
    session that can no longer be stopped.
    """
    if not is_open(record):
        raise ActionError("Only a running activity can be paused")
    pause = now_millis() if pause_millis is None else int(pause_millis)
    start = _millis(record, "startMillis")
    if pause < start:
        raise ActionError("An activity cannot be paused before it started")
    credited = _credited_if_sided(record)
    if credited is not None and pause - start < credited:
        raise ActionError(
            "The pause is before the time already recorded for the sides"
        )
    return {
        "pauseMillis": pause,
        "inProgress": False,
        "updatedMillis": now_millis() if now is None else int(now),
    }


def resume_changes(
    record: Mapping[str, Any],
    *,
    resume_millis: int | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """The fields a resume touches.

    The pause is *absorbed into the start* rather than recorded anywhere: the app
    shifts ``startMillis`` forward by how long it was paused and clears
    ``pauseMillis``, so every reader that works out a duration from the span gets
    the active time without knowing pauses exist.

    A finished record is refused. A stop leaves ``pauseMillis`` behind, so that
    field alone cannot tell "paused" from "paused and then finished": resuming one
    of those would move the start past the end it already has, and a reader that
    goes by the end would then see a running timer with a duration of nothing.
    """
    if _end_millis(record) is not None:
        raise ActionError("A finished activity cannot be resumed")
    resume = now_millis() if resume_millis is None else int(resume_millis)
    pause = _millis(record, "pauseMillis")
    if not pause:
        raise ActionError("This activity is not paused")
    if resume < pause:
        raise ActionError("An activity cannot resume before it was paused")
    return {
        "startMillis": _millis(record, "startMillis") + (resume - pause),
        "pauseMillis": 0,
        "inProgress": True,
        "updatedMillis": now_millis() if now is None else int(now),
    }


def switch_side_changes(
    record: Mapping[str, Any],
    side: str,
    *,
    at_millis: int | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """The fields a side switch touches.

    The elapsed stretch is credited to the side being left, so the two side
    durations always add up to the session's active time. Switched to the side it
    is already on, this is a no-op that still stamps the time.

    Breastfeeding only, and only from one side to the other: the app's own client
    exposes no switch for anything else, and a pump's ``both`` session is logged
    as a whole — with no rule for where the time goes on the way out of it, the
    arithmetic below would quietly hand the whole stretch to the next side.

    A paused record stops accruing when it was paused: the stretch after that is
    not time on the side, and a resume will move the start past it anyway.
    """
    if str(record.get("type")) != TYPE_BREASTFEEDING:
        raise ActionError("Only breastfeeding switches sides")
    if side not in ("left", "right"):
        raise ActionError("A side switch goes to the left or the right")
    previous = str(record.get("side") or "")
    if previous not in ("left", "right"):
        raise ActionError("Only a session recorded on one side can be switched")
    if _end_millis(record) is not None:
        raise ActionError("A finished activity cannot switch sides")

    at = now_millis() if at_millis is None else int(at_millis)
    start = _millis(record, "startMillis")
    left = _millis(record, "leftDuration")
    right = _millis(record, "rightDuration")
    pause = _millis(record, "pauseMillis")
    if pause:
        at = min(at, pause)
    elapsed = max(0, at - start - left - right)

    return {
        "side": side,
        "leftDuration": left + (elapsed if previous == "left" else 0),
        "rightDuration": right + (elapsed if previous == "right" else 0),
        "updatedMillis": now_millis() if now is None else int(now),
    }


def delete_changes(*, now: int | None = None) -> dict[str, Any]:
    """The fields a delete touches: soft, like the app's own.

    The app spreads the whole record and sets ``deleted``; naming only these two
    fields reaches the same state while touching nothing else, which matters when
    the phone is editing the same row.

    ``deleted`` is a **boolean**, which is what the app's own tombstones carry (all
    114 of Adam's do). This is not the 0/1 the app uses for ``pee``/``poo``/
    ``inProgress``: an integer here is a type the app's model cannot cast, and a log
    holding one made **both** phones fail to sync until it was removed. The two
    fields are pinned by ``test_a_delete_is_shaped_like_the_apps_own_tombstone``.
    """
    return {"deleted": True, "updatedMillis": now_millis() if now is None else int(now)}


def retime_changes(
    record: Mapping[str, Any],
    *,
    start_millis: int,
    end_millis: int | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """The fields a correction touches.

    A running record moves its start and keeps its open end. A finished one takes
    the new end and a duration to match, and a sided record keeps
    ``leftDuration + rightDuration == duration`` by absorbing the difference into
    the side it last fed on — a correction should not invent a side that was
    never used, and the app renders the two side totals side by side.
    """
    started = int(start_millis)
    changes: dict[str, Any] = {
        "startMillis": started,
        "updatedMillis": now_millis() if now is None else int(now),
    }

    current_end = _end_millis(record)
    end = current_end if end_millis is None else int(end_millis)
    if end is None:
        # A running record: the start is all there is to move. A *paused* one is not
        # quite running for this purpose — the next stop clamps its end to the pause —
        # so a start at or past that instant writes an end before the start, and one
        # late enough to leave less than the sides already account for writes a
        # session that can no longer be stopped: the stop's own check would refuse.
        pause = _millis(record, "pauseMillis")
        if pause:
            if started >= pause:
                raise ActionError(
                    "An activity cannot start at or after the time it was paused"
                )
            credited = _credited_if_sided(record)
            if credited is not None and pause - started < credited:
                raise ActionError(
                    "The start leaves less time than is already recorded for the sides"
                )
        return changes
    if end < started:
        raise ActionError("An activity cannot end before it starts")

    duration = max(0, end - started)
    changes["endMillis"] = end
    changes["duration"] = duration
    if is_open(record):
        # Giving an open record an end finishes it. Leaving the flag set would
        # tell the app's own reader that it is still running while ours, which
        # goes by the end, sees a finished row.
        changes["inProgress"] = False

    if str(record.get("type")) in SIDED_TYPES:
        left = _millis(record, "leftDuration")
        right = _millis(record, "rightDuration")
        side = str(record.get("side") or "")
        if side == "both":
            # Both sides were fed at once, so each holds the session's whole length
            # rather than a partition of it — the rule ``_credited_to_sides``
            # follows. Applying the partition below would leave each side claiming
            # half of a session that no longer runs that long.
            changes["leftDuration"] = duration
            changes["rightDuration"] = duration
        elif side in ("left", "right"):
            # Keep left + right == duration without inventing a side that was
            # never used: the side being fed when the session ended absorbs the
            # difference, and only if it cannot — a correction shorter than the
            # other side's total — does the earlier side shrink too. Both at zero
            # means the whole corrected session went to the side it was on.
            earlier = left if side == "right" else right
            last_kept = max(0, duration - earlier)
            earlier_kept = min(earlier, duration - last_kept)
            changes["leftDuration"] = last_kept if side == "left" else earlier_kept
            changes["rightDuration"] = last_kept if side == "right" else earlier_kept
    return changes
