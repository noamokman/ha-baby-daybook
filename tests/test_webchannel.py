"""The WebChannel wire format: framing, encoding, and decoding."""

from __future__ import annotations

import codecs

import pytest

from custom_components.baby_daybook.webchannel import (
    WebChannelError,
    _decode_chunk,
    decode_frame,
    encode_forward_message,
    split_frames,
)


def test_split_frames_returns_whole_frames_and_keeps_a_partial() -> None:
    frames, rest = split_frames("3\nabc3\ndef")
    assert frames == ["abc", "def"]
    assert rest == ""


def test_split_frames_keeps_an_incomplete_frame_for_the_next_read() -> None:
    frames, rest = split_frames("5\nab")
    assert frames == []
    assert rest == "5\nab"


def test_split_frames_stops_on_a_header_that_is_not_a_number() -> None:
    # A non-numeric header cannot be trusted; its bytes (and everything after)
    # stay put rather than being consumed as a frame.
    frames, rest = split_frames("oops\nabc")
    assert frames == []
    assert rest == "oops\nabc"


def test_encode_forward_message_wraps_the_json_as_the_data_key() -> None:
    body = encode_forward_message({"database": "projects/p/databases/(default)"})
    assert body.startswith("count=1&ofs=0&req0___data__=")
    # The JSON is url-encoded; the safe set leaves the parentheses of
    # "(default)" readable, exactly as the browser SDK sends them.
    assert "%7B%22database%22%3A%22projects%2Fp%2Fdatabases%2F(default)%22%7D" in body


def test_decode_frame_reads_the_handshake_acknowledgement() -> None:
    session_id, payloads, array_id = decode_frame(
        '[[0,["c","SID-123","",8,15,30000]]]'
    )
    assert session_id == "SID-123"
    assert payloads == []
    assert array_id == 0


def test_decode_frame_ignores_a_noop_heartbeat() -> None:
    session_id, payloads, array_id = decode_frame('[[1,["noop"]]]')
    assert session_id is None
    assert payloads == []
    assert array_id == 1


def test_decode_frame_reads_a_direct_response_object() -> None:
    # A streaming call sends the response objects unwrapped: [[id, [{...}]]].
    session_id, payloads, array_id = decode_frame(
        '[[2,[{"targetChange":{"targetChangeType":"ADD"}}]]]'
    )
    assert session_id is None
    assert payloads == [{"targetChange": {"targetChangeType": "ADD"}}]
    assert array_id == 2


def test_decode_frame_reads_a_wrapped_data_payload() -> None:
    _session_id, payloads, array_id = decode_frame(
        '[[3,["d",{"__data__":"{\\"a\\":1}"}]]]'
    )
    assert payloads == [{"a": 1}]
    assert array_id == 3


def test_decode_frame_raises_when_the_server_stops_the_channel() -> None:
    with pytest.raises(WebChannelError):
        decode_frame('[[4,["stop"]]]')


def test_decode_chunk_turns_unreadable_bytes_into_a_webchannel_error() -> None:
    # An escaping UnicodeDecodeError comes back out of close() and ends the
    # consumer; a WebChannelError follows the stream's drop-and-retry path.
    decoder = codecs.getincrementaldecoder("utf-8")()
    with pytest.raises(WebChannelError):
        _decode_chunk(decoder, b"\xff\xfe")


def test_decode_chunk_carries_a_split_character_over() -> None:
    decoder = codecs.getincrementaldecoder("utf-8")()
    encoded = "é".encode()
    assert _decode_chunk(decoder, encoded[:1]) == ""
    assert _decode_chunk(decoder, encoded[1:]) == "é"


def test_split_frames_counts_characters_not_bytes() -> None:
    # The wire format declares a length in characters, so a multi-byte character
    # counts as one — which is why the decoder must never split one in half.
    message = "é"  # two bytes, one character
    frames, rest = split_frames(f"1\n{message}x")
    assert frames == [message]
    assert rest == "x"


def test_decode_frame_raises_on_an_unreadable_wrapped_payload() -> None:
    # A malformed __data__ must surface as a WebChannelError, not a JSONDecodeError
    # the backchannel loop does not catch (which would strand the consumer).
    with pytest.raises(WebChannelError):
        decode_frame('[[1,["d",{"__data__":"{not json"}]]]')


def test_decode_frame_rejects_a_frame_that_is_not_an_array() -> None:
    with pytest.raises(WebChannelError):
        decode_frame('{"not":"an array"}')
