"""The services this integration offers.

``get_history`` answers out of the log the coordinator already holds, so it needs
no write path and nothing switched on. The write services live here too, and they
do the opposite: they reach the server, and only for an account whose options say
writes are allowed. Keeping both in one module is deliberate — the resolution of
"which baby is this about, and which entry answers for it" is the same question
either way, and a write must not resolve it differently from a read.
"""

from __future__ import annotations

import functools
import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

import voluptuous as vol
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.util import dt as dt_util

from .actions import (
    ActionError,
    build_record,
    delete_changes,
    now_millis,
    retime_changes,
    stop_changes,
    switch_side_changes,
)
from .activities import (
    activity_in_window,
    activity_window_minutes,
    coerce_int,
    is_diaper,
    is_feeding,
    is_running,
    is_sleep,
    normalize_activities,
    normalize_activity,
    sleep_duration_minutes,
)
from .api import daily_action_path
from .const import (
    ACTIVITY_RETENTION_DAYS,
    CONF_ENABLE_WRITES,
    DEFAULT_ENABLE_WRITES,
    DIAPER_KINDS,
    DOMAIN,
    HISTORY_DEFAULT_DAYS,
    HISTORY_MAX_DAYS,
    MAX_BOTTLE_ML,
    MAX_CORRECTION_MINUTES,
    MAX_MINUTES_AGO,
    MIN_BOTTLE_ML,
    SERVICE_ACTIVITIES,
    SERVICE_ADD_NOTE,
    SERVICE_CORRECT_DIAPER,
    SERVICE_DELETE_LAST,
    SERVICE_FELL_ASLEEP,
    SERVICE_GET_HISTORY,
    SERVICE_LOG_BOTTLE,
    SERVICE_LOG_DIAPER,
    SERVICE_START_BREASTFEEDING,
    SERVICE_STOP_BREASTFEEDING,
    SERVICE_WOKE_UP,
    TYPE_BOTTLE,
    TYPE_BREASTFEEDING,
    TYPE_DIAPER,
    TYPE_SLEEPING,
)
from .coordinator import payload_held_since

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from . import BabyDaybookConfigEntry
    from .coordinator import BabyData

_LOGGER = logging.getLogger(__name__)

ATTR_BABY = "baby"
ATTR_ACTIVITY = "activity"
ATTR_DAYS = "days"
ATTR_START = "start"
ATTR_END = "end"
ATTR_KIND = "kind"
ATTR_MINUTES_AGO = "minutes_ago"
ATTR_AT = "at"
ATTR_SIDE = "side"
ATTR_AMOUNT = "amount"
ATTR_NOTE = "note"

# What the log carries, read back to the name a caller used.
_ACTIVITY_NAMES = {type_id: name for name, type_id in SERVICE_ACTIVITIES.items()}

GET_HISTORY_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_BABY): cv.string,
        vol.Optional(ATTR_ACTIVITY): vol.In(sorted(SERVICE_ACTIVITIES)),
        vol.Optional(ATTR_DAYS): vol.All(vol.Coerce(int), vol.Range(min=1, max=HISTORY_MAX_DAYS)),
        vol.Optional(ATTR_START): cv.datetime,
        vol.Optional(ATTR_END): cv.datetime,
    }
)

# A write says *when* in one of two ways, never both: how long ago, or the moment
# itself. `minutes_ago` is what an automation with a delay or a voice intent says
# ("ten minutes ago"), and `at` is what a template with a timestamp says.
_WHEN: dict[Any, Any] = {
    vol.Optional(ATTR_MINUTES_AGO): vol.All(
        vol.Coerce(int), vol.Range(min=0, max=MAX_MINUTES_AGO)
    ),
    vol.Optional(ATTR_AT): cv.datetime,
}

LOG_DIAPER_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_BABY): cv.string,
        vol.Required(ATTR_KIND): vol.In(sorted(DIAPER_KINDS)),
        **_WHEN,
    }
)

# Starting or stopping a timer names no time: it is happening now, which is also
# what makes the read-before-write guard meaningful — "now" is the only moment a
# phone can have beaten us to. A delete names only the baby for the same reason:
# what it acts on is the newest row, which is a question for the server.
BABY_ONLY_SCHEMA = vol.Schema({vol.Optional(ATTR_BABY): cv.string})

# A correction says what is wrong: the kind, the moment, or both. Everything
# optional, because a caller fixing a mis-tapped `wet` should not have to repeat
# the time the app already has.
CORRECT_DIAPER_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_BABY): cv.string,
        vol.Optional(ATTR_KIND): vol.In(sorted(DIAPER_KINDS)),
        **_WHEN,
    }
)

