"""Coordinator: one poll loop per account, one device per baby."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from . import summary as summary_module
from .api import (
    BabyDaybookApi,
    BabyDaybookAuthError,
    BabyDaybookConnectionError,
    BabyDaybookError,
    BabyDaybookPermissionError,
    BabyDaybookSession,
    baby_document_id,
)
from .const import (
    BACKFILL_DAYS,
    COLLECTION_DAILY_NOTES,
    COLLECTION_TEETHING,
    DEFAULT_POLL_INTERVAL,
    DOMAIN,
    QUERY_PAGE_SIZE,
    RECONCILE_WINDOW,
)
from .summary import BabySummary

_LOGGER = logging.getLogger(__name__)

# Growth/teeth/notes change rarely; re-reading them every poll would burn the
# Firestore daily read quota for nothing.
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
    last_seen_millis: int = 0
    metadata_fetched_at: datetime | None = None
    summary: BabySummary | None = None
    # Set while this baby's payload is held from an earlier poll because a read
    # for it failed. Nothing else hides the age of a held payload: the update
    # itself succeeds, so entities report it as an attribute.
    stale_since: datetime | None = None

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


def _carry_forward(previous: BabyData | None, uid: str) -> BabyData:
    """Start this poll's baby from the previous payload's state.

    The incremental cursor (``last_seen_millis``) and the metadata cache
    (``metadata_fetched_at``) only save anything if they survive a poll: a fresh
    ``BabyData`` every time re-reads the whole backfill window and every growth,
    teething and daily-note document on every single poll.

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
        last_seen_millis=previous.last_seen_millis,
        metadata_fetched_at=previous.metadata_fetched_at,
    )


class BabyDaybookCoordinator(DataUpdateCoordinator[BabyDaybookData]):
    """Polls the Baby Daybook backend for one account."""

    def __init__(
        self,
        hass: HomeAssistant,
        *,
        api: BabyDaybookApi,
        session: BabyDaybookSession,
        baby_uids: list[str] | None = None,
        all_babies: bool = False,
        nap_count_override: int | None = None,
        update_interval: timedelta | None = None,
    ) -> None:
        self.api = api
        self.session = session
        self.baby_uids = list(baby_uids or [])
        self.nap_count_override = nap_count_override
        # "Every baby" is a choice the user makes, so an empty selection cannot
        # quietly mean it. The ``not self.baby_uids`` half is only for entries
        # written before the flag existed — the flows can no longer produce it.
        self.select_all_babies = bool(all_babies) or not self.baby_uids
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
        members = await self.api.async_list_baby_uids(self.session)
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
                    known: baby
                    for known, baby in previous.items()
                    if known not in gone
                }
                recovered.update(data.babies)
                self.data = BabyDaybookData(babies=recovered)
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
        return data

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
                return _BabyOutcome(dropped=True)
            baby.profile = profile
            await self._async_refresh_activities(baby, now)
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
            return _BabyOutcome(dropped=True)
        except BabyDaybookError as err:
            if held is None:
                _LOGGER.debug("Baby Daybook: skipping %s, could not be read: %s", uid, err)
                return _BabyOutcome(failure=err)
            _LOGGER.debug("Baby Daybook: keeping the last good payload for %s: %s", uid, err)
            return _BabyOutcome(baby=replace(held, stale_since=held.stale_since or now))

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

        return _BabyOutcome(baby=self._summarize(baby, now, tz))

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

    async def _async_refresh_activities(self, baby: BabyData, now: datetime) -> None:
        """Re-read a rolling window of activities and merge it into the held rows.

        The backend can only be filtered on ``startMillis`` — there is no
        modification-time cursor to poll on — so a query limited to rows newer
        than the newest one we hold can never notice an edit to, or a deletion
        of, an older row. Everything that started within ``RECONCILE_WINDOW`` is
        therefore re-read on every poll, which makes those rows visible again;
        a held row inside the re-read range that the backend does not return any
        more was deleted in the app, so it is dropped instead of lingering in
        the summaries until the next reload.
        """
        if baby.last_seen_millis == 0:
            since = int((now - timedelta(days=BACKFILL_DAYS)).timestamp() * 1000)
        else:
            # Never narrow the range to the cursor: the rolling window is what
            # brings back the rows the app may have changed since the last poll.
            window_start = int((now - RECONCILE_WINDOW).timestamp() * 1000)
            since = min(baby.last_seen_millis, window_start)

        rows = await self.api.async_list_activities_since(
            self.session, baby.uid, since, limit=QUERY_PAGE_SIZE
        )

        starts = [int(row.get("startMillis") or 0) for row in rows]
        # A page shorter than the limit is the complete answer for everything
        # after `since`. A full page may have been truncated, so it only proves
        # the range at or above its oldest row — and rows sharing that oldest
        # start could be the ones the limit cut off, so the boundary counts as
        # proven. A held row is dropped only above it.
        boundary = since if len(rows) < QUERY_PAGE_SIZE else min(starts)
        returned = {str(row.get("uid")) for row in rows}
        kept = [
            activity
            for activity in baby.activities
            if int(activity.get("startMillis") or 0) <= boundary
            or str(activity.get("uid")) in returned
        ]
        if len(kept) != len(baby.activities):
            _LOGGER.debug(
                "%s: %s activities were deleted in the app",
                baby.uid,
                len(baby.activities) - len(kept),
            )
            baby.activities = kept

        # Rows inside the re-read range arrive again every poll, so an existing
        # uid must be REPLACED, not skipped: a timer that was running when it
        # first arrived gets its endMillis in a later poll, and an edited row
        # gets its new values.
        index = {str(activity.get("uid")): position for position, activity in enumerate(baby.activities)}
        for row in rows:
            key = str(row.get("uid"))
            if key in index:
                baby.activities[index[key]] = row
            else:
                index[key] = len(baby.activities)
                baby.activities.append(row)
        baby.activities.sort(key=lambda activity: activity.get("startMillis") or 0)

        newest = max(starts, default=0)
        if newest:
            baby.last_seen_millis = newest - 1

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


__all__ = ["BabyData", "BabyDaybookCoordinator", "BabyDaybookData"]
