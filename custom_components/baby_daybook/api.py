"""Async client for the Baby Daybook app's Firebase backend.

There is no official API. This talks to the same public endpoints the Android
app itself uses:

* Identity Toolkit for email/password sign-in and token refresh (with the
  ``X-Android-Package`` / ``X-Android-Cert`` headers — the API key refuses
  unidentified clients, and the failure looks like a plain 401/403);
* the Firestore REST API for reads. The log is listed once per baby and then
  followed by ``svt`` (the server timestamp of the last write), because that is
  the only field the backend still indexes on it; ``documents:runQuery`` carries
  the incremental read.

Only ``aiohttp`` (already a Home Assistant dependency) is used, and the client
never logs tokens, emails, or payload bodies.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import quote

import aiohttp

from .activities import coerce_int
from .const import (
    ANDROID_CERTIFICATE_SHA1,
    ANDROID_PACKAGE_NAME,
    COLLECTION_ACTIONS,
    COLLECTION_GROWTH,
    DOCUMENT_ROOT,
    FIREBASE_API_KEY,
    FIRESTORE_URL,
    IDENTITY_TOOLKIT_URL,
    MAX_INCREMENT_PAGES,
    QUERY_PAGE_SIZE,
    SECURE_TOKEN_URL,
)
from .firestore import (
    commit_body,
    commit_write,
    decode_baby,
    decode_document,
    encode_value,
    field_filter_query,
    position_query,
)

_LOGGER = logging.getLogger(__name__)

TIMEOUT = aiohttp.ClientTimeout(total=30)
# The Firebase refresh token is valid for a long time; the ID token is not.
_TOKEN_EXPIRY_SLACK = 60
# The app prefixes baby uids with this inside Firestore.
BABY_DOCUMENT_PREFIX = "babyUid_"


@dataclass(frozen=True, slots=True)
class ActionPosition:
    """Where a walk of ``dailyActions`` stopped.

    The two fields the query orders by: the row's ``svt`` and the row's document
    path. Together they are an exact place in the collection, which is what makes
    rows that share a write time readable once instead of once per poll.
    """

    svt: datetime
    path: str


@dataclass(frozen=True, slots=True)
class ActionPage:
    """One incremental read: the rows, and where to carry on from.

    ``position`` is the place of the last row read, or the place the read started
    from when it returned nothing — so a caller stores it either way, and a read
    that comes back empty leaves the walk exactly where it was.

    ``exhausted`` says whether the walk reached the end of what matched. A walk
    that stopped at the page cap, or on a row it could not page past, still has
    rows to read: what it returned is real, but it is not the whole increment, and
    the caller needs to know that before it calls its view of the log current.
    """

    rows: list[dict[str, Any]]
    position: ActionPosition | None
    exhausted: bool = True


class BabyDaybookError(Exception):
    """Base error for the integration."""


class BabyDaybookAuthError(BabyDaybookError):
    """Authentication failed (dead credentials, revoked session)."""

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


class BabyDaybookApiError(BabyDaybookError):
    """The Firebase backend answered with an error."""

    def __init__(self, message: str, *, status: int | None = None, code: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


class BabyDaybookPermissionError(BabyDaybookApiError):
    """The account is not allowed to read that document any more.

    A decision, not a hiccup: retrying it changes nothing, so the coordinator
    drops the baby instead of serving a cache the app refuses to confirm. Kept a
    subclass of ``BabyDaybookApiError`` so the sign-in paths, which read a 403 as
    "these credentials are wrong", keep working unchanged.
    """


class BabyDaybookConnectionError(BabyDaybookError):
    """The backend could not be reached."""


def _android_headers(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    headers = {"X-Android-Package": ANDROID_PACKAGE_NAME, "X-Android-Cert": ANDROID_CERTIFICATE_SHA1}
    if extra:
        headers.update(extra)
    return headers


def baby_document_id(baby_uid: str) -> str:
    """The app prefixes baby uids with ``babyUid_`` inside Firestore."""
    return (
        baby_uid if baby_uid.startswith(BABY_DOCUMENT_PREFIX) else f"{BABY_DOCUMENT_PREFIX}{baby_uid}"
    )


def baby_uid_from_document_id(document_id: str) -> str:
    """The bare uid behind a ``babyUid_``-prefixed Firestore document id.

    Membership links live under the prefix (``userData/<user>/acceptedInvites/babyUid_<uid>``,
    and the created-baby links the same way) while the profiles, the config entry
    and everything the coordinator matches against are keyed by the bare uid. The
    prefix therefore has to come off exactly here: a membership uid left prefixed
    matches no saved selection, and the account reads as having no babies at all.
    """
    return str(document_id).removeprefix(BABY_DOCUMENT_PREFIX)


def baby_profile(document_id: str, data: Mapping[str, Any]) -> dict[str, Any]:
    """A Firestore baby document -> the integration's baby profile dict."""
    profile = decode_baby(dict(data))
    if not profile.get("uid"):
        profile["uid"] = baby_uid_from_document_id(document_id)
    return profile


