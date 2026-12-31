"""A minimal Firestore WebChannel transport over aiohttp.

Firestore's realtime stream (``Listen``) is not on the REST surface: the app's
own SDK speaks it over gRPC, and the browser SDK speaks the same call over
Google's "WebChannel" — an HTTP transport that carries the call's messages as
length-prefixed frames on a long-lived response. This module implements just
enough of that transport to hold one streaming call:

* a POST handshake that opens the channel and returns a session id, and
* a streaming GET "backchannel" that carries the server's messages back.

Only what one client needs to hold a Listen stream is here — no multiplexing,
no buffering-proxy detection, no origin trials. The wire format is the Closure
v8 one:

* a forward message is ``count=N&ofs=<id>&req<i>___data__=<urlencoded JSON>``;
* a backchannel frame is ``<length>\\n<message>``, and the message is a JSON
  array of ``[arrayId, ["d", {"__data__": "<JSON>"}, ...]]`` (an ack is
  ``[["c", <session id>, ...]]``).

The session id, the acknowledged array id and the ``gsessionid`` value are
carried on every request so the server can tie the POSTs and the GET to one
channel. The three requests do not carry the same headers: the handshake and a
forward POST carry the bearer, but the backchannel carries only the client
token (the session is identified by ``SID``/``gsessionid``), and
``X-Client-Protocol`` belongs to the handshake alone. Getting that shape wrong
is answered with a bare ``400``.
"""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import json
import logging
import random
import string
from collections.abc import AsyncIterator, Mapping
from typing import Any, Final
from urllib.parse import quote

import aiohttp

_LOGGER = logging.getLogger(__name__)

# The Firestore Listen streaming call, spoken over WebChannel.
LISTEN_CHANNEL_URL: Final = (
    "https://firestore.googleapis.com/google.firestore.v1.Firestore/Listen/channel"
)

CHANNEL_VERSION: Final = "8"
# The client-version token the browser SDK sends; the server accepts it and uses
# it only to gate response features we do not rely on.
CLIENT_VERSION: Final = "22"
CLIENT_PROFILE: Final = "gl-js/ fire/11.0.0"
# The placeholder sent in ``X-HTTP-Session-Id`` before a real session id exists.
SESSION_PLACEHOLDER: Final = "gsessionid"

HANDSHAKE_TIMEOUT: Final = 30
# The backchannel is a long-lived stream: no total timeout, and an idle read
# longer than this means the connection is dead.
BACKCHANNEL_IDLE_TIMEOUT: Final = 120

_SAFE_VALUE_CHARS: Final = "~()*!.'"


class WebChannelError(Exception):
    """The channel could not be opened, framed, or was stopped by the server.

    ``status`` carries the HTTP status when the failure came with one, so a
    ``401`` can be told apart from a transport hiccup and routed to
    reauthentication instead of a retry loop.
    """

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def _random_token(length: int = 12) -> str:
    return "".join(random.choices(string.ascii_lowercase + string.digits, k=length))


def encode_forward_message(message: Mapping[str, Any]) -> str:
    """One message as a WebChannel v8 forward payload.

    A single map, sent as map id ``0``: ``count=1&ofs=0&req0___data__=<json>``.
    The payload travels as the ``__data__`` key because this is a streaming
    call: the server hands the value straight to the call's request parser.
    """
    encoded = quote(
        json.dumps(message, separators=(",", ":")), safe=_SAFE_VALUE_CHARS
    )
    return f"count=1&ofs=0&req0___data__={encoded}"


def _decode_chunk(decoder: codecs.IncrementalDecoder, chunk: bytes) -> str:
    """Decode one network chunk, carrying an unfinished character over.

    Bytes that are not UTF-8 at all raise :class:`UnicodeDecodeError`; it is
    turned into a ``WebChannelError`` here because that is what the stream's own
    handlers catch and reopen on. An escaping ``UnicodeDecodeError`` would instead
    come back out of ``close()`` — which suppresses ``WebChannelError`` only — and
    end the coordinator's consumer for good.
    """
    try:
        return decoder.decode(chunk)
    except UnicodeDecodeError as err:
        raise WebChannelError(
            f"Unreadable bytes in the WebChannel stream: {err}"
        ) from err


def split_frames(buffer: str) -> tuple[list[str], str]:
    """Split ``<length>\\n<message>`` frames off the front of ``buffer``.

    Returns the complete frames and whatever is left — a partial frame is kept
    for the next read. A frame whose declared length has not arrived yet is left
    whole; a header that is not a number ends the scan (nothing after it can be
    trusted), and its bytes stay in the buffer for the caller to decide about.
    """
    frames: list[str] = []
    while True:
        header, separator, rest = buffer.partition("\n")
        if not separator:
            break
        length = header.strip()
        if not length.isdigit():
            break
        size = int(length)
        if len(rest) < size:
            break
        frames.append(rest[:size])
        buffer = rest[size:]
    return frames, buffer