ADD_NOTE_SCHEMA = vol.Schema(
    {vol.Optional(ATTR_BABY): cv.string, vol.Required(ATTR_NOTE): cv.string}
)

# Which side is being fed is asked for rather than defaulted: a session logged on
# the wrong side is a wrong number in every daily total that reads sides, and the
# app's own clients all make the person choose. `both` is absent deliberately — it
# is a pump's state, reached by switching sides, not a way to start feeding.
_FEEDING_SIDES: Final = ("left", "right")

START_BREASTFEEDING_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_BABY): cv.string,
        vol.Required(ATTR_SIDE): vol.In(_FEEDING_SIDES),
    }
)

LOG_BOTTLE_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_BABY): cv.string,
        vol.Required(ATTR_AMOUNT): vol.All(
            vol.Coerce(int), vol.Range(min=MIN_BOTTLE_ML, max=MAX_BOTTLE_ML)
        ),
        **_WHEN,
    }
)


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register this integration's services.

    Idempotent, and registered for the DOMAIN rather than for one entry: two
    accounts are two entries, and the handler resolves which one a call is about.

    The write services are registered whatever the options say. A service that came
    and went with a setting could not be referred to by an automation that is only
    *sometimes* valid, and a caller would get "service not found" rather than an
    explanation; registered always, they refuse with the way to switch them on.
    """
    if hass.services.has_service(DOMAIN, SERVICE_GET_HISTORY):
        return
    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_HISTORY,
        functools.partial(_async_get_history, hass),
        schema=GET_HISTORY_SCHEMA,
        # Read-only by nature: a caller that does not ask for the answer has
        # nothing to gain, and HA says so rather than returning silently.
        supports_response=SupportsResponse.ONLY,
    )
    for service in _WRITE_SERVICES:
        hass.services.async_register(
            DOMAIN,
            service,
            functools.partial(_WRITE_HANDLERS[service], hass),
            schema=_WRITE_SCHEMAS[service],
        )


@callback
def async_unload_services(hass: HomeAssistant) -> None:
    """Drop the services, once no entry is left to answer for."""
    for service in (SERVICE_GET_HISTORY, *_WRITE_SERVICES):
        if hass.services.has_service(DOMAIN, service):
            hass.services.async_remove(DOMAIN, service)


def _freshness(baby: BabyData) -> tuple[int, float]:
    """How current one entry's copy of this baby is — larger is fresher.

    ``stream_live`` comes first: a connected stream owns that baby's log. Then how
    recently the payload stopped being current — a payload that was never held is
    the freshest, and of two held ones the hold that began later is the more
    recent read.
    """
    held = payload_held_since(baby)
    return (int(bool(baby.stream_live)), float("inf") if held is None else held.timestamp())


def _resolve_baby(
    hass: HomeAssistant, call: ServiceCall
) -> tuple[BabyDaybookConfigEntry, BabyData, str]:
    """The one baby this call is about: its entry, the baby, and its uid.

    ``baby`` may be a name or a uid, and may be left out when the account follows
    exactly one baby.

    The **entry** comes back with it because a write needs more than the reading:
    the options that say whether this account may write at all, and the session and
    API that reach the server. Resolving both here keeps a write from ever
    resolving "which baby" differently from a read.

    **Two accounts can follow the same baby** — that is supported, and the entry
    for each reads the same log. That is one baby read twice, not an ambiguity, so
    matches are collapsed by uid and the most current copy answers. Without the
    collapse a caller naming the exact uid was refused with advice to name the
    baby, which cannot help: any name they gave would match both entries too.

    Anything genuinely ambiguous — no name and two different babies, or one name
    two accounts each give to a different child — is refused with the candidates
    named, rather than answering for whichever baby happened to come first.
    """
    wanted = str(call.data.get(ATTR_BABY) or "").strip()
    # Imported here rather than at the top: __init__ imports this module while it
    # is setting up, so a module-level import would be a cycle.
    from . import baby_is_still_selected

    best: dict[str, tuple[tuple[int, float, str], BabyDaybookConfigEntry, BabyData]] = {}
    for entry in hass.config_entries.async_loaded_entries(DOMAIN):
        data = entry.runtime_data.coordinator.data
        if data is None:
            continue
        for uid, baby in data.babies.items():
            if wanted and wanted != uid and baby.name.casefold() != wanted.casefold():
                continue
            # The entry is the authority on which babies are exposed. A narrowed
            # selection keeps the dropped baby's rows in the coordinator until its
            # reload lands, and that window must not be answerable — the same
            # guard the entities and diagnostics use.
            if not baby_is_still_selected(entry, uid):
                continue
            # The entry id is the last part of the rank, so two equally current
            # copies resolve the same way every time rather than by iteration order.
            rank = (*_freshness(baby), entry.entry_id)
            if uid not in best or rank > best[uid][0]:
                best[uid] = (rank, entry, baby)

    if not best:
        if wanted:
            raise ServiceValidationError(f"No baby is called {wanted!r}")
        raise ServiceValidationError("Baby Daybook is not set up")
    if len(best) > 1:
        names = ", ".join(sorted(baby.name for _, _, baby in best.values()))
        raise ServiceValidationError(
            f"More than one baby matches ({names}); name one with `{ATTR_BABY}`"
        )
    uid, (_, entry, baby) = next(iter(best.items()))
    return entry, baby, uid


def _aware(value: datetime) -> datetime:
    """A service datetime: the local zone when it carries none.

    Converting to the local zone can run off the calendar on its own — the first
    instant of year 1 in a zone behind UTC, the last of 9999 in one ahead of it —
    so a date this instance cannot hold is refused here rather than raising out of
    the service call.
    """
    if value.tzinfo is None:
        return value.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)
    try:
        return dt_util.as_local(value)
    except OverflowError as err:
        raise ServiceValidationError(
            f"{value.isoformat()} is not a date this system can hold in "
            f"{dt_util.DEFAULT_TIME_ZONE}"
        ) from err


def _window(call: ServiceCall, now: datetime) -> tuple[datetime, datetime, bool]:
    """The requested window, and whether the held log cut its start short.

    Answering is a promise about the window we were asked for, so a request that
    reaches past what we hold is answered from the oldest row we have and reports
    ``truncated`` — an empty answer would read as "nothing happened".
    """
    requested_start = call.data.get(ATTR_START)
    requested_end = call.data.get(ATTR_END)
    end = _aware(requested_end) if requested_end else now
    if requested_start is not None:
        start = _aware(requested_start)
    else:
        # `days` is a lookback from the END of the window, not from now: an `end`
        # in the past with `days=1` asks for the day before that, and ignoring it
        # answered a fortnight instead. The schema bounds `days`, but a legitimately
        # sized lookback from an `end` near the start of the calendar still runs off
        # it — arithmetic that cannot be done is a refusal, not a traceback.
        try:
            start = end - timedelta(
                days=int(call.data.get(ATTR_DAYS, HISTORY_DEFAULT_DAYS))
            )
        except OverflowError as err:
            raise ServiceValidationError(
                f"`{ATTR_END}` minus `{ATTR_DAYS}` days is not a date this system can hold"
            ) from err
    # Compared as instants, not as wall times: through a DST fall-back the local
    # clock repeats an hour, and "01:45 then 01:15" is half an hour forward.
    if start.timestamp() >= end.timestamp():
        raise ServiceValidationError(f"`{ATTR_START}` must be before `{ATTR_END}`")

    held_from = now - timedelta(days=ACTIVITY_RETENTION_DAYS)
    if end.timestamp() <= held_from.timestamp():
        # The whole window is older than anything we hold. Answered empty, with
        # the window that was asked for: clamping its start would invert it and
        # report a period that never existed.
        return start, end, True
    if start.timestamp() < held_from.timestamp():
        return held_from, end, True
    return start, end, False


def _own_minutes(row: dict[str, Any], now_millis: int) -> float | None:
    """The activity's own length, or None when it is a moment, not a span.

    A diaper or a bottle carries no end and never runs: there is no length to
    report. Everything else goes through the module's duration helper, which
    prefers the app's own stored duration (pauses already removed) and falls back
    to the timestamp span — it is named for sleep but reads any timed row.
    """
    if row.get("endMillis") is None and not is_running(row):
        return None
    return round(sleep_duration_minutes(row, now_millis) or 0.0, 2)


def _describe(
    row: dict[str, Any],
    window_start: int,
    window_end: int,
    now_millis: int,
) -> dict[str, Any]:
    """One history row, in the shape a caller (and a template) can read."""
    start = row.get("startMillis")
    end = row.get("endMillis")
    row_type = str(row.get("type") or "")
    return {
        "uid": row.get("uid"),
        "type": row_type,
        "activity": _ACTIVITY_NAMES.get(row_type, row_type),
        "start": (
            datetime.fromtimestamp(start / 1000, tz=UTC).isoformat() if start else None
        ),
        "end": datetime.fromtimestamp(end / 1000, tz=UTC).isoformat() if end else None,
        "in_progress": bool(is_running(row)),
        "minutes": _own_minutes(row, now_millis),
        "minutes_in_window": round(
            activity_window_minutes(row, window_start, window_end, now_millis), 2
        ),
    }


async def _async_get_history(hass: HomeAssistant, call: ServiceCall) -> dict[str, Any]:
    """Answer what the log holds for a period, out of what is already loaded.

    A period is a window, not a filter on when a row *started*: a sleep that
    began before the window and runs into it is part of the answer, which is how
    the app's own daily cards count, and each row says how much of it falls
    inside (``minutes_in_window``) beside its own length (``minutes``).
    """
    _entry, baby, uid = _resolve_baby(hass, call)
    now = dt_util.now()
    start, end, truncated = _window(call, now)

    now_millis = int(now.timestamp() * 1000)
    window_start = int(start.timestamp() * 1000)
    window_end = int(end.timestamp() * 1000)
    wanted = call.data.get(ATTR_ACTIVITY)
    wanted_type = SERVICE_ACTIVITIES.get(wanted) if wanted else None

    rows = [
        row
        # The coordinator holds the app's rows as they arrived; normalising is
        # what gives them an `endMillis` of None rather than 0 for a running
        # timer, folds `duration` into `storedDuration`, and drops the soft-deleted
        # ones. Filtering the raw rows instead silently loses running timers.
        for row in normalize_activities(baby.activities)
        if (wanted_type is None or str(row.get("type")) == wanted_type)
        and activity_in_window(row, window_start, window_end, now_millis)
    ]
    activities = [_describe(row, window_start, window_end, now_millis) for row in rows]

    totals: dict[str, dict[str, float]] = {}
    for activity in activities:
        bucket = totals.setdefault(
            activity["activity"], {"count": 0, "minutes": 0.0}
        )
        bucket["count"] += 1
        bucket["minutes"] = round(bucket["minutes"] + activity["minutes_in_window"], 2)

    # Whether what answered is the log as it stands or the last good read of it.
    # The entities publish these; without them here a call during an outage answers
    # `count: 0` with nothing to distinguish that from a quiet period. The clock
    # itself is untouched by `now`, so "we hold nothing newer than 06:12" is
    # exactly what a caller needs to decide whether to trust the answer.
    held_since = payload_held_since(baby)
    return {
        "baby": baby.name,
        "baby_uid": uid,
        "start": dt_util.as_local(start).isoformat(),
        "end": dt_util.as_local(end).isoformat(),
        "retention_days": ACTIVITY_RETENTION_DAYS,
        "truncated": truncated,
        "data_stale": held_since is not None,
        "data_stale_since": held_since.isoformat() if held_since else None,
        "count": len(activities),
        "totals": totals,
        "activities": activities,
    }


# ---------------------------------------------------------------------------
# Writing to the log
# ---------------------------------------------------------------------------


def writes_enabled(entry: BabyDaybookConfigEntry) -> bool:
    """Whether this account has switched writing on.

    Public because the platforms ask it before they build anything: a button that
    cannot write is not an entity to show greyed out, it is one not to create.
    """
    return bool((entry.options or {}).get(CONF_ENABLE_WRITES, DEFAULT_ENABLE_WRITES))


def _ensure_writes_enabled(entry: BabyDaybookConfigEntry) -> None:
    """Refuse a write on an account that has not switched writes on.

    Read-only is the default deliberately: this integration reads a baby's real
    log, where a mistake on the reading side is a wrong number, and a mistake on
    the writing side is a row a parent has to notice and delete.
    """
    if not writes_enabled(entry):
        raise ServiceValidationError(
            "Baby Daybook is read-only for this account: open the integration's "
            'options, turn on "Write to the log", and try again.'
        )


def _label(entry: BabyDaybookConfigEntry, baby_uid: str) -> str:
    """What to call this baby in a message a person reads."""
    data = entry.runtime_data.coordinator.data
    baby = data.get(baby_uid) if data is not None else None
    return baby.name if baby is not None else baby_uid


def _moment(millis: Any) -> str:
    """A log instant, read back in the local zone — for messages a person reads."""
    return dt_util.as_local(
        dt_util.utc_from_timestamp(int(millis) / 1000)
    ).strftime("%H:%M")


def _at_millis(call: ServiceCall) -> int:
    """When a write that names a time is about, in milliseconds.

    ``minutes_ago`` and ``at`` are alternatives rather than preferences: a caller
    that sends both is confused about the time, and honouring one would write the
    row somewhere they did not mean, so it is refused. Past a day back the number
    is more likely a mistake than an intent — the app's own screens are day-based —
    and a future time is not a log entry at all.
    """
    minutes_ago = call.data.get(ATTR_MINUTES_AGO)
    at = call.data.get(ATTR_AT)
    if minutes_ago is not None and at is not None:
        raise ServiceValidationError(
            f"Give either `{ATTR_MINUTES_AGO}` or `{ATTR_AT}`, not both"
        )
    if at is not None:
        millis = int(_aware(at).timestamp() * 1000)
    elif minutes_ago is not None:
        millis = now_millis() - int(minutes_ago) * 60_000
    else:
        millis = now_millis()
    # A minute of slack: a template that says "now" and a clock that ticks between
    # the call and this line is not a request to log the future.
    if millis > now_millis() + 60_000:
        raise ServiceValidationError("An activity cannot be logged in the future")
    return millis


async def _async_write(
    entry: BabyDaybookConfigEntry, baby_uid: str, record: Mapping[str, Any]
) -> None:
    """Send a new record to the baby's log.

    A create asserts that it *is* one (``exists=False``): the uid is ours and
    random, so a document already sitting at that path means something is wrong,
    and refusing beats merging our row into whatever is there.
    """
    await entry.runtime_data.api.async_commit(
        entry.runtime_data.session,
        daily_action_path(baby_uid, str(record["uid"])),
        record,
        exists=False,
    )


async def _async_change(
    entry: BabyDaybookConfigEntry,
    baby_uid: str,
    record: Mapping[str, Any],
    changes: Mapping[str, Any],
) -> None:
    """Apply a change to a record that is already in the log.

    Masked and merged, so only the named fields move and a field the app changed
    in the meantime is left as it is.
    """
    await entry.runtime_data.api.async_commit(
        entry.runtime_data.session,
        daily_action_path(baby_uid, str(record["uid"])),
        changes,
    )


async def _async_running(
    entry: BabyDaybookConfigEntry, baby_uid: str, matches: Callable[[Any], bool]
) -> dict[str, Any] | None:
    """This baby's running record of one kind, read from the server *now*.

    Not from the coordinator, and that is the point of it: a phone can start a
    timer a few seconds before an automation fires, while the coordinator's copy is
    up to a poll old. A stop written against that view finds nothing running and
    creates a second record; a start written against it adds the duplicate the card
    asks us to avoid. The cost is one listing, and only when a timer is actually
    being started or stopped.
    """
    rows = await entry.runtime_data.api.async_list_actions(
        entry.runtime_data.session, baby_uid
    )
    for row in rows:
        normalized = normalize_activity(row)
        if normalized is not None and matches(normalized) and is_running(normalized):
            # The **app's own row**, not our projection of it. A change is built
            # from the fields the app wrote, and normalization is a reading view:
            # it drops `side`, `leftDuration` and `rightDuration`, which is exactly
            # what a feeding stop credits. Returning the normalized row here would
            # write a session whose sides account for none of it.
            return dict(row)
    return None


def _stop(record: Mapping[str, Any]) -> dict[str, Any]:
    """Stop a running record, the change rules' refusals in HA's own words.

    The rules live in ``actions`` and speak in terms of the log; a caller — a
    service, or a switch in the UI — needs Home Assistant's error type and a
    sentence about what to do instead.
    """
    try:
        return stop_changes(record, end_millis=now_millis())
    except ActionError as err:
        raise ServiceValidationError(str(err)) from err


def _switch_side(record: Mapping[str, Any], side: str) -> dict[str, Any]:
    """Move a running session onto ``side``, refusals put into HA's words."""
    try:
        return switch_side_changes(record, side, at_millis=now_millis())
    except ActionError as err:
        raise ServiceValidationError(str(err)) from err