def daily_action_path(baby_uid: str, uid: str) -> str:
    """The document path of one logged record.

    ``babyData/babyUid_<babyUid>/dailyActions/<uid>`` — the app's own layout, and
    the path a write has to name: Firestore creates the document when the commit
    reaches a path that has none.
    """
    return f"babyData/{baby_document_id(baby_uid)}/{COLLECTION_ACTIONS}/{uid}"


def _encode_path(path: str) -> str:
    return "/".join(quote(segment, safe="") for segment in path.split("/") if segment)


class BabyDaybookSession:
    """Holds the ID/refresh token pair and keeps the ID token fresh."""

    def __init__(self, refresh_token: str, *, user_id: str = "") -> None:
        self.refresh_token = refresh_token
        self.user_id = user_id
        self.id_token = ""
        self.expires_at = 0.0

    @classmethod
    def from_sign_in(cls, payload: Mapping[str, Any]) -> BabyDaybookSession:
        session = cls(str(payload["refreshToken"]), user_id=str(payload.get("localId", "")))
        session.id_token = str(payload["idToken"])
        session.expires_at = time.time() + int(payload.get("expiresIn", 3600))
        return session

    @property
    def needs_refresh(self) -> bool:
        return not self.id_token or time.time() >= self.expires_at - _TOKEN_EXPIRY_SLACK


