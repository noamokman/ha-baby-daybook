"""Firestore REST (typed JSON) encoding and decoding.

Firestore's REST API wraps every value in a tagged object::

    {"integerValue": "1735900000000"}   # note: integers come back as STRINGS
    {"booleanValue": true}
    {"timestampValue": "2026-12-26T10:00:00Z"}
    {"mapValue": {"fields": {...}}}
    {"arrayValue": {"values": [...]}}

``decode_value``/``decode_fields`` turn those into plain Python values, which is
what the rest of the integration works with. ``encode_value`` is only used to
build query filters (the write path is a later phase).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from .const import DOCUMENT_ROOT

__all__ = [
    "ACTIVITY_FLAG_FIELDS",
    "BABY_FLAG_FIELDS",
    "commit_body",
    "commit_write",
    "decode_baby",
    "decode_document",
    "decode_fields",
    "decode_value",
    "encode_fields",
    "encode_value",
    "field_filter_query",
    "native_flag",
    "native_flags",
]

# The app stores these booleans as 0/1 integers (it calls them "native flags").
BABY_FLAG_FIELDS = ("isPremature", "convertUnits", "sleepPredictionEnabled")
ACTIVITY_FLAG_FIELDS = ("inProgress", "pee", "poo", "hairWash")


def native_flag(value: Any) -> bool:
    """The app's 0/1 flag -> bool, tolerating real booleans and numeric strings."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes"}
    return bool(value)


def decode_baby(data: dict[str, Any]) -> dict[str, Any]:
    """A baby profile with its ``0``/``1`` flags normalised to booleans.

    Mirrors the SDK's ``decodeBaby``: ``isPremature`` (and friends) come back
    from Firestore as ``integerValue``, and the age maths must not read ``0`` as
    a truthy "premature" flag.
    """
    decoded = dict(data)
    for field in BABY_FLAG_FIELDS:
        if field in decoded:
            decoded[field] = native_flag(decoded[field])
    if "birthdayMillis" in decoded:
        decoded["birthdayMillis"] = _as_int(decoded["birthdayMillis"])
    if "expectedBirthdayMillis" in decoded:
        decoded["expectedBirthdayMillis"] = _as_int(decoded["expectedBirthdayMillis"])
    if "sleepPredictionNapCount" in decoded:
        decoded["sleepPredictionNapCount"] = _as_int(decoded["sleepPredictionNapCount"])
    return decoded


def _as_int(value: Any) -> Any:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return value



def decode_value(value: Any) -> Any:
    """Decode one Firestore typed value."""
    if not isinstance(value, dict):
        return value
    if "nullValue" in value:
        return None
    if "stringValue" in value:
        return value["stringValue"]
    if "booleanValue" in value:
        return value["booleanValue"]
    if "integerValue" in value:
        # Firestore sends integers as strings to preserve 64-bit precision.
        return int(value["integerValue"])
    if "doubleValue" in value:
        return float(value["doubleValue"])
    if "timestampValue" in value:
        return _parse_timestamp(str(value["timestampValue"]))
    if "referenceValue" in value:
        return value["referenceValue"]
    if "geoPointValue" in value:
        return value["geoPointValue"]
    if "bytesValue" in value:
        return value["bytesValue"]
    if "arrayValue" in value:
        return [decode_value(item) for item in value["arrayValue"].get("values", [])]
    if "mapValue" in value:
        return decode_fields(value["mapValue"].get("fields", {}))
    return None


def _parse_timestamp(raw: str) -> datetime | None:
    """``2026-12-26T10:00:00Z`` -> aware datetime (never raises)."""
    text = raw.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def decode_fields(fields: dict[str, Any] | None) -> dict[str, Any]:
    """Decode a Firestore ``fields`` map."""
    if not fields:
        return {}
    return {key: decode_value(value) for key, value in fields.items()}


def decode_document(document: dict[str, Any] | None) -> dict[str, Any] | None:
    """Decode a Firestore document into ``{id, path, create_time, update_time, data}``.

    Returns ``None`` for a missing document (a ``runQuery`` result carries an
    empty object when nothing matched).
    """
    if not document or "name" not in document:
        return None
    name = document["name"]
    path = name.split("/documents/")[-1]
    return {
        "id": path.split("/")[-1],
        "path": path,
        "create_time": _parse_timestamp(document.get("createTime", "")) if document.get("createTime") else None,
        "update_time": _parse_timestamp(document.get("updateTime", "")) if document.get("updateTime") else None,
        "data": decode_fields(document.get("fields")),
    }


def encode_value(value: Any) -> dict[str, Any]:
    """Encode a Python value for a query filter (mirror of ``decode_value``)."""
    if value is None:
        return {"nullValue": None}
    if isinstance(value, bool):
        return {"booleanValue": value}
    if isinstance(value, int):
        return {"integerValue": str(value)}
    if isinstance(value, float):
        return {"doubleValue": value}
    if isinstance(value, str):
        return {"stringValue": value}
    if isinstance(value, datetime):
        return {"timestampValue": value.astimezone(UTC).isoformat().replace("+00:00", "Z")}
    raise TypeError(f"Unsupported Firestore query value: {type(value)!r}")