# ---------------------------------------------------------------------------
# The writes themselves — one function per action.
#
# The services and the entities both call these, so a switch and a service call
# cannot drift apart in what they write, in what they refuse, or in the guard they
# read the server through. Each one gates itself, so nothing reaches the write path
# without passing the option.
# ---------------------------------------------------------------------------


async def async_log_diaper(
    entry: BabyDaybookConfigEntry,
    baby_uid: str,
    kind: str,
    *,
    at_millis: int | None = None,
) -> None:
    """Log a diaper change — the app's own one-tap action, and the button's."""
    _ensure_writes_enabled(entry)
    pee, poo = DIAPER_KINDS[kind]
    record = build_record(
        activity_type=TYPE_DIAPER,
        user_uid=entry.runtime_data.session.user_id,
        baby_uid=baby_uid,
        start_millis=now_millis() if at_millis is None else int(at_millis),
        pee=pee,
        poo=poo,
    )
    await _async_write(entry, baby_uid, record)
    _LOGGER.debug("Baby Daybook: logged a %s diaper for %s", kind, baby_uid)


async def async_log_bottle(
    entry: BabyDaybookConfigEntry,
    baby_uid: str,
    amount: int,
    *,
    at_millis: int | None = None,
) -> None:
    """Log a bottle.

    The volume goes in ``volume``, which is the field the app's own bottle rows
    carry and the field every reader here totals — the record's ``amount``/
    ``amountUnit`` pair belongs to the kinds that count things rather than
    millilitres.
    """
    _ensure_writes_enabled(entry)
    record = build_record(
        activity_type=TYPE_BOTTLE,
        user_uid=entry.runtime_data.session.user_id,
        baby_uid=baby_uid,
        start_millis=now_millis() if at_millis is None else int(at_millis),
        volume=int(amount),
    )
    await _async_write(entry, baby_uid, record)
    _LOGGER.debug("Baby Daybook: logged %s ml for %s", amount, baby_uid)