class BabyDaybookApi:
    """Minimal Async client for the endpoints this integration needs."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        api_key: str = FIREBASE_API_KEY,
        on_token_refreshed: Callable[[BabyDaybookSession], None] | None = None,
    ) -> None:
        self._session = session
        self._api_key = api_key
        self._token_lock = asyncio.Lock()
        self._on_token_refreshed = on_token_refreshed

    # ------------------------------------------------------------------
    # low level plumbing
    # ------------------------------------------------------------------
    async def _request_json(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        json_body: Any = None,
        data: Any = None,
        params: Mapping[str, Any] | None = None,
    ) -> Any:
        try:
            async with self._session.request(
                method,
                url,
                headers=dict(headers) if headers else None,
                json=json_body,
                data=data,
                params=dict(params) if params else None,
                timeout=TIMEOUT,
            ) as response:
                text = await response.text()
        except (TimeoutError, aiohttp.ClientError) as err:
            raise BabyDaybookConnectionError(f"Cannot reach the Baby Daybook backend: {err}") from err

        payload: Any = None
        if text:
            try:
                import json

                payload = json.loads(text)
            except ValueError:
                payload = text

        if response.status >= 400:
            error = payload.get("error") if isinstance(payload, dict) else None
            if isinstance(error, str):
                message = error
            elif isinstance(error, dict):
                message = str(error.get("message") or error)
            elif isinstance(payload, dict):
                message = str(payload.get("message") or response.reason)
            else:
                message = str(response.reason)
            code = None
            if isinstance(error, dict):
                code = error.get("status") or error.get("code")
            raise BabyDaybookApiError(
                f"Baby Daybook request failed ({response.status}): {message}",
                status=response.status,
                code=str(code) if code else None,
            )
        return payload

    # ------------------------------------------------------------------
    # auth
    # ------------------------------------------------------------------
    async def async_sign_in(self, email: str, password: str) -> BabyDaybookSession:
        """Sign in with the account's email/password (only used by the config flow)."""
        payload = await self._identity(
            "accounts:signInWithPassword",
            {"email": email, "password": password, "returnSecureToken": True},
        )
        return BabyDaybookSession.from_sign_in(payload)

    async def _identity(self, endpoint: str, body: Mapping[str, Any]) -> dict[str, Any]:
        try:
            payload = await self._request_json(
                "POST",
                f"{IDENTITY_TOOLKIT_URL}/{endpoint}",
                headers=_android_headers({"content-type": "application/json"}),
                json_body=dict(body),
                params={"key": self._api_key},
            )
        except BabyDaybookApiError as err:
            if err.status in (400, 401, 403):
                raise BabyDaybookAuthError(
                    _auth_message(err), code=str(err.status)
                ) from err
            raise
        if not isinstance(payload, dict):
            raise BabyDaybookAuthError("Unexpected sign-in response from Baby Daybook")
        return payload

    async def async_refresh(self, session: BabyDaybookSession) -> None:
        """Exchange the refresh token for a new ID token."""
        try:
            payload = await self._request_json(
                "POST",
                SECURE_TOKEN_URL,
                headers=_android_headers({"content-type": "application/x-www-form-urlencoded"}),
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": session.refresh_token,
                },
                params={"key": self._api_key},
            )
        except BabyDaybookApiError as err:
            if err.status in (400, 401, 403):
                raise BabyDaybookAuthError(
                    "The stored Baby Daybook session has expired; sign in again",
                    code=str(err.status),
                ) from err
            raise
        if not isinstance(payload, dict) or "id_token" not in payload:
            raise BabyDaybookAuthError("Unexpected token refresh response from Baby Daybook")
        session.id_token = str(payload["id_token"])
        session.refresh_token = str(payload.get("refresh_token") or session.refresh_token)
        session.user_id = str(payload.get("user_id") or session.user_id)
        session.expires_at = time.time() + int(payload.get("expires_in", 3600))
        if self._on_token_refreshed is not None:
            self._on_token_refreshed(session)

    async def async_ensure_token(self, session: BabyDaybookSession) -> str:
        """Return a valid ID token, refreshing it when needed (single-flight)."""
        if not session.needs_refresh:
            return session.id_token
        async with self._token_lock:
            if session.needs_refresh:
                await self.async_refresh(session)
        return session.id_token

    async def _auth_headers(self, session: BabyDaybookSession) -> dict[str, str]:
        token = await self.async_ensure_token(session)
        return {"Authorization": f"Bearer {token}", "content-type": "application/json"}

    # ------------------------------------------------------------------
    # Firestore reads
    # ------------------------------------------------------------------
    def _document_url(self, path: str) -> str:
        return f"{FIRESTORE_URL}/{_encode_path(path)}"

    def _collection_url(self, path: str) -> str:
        return f"{FIRESTORE_URL}/{_encode_path(path)}"

    async def _firestore_request(
        self,
        session: BabyDaybookSession,
        method: str,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: Mapping[str, Any] | None = None,
    ) -> Any:
        """One Firestore call, with the rejections every read shape shares.

        A document read, a collection listing and a query all carry the same
        bearer token, so a 401 means the same thing for each of them: Home
        Assistant has to reauthenticate. Only the document read used to say so,
        which let a 401 from a listing or a query look like a per-baby hiccup and
        quietly fall back to cached data.
        """
        try:
            return await self._request_json(
                method,
                url,
                headers=await self._auth_headers(session),
                params=params,
                json_body=json_body,
            )
        except BabyDaybookApiError as err:
            if err.status == 401:
                raise BabyDaybookAuthError("Firestore rejected the token", code="401") from err
            if err.status == 403 and _is_denial_code(err.code):
                # A denial is a decision, not a hiccup: retrying it changes
                # nothing, so it is reported as its own kind of failure.
                raise BabyDaybookPermissionError(
                    str(err), status=403, code=err.code
                ) from err
            raise

    async def async_get_document(self, session: BabyDaybookSession, path: str) -> dict[str, Any] | None:
        try:
            payload = await self._firestore_request(session, "GET", self._document_url(path))
        except BabyDaybookApiError as err:
            if err.status == 404:
                return None
            raise
        document = decode_document(payload) if isinstance(payload, dict) else None
        if document is None:
            # A 200 that is not a document is a failed read, not a missing one:
            # `None` here means "gone from the account", which the coordinator
            # commits as a confirmed drop of a child it is serving.
            raise BabyDaybookApiError(f"{path}: the document response was not a document")
        return document

    async def async_commit(
        self,
        session: BabyDaybookSession,
        document_path: str,
        record: Mapping[str, Any],
        *,
        merge: bool = True,
        exists: bool | None = None,
    ) -> dict[str, Any]:
        """Write one record with ``documents:commit``, returning the write results.

        The body is the one the app's own client sends: a masked update that also
        creates the document when the path has none, with ``svt`` stamped from
        the server's clock *by the write itself*. That last part is what puts a
        row written here on the same footing as one written on the phone — our
        incremental reads and the live stream both follow ``svt``, so our own
        change comes back to us through the same door.

        ``exists=False`` makes the write fail rather than land on top of an
        existing document, which is how a create asserts that it is one.

        The rejections are the read path's: a 401 means Home Assistant has to
        reauthenticate, and a rules denial is a decision, not a hiccup.
        """
        payload = await self._firestore_request(
            session,
            "POST",
            f"{FIRESTORE_URL}:commit",
            json_body=commit_body(
                commit_write(document_path, record, merge=merge, exists=exists)
            ),
        )
        if not isinstance(payload, dict):
            raise BabyDaybookApiError(f"{document_path}: the commit response was not an object")
        for result in payload.get("writeResults") or []:
            # A commit answers 200 with a per-write status, so a refusal that is
            # not an HTTP error still has to be raised rather than returned as a
            # successful write.
            status = result.get("status") if isinstance(result, dict) else None
            if isinstance(status, dict) and status.get("code"):
                raise BabyDaybookApiError(
                    f"{document_path}: the write was refused: "
                    f"{status.get('message') or status['code']}",
                    code=str(status["code"]),
                )
        return payload

    async def async_list_collection(
        self,
        session: BabyDaybookSession,
        path: str,
        *,
        page_size: int = QUERY_PAGE_SIZE,
    ) -> list[dict[str, Any]]:
        """List a collection, following page tokens."""
        documents: list[dict[str, Any]] = []
        page_token: str | None = None
        while True:
            params: dict[str, Any] = {"pageSize": page_size}
            if page_token:
                params["pageToken"] = page_token
            payload = await self._firestore_request(
                session, "GET", self._collection_url(path), params=params
            )
            if not isinstance(payload, dict):
                # A page that cannot be read is not an empty page. Returning what
                # was accumulated would look like a complete listing, and the
                # caller reads an omission from a complete listing as a removal.
                raise BabyDaybookApiError(f"{path}: the listing response was not a page")
            for document in payload.get("documents", []) or []:
                decoded = decode_document(document)
                if decoded is not None:
                    documents.append(decoded)
            page_token = payload.get("nextPageToken")
            if not page_token:
                break
        return documents

    async def async_run_query(
        self, session: BabyDaybookSession, parent_path: str, structured_query: Mapping[str, Any]
    ) -> list[dict[str, Any]]:
        """Run a ``documents:runQuery`` against a document parent path."""
        payload = await self._firestore_request(
            session,
            "POST",
            f"{self._collection_url(parent_path)}:runQuery",
            json_body=dict(structured_query),
        )
        if not isinstance(payload, list):
            # An unreadable query is not an empty answer either: the caller reads
            # an empty result as "nothing in this range is left", which is how a
            # malformed response would delete a baby's held activities.
            raise BabyDaybookApiError(f"{parent_path}: the query response was not a result set")
        documents: list[dict[str, Any]] = []
        for row in payload:
            if not isinstance(row, dict) or "document" not in row:
                continue
            decoded = decode_document(row["document"])
            if decoded is not None:
                documents.append(decoded)
        return documents

    # ------------------------------------------------------------------
    # domain helpers
    # ------------------------------------------------------------------
    async def async_get_baby(self, session: BabyDaybookSession, baby_uid: str) -> dict[str, Any] | None:
        """One baby's profile, or None when it is gone from the account."""
        document = await self.async_get_document(session, f"babyData/{baby_document_id(baby_uid)}")
        if document is None:
            return None
        data = document.get("data") or {}
        if _truthy(data.get("deleted")):
            return None
        return baby_profile(document["id"], data)

    async def async_list_baby_uids(self, session: BabyDaybookSession) -> list[str]:
        """The uids of every baby this account created or accepted an invite for.

        Membership only: no profile is read here, so the caller decides which
        profiles a poll actually needs.
        """
        created, accepted = await asyncio.gather(
            self.async_list_collection(session, f"userData/{session.user_id}/createdBabies"),
            self.async_list_collection(session, f"userData/{session.user_id}/acceptedInvites"),
        )
        uids: list[str] = []
        for document in [*created, *accepted]:
            data = document.get("data") or {}
            if _truthy(data.get("deleted")):
                continue
            # A link document is named ``babyUid_<uid>`` and normally carries no
            # ``babyUid`` field of its own, so the uid has to come off the
            # document id — left prefixed it matches no saved selection, and the
            # account reads as having none of its babies any more.
            uid = baby_uid_from_document_id(data.get("babyUid") or document.get("id") or "")
            if uid and uid not in uids:
                uids.append(uid)
        return uids

    async def async_list_babies(self, session: BabyDaybookSession) -> list[dict[str, Any]]:
        """Every baby this account created or accepted an invite for."""
        uids = await self.async_list_baby_uids(session)
        babies = await asyncio.gather(*(self.async_get_baby(session, uid) for uid in uids))
        return [profile for profile in babies if profile is not None]

    async def async_list_actions(self, session: BabyDaybookSession, baby_uid: str) -> list[dict[str, Any]]:
        """Every logged record of one baby, oldest first.

        A plain listing, not a query: ``dailyActions`` has no usable index on
        ``startMillis`` any more — the backend refuses to filter or sort on it
        (``400 ... requires a COLLECTION_DESC index``) — while listing a
        collection needs no index at all. The coordinator does this once per
        baby, at setup, and follows ``svt`` from then on.
        """
        parent = f"babyData/{baby_document_id(baby_uid)}"
        documents = await self.async_list_collection(session, f"{parent}/{COLLECTION_ACTIONS}")
        rows = [document["data"] for document in documents]
        # Sorted through the same coercion the coordinator sorts held rows by:
        # Firestore integers arrive as strings on some rows, and a key that mixes
        # the two raises TypeError — which is not a read failure to any handler
        # here, so the poll would repeat this listing for ever.
        rows.sort(key=lambda row: coerce_int(row.get("startMillis"), 0))
        return rows

    async def async_list_actions_changed_since(
        self,
        session: BabyDaybookSession,
        baby_uid: str,
        since: datetime | None = None,
        *,
        position: ActionPosition | None = None,
        limit: int = QUERY_PAGE_SIZE,
    ) -> ActionPage:
        """Rows written after ``since``, or after ``position``, oldest write first.

        ``svt`` is the server timestamp of a row's last write and the only field
        the backend indexes here, which is what makes it usable as a sync cursor: an
        edit, a correction and a soft delete all bump it, so those reach Home
        Assistant instead of staying invisible behind a newer-than-the-newest-
        startMillis query.

        A time anchor is only for the start of a walk — nothing newer than ``since``
        is asked for. Once there is a row to stand on, the walk continues from that
        row's position and drops the time filter entirely: with the filter, every
        row that shares the anchor's timestamp comes back on every single poll for
        as long as nothing newer is written (a bulk rewrite stamps thousands of rows
        within seconds), and the cursor can never move past them.

        The whole result is paged through here. One page is not enough: a page can
        be filled entirely with rows the caller already holds. A caller that stopped
        at the first page would neither advance its cursor nor see the rows behind
        them, and would get that same page for ever until the next daily listing.
        The next page is asked for with a cursor on the last row read — a cursor
        that skips documents by position (``offset``) is billed a read for every
        document it skips — ordered by ``svt`` and then by the document name, so two
        rows that share a write time cannot straddle a page boundary.
        """
        parent = f"babyData/{baby_document_id(baby_uid)}"
        rows: list[dict[str, Any]] = []
        query_position = position
        read_position = position
        # The loop is bounded, so a poll cannot spin on a backend that keeps
        # answering with full pages: 40 pages is 12,000 rows, more than the whole
        # collection of any account this was measured against (~4,400). Reaching
        # it is not an error — what was read stands, and the position returned with
        # it is what the next poll carries on from.
        for _ in range(MAX_INCREMENT_PAGES):
            query = (
                position_query(
                    COLLECTION_ACTIONS,
                    order_by=("svt", "__name__"),
                    start_after=_cursor_values(query_position),
                    limit=limit,
                )
                if query_position is not None
                else field_filter_query(
                    COLLECTION_ACTIONS,
                    "svt",
                    "GREATER_THAN",
                    since,
                    order_by=("svt", "__name__"),
                    direction="ASCENDING",
                    limit=limit,
                )
            )
            page = await self.async_run_query(session, parent, query)
            rows.extend(row["data"] for row in page)
            if page:
                # The place to carry on from is the last row actually read, never
                # the filter that started the walk: a read that ends on an empty
                # page must not hand the caller back where it began.
                last = _position_of(page[-1])
                if last is not None:
                    read_position = last
            # A page that is not full is the end of the result: with a limit set,
            # matching fewer documents is the only way this says "nothing left".
            if len(page) < limit:
                return ActionPage(rows, read_position)
            query_position = _position_of(page[-1])
            if query_position is None:
                # A row with no readable write time or path cannot order the next
                # page, and the row after it is not worth guessing at: what was read
                # is returned with the position it reached, and the next poll asks
                # again from there.
                _LOGGER.debug(
                    "Baby Daybook: the increment for %s has no position to page on",
                    baby_uid,
                )
                return ActionPage(rows, read_position, exhausted=False)
        _LOGGER.debug(
            "Baby Daybook: the increment for %s did not reach the end of the result",
            baby_uid,
        )
        return ActionPage(rows, read_position, exhausted=False)

    async def async_list_growth(self, session: BabyDaybookSession, baby_uid: str) -> list[dict[str, Any]]:
        """Growth measurements, newest first.

        Growth is a small collection, so this is a plain listing rather than a
        query: an ``orderBy dateMillis`` filter would need a composite index the
        app never created.
        """
        parent = f"babyData/{baby_document_id(baby_uid)}"
        documents = await self.async_list_collection(session, f"{parent}/{COLLECTION_GROWTH}")
        rows = [document["data"] for document in documents]
        # Coerced for the same reason the log is: a date that arrives as a string
        # would raise out of the listing rather than sort.
        rows.sort(key=lambda row: coerce_int(row.get("dateMillis"), 0), reverse=True)
        return rows