def decode_frame(frame: str) -> tuple[str | None, list[dict[str, Any]], int | None]:
    """Decode one backchannel frame.

    Returns ``(session_id, payloads, array_id)``: the ack frame carries the
    session id, a ``['d', {...}]`` frame carries the call's messages, and every
    frame carries an array id (which the client acknowledges on the next
    request). Unknown shapes — a ``noop`` heartbeat — carry nothing.
    """
    try:
        decoded = json.loads(frame)
    except ValueError as err:
        raise WebChannelError(f"Unreadable WebChannel frame: {frame[:80]!r}") from err
    if not isinstance(decoded, list):
        raise WebChannelError("WebChannel frame was not an array")

    session_id: str | None = None
    payloads: list[dict[str, Any]] = []
    array_id: int | None = None
    for entry in decoded:
        if not isinstance(entry, list) or len(entry) < 2:
            continue
        if isinstance(entry[0], int):
            array_id = entry[0]
        content = entry[1]
        if not isinstance(content, list) or not content:
            continue
        tag = content[0]
        if tag == "c":
            # The handshake acknowledgement: ["c", <session id>, <host prefix>, ...].
            if len(content) > 1 and isinstance(content[1], str):
                session_id = content[1]
        elif tag == "d":
            # A framed payload: each item carries the JSON under "__data__".
            for item in content[1:]:
                if isinstance(item, dict) and isinstance(item.get("__data__"), str):
                    try:
                        payloads.append(json.loads(item["__data__"]))
                    except ValueError as err:
                        raise WebChannelError(
                            f"Unreadable payload in a WebChannel frame: {item['__data__'][:80]!r}"
                        ) from err
        elif tag in ("stop", "close"):
            raise WebChannelError(f"The server closed the channel ({tag})")
        elif tag == "noop":
            continue
        else:
            # A streaming call sends the response objects directly: the entry is
            # ``[<array id>, [<ListenResponse>, ...]]`` with no "d"/"__data__"
            # wrapper. Anything that is a mapping here is one such response.
            for item in content:
                if isinstance(item, dict):
                    payloads.append(item)
    return session_id, payloads, array_id