async def async_fell_asleep(entry: BabyDaybookConfigEntry, baby_uid: str) -> None:
    """Start the sleep timer — unless this baby is already asleep."""
    _ensure_writes_enabled(entry)
    running = await _async_running(entry, baby_uid, is_sleep)
    if running is not None:
        raise ServiceValidationError(
            f"{_label(entry, baby_uid)} has been asleep since "
            f"{_moment(running.get('startMillis'))}: a second sleep would be a second "
            f"row. Use `{DOMAIN}.{SERVICE_WOKE_UP}` to end this one."
        )
    record = build_record(
        activity_type=TYPE_SLEEPING,
        user_uid=entry.runtime_data.session.user_id,
        baby_uid=baby_uid,
        start_millis=now_millis(),
        in_progress=True,
    )
    await _async_write(entry, baby_uid, record)
    _LOGGER.debug("Baby Daybook: %s fell asleep", baby_uid)


async def async_woke_up(entry: BabyDaybookConfigEntry, baby_uid: str) -> None:
    """End the sleep that is running, as the server has it this moment."""
    _ensure_writes_enabled(entry)
    running = await _async_running(entry, baby_uid, is_sleep)
    if running is None:
        raise ServiceValidationError(
            f"{_label(entry, baby_uid)} is not asleep: there is no running sleep to end."
        )
    await _async_change(entry, baby_uid, running, _stop(running))
    _LOGGER.debug("Baby Daybook: %s woke up", baby_uid)


