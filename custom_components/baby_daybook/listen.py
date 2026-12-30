"""The Firestore ``Listen`` stream for one baby's activity log.

The transport (:mod:`webchannel`) moves the messages; this module speaks the
call: it opens a target on a baby's ``dailyActions`` collection, turns the
``ListenResponse`` messages into a small stream of events the coordinator can
apply, and — the reason the stream is worth having at all — reconnects from a
resume token when the connection drops, so a blip does not cost a fresh
snapshot.

The **first** ``CURRENT`` a target reports marks the end of the initial
snapshot: everything before it is the state as it stands, everything after it is
a change. ``documentChange`` covers added, edited and soft-deleted rows (the app
soft-deletes, so a row arrives with ``deleted`` set rather than vanishing), while
``documentDelete``/``documentRemove`` are real removals. The resume token rides
on every ``targetChange``; the newest one is what a reconnect hands back so the
server sends only what was missed.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from typing import Any

import aiohttp

from .api import (
    BabyDaybookApi,
    BabyDaybookAuthError,
    BabyDaybookError,
    BabyDaybookSession,
    baby_document_id,
)
from .const import COLLECTION_ACTIONS, FIREBASE_PROJECT_ID
from .firestore import decode_document
from .webchannel import WebChannelError, WebChannelStream, database_path

_LOGGER = logging.getLogger(__name__)

# Reconnect backoff: a dropped stream is expected (idle timeouts, network), so
# retry quickly at first and then back off, capped, with a little jitter so two
# babies' streams do not reconnect in lockstep.
RECONNECT_INITIAL_SECONDS = 1.0
RECONNECT_MAX_SECONDS = 60.0
RECONNECT_JITTER = 0.25
# The backoff doubles per attempt, so the exponent is capped well before it could
# overflow: ``2 ** 1024`` raises rather than saturating, which would end the retry
# loop exactly when a long outage needs it most.
MAX_BACKOFF_EXPONENT = 16

# Firestore's own target id for the one target this stream holds.
_TARGET_ID = 2

# The gRPC status a target removal carries when the token is the problem (as
# opposed to PERMISSION_DENIED, which is a rules decision a retry cannot change).
_UNAUTHENTICATED = 16


@dataclass(slots=True)
class ActivityStreamEvent:
    """One step of the stream, normalised for the coordinator.

    ``rows`` are documents that were added or changed; ``removed`` are full
    document paths that went away; ``snapshot_complete`` is set on the
    ``CURRENT`` that ends the initial snapshot.
    """

    rows: list[dict[str, Any]] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    snapshot_complete: bool = False
    resume_token: str | None = None
    # Set when the session ended and a reconnect is about to be attempted: the
    # coordinator marks the baby's payload held until the next event arrives.
    dropped: bool = False
    # Set at the start of a session, before any of its rows. ``replaces_snapshot``
    # says the session starts a brand new snapshot (no resume token), so the rows
    # that follow are the whole state and must *replace* what is held rather than
    # merge into it — otherwise a row that vanished while the stream was down
    # would stay held, since a snapshot sends no deletion for what it no longer
    # contains.
    opening: bool = False
    replaces_snapshot: bool = False
    # Set when the server RESET the target: everything after it describes a new
    # initial state, so the snapshot is rebuilt from scratch.
    reset: bool = False


class ActivityStreamError(WebChannelError):
    """The stream could not be read (the transport, or a refused target)."""


def _collection_parent(baby_uid: str) -> str:
    """The full document resource the target's query hangs off."""
    return (
        f"{database_path(FIREBASE_PROJECT_ID)}/documents/"
        f"babyData/{baby_document_id(baby_uid)}"
    )