class WebChannelStream:
    """One WebChannel session against the Firestore Listen endpoint.

    Open it, send the call's request(s), then read :meth:`messages`. The
    transport is single-use: a dropped stream is reopened from a *new* session by
    the caller (which is also where the resume token belongs), not resumed here.
    """

    def __init__(
        self,
        session: aiohttp.ClientSession,
        *,
        database: str,
        token: str,
        url: str = LISTEN_CHANNEL_URL,
    ) -> None:
        self._session = session
        self._database = database
        self._token = token
        self._url = url

        self._session_id: str | None = None
        self._gsessionid: str | None = None
        self._next_rid = random.randint(1, 100_000)
        self._acknowledged_array_id = 0

        self._incoming: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._backchannel: asyncio.Task[None] | None = None
        self._closed = False

    @property
    def session_id(self) -> str | None:
        return self._session_id

    def _base_params(self) -> dict[str, str]:
        params = {
            "VER": CHANNEL_VERSION,
            "zx": _random_token(),
            "database": self._database,
            "X-HTTP-Session-Id": self._gsessionid or SESSION_PLACEHOLDER,
            "t": str(random.randint(1, 10_000)),
        }
        if self._gsessionid:
            params["gsessionid"] = self._gsessionid
        return params

    def _headers(
        self, *, auth: bool, protocol: bool, content_type: bool
    ) -> dict[str, str]:
        headers = {"X-Goog-Api-Client": CLIENT_PROFILE}
        if auth:
            headers["Authorization"] = f"Bearer {self._token}"
        if protocol:
            headers["X-Client-Protocol"] = "webchannel"
        if content_type:
            headers["Content-Type"] = "application/x-www-form-urlencoded;charset=UTF-8"
        return headers

    async def open(self) -> None:
        """Open the channel with the POST handshake (no message carried)."""
        params = self._base_params()
        params["RID"] = str(self._next_rid)
        self._next_rid += 1
        params["CVER"] = CLIENT_VERSION

        try:
            async with self._session.post(
                self._url,
                params=params,
                headers=self._headers(auth=True, protocol=True, content_type=True),
                data="count=0&ofs=0",
                timeout=aiohttp.ClientTimeout(total=HANDSHAKE_TIMEOUT),
            ) as response:
                body = await response.text()
                self._gsessionid = response.headers.get(
                    "X-HTTP-Session-Id", self._gsessionid
                )
                if response.status >= 400:
                    raise WebChannelError(
                        f"WebChannel handshake failed ({response.status}): {body[:200]}",
                        status=response.status,
                    )
        except (TimeoutError, aiohttp.ClientError) as err:
            raise WebChannelError(f"Cannot reach the Firestore channel: {err}") from err

        for frame in split_frames(body)[0]:
            session_id, _payloads, array_id = decode_frame(frame)
            if session_id is not None:
                self._session_id = session_id
            if array_id is not None:
                self._acknowledged_array_id = array_id
        if self._session_id is None:
            raise WebChannelError("The WebChannel handshake returned no session id")

        self._backchannel = asyncio.create_task(self._run_backchannel())

    async def send(self, message: Mapping[str, Any]) -> None:
        """Forward one call message (e.g. the ``Listen`` ``addTarget``)."""
        if self._session_id is None:
            raise WebChannelError("The channel is not open")
        params = self._base_params()
        params["SID"] = self._session_id
        params["RID"] = str(self._next_rid)
        self._next_rid += 1
        params["AID"] = str(self._acknowledged_array_id)
        params["CVER"] = CLIENT_VERSION

        try:
            async with self._session.post(
                self._url,
                params=params,
                headers=self._headers(auth=True, protocol=False, content_type=True),
                data=encode_forward_message(message),
                timeout=aiohttp.ClientTimeout(total=HANDSHAKE_TIMEOUT),
            ) as response:
                body = await response.text()
                if response.status >= 400:
                    raise WebChannelError(
                        f"WebChannel message failed ({response.status}): {body[:200]}",
                        status=response.status,
                    )
        except (TimeoutError, aiohttp.ClientError) as err:
            raise WebChannelError(f"Cannot reach the Firestore channel: {err}") from err

        for frame in split_frames(body)[0]:
            session_id, payloads, array_id = decode_frame(frame)
            if session_id is not None:
                self._session_id = session_id
            if array_id is not None:
                self._acknowledged_array_id = array_id
            for payload in payloads:
                await self._incoming.put(payload)

    async def messages(self) -> AsyncIterator[dict[str, Any]]:
        """Yield the call's responses until the stream ends."""
        while True:
            payload = await self._incoming.get()
            if payload is None:
                return
            yield payload

    async def _run_backchannel(self) -> None:
        """Hold the streaming GET and feed its messages into the queue.

        The backchannel is re-issued when the server closes it after an idle
        period (the streaming call stays open); a hard failure ends the stream so
        the caller reopens the session. The end marker is queued in a ``finally``
        so that no failure — including one this loop does not expect — can leave
        :meth:`messages` waiting on a stream that has already stopped.
        """
        try:
            while not self._closed:
                try:
                    await self._read_backchannel()
                except asyncio.CancelledError:
                    raise
                except WebChannelError as err:
                    _LOGGER.debug("Baby Daybook: the WebChannel stream ended: %s", err)
                    break
                except (TimeoutError, aiohttp.ClientError) as err:
                    _LOGGER.debug("Baby Daybook: the WebChannel backchannel failed: %s", err)
                    break
        finally:
            await self._incoming.put(None)

    async def _read_backchannel(self) -> None:
        params = self._base_params()
        params.update(
            {
                "RID": "rpc",
                "SID": self._session_id or "",
                "AID": str(self._acknowledged_array_id),
                "CI": "0",
                "TYPE": "xmlhttp",
                "CVER": CLIENT_VERSION,
            }
        )
        timeout = aiohttp.ClientTimeout(
            total=None, sock_read=BACKCHANNEL_IDLE_TIMEOUT, connect=HANDSHAKE_TIMEOUT
        )
        async with self._session.get(
            self._url,
            params=params,
            headers=self._headers(auth=False, protocol=False, content_type=False),
            timeout=timeout,
        ) as response:
            if response.status >= 400:
                body = await response.text()
                raise WebChannelError(
                    f"WebChannel backchannel failed ({response.status}): {body[:200]}",
                    status=response.status,
                )
            buffer = ""
            # Chunks are cut by the network, not by frames: a multi-byte
            # character can straddle two of them, and decoding each chunk on its
            # own would corrupt it (and the frame length it sits in). The
            # incremental decoder holds the partial bytes until the rest arrives.
            decoder = codecs.getincrementaldecoder("utf-8")()
            async for chunk in response.content.iter_any():
                buffer += _decode_chunk(decoder, chunk)
                frames, buffer = split_frames(buffer)
                for frame in frames:
                    session_id, payloads, array_id = decode_frame(frame)
                    if session_id is not None:
                        self._session_id = session_id
                    if array_id is not None:
                        self._acknowledged_array_id = array_id
                    for payload in payloads:
                        await self._incoming.put(payload)

    async def close(self) -> None:
        """Close the channel and stop the backchannel."""
        if self._closed:
            return
        self._closed = True
        if self._backchannel is not None:
            self._backchannel.cancel()
            with contextlib.suppress(asyncio.CancelledError, WebChannelError):
                await self._backchannel
            self._backchannel = None
        await self._incoming.put(None)


def database_path(project_id: str) -> str:
    """The Firestore database resource both the URL params and the call expect."""
    return f"projects/{project_id}/databases/(default)"


__all__ = [
    "CLIENT_VERSION",
    "LISTEN_CHANNEL_URL",
    "WebChannelError",
    "WebChannelStream",
    "database_path",
    "decode_frame",
    "encode_forward_message",
    "split_frames",
]
