"""The services this integration offers.

Only ``get_history`` lives here for now. It answers out of the log the
coordinator already holds, so it needs no write path and nothing switched on —
which is why it can ship before the write layer does. The write services (and
the switch that enables them) arrive with that layer.
"""

from __future__ import annotations

import functools
import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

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

from .activities import (
    activity_in_window,
    activity_window_minutes,
    is_running,
    normalize_activities,
    sleep_duration_minutes,
)
from .const import (
    ACTIVITY_RETENTION_DAYS,
    DOMAIN,
    HISTORY_DEFAULT_DAYS,
    HISTORY_MAX_DAYS,
    SERVICE_ACTIVITIES,
    SERVICE_GET_HISTORY,
)
from .coordinator import payload_held_since

if TYPE_CHECKING:
    from .coordinator import BabyData

_LOGGER = logging.getLogger(__name__)

ATTR_BABY = "baby"
ATTR_ACTIVITY = "activity"
ATTR_DAYS = "days"
ATTR_START = "start"
ATTR_END = "end"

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


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register this integration's services.

    Idempotent, and registered for the DOMAIN rather than for one entry: two
    accounts are two entries, and the handler resolves which one a call is about.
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


@callback
def async_unload_services(hass: HomeAssistant) -> None:
    """Drop the services, once no entry is left to answer for."""
    if hass.services.has_service(DOMAIN, SERVICE_GET_HISTORY):
        hass.services.async_remove(DOMAIN, SERVICE_GET_HISTORY)


def _freshness(baby: BabyData) -> tuple[int, float]:
    """How current one entry's copy of this baby is — larger is fresher.

    ``stream_live`` comes first: a connected stream owns that baby's log. Then how
    recently the payload stopped being current — a payload that was never held is
    the freshest, and of two held ones the hold that began later is the more
    recent read.
    """
    held = payload_held_since(baby)
    return (int(bool(baby.stream_live)), float("inf") if held is None else held.timestamp())


def _resolve_baby(hass: HomeAssistant, call: ServiceCall) -> tuple[BabyData, str]:
    """The one baby this call is about, and its uid.

    ``baby`` may be a name or a uid, and may be left out when the account follows
    exactly one baby.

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

    best: dict[str, tuple[tuple[int, float, str], BabyData]] = {}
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
                best[uid] = (rank, baby)

    if not best:
        if wanted:
            raise ServiceValidationError(f"No baby is called {wanted!r}")
        raise ServiceValidationError("Baby Daybook is not set up")
    if len(best) > 1:
        names = ", ".join(sorted(baby.name for _, baby in best.values()))
        raise ServiceValidationError(
            f"More than one baby matches ({names}); name one with `{ATTR_BABY}`"
        )
    uid, (_, baby) = next(iter(best.items()))
    return baby, uid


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
    baby, uid = _resolve_baby(hass, call)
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