def _position_of(row: Mapping[str, Any]) -> ActionPosition | None:
    """Where ``row`` stands in the ``(svt, __name__)`` order, or ``None``.

    ``None`` when the row carries no readable write time or no path: there is
    nothing to order a next page by, and a page built on a guess is worse than
    not asking for one.
    """
    stamp = (row.get("data") or {}).get("svt")
    path = row.get("path")
    if not isinstance(stamp, datetime) or not path:
        return None
    return ActionPosition(svt=stamp, path=str(path))


def _cursor_values(position: ActionPosition) -> list[dict[str, Any]]:
    """The encoded ``startAt`` values for a position: its ``svt`` and its document."""
    return [
        encode_value(position.svt),
        {"referenceValue": f"{DOCUMENT_ROOT}/{position.path}"},
    ]


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes"}
    return False


# A denial and a throttle can both arrive as 403: Firestore says
# ``PERMISSION_DENIED``/``FORBIDDEN`` for the first and ``rateLimitExceeded`` /
# ``quotaExceeded`` for the second. Only the first is final.
_DENIAL_CODES = {"PERMISSIONDENIED", "FORBIDDEN", "UNAUTHENTICATED"}


def _is_denial_code(code: Any) -> bool:
    if not code:
        return False
    return str(code).upper().replace("_", "").replace("-", "") in _DENIAL_CODES