async def async_start_feeding(
    entry: BabyDaybookConfigEntry, baby_uid: str, side: str
) -> None:
    """Start a feeding session on one side — unless one is already running."""
    _ensure_writes_enabled(entry)
    running = await _async_running(entry, baby_uid, is_feeding)
    if running is not None:
        raise ServiceValidationError(
            f"{_label(entry, baby_uid)} has been feeding since "
            f"{_moment(running.get('startMillis'))}: a second session would be a "
            f"second row. Use `{DOMAIN}.{SERVICE_STOP_BREASTFEEDING}` to end this one."
        )
    record = build_record(
        activity_type=TYPE_BREASTFEEDING,
        user_uid=entry.runtime_data.session.user_id,
        baby_uid=baby_uid,
        start_millis=now_millis(),
        side=side,
        in_progress=True,
    )
    await _async_write(entry, baby_uid, record)
    _LOGGER.debug("Baby Daybook: %s started feeding on the %s", baby_uid, side)


async def async_stop_feeding(entry: BabyDaybookConfigEntry, baby_uid: str) -> None:
    """End the feeding session that is running, crediting the side it was on."""
    _ensure_writes_enabled(entry)
    running = await _async_running(entry, baby_uid, is_feeding)
    if running is None:
        raise ServiceValidationError(
            f"{_label(entry, baby_uid)} is not feeding: there is no running session to end."
        )
    await _async_change(entry, baby_uid, running, _stop(running))
    _LOGGER.debug("Baby Daybook: %s stopped feeding", baby_uid)


