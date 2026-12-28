"""The Firestore typed-JSON decoder."""

from __future__ import annotations

from datetime import UTC, datetime

from custom_components.baby_daybook.firestore import (
    decode_baby,
    decode_document,
    decode_value,
    encode_value,
    field_filter_query,
)

from .conftest import load_fixture


def test_decode_scalar_types():
    assert decode_value({"nullValue": None}) is None
    assert decode_value({"stringValue": "hi"}) == "hi"
    assert decode_value({"booleanValue": True}) is True
    # integers come back as STRINGS and must not stay strings
    assert decode_value({"integerValue": "1754262000000"}) == 1754262000000
    assert decode_value({"doubleValue": 8.5}) == 8.5


def test_decode_large_integer_keeps_precision():
    assert decode_value({"integerValue": "9007199254740993"}) == 9007199254740993


def test_decode_timestamp_and_nested():
    decoded = decode_value({"timestampValue": "2025-08-04T10:15:30Z"})
    assert decoded == datetime(2025, 8, 4, 10, 15, 30, tzinfo=UTC)
    assert decode_value({"arrayValue": {"values": [{"integerValue": "1"}]}}) == [1]
    assert decode_value({"mapValue": {"fields": {"a": {"booleanValue": False}}}}) == {"a": False}


def test_decode_baby_document_fixture():
    document = load_fixture("firestore_typed_json.json")["baby_document"]
    decoded = decode_document(document)

    assert decoded is not None
    assert decoded["id"] == "babyUid_adam0001"
    assert decoded["path"] == "babyData/babyUid_adam0001"
    data = decoded["data"]
    assert data["uid"] == "adam0001"
    assert data["birthdayMillis"] == 1754262000000
    assert data["isPremature"] == 0  # raw decode keeps what Firestore sent
    assert data["settings"] == {"unitSystem": "metric", "alarmsEnabled": True}
    assert data["tags"] == ["premature", "twins"]
    assert data["note"] is None
    assert decoded["update_time"].year == 2026


def test_decode_baby_normalises_native_flags():
    document = load_fixture("firestore_typed_json.json")["baby_document"]
    data = decode_baby(decode_document(document)["data"])

    assert data["isPremature"] is False
    assert data["convertUnits"] is False
    assert data["sleepPredictionEnabled"] is True
    # And the millis stay integers, not strings.
    assert data["birthdayMillis"] == 1754262000000
    assert data["sleepPredictionNapCount"] == 1


def test_decode_baby_treats_one_as_true():
    assert decode_baby({"isPremature": 1})["isPremature"] is True
    assert decode_baby({"isPremature": "1"})["isPremature"] is True
    assert decode_baby({"isPremature": True})["isPremature"] is True
    assert decode_baby({"isPremature": 0})["isPremature"] is False


def test_decode_missing_document_is_none():
    assert decode_document(None) is None
    assert decode_document({}) is None
    # runQuery returns a bare readTime row when nothing matched
    assert decode_document({"readTime": "2026-12-26T10:00:00Z"}) is None


def test_encode_value_round_trips_query_filters():
    assert encode_value(1000) == {"integerValue": "1000"}
    assert encode_value(False) == {"booleanValue": False}
    assert encode_value("ml") == {"stringValue": "ml"}


def test_field_filter_query_shape():
    query = field_filter_query(
        "activities", "startMillis", "GREATER_THAN", 1234, order_by="startMillis", limit=50
    )
    structured = query["structuredQuery"]
    assert structured["from"] == [{"collectionId": "activities"}]
    assert structured["where"]["fieldFilter"]["op"] == "GREATER_THAN"
    assert structured["where"]["fieldFilter"]["value"] == {"integerValue": "1234"}
    assert structured["orderBy"] == [{"field": {"fieldPath": "startMillis"}, "direction": "DESCENDING"}]
    assert structured["limit"] == 50
