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

from .api import BabyDaybookApi, BabyDaybookSession, baby_document_id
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

# Firestore's own target id for the one target this stream holds.
_TARGET_ID = 2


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

        The generator never ends on its own: a dropped stream (or a refused
        target) is retried with backoff, and only the caller stopping it ends
        the loop. It raises only a :class:`BabyDaybookAuthError`-shaped failure,
        through the API's token refresh, when the account can no longer be
        authenticated — anything else is a stream to be reopened.
        """
        attempt = 0
        while not self._closed:
            try:
                async for event in self._one_session():
                    attempt = 0
                    yield event
            except asyncio.CancelledError:
                raise
            except WebChannelError as err:
                _LOGGER.debug(
                    "Baby Daybook: the activity stream for %s dropped: %s",
                    self._baby_uid,
                    err,
                )
            if self._closed:
                return
            # Tell the consumer the stream is down — it is about to be reopened,
            # so what the consumer holds is now a held reading, not a current one.
            yield ActivityStreamEvent(dropped=True)
            delay = min(
                RECONNECT_MAX_SECONDS, RECONNECT_INITIAL_SECONDS * (2**attempt)
            )
            attempt += 1
            jitter = delay * RECONNECT_JITTER
            await asyncio.sleep(delay + _jitter(jitter))

    async def _one_session(self) -> AsyncIterator[ActivityStreamEvent]:
        """One connection: open, add the target, translate its responses."""
        token = await self._api.async_ensure_token(self._session)
        stream = WebChannelStream(
            self._http, database=database_path(FIREBASE_PROJECT_ID), token=token
        )
        await stream.open()
        try:
            await stream.send(self.request())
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
                self._resume_token = resume
            if change_type == "REMOVE":
                cause = change.get("cause") or {}
                raise ActivityStreamError(
                    "The log target was refused: "
                    f"{cause.get('message') or cause.get('code') or 'unknown'}"
                )
            if change_type == "CURRENT":
                return ActivityStreamEvent(
                    snapshot_complete=True, resume_token=self._resume_token
                )
            # ADD, NO_CHANGE and RESET carry nothing to apply; a resume token, if
            # one arrived, is already recorded.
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