async def async_switch_feeding_side(
    entry: BabyDaybookConfigEntry, baby_uid: str, side: str
) -> None:
    """Put the feeding on this side — what the phone's own side buttons do.

    With nothing running this **starts** a session rather than refusing. Two
    switches on a baby's card read as a choice, so tapping the idle one means "feed
    on this side"; a refusal there is a switch that does nothing, which defeats the
    point of having it.
    """
    _ensure_writes_enabled(entry)
    running = await _async_running(entry, baby_uid, is_feeding)
    if running is None:
        await async_start_feeding(entry, baby_uid, side)
        return
    if str(running.get("side") or "") == side:
        # Already on this side. Writing anyway would stamp the row and cost a read
        # for nothing, and a UI calls `turn_on` on a switch that is already on more
        # often than its state suggests.
        return
    await _async_change(entry, baby_uid, running, _switch_side(running, side))


# ---------------------------------------------------------------------------
# The service handlers: resolve which baby the call is about, then hand over.
# ---------------------------------------------------------------------------


async def _async_log_diaper(hass: HomeAssistant, call: ServiceCall) -> None:
    """Log a diaper change, now or a stated while ago."""
    entry, _baby, uid = _resolve_baby(hass, call)
    await async_log_diaper(
        entry, uid, str(call.data[ATTR_KIND]), at_millis=_at_millis(call)
    )