def _auth_message(err: BabyDaybookApiError) -> str:
    text = str(err).upper()
    if "EMAIL_NOT_FOUND" in text:
        return "No Baby Daybook account exists for that email address"
    if "INVALID_PASSWORD" in text or "INVALID_LOGIN_CREDENTIALS" in text:
        # The usual cause is not a typo: an account created with Google, Facebook
        # or Apple sign-in has no password at all, so the sign-in is refused until
        # one is set — which the app offers as "e-mail me a link to set a password".
        return (
            "Incorrect email or password. An account that signs in with Google, "
            "Facebook or Apple has no password yet — set one from the app's sign-in "
            'screen ("e-mail me a link to set a password") and use it here.'
        )
    if "TOO_MANY_ATTEMPTS_TRY_LATER" in text:
        return "Too many sign-in attempts; try again later"
    if "USER_DISABLED" in text:
        return "This Baby Daybook account has been disabled"
    return str(err)


def account_email_redacted(email: str) -> str:
    """``noam@example.com`` -> ``n***@example.com`` (for diagnostics)."""
    if "@" not in email:
        return "***"
    local, _, domain = email.partition("@")
    head = local[:1] if local else ""
    return f"{head}***@{domain}"


__all__ = [
    "BabyDaybookApi",
    "BabyDaybookApiError",
    "BabyDaybookAuthError",
    "BabyDaybookConnectionError",
    "BabyDaybookError",
    "BabyDaybookPermissionError",
    "BabyDaybookSession",
    "account_email_redacted",
    "baby_document_id",
    "baby_uid_from_document_id",
]
