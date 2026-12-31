"""Coordinator: one poll loop per account, one device per baby."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from . import summary as summary_module
from .activities import coerce_bool, coerce_int
from .api import (
    ActionPosition,
    BabyDaybookApi,
    BabyDaybookAuthError,
    BabyDaybookConnectionError,
    BabyDaybookError,
    BabyDaybookPermissionError,
    BabyDaybookSession,
    baby_document_id,
)
from .const import (
    ACTIVITY_RETENTION_DAYS,
    COLLECTION_DAILY_NOTES,
    COLLECTION_TEETHING,
    DEFAULT_POLL_INTERVAL,
    DOMAIN,
    LOG_RELIST_INTERVAL,
    MAX_INCREMENT_PAGES,
    SVT_CURSOR_OVERLAP,
)
from .listen import ActivityStream, ActivityStreamEvent
from .summary import BabySummary

_LOGGER = logging.getLogger(__name__)

# Growth, teething, daily notes and the membership list change rarely and are not
# on the activity stream, so they are re-read on this slow clock instead of the
# retired poll. The activity log itself is never polled again.
RECONCILE_INTERVAL = timedelta(minutes=30)

# Without the poll, the metadata cache is refreshed by the reconcile above and on
# reconnect; this keeps a reconcile from re-reading it when nothing is due.
METADATA_REFRESH_SECONDS = 600


@dataclass(slots=True)
class BabyData:
    """Everything the coordinator knows about one baby."""

    uid: str
    profile: dict[str, Any] = field(default_factory=dict)
    activities: list[dict[str, Any]] = field(default_factory=list)
    growth: list[dict[str, Any]] = field(default_factory=list)
    teeth: list[dict[str, Any]] = field(default_factory=list)
    daily_notes: list[dict[str, Any]] = field(default_factory=list)
    # The log is loaded once per baby (``log_loaded``), by listing the
    # collection, and followed from then on by ``last_svt`` — the server timestamp
    # of the newest row this coordinator has seen — starting at ``read_position``:
    # the place in the ``(svt, name)`` order the walk stopped at. A position, not
    # a timestamp, is what stops rows a bulk rewrite shares one ``svt`` with from
    # being read again on every poll. ``log_listed_at`` is when the listing last
    # ran, so it can run again daily as a safety net. ``None`` means "nothing seen
    # yet", which only stays true until the first load finishes.
    log_loaded: bool = False
    log_listed_at: datetime | None = None
    last_svt: datetime | None = None
    read_position: ActionPosition | None = None
    metadata_fetched_at: datetime | None = None
    summary: BabySummary | None = None
    # Set while this baby's payload is held from an earlier poll because a read
    # for it failed, or because an increment stopped at the page cap before it
    # reached the end of the log — what is held may be superseded by a row beyond
    # it. Nothing else hides the age of a held payload: the update itself
    # succeeds, so entities report it as an attribute.
    stale_since: datetime | None = None
    # The same idea for the stream, kept apart from ``stale_since`` because the
    # two holds have different causes: a stream that dropped holds the log until
    # it recovers — a successful reconcile cannot make it current again, and a
    # metadata read failure cannot be cleared by a stream snapshot. What the
    # entities publish as ``data_stale_since`` is the oldest of the two.
    stream_stale_since: datetime | None = None
    # True once the baby's activity stream has delivered its snapshot and has not
    # dropped since. While it is true the reconcile leaves the log alone: the
    # stream owns it, so there is nothing to list or follow by ``svt``.
    stream_live: bool = False

    @property
    def name(self) -> str:
        return str(self.profile.get("name") or "Baby")


@dataclass(slots=True)
class _BabyOutcome:
    """What one poll decided for one baby."""

    baby: BabyData | None = None
    failure: BabyDaybookError | None = None
    dropped: bool = False


@dataclass(slots=True)
class BabyDaybookData:
    """Coordinator payload: every selected baby of one account."""

    babies: dict[str, BabyData] = field(default_factory=dict)

    def get(self, uid: str) -> BabyData | None:
        return self.babies.get(uid)


def _within_retention(rows: Iterable[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    """The last ``ACTIVITY_RETENTION_DAYS`` of the log, oldest first.

    Applied wherever a payload is published, not only where it is read: a held
    payload served through an outage ages past the window the README promises, and
    the authentication-recovery payload is built from exactly those held rows.

    A row is kept when any part of it falls inside the window, not only when it
    *starts* inside it: a sleep that began before the cutoff and ran past it is
    part of the window, and testing ``startMillis`` alone left the window's oldest
    edge with a hole exactly where a long row straddles it.
    """
    cutoff = int((now - timedelta(days=ACTIVITY_RETENTION_DAYS)).timestamp() * 1000)

    def reaches_into_the_window(row: dict[str, Any]) -> bool:
        start = coerce_int(row.get("startMillis"), 0) or 0
        end = coerce_int(row.get("endMillis"), 0) or 0
        return max(start, end) >= cutoff

    return sorted(
        (row for row in rows if reaches_into_the_window(row)),
        key=lambda row: coerce_int(row.get("startMillis"), 0) or 0,
    )


def cannot_read_issue_prefix(user_id: str) -> str:
    """The part of a repair notice's id that says which account's notice it is."""
    return f"cannot_read_baby_{user_id}_"


def cannot_read_issue_id(user_id: str, baby_uid: str) -> str:
    """One notice per account AND baby.

    The config flow's unique id is the account (``session.user_id``), so two
    entries can follow the same baby. A baby-only key would let one account's
    successful poll delete the notice standing for the other account's denial,
    which is the only actionable signal that account has.

    It is a module function rather than a method because removal needs it too:
    when an entry goes away there is no coordinator left to ask, and the notice
    still has to be found.
    """
    return f"{cannot_read_issue_prefix(user_id)}{baby_uid}"


def payload_held_since(baby: BabyData) -> datetime | None:
    """When what this baby publishes stopped being current, if it has.

    Two holds are tracked apart — the poll's own read (``stale_since``) and the
    activity stream (``stream_stale_since``) — because either can apply on its
    own: a reconcile that succeeds cannot make a dropped stream current again, and
    a stream snapshot cannot clear a metadata read that failed. What the entities
    report is how long the payload has been held, which is the older of the two.
    """
    stamps = [s for s in (baby.stale_since, baby.stream_stale_since) if s is not None]
    return min(stamps) if stamps else None


def _deleted(row: Mapping[str, Any]) -> bool:
    """The app soft-deletes: the row stays in the collection, marked deleted.

    ``deleted`` arrives as ``0``/``1`` on some rows and as a real boolean on
    others, which is why it goes through the same coercion the summaries use.
    """
    return coerce_bool(row.get("deleted"))


def _newest_svt(rows: Iterable[Mapping[str, Any]]) -> datetime | None:
    """The newest server timestamp of ``rows``, ignoring anything unparsable."""
    stamps = [stamp for stamp in (row.get("svt") for row in rows) if isinstance(stamp, datetime)]
    return max(stamps) if stamps else None


def _carry_forward(previous: BabyData | None, uid: str) -> BabyData:
    """Start this poll's baby from the previous payload's state.

    The sync cursor (``last_svt``, with ``log_loaded`` saying whether the one
    full listing has happened) and the metadata cache (``metadata_fetched_at``)
    only save anything if they survive a poll: a fresh ``BabyData`` every time
    re-lists the whole log and re-reads every growth, teething and daily-note
    document on every single poll.

    The lists are copied so the payload that entities are currently reading is
    never mutated while the new refresh is still in flight.
    """
    if previous is None:
        return BabyData(uid=uid)
    return BabyData(
        uid=uid,
        profile=dict(previous.profile),
        activities=list(previous.activities),
        growth=list(previous.growth),
        teeth=list(previous.teeth),
        daily_notes=list(previous.daily_notes),
        log_loaded=previous.log_loaded,
        log_listed_at=previous.log_listed_at,
        last_svt=previous.last_svt,
        read_position=previous.read_position,
        metadata_fetched_at=previous.metadata_fetched_at,
        stream_live=previous.stream_live,
        stream_stale_since=previous.stream_stale_since,
    )


class BabyDaybookCoordinator(DataUpdateCoordinator[BabyDaybookData]):
    """Polls the Baby Daybook backend for one account."""

    def __init__(
        self,
        hass: HomeAssistant,
        *,
        api: BabyDaybookApi,
        session: BabyDaybookSession,
        websession: aiohttp.ClientSession | None = None,
        entry: ConfigEntry | None = None,
        baby_uids: list[str] | None = None,
        all_babies: bool = False,
        nap_count_override: int | None = None,
        update_interval: timedelta | None = None,
        stream_factory: type[ActivityStream] | None = None,
    ) -> None:
        self.api = api
        self.session = session
        # The aiohttp session the activity streams run on (the client the whole
        # poll used to share), and the entry, so a stream that cannot be
        # authenticated any more can start reauthentication.
        self._http = websession
        self.entry = entry
        self._stream_factory = stream_factory or ActivityStream
        self.baby_uids = list(baby_uids or [])
        self.nap_count_override = nap_count_override
        # "Every baby" is a choice the user makes, so an empty selection cannot
        # quietly mean it. The ``not self.baby_uids`` half is only for entries
        # written before the flag existed — the flows can no longer produce it.
        self.select_all_babies = bool(all_babies) or not self.baby_uids
        # One live activity stream per selected baby, keyed by uid.
        self._streams: dict[str, ActivityStream] = {}
        self._stream_tasks: dict[str, asyncio.Task[None]] = {}
        # The rows of an in-progress snapshot, per baby: a fresh (non-resumed)
        # session's rows replace the held log when it completes rather than
        # merging into it, so they are collected here first.
        self._snapshots: dict[str, dict[str, dict[str, Any]]] = {}
        # Set once shutdown starts, so a fetch still awaiting a read cannot start
        # a stream on a coordinator that is already gone.
        self._closing = False
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN} ({session.user_id})",
            update_interval=update_interval or timedelta(seconds=DEFAULT_POLL_INTERVAL),
        )
        self.data = BabyDaybookData()

    # ------------------------------------------------------------------
    async def _async_update_data(self) -> BabyDaybookData:
        try:
            return await self._async_fetch()
        except BabyDaybookAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except BabyDaybookConnectionError as err:
            raise UpdateFailed(str(err)) from err
        except BabyDaybookError as err:
            raise UpdateFailed(str(err)) from err

    async def _async_fetch(self) -> BabyDaybookData:
        now = dt_util.now()
        tz = dt_util.DEFAULT_TIME_ZONE
        # Membership discovery first, so the saved selection decides which
        # profiles are read: a profile that cannot be fetched is a per-baby
        # problem and must not take the whole poll down with it.
        try:
            members = await self.api.async_list_baby_uids(self.session)
        except BabyDaybookError:
            # A failed poll leaves the previous payload in place, and a diagnostics
            # download still exports it — so the window applies here too: without
            # this, a row that ages out during an outage of the membership read
            # stays in that payload for as long as the outage lasts. Nothing else
            # about the failure changes: the error propagates as it did, and the
            # payload keeps its summary and its marker.
            self._trim_held(now)
            raise
        previous = self.data.babies if self.data else {}

        # Discovery is the account's answer about who is there, so the poll has to
        # commit the children it stopped listing — even when the children that
        # replaced them cannot be read. Raising instead leaves the previous payload
        # (and the disappeared child with it) in place for as long as those
        # failures last, in the entities and in a diagnostics download alike.
        removed = [uid for uid in previous if uid not in members]
        if removed:
            _LOGGER.debug("Baby Daybook: %s left the account", ", ".join(removed))
        if not members:
            _LOGGER.debug("Baby Daybook: the account lists no babies")
        dropped = bool(removed) or not members

        if self.select_all_babies:
            selected = list(members)
        else:
            selected = [uid for uid in members if uid in self.baby_uids]
            if not selected:
                # The selection is authoritative: an empty intersection means the
                # chosen babies are gone, not that the account's other babies are
                # now wanted. Polling them would collect what nobody selected.
                _LOGGER.debug(
                    "Baby Daybook: none of the selected babies are on the account any more"
                )
                dropped = True

        # Reconciliation needs the membership read and nothing else, so it happens
        # here rather than at the end of the poll: a baby that fails to be read —
        # or an auth failure that ends the loop early — must not keep a notice
        # alive for a baby the selection has already dropped. A poll that could not
        # read the membership never reaches this line.
        self._reconcile_cannot_read(selected)

        data = BabyDaybookData()
        failures: list[BabyDaybookError] = []
        # Every child this poll has confirmed should not be served any more: the
        # ones the account stopped listing, and the ones it read as dropped.
        gone: set[str] = set(removed)
        for uid in selected:
            outcome = await self._async_load_baby(uid, previous.get(uid), now, tz)
            if outcome.baby is not None:
                data.babies[uid] = outcome.baby
            if isinstance(outcome.failure, BabyDaybookAuthError):
                # Reauthentication has to start, but not before what this poll has
                # already confirmed is committed: a failed update is what keeps
                # those children in the payload — and in a diagnostics download —
                # for as long as the flow takes. What the poll already reconciled
                # wins over the previous payload, or the rows it has just proven
                # deleted would come back.
                recovered = {
                    known: replace(baby, activities=_within_retention(baby.activities, now))
                    for known, baby in previous.items()
                    if known not in gone
                }
                recovered.update(data.babies)
                recovered_data = BabyDaybookData(babies=recovered)
                # The same preservation the normal exit does, and for the same
                # reason: this payload is built from the snapshot taken before
                # the reads, so a stream event that landed while they were in
                # flight has to survive it. Without this, a removal the stream
                # delivered mid-poll is undone by the older activity list here —
                # and this exit raises, so nothing repairs it afterwards.
                self._preserve_live_logs(recovered_data, now)
                self.data = recovered_data
                raise outcome.failure
            if outcome.dropped:
                gone.add(uid)
            dropped = dropped or outcome.dropped
            if outcome.failure is not None:
                failures.append(outcome.failure)

        if not data.babies and not dropped:
            raise UpdateFailed(str(failures[0]) if failures else "No baby could be loaded")
        # A drop is published even when it leaves nothing to serve: keeping the
        # previous payload would keep serving the baby the account just stopped
        # letting us read, in the entities and in a diagnostics download alike.
        # Only a failure that a retry could fix is worth raising for.
        # A stream event can land while this poll is awaiting its reads. The copy
        # above was built from the snapshot taken *before* those awaits, so for a
        # baby the stream owns it is already out of date. Take the live baby's log
        # and stream state from the current payload — everything else (profile,
        # metadata) still comes from the freshly read copy. Committing the older
        # copy would silently drop every change that arrived mid-poll, and the
        # next reconcile would not repair it.
        self._preserve_live_logs(data, now)

        # The activity streams follow the reconciled membership: a baby that just
        # appeared gets one, a baby that just left has its stream stopped.
        self._sync_streams(set(data.babies))
        return data

    def _preserve_live_logs(self, data: BabyDaybookData, now: datetime) -> None:
        """Keep a stream-owned log through a reconcile that started before it.

        The retention window is applied here too: a stream only trims when it
        applies a row, so a log that has gone quiet still has to be trimmed by the
        reconcile — taking the published list verbatim would put back a row the
        reconcile's own read had just aged out.
        """
        current = self.data.babies if self.data else {}
        for uid, baby in list(data.babies.items()):
            live = current.get(uid)
            if live is None or not live.stream_live:
                continue
            baby.activities = _within_retention(live.activities, now)
            baby.stream_live = True
            baby.stream_stale_since = live.stream_stale_since
            self._summarize(baby, now, dt_util.DEFAULT_TIME_ZONE)

    async def _async_load_baby(
        self,
        uid: str,
        held: BabyData | None,
        now: datetime,
        tz: ZoneInfo,
    ) -> _BabyOutcome:
        """Read one baby and decide what, if anything, to publish for it.

        Failures are contained to this baby so the others keep being served, and
        what is published says which of the two it is: a fresh payload, or the
        last good one marked stale. No baby means there is nothing to serve: gone
        from the account, or the account may no longer read it — a decision
        retrying cannot change, so it is not papered over with a cache and it is
        reported as a drop for the poll to publish. A baby that can be neither
        read nor recovered from cache is reported as a failure instead, which the
        poll retries.
        """
        baby = _carry_forward(held, uid)
        reconciled = False
        try:
            profile = await self.api.async_get_baby(self.session, uid)
            if profile is None:
                _LOGGER.debug("Baby Daybook: %s is gone from the account", uid)
                self._clear_cannot_read(uid)
                return _BabyOutcome(dropped=True)
            baby.profile = profile
            followed = await self._async_refresh_activities(baby, now)
            reconciled = True
        except BabyDaybookAuthError as err:
            if not reconciled:
                # Nothing of this baby's own was read, so the previous payload —
                # summary and freshness included — is the better answer, and the
                # recovery already starts from it.
                return _BabyOutcome(failure=err)
            # The activities are reconciled and true, so they go back with the
            # failure: the poll commits them rather than letting the exception
            # take away what it just proved deleted.
            baby.stale_since = held.stale_since if held is not None else None
            return _BabyOutcome(baby=self._summarize(baby, now, tz), failure=err)
        except BabyDaybookPermissionError as err:
            _LOGGER.warning("Baby Daybook: no permission to read %s, dropping it: %s", uid, err)
            self._report_cannot_read(uid, baby, err)
            return _BabyOutcome(dropped=True)
        except BabyDaybookError as err:
            if held is None:
                _LOGGER.debug("Baby Daybook: skipping %s, could not be read: %s", uid, err)
                return _BabyOutcome(failure=err)
            _LOGGER.debug("Baby Daybook: keeping the last good payload for %s: %s", uid, err)
            # The retention window is a promise about what is published, so it
            # applies to a held payload too: through a long outage these rows are
            # the only ones served, and they age out just the same.
            return _BabyOutcome(
                baby=replace(
                    held,
                    activities=_within_retention(held.activities, now),
                    stale_since=held.stale_since or now,
                )
            )

        # Growth, teething and daily notes are a cache with their own refresh
        # interval, so a failure here must not throw away the activities this poll
        # has already reconciled: republishing the older payload would bring back a
        # row the app has confirmed as deleted.
        try:
            await self._async_refresh_metadata(baby, now)
        except BabyDaybookAuthError as err:
            # The activities are reconciled and true and the metadata is the held
            # cache, which is what this cache's own failure path publishes too:
            # summarized, marked on the same clock, handed back with the failure.
            baby.stale_since = (held.stale_since if held is not None else None) or now
            return _BabyOutcome(baby=self._summarize(baby, now, tz), failure=err)
        except BabyDaybookPermissionError as err:
            _LOGGER.warning("Baby Daybook: no permission to read %s, dropping it: %s", uid, err)
            self._report_cannot_read(uid, baby, err)
            return _BabyOutcome(dropped=True)
        except BabyDaybookError as err:
            if held is None:
                _LOGGER.debug("Baby Daybook: skipping %s, could not be read: %s", uid, err)
                return _BabyOutcome(failure=err)
            _LOGGER.debug(
                "Baby Daybook: keeping the cached metadata for %s, activities are current: %s",
                uid, err,
            )
            baby.growth = list(held.growth)
            baby.teeth = list(held.teeth)
            baby.daily_notes = list(held.daily_notes)
            baby.metadata_fetched_at = held.metadata_fetched_at
            baby.stale_since = held.stale_since or now
        else:
            baby.stale_since = None
        if not followed:
            # The walk stopped at the page cap with rows still to read, so what is
            # held may be superseded by a row beyond it — an edit, a correction or a
            # soft deletion this poll never saw. The rows stand and the position
            # advanced, so the next polls finish the backlog and clear this; until
            # then the payload is published as held, not as current.
            _LOGGER.warning(
                "Baby Daybook: the increment for %s did not finish within %s pages; "
                "carrying on from where it stopped",
                uid,
                MAX_INCREMENT_PAGES,
            )
            # From the previous payload rather than this poll's ``baby``: the
            # metadata step above clears ``baby.stale_since`` when it succeeds, so
            # reading it here would restart the hold on every consecutive capped
            # poll. What the attribute reports is how long the payload has been
            # held, which is the first cap's clock.
            baby.stale_since = (held.stale_since if held is not None else None) or now
        self._clear_cannot_read(uid)

        return _BabyOutcome(baby=self._summarize(baby, now, tz))

    # ------------------------------------------------------------------
    # Live activity streams
    # ------------------------------------------------------------------
    def _sync_streams(self, active: set[str]) -> None:
        """Keep exactly one activity stream per selected baby."""
        if self._http is None or self._closing:
            # A coordinator built without a websession (some tests do) leaves the
            # log to the reconcile; one that is shutting down must not start a
            # stream a fetch that was awaiting a read has just decided it needs.
            return
        for uid in list(self._streams):
            if uid not in active:
                self._stop_stream(uid)
        for uid in active:
            self._start_stream(uid)

    def _start_stream(self, uid: str) -> None:
        if uid in self._streams:
            return
        stream = self._stream_factory(self._http, self.api, self.session, uid)
        self._streams[uid] = stream
        self._stream_tasks[uid] = self.hass.async_create_background_task(
            self._async_consume(uid, stream), f"{DOMAIN} activity stream {uid}"
        )

    def _stop_stream(self, uid: str) -> None:
        stream = self._streams.pop(uid, None)
        task = self._stream_tasks.pop(uid, None)
        if task is not None:
            task.cancel()
        if stream is not None and self._http is not None:
            self.hass.async_create_task(stream.aclose())

    async def _async_consume(self, uid: str, stream: ActivityStream) -> None:
        """Apply one baby's activity stream for as long as it runs."""
        try:
            async for event in stream.stream():
                self._apply_stream_event(uid, event)
        except asyncio.CancelledError:
            # A deliberate stop: ``_stop_stream`` has already forgotten it.
            raise
        except BabyDaybookAuthError as err:
            # The id token can no longer be refreshed mid-stream: only a fresh
            # sign-in fixes it, and this is the sole place that can start one now
            # that nothing polls.
            _LOGGER.warning(
                "Baby Daybook: reauthentication is needed for the stream of %s: %s",
                uid,
                err,
            )
            self._stream_ended(uid, stream)
            if self.entry is not None:
                self.entry.async_start_reauth(self.hass)
        except BabyDaybookError as err:
            _LOGGER.error("Baby Daybook: the activity stream for %s failed: %s", uid, err)
            self._stream_ended(uid, stream)
        except Exception:
            _LOGGER.exception("Baby Daybook: the activity stream for %s crashed", uid)
            self._stream_ended(uid, stream)

    def _stream_ended(self, uid: str, stream: ActivityStream) -> None:
        """A consumer stopped by itself: forget it and publish its reading held.

        The registration has to go. A reconcile would find the uid in
        ``_streams``, skip the baby's activity read (it looks live) and never
        replace the stream (there is already one) — so a consumer that ended and
        stayed registered would freeze the log while it still reported as
        current. The registration is only dropped if it is still this consumer's:
        a replacement may already have been started, and its predecessor's exit
        must not stop it.
        """
        if self._streams.get(uid) is not stream:
            return
        self._streams.pop(uid, None)
        self._stream_tasks.pop(uid, None)
        baby = self.data.babies.get(uid) if self.data else None
        if baby is None:
            return
        baby.stream_live = False
        self._snapshots.pop(uid, None)
        if baby.stream_stale_since is None:
            baby.stream_stale_since = dt_util.now()
        self.async_update_listeners()

    def _apply_stream_event(self, uid: str, event: ActivityStreamEvent) -> None:
        """Fold one stream event into the baby's held log and publish it."""
        baby = self.data.babies.get(uid) if self.data else None
        if baby is None:
            return
        now = dt_util.now()

        if event.dropped:
            # The stream is down and about to be reopened: what the baby holds is
            # now a held reading, which the entities report through the stream's
            # own clock. A half-built snapshot is discarded with it.
            baby.stream_live = False
            self._snapshots.pop(uid, None)
            if baby.stream_stale_since is None:
                baby.stream_stale_since = now
            self.async_update_listeners()
            return

        if event.opening:
            # A session starts. A fresh one (no resume token) will send the whole
            # state, so its rows replace the held log when it completes; a resumed
            # one sends only what was missed and merges as usual.
            baby.stream_live = False
            if event.replaces_snapshot:
                self._snapshots[uid] = {}
            else:
                self._snapshots.pop(uid, None)
            return

        if event.reset:
            # The server is rebuilding the target: everything after this is a new
            # initial state, so the same replacement rule applies.
            baby.stream_live = False
            self._snapshots[uid] = {}
            return

        snapshot = self._snapshots.get(uid)
        if snapshot is not None:
            # Inside a rebuilding snapshot: collect its rows, do not merge them,
            # and do not publish row by row — a snapshot is one update.
            for row in event.rows:
                key = str(row.get("uid"))
                if _deleted(row):
                    snapshot.pop(key, None)
                else:
                    snapshot[key] = row
            for path in event.removed:
                snapshot.pop(path.rsplit("/", 1)[-1], None)
            if not event.snapshot_complete:
                return
            # The snapshot is the whole state, so it *replaces* what is held: a
            # row that left the collection while the stream was down appears in no
            # snapshot and sends no deletion, so merging would keep it forever.
            del self._snapshots[uid]
            baby.activities = _within_retention(snapshot.values(), now)
            baby.stream_live = True
            baby.stream_stale_since = None
        else:
            held = {str(row.get("uid")): row for row in baby.activities}
            for path in event.removed:
                held.pop(path.rsplit("/", 1)[-1], None)
            for row in event.rows:
                key = str(row.get("uid"))
                if _deleted(row):
                    held.pop(key, None)
                else:
                    held[key] = row
            baby.activities = _within_retention(held.values(), now)
            was_live = baby.stream_live
            if event.snapshot_complete:
                baby.stream_live = True
                baby.stream_stale_since = None
            # A resumed session's changes arrive before its ``CURRENT``; publishing
            # on every one of them, when what is held is still the pre-reconnect
            # log, would be a burst of updates for no new state.
            if not was_live and not event.snapshot_complete:
                return
            if not event.rows and not event.removed and not event.snapshot_complete:
                return

        self._summarize(baby, now, dt_util.DEFAULT_TIME_ZONE)
        # ``async_update_listeners``, not ``async_set_updated_data``: the latter
        # cancels the pending refresh and reschedules the whole interval, so a
        # busy stream would postpone the membership/metadata reconcile for as long
        # as changes keep arriving. This publishes without moving that clock.
        self.async_update_listeners()

    async def async_shutdown(self) -> None:
        """Stop every stream before the coordinator goes away."""
        # Set before anything is awaited: a fetch still awaiting a read must not
        # start a stream on a coordinator that is already shutting down.
        self._closing = True
        self._snapshots.clear()
        for task in list(self._stream_tasks.values()):
            task.cancel()
        self._stream_tasks.clear()
        for stream in list(self._streams.values()):
            with contextlib.suppress(Exception):
                await stream.aclose()
        self._streams.clear()
        await super().async_shutdown()

    def _trim_held(self, now: datetime) -> None:
        """Apply the retention window to the payload a failed poll leaves in place.

        The window is a promise about what is published, and this payload keeps
        being published: entities report the update as failed, while a diagnostics
        download exports it as it stands.
        """
        if self.data is None:
            return
        self.data = BabyDaybookData(
            babies={
                uid: replace(baby, activities=_within_retention(baby.activities, now))
                for uid, baby in self.data.babies.items()
            }
        )

    def _cannot_read_issue_id(self, uid: str) -> str:
        return cannot_read_issue_id(self.session.user_id, uid)

    def _cannot_read_prefix(self) -> str:
        """The part of the id that says which account's notices these are."""
        return cannot_read_issue_prefix(self.session.user_id)

    def _report_cannot_read(self, uid: str, baby: BabyData, err: BabyDaybookError) -> None:
        """Make a baby that cannot be read visible instead of silently absent.

        A denial is a decision, not a hiccup: the poll drops the baby and the
        entry stays set up, so without this the integration publishes nothing for
        that baby and says nothing about why — which reads exactly like a bug in
        the integration rather than a decision made on the account.
        """
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._cannot_read_issue_id(uid),
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key="cannot_read_baby",
            translation_placeholders={
                "baby": str(baby.profile.get("name") or uid),
                "error": str(err),
            },
        )

    def _clear_cannot_read(self, uid: str) -> None:
        ir.async_delete_issue(self.hass, DOMAIN, self._cannot_read_issue_id(uid))

    def _reconcile_cannot_read(self, served: Iterable[str]) -> None:
        """Drop this account's notices for babies this poll no longer serves.

        A notice describes a decision the account made about one baby, so it is
        scoped to the entry's current selection: once the baby is off the account
        or out of the selection, no poll visits it again and neither per-baby
        clear path ever runs — the selection is what the entry thinks, and a
        reload builds a coordinator that never looks at that baby at all. The
        callers only reach this on a poll whose membership read succeeded, so a
        failure never takes a notice away with it.
        """
        prefix = self._cannot_read_prefix()
        keep = {self._cannot_read_issue_id(uid) for uid in served}
        stale = [
            issue_id
            for (domain, issue_id) in list(ir.async_get(self.hass).issues)
            if domain == DOMAIN and issue_id.startswith(prefix) and issue_id not in keep
        ]
        for issue_id in stale:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    def _summarize(self, baby: BabyData, now: datetime, tz: ZoneInfo) -> BabyData:
        """Build a baby's summary from what this poll has, for publishing it.

        The paths that publish a baby without finishing the read — a metadata read
        that ends the poll on an authentication failure — have to build it too, or
        committing them would replace a held summary with nothing.
        """
        baby.summary = summary_module.build_summary(
            baby.profile,
            activities=baby.activities,
            growth=baby.growth,
            teeth=baby.teeth,
            daily_notes=baby.daily_notes,
            now=now,
            tz=tz,
            nap_count_override=self.nap_count_override,
        )
        return baby

    async def _async_refresh_activities(self, baby: BabyData, now: datetime) -> bool:
        """Load a baby's log once, then follow it by server timestamp.

        The app's records live in ``dailyActions``, which the backend will not
        filter or sort on ``startMillis`` any more, so the first read is the whole
        collection, listed page by page, and every later poll asks only for the
        rows whose ``svt`` — the server timestamp of the last write — is newer
        than the newest one already held. An edit, a correction and a soft delete
        all bump ``svt``, so those arrive here; the old "newer than the newest
        start we hold" query could never see them. What is held is trimmed to a
        bounded window so a long-lived instance does not grow with the account's
        whole history.

        The listing also runs again once a day: a ``svt`` poll notices a write,
        while a row that left the collection without one would otherwise stay
        held until the next reload.

        Returns whether the log was followed to the end of what matched: a listing
        always is, while an increment that stopped at the page cap is not, and the
        caller has to publish what it holds differently when it was not.
        """
        if baby.stream_live:
            # The activity stream owns this baby's log: it has delivered the
            # snapshot and everything since, so there is nothing here to list or
            # follow. This is what retires the poll's log reads. The retention
            # window still applies — the stream only trims when it applies a row,
            # so a log that has gone quiet would otherwise keep its oldest rows
            # past the window.
            baby.activities = _within_retention(baby.activities, now)
            return True
        relist_due = (
            baby.log_listed_at is None or now - baby.log_listed_at >= LOG_RELIST_INTERVAL
        )
        if not baby.log_loaded or relist_due:
            rows = await self.api.async_list_actions(self.session, baby.uid)
            followed = True
            baby.log_loaded = True
            baby.log_listed_at = now
            # A listing is the whole collection, so it decides what is held: a row
            # that is simply not in it any more is not held either.
            held: dict[str, dict[str, Any]] = {}
        else:
            # With a position to stand on the walk continues from that exact row,
            # and asks for nothing else: a time filter here is what would drag
            # every row sharing the newest write time back into every poll.
            # Without one — the first increment after a listing, or after a read
            # that came back empty — the anchor is a time, and the listing's own
            # time when the listing held nothing: reading "now" back ten minutes
            # every poll would step over whatever was written between one poll and
            # the next whenever a read fails for longer than the overlap.
            position = baby.read_position
            since = (
                None
                if position is not None
                else (baby.last_svt or baby.log_listed_at or now) - SVT_CURSOR_OVERLAP
            )
            page = await self.api.async_list_actions_changed_since(
                self.session, baby.uid, since, position=position
            )
            rows = page.rows
            followed = page.exhausted
            # A read that returned nothing hands back the place it started from,
            # so the walk is left exactly where it was.
            baby.read_position = page.position
            # An increment only reports writes, so it merges into what is held.
            held = {str(row.get("uid")): row for row in baby.activities}

        newest_svt = _newest_svt(rows)
        if newest_svt is not None and (baby.last_svt is None or newest_svt > baby.last_svt):
            baby.last_svt = newest_svt

        # Merge by uid: a row the app has deleted is dropped rather than kept, an
        # edited row replaces the one held under the same uid, and a new uid is
        # added. Sorting restores start order, which fires have left.
        for row in rows:
            key = str(row.get("uid"))
            if _deleted(row):
                held.pop(key, None)
                continue
            held[key] = row

        baby.activities = _within_retention(held.values(), now)
        return followed

    async def _async_refresh_metadata(self, baby: BabyData, now: datetime) -> None:
        fetched = baby.metadata_fetched_at
        if fetched is not None and (now - fetched).total_seconds() < METADATA_REFRESH_SECONDS:
            return
        parent = f"babyData/{baby_document_id(baby.uid)}"
        baby.growth = await self.api.async_list_growth(self.session, baby.uid)
        for collection, target in (
            (COLLECTION_TEETHING, "teeth"),
            (COLLECTION_DAILY_NOTES, "daily_notes"),
        ):
            documents = await self.api.async_list_collection(self.session, f"{parent}/{collection}")
            setattr(baby, target, [document["data"] for document in documents])
        baby.metadata_fetched_at = now


__all__ = ["BabyData", "BabyDaybookCoordinator", "BabyDaybookData", "payload_held_since"]