async def _async_fell_asleep(hass: HomeAssistant, call: ServiceCall) -> None:
    """Start the sleep timer."""
    entry, _baby, uid = _resolve_baby(hass, call)
    await async_fell_asleep(entry, uid)


async def _async_woke_up(hass: HomeAssistant, call: ServiceCall) -> None:
    """End the running sleep."""
    entry, _baby, uid = _resolve_baby(hass, call)
    await async_woke_up(entry, uid)


async def _async_start_breastfeeding(hass: HomeAssistant, call: ServiceCall) -> None:
    """Start a feeding session on the side given."""
    entry, _baby, uid = _resolve_baby(hass, call)
    await async_start_feeding(entry, uid, str(call.data[ATTR_SIDE]))


async def _async_stop_breastfeeding(hass: HomeAssistant, call: ServiceCall) -> None:
    """End the running feeding session."""
    entry, _baby, uid = _resolve_baby(hass, call)
    await async_stop_feeding(entry, uid)


async def _async_log_bottle(hass: HomeAssistant, call: ServiceCall) -> None:
    """Log a bottle, now or a stated while ago."""
    entry, _baby, uid = _resolve_baby(hass, call)
    await async_log_bottle(
        entry, uid, int(call.data[ATTR_AMOUNT]), at_millis=_at_millis(call)
    )


async def _async_newest(
    entry: BabyDaybookConfigEntry, baby_uid: str, matches: Callable[[Any], bool]
) -> dict[str, Any] | None:
    """The most recent record of a kind, read from the server *now*.

    "The last one" is a question only the server can answer: the coordinator's copy
    is up to a poll old, and the row someone is correcting or deleting is usually
    the one they just logged on the phone. Same guard as the timers, same reason —
    acting on a stale view means acting on the wrong row.
    """
    rows = await entry.runtime_data.api.async_list_actions(
        entry.runtime_data.session, baby_uid
    )
    newest: Mapping[str, Any] | None = None
    newest_millis = 0
    for row in rows:
        normalized = normalize_activity(row)
        if normalized is None or not matches(normalized):
            continue
        moment = coerce_int(normalized.get("startMillis"), 0) or 0
        if newest is None or moment >= newest_millis:
            newest, newest_millis = row, moment
    return dict(newest) if newest is not None else None


def _names_a_time(call: ServiceCall) -> bool:
    """Whether the call said *when* at all."""
    return call.data.get(ATTR_AT) is not None or call.data.get(ATTR_MINUTES_AGO) is not None


def _require_a_correction_size(moment: int, record: Mapping[str, Any]) -> None:
    """Refuse a correction that moves a row further than a correction ever should.

    Three hours is not a rule about the log, it is a rule about intent: past it the
    caller is describing a different event, and a correction that lands in the wrong
    place is worse than a refusal — it silently changes a total someone is reading.
    """
    current = coerce_int(record.get("startMillis"), 0) or 0
    moved = abs(moment - current) // 60_000
    if moved > MAX_CORRECTION_MINUTES:
        raise ServiceValidationError(
            f"That moves the activity by {moved} minutes and a correction may move "
            f"one by {MAX_CORRECTION_MINUTES}. Log a new activity instead."
        )