class ActivityStream:
    """A resumable Listen stream over one baby's ``dailyActions`` collection."""

    def __init__(
        self,
        websession: aiohttp.ClientSession,
        api: BabyDaybookApi,
        session: BabyDaybookSession,
        baby_uid: str,
    ) -> None:
        self._http = websession
        self._api = api
        self._session = session
        self._baby_uid = baby_uid
        self._resume_token: str | None = None
        # A token that arrived before its snapshot completed. It is held here
        # until ``CURRENT`` proves that snapshot is the one the coordinator kept:
        # see ``_translate``.
        self._pending_resume_token: str | None = None
        # Whether this session has reached its ``CURRENT``. Before it the
        # snapshot is still discardable, so tokens are only held; after it they
        # describe a state the coordinator has in full and are committed at once.
        self._snapshot_done = False
        self._closed = False

    def request(self) -> dict[str, Any]:
        """The ``Listen`` ``addTarget`` for this baby's log.

        On a reconnect the last resume token rides on the target, so the server
        sends only what changed while the stream was down instead of the whole
        collection again.
        """
        target: dict[str, Any] = {
            "query": {
                "parent": _collection_parent(self._baby_uid),
                "structuredQuery": {"from": [{"collectionId": COLLECTION_ACTIONS}]},
            },
            "targetId": _TARGET_ID,
        }
        if self._resume_token is not None:
            target["resumeToken"] = self._resume_token
        return {
            "database": database_path(FIREBASE_PROJECT_ID),
            "addTarget": target,
        }

    async def aclose(self) -> None:
        self._closed = True

    async def stream(self) -> AsyncIterator[ActivityStreamEvent]:
        """Yield the log's events, reconnecting until closed.

        The generator never ends on its own: a dropped stream, a refused target
        or a temporary API failure is retried with backoff, and only the caller
        stopping it ends the loop. It raises :class:`BabyDaybookAuthError` when
        the account can no longer be authenticated — the one failure a retry
        cannot fix, and the coordinator's cue to start reauthentication.
        """
        attempt = 0
        while not self._closed:
            try:
                async for event in self._one_session():
                    if event.snapshot_complete:
                        # The server accepted the target and delivered a snapshot,
                        # so this session really works and the next failure starts
                        # from the initial delay again. Not on the opening event:
                        # that one arrives before the target is accepted, so a
                        # target refused every single time would retry at the
                        # initial delay forever.
                        attempt = 0
                    yield event
            except asyncio.CancelledError:
                raise
            except BabyDaybookAuthError:
                # A session that cannot be authenticated is not a stream to
                # reopen; the coordinator has to start a sign-in instead.
                raise
            except WebChannelError as err:
                if err.status == 401:
                    # The server refused the token itself: refreshing it is what
                    # fixes this, so hand it up rather than retrying the same one.
                    raise BabyDaybookAuthError(
                        "The Baby Daybook session is no longer authorized",
                        code="401",
                    ) from err
                _LOGGER.debug(
                    "Baby Daybook: the activity stream for %s dropped: %s",
                    self._baby_uid,
                    err,
                )
            except BabyDaybookError as err:
                # A temporary API failure (a read that timed out, a 5xx) is a
                # stream to reopen, not a reason to stop streaming for good.
                _LOGGER.debug(
                    "Baby Daybook: the activity stream for %s hit a temporary "
                    "failure, reopening: %s",
                    self._baby_uid,
                    err,
                )
            if self._closed:
                return
            # Tell the consumer the stream is down — it is about to be reopened,
            # so what the consumer holds is now a held reading, not a current one.
            yield ActivityStreamEvent(dropped=True)
            delay = min(
                RECONNECT_MAX_SECONDS,
                RECONNECT_INITIAL_SECONDS * (2 ** min(attempt, MAX_BACKOFF_EXPONENT)),
            )
            attempt += 1
            await asyncio.sleep(delay + _jitter(delay * RECONNECT_JITTER))

    def _begin_session(self) -> None:
        """Enter a session's snapshot phase.

        Until this session's own ``CURRENT`` arrives, a token describes state the
        coordinator may still discard — and nothing from the previous session's
        partial snapshot is carried in either, so a pending one is dropped here.
        """
        self._snapshot_done = False
        self._pending_resume_token = None

    async def _one_session(self) -> AsyncIterator[ActivityStreamEvent]:
        """One connection: open, add the target, translate its responses.

        The opening event leads every session: it tells the coordinator whether
        the rows that follow are a fresh snapshot that must replace the held log
        (no resume token) or a resume that merges into it.
        """
        resumed = self._resume_token is not None
        self._begin_session()
        token = await self._api.async_ensure_token(self._session)
        stream = WebChannelStream(
            self._http, database=database_path(FIREBASE_PROJECT_ID), token=token
        )
        await stream.open()
        try:
            await stream.send(self.request())
            yield ActivityStreamEvent(opening=True, replaces_snapshot=not resumed)
            async for message in stream.messages():
                event = self._translate(message)
                if event is not None:
                    yield event
        finally:
            await stream.close()

    def _translate(self, message: Mapping[str, Any]) -> ActivityStreamEvent | None:
        """One ``ListenResponse`` -> one event, or ``None`` if it carries nothing."""
        if "targetChange" in message:
            change = message["targetChange"]
            change_type = change.get("targetChangeType")
            resume = change.get("resumeToken")
            if resume:
                if self._snapshot_done:
                    # Past ``CURRENT``, so this token describes a state the
                    # coordinator holds in full — and it is the newest one.
                    # Holding it back would make a reconnect re-request changes
                    # the live stream had already delivered.
                    self._resume_token = resume
                else:
                    # Held, not committed. A token that arrives before the
                    # snapshot completes describes state the coordinator is still
                    # free to throw away: a fresh snapshot is buffered apart and
                    # dropped wholesale if the stream fails before ``CURRENT``.
                    # Resuming from that token would make the server send only
                    # what changed after it, skipping the rows it had already
                    # sent — and the discarded snapshot was the copy that held
                    # them, so they would stay missing for as long as the stream
                    # stayed up.
                    self._pending_resume_token = resume
            if change_type == "REMOVE":
                cause = change.get("cause") or {}
                code = cause.get("code")
                if code == _UNAUTHENTICATED:
                    # The token is the problem, not the target: refreshing it is
                    # what fixes this, so it is an authentication failure rather
                    # than a stream to retry unchanged.
                    raise BabyDaybookAuthError(
                        "The log target was refused as unauthenticated: "
                        f"{cause.get('message') or code}"
                    )
                raise ActivityStreamError(
                    "The log target was refused: "
                    f"{cause.get('message') or code or 'unknown'}"
                )
            if change_type == "RESET":
                # The server is rebuilding this target: everything that follows
                # describes a new initial state, so the snapshot is rebuilt from
                # scratch instead of merged into what is held. Both tokens
                # describe the discarded state, and the session is back before a
                # snapshot, so they go too.
                self._resume_token = None
                self._pending_resume_token = None
                self._snapshot_done = False
                return ActivityStreamEvent(reset=True)
            if change_type == "CURRENT":
                # The snapshot this session sent is complete, so it is worth
                # resuming from now: commit the token that came with it, and let
                # the ones after it through. ``_resume_token`` is only left alone
                # when the session sent no token at all — then the last completed
                # session's token stands, and resuming from it re-sends rows this
                # session already delivered (a harmless merge) rather than
                # skipping any.
                self._snapshot_done = True
                if self._pending_resume_token is not None:
                    self._resume_token = self._pending_resume_token
                    self._pending_resume_token = None
                return ActivityStreamEvent(
                    snapshot_complete=True, resume_token=self._resume_token
                )
            # ADD and NO_CHANGE carry nothing to apply; a resume token, if one
            # arrived, is already recorded.
            return None

        if "documentChange" in message:
            change = message["documentChange"]
            document = change.get("document") or {}
            if change.get("removed"):
                path = _document_path(document.get("name"))
                return ActivityStreamEvent(
                    removed=[path] if path else [], resume_token=self._resume_token
                )
            decoded = decode_document(document)
            if decoded is None:
                return None
            return ActivityStreamEvent(
                rows=[decoded["data"]], resume_token=self._resume_token
            )

        for key in ("documentDelete", "documentRemove"):
            if key in message:
                # ``document`` here is the resource name string, not a document.
                path = _document_path(message[key].get("document"))
                return ActivityStreamEvent(
                    removed=[path] if path else [], resume_token=self._resume_token
                )

        return None


def _document_path(name: Any) -> str | None:
    """The collection-relative path of a document, from its resource name."""
    if not isinstance(name, str) or "/documents/" not in name:
        return None
    return name.split("/documents/", 1)[1]


def _jitter(span: float) -> float:
    import random

    return random.uniform(0, span)


__all__ = ["ActivityStream", "ActivityStreamError", "ActivityStreamEvent"]