def native_flags(record: Mapping[str, Any]) -> dict[str, Any]:
    """The record with the flag fields as the app's native ``0``/``1``.

    The app's own client converts ``inProgress``, ``pee``, ``poo`` and
    ``hairWash`` between a boolean and the integer the document holds, on both
    the read and the write side — the same four fields ``native_flag`` decodes
    here. Applying it on the way out lets a record read ``in_progress: True`` in
    Python and still land as the ``1`` the phone expects.

    ``None`` is passed through untouched rather than read as false: it means "this
    write has no opinion about that field", and the omission filter that runs
    after this would otherwise never see it — turning a flag the caller did not
    mention into an explicit ``0`` that clears whatever is on the server.
    """
    def encoded(key: str, value: Any) -> Any:
        if value is None:
            return None  # "no opinion", for the omission filter to drop
        return int(bool(value)) if key in ACTIVITY_FLAG_FIELDS else value

    return {key: encoded(key, value) for key, value in record.items()}


def encode_fields(data: Mapping[str, Any]) -> dict[str, Any]:
    """Encode a record for a document's ``fields`` (mirror of ``decode_fields``).

    ``None`` is dropped rather than encoded as ``nullValue``: that is what the
    app's own client does with an unset field, and it keeps an update from
    naming a field it means to leave alone.
    """
    return {key: encode_value(value) for key, value in data.items() if value is not None}


def commit_write(
    document_path: str,
    record: Mapping[str, Any],
    *,
    merge: bool = True,
    exists: bool | None = None,
) -> dict[str, Any]:
    """One write for ``documents:commit``, shaped as the app itself writes.

    ``svt`` is never sent as a field: it is stamped with the server's own clock
    by the write itself (``REQUEST_TIME``). That field is what our entire read
    path follows, so a row written here re-enters our reads through the same door
    the phone's writes do — including on the live stream, within seconds.

    ``merge`` sends a field mask naming exactly the fields written, so a write
    here is last-writer-wins per field and leaves every field it does not name
    alone. ``exists`` is the only way to make a create fail instead of landing on
    top of an existing document; the app's own client leaves it unset, and a
    commit against a path with no document creates it.
    """
    fields = {
        key: value
        for key, value in native_flags(record).items()
        if key != "svt" and value is not None
    }
    write: dict[str, Any] = {
        "update": {
            "name": f"{DOCUMENT_ROOT}/{document_path}",
            "fields": encode_fields(fields),
        },
        "updateTransforms": [{"fieldPath": "svt", "setToServerValue": "REQUEST_TIME"}],
    }
    if merge:
        write["updateMask"] = {"fieldPaths": list(fields)}
    if exists is not None:
        write["currentDocument"] = {"exists": exists}
    return write


def commit_body(*writes: Mapping[str, Any]) -> dict[str, Any]:
    """The ``documents:commit`` request body for one or more writes."""
    return {"writes": list(writes)}


def field_filter_query(
    collection_id: str,
    field_path: str,
    op: str,
    value: Any,
    *,
    order_by: str | Sequence[str] | None = None,
    direction: str = "DESCENDING",
    limit: int | None = None,
    start_after: Sequence[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build the ``structuredQuery`` for ``documents:runQuery``.

    ``op`` is one of the Firestore operator names, e.g. ``GREATER_THAN``.
    ``order_by`` takes one field or several, which is how a query that pages by
    ``start_after`` keeps a total order at a page boundary: every Firestore index
    carries ``__name__`` as its last field, so naming it does not cost an index.
    ``start_after`` is the cursor, already encoded, because a cursor value that
    names a document is a ``referenceValue`` and not a string. It is sent as
    ``startAt`` with ``before: false``: the REST query has no ``startAfter``
    field, and an exclusive ``startAt`` is what the client libraries call
    ``start_after``.
    """
    return _query(
        collection_id,
        where={
            "fieldFilter": {
                "field": {"fieldPath": field_path},
                "op": op,
                "value": encode_value(value),
            }
        },
        order_by=order_by,
        direction=direction,
        limit=limit,
        start_after=start_after,
    )


def position_query(
    collection_id: str,
    *,
    order_by: str | Sequence[str],
    start_after: Sequence[dict[str, Any]],
    direction: str = "ASCENDING",
    limit: int | None = None,
) -> dict[str, Any]:
    """Build the ``structuredQuery`` that walks a collection from where it stopped.

    No ``where`` at all: the ordering plus the cursor is the whole query. That is
    the point — a filter on the field being ordered by is exactly what pins every
    row that shares the filter's value to every read for as long as nothing newer
    arrives, which is the cost of "everything after time T" and not of "everything
    after this row".
    """
    return _query(
        collection_id,
        where=None,
        order_by=order_by,
        direction=direction,
        limit=limit,
        start_after=start_after,
    )


def _query(
    collection_id: str,
    *,
    where: Mapping[str, Any] | None,
    order_by: str | Sequence[str] | None,
    direction: str,
    limit: int | None,
    start_after: Sequence[dict[str, Any]] | None,
) -> dict[str, Any]:
    """Assemble one ``structuredQuery`` from its parts."""
    query: dict[str, Any] = {"from": [{"collectionId": collection_id}]}
    if where is not None:
        query["where"] = where
    if order_by is not None:
        fields = [order_by] if isinstance(order_by, str) else list(order_by)
        query["orderBy"] = [
            {"field": {"fieldPath": field}, "direction": direction} for field in fields
        ]
    if start_after is not None:
        query["startAt"] = {"values": list(start_after), "before": False}
    if limit is not None:
        query["limit"] = limit
    return {"structuredQuery": query}