async def _async_correct_diaper(hass: HomeAssistant, call: ServiceCall) -> None:
    """Correct the newest diaper: its kind, its moment, or both."""
    entry, baby, uid = _resolve_baby(hass, call)
    _ensure_writes_enabled(entry)
    kind = call.data.get(ATTR_KIND)
    when = _names_a_time(call)
    if kind is None and not when:
        raise ServiceValidationError(
            f"Give a `{ATTR_KIND}`, a time, or both — a correction has to say what "
            "is wrong"
        )
    row = await _async_newest(entry, uid, is_diaper)
    if row is None:
        raise ServiceValidationError(f"There is no diaper in {baby.name}'s log to correct")

    changes: dict[str, Any] = {}
    if kind is not None:
        pee, poo = DIAPER_KINDS[str(kind)]
        changes["pee"], changes["poo"] = pee, poo
    if when:
        moment = _at_millis(call)
        _require_a_correction_size(moment, row)
        try:
            # A diaper is a moment: with no end of its own, this moves the start and
            # leaves the shape alone. `retime_changes` is the one home of that rule.
            changes.update(retime_changes(row, start_millis=moment))
        except ActionError as err:
            raise ServiceValidationError(str(err)) from err
    await _async_change(entry, uid, row, changes)


async def _async_add_note(hass: HomeAssistant, call: ServiceCall) -> None:
    """Attach a note to the newest activity."""
    entry, baby, uid = _resolve_baby(hass, call)
    _ensure_writes_enabled(entry)
    row = await _async_newest(entry, uid, lambda _row: True)
    if row is None:
        raise ServiceValidationError(f"{baby.name}'s log is empty: there is nothing to note")
    await _async_change(
        entry, uid, row, {"notes": str(call.data[ATTR_NOTE]), "updatedMillis": now_millis()}
    )


async def _async_delete_last(hass: HomeAssistant, call: ServiceCall) -> None:
    """Remove the newest activity, softly — the way the app's own delete does."""
    entry, baby, uid = _resolve_baby(hass, call)
    _ensure_writes_enabled(entry)
    row = await _async_newest(entry, uid, lambda _row: True)
    if row is None:
        raise ServiceValidationError(
            f"{baby.name}'s log is empty: there is nothing to delete"
        )
    await _async_change(entry, uid, row, delete_changes())


# What the write services are, which handler answers each, and what it validates
# against — one place, so setup and unload cannot disagree about the set. Declared
# after the handlers because it names them: ``async_setup_services`` reads this when
# a service is registered, not when the module is imported.
_WRITE_SERVICES: Final = (
    SERVICE_LOG_DIAPER,
    SERVICE_FELL_ASLEEP,
    SERVICE_WOKE_UP,
    SERVICE_START_BREASTFEEDING,
    SERVICE_STOP_BREASTFEEDING,
    SERVICE_LOG_BOTTLE,
    SERVICE_CORRECT_DIAPER,
    SERVICE_ADD_NOTE,
    SERVICE_DELETE_LAST,
)

_WRITE_SCHEMAS: Final = {
    SERVICE_LOG_DIAPER: LOG_DIAPER_SCHEMA,
    SERVICE_FELL_ASLEEP: BABY_ONLY_SCHEMA,
    SERVICE_WOKE_UP: BABY_ONLY_SCHEMA,
    SERVICE_START_BREASTFEEDING: START_BREASTFEEDING_SCHEMA,
    SERVICE_STOP_BREASTFEEDING: BABY_ONLY_SCHEMA,
    SERVICE_LOG_BOTTLE: LOG_BOTTLE_SCHEMA,
    SERVICE_CORRECT_DIAPER: CORRECT_DIAPER_SCHEMA,
    SERVICE_ADD_NOTE: ADD_NOTE_SCHEMA,
    SERVICE_DELETE_LAST: BABY_ONLY_SCHEMA,
}

_WRITE_HANDLERS: Final = {
    SERVICE_LOG_DIAPER: _async_log_diaper,
    SERVICE_FELL_ASLEEP: _async_fell_asleep,
    SERVICE_WOKE_UP: _async_woke_up,
    SERVICE_START_BREASTFEEDING: _async_start_breastfeeding,
    SERVICE_STOP_BREASTFEEDING: _async_stop_breastfeeding,
    SERVICE_LOG_BOTTLE: _async_log_bottle,
    SERVICE_CORRECT_DIAPER: _async_correct_diaper,
    SERVICE_ADD_NOTE: _async_add_note,
    SERVICE_DELETE_LAST: _async_delete_last,
}
