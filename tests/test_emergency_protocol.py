"""EM1 wire tests only; stateful replay and physical radio need later phases."""

import base64
from dataclasses import replace

import pytest

from services.emergency_protocol.authentication import (
    AuthenticationError,
    authentication_tag,
    hmac_sha256,
)
from services.emergency_protocol.constants import AckResult, Opcode
from services.emergency_protocol.frames import (
    Frame,
    decode_authenticated_frame,
    encode_authenticated_frame,
    parse_unverified_frame,
)
from services.emergency_protocol.serial import (
    SerialEnvelopeError,
    encode_frame_envelope,
    encode_tx_done,
    encode_tx_error,
    parse_serial_envelope,
)
from services.emergency_protocol.validation import (
    FrameError,
    decode_event_identity,
    encode_alert_message,
    encode_command_reference,
    encode_event_identity,
)

KEY = bytes(range(32))
TOKEN = bytes.fromhex("1011121314151617")
COMMAND_ID = 0x0102030405060708


class RadioKeys:
    def __init__(self, keys=None):
        self.keys = keys if keys is not None else {("node-1", 1): KEY}

    def get_key(self, device_id, key_id):
        return self.keys.get((device_id, key_id))


def make_frame(opcode=Opcode.ALERT, payload=b"Hi", **changes):
    fields = {"opcode": opcode, "key_id": 1, "radio_address": 0x1234,
              "command_id": COMMAND_ID, "freshness_token": TOKEN, "payload": payload}
    fields.update(changes)
    return Frame(**fields)


def encode(frame, provider=None):
    return encode_authenticated_frame(
        frame, device_id="node-1", expected_radio_address=0x1234,
        key_provider=provider or RadioKeys(),
    )


def decode(raw, provider=None):
    return decode_authenticated_frame(
        raw, device_id="node-1", expected_radio_address=0x1234,
        key_provider=provider or RadioKeys(),
    )


# Independently fixed bytes: header/payload assembled from the documented offsets;
# tags calculated from RFC 2104 HMAC-SHA-256, outside the protocol implementation.
GOLDEN = [
    (Opcode.CHALLENGE_REQ, "", "454d01010112340102030405060708101112131415161700029119092cf1f45575cd2e2a20ab39e8"),
    (Opcode.CHALLENGE, "1011121314151617", "454d0102011234010203040506070810111213141516170810111213141516179c91064ab4ea363cd6cc2657106630da"),
    (Opcode.ALERT, "4869", "454d0110011234010203040506070810111213141516170248698fddd0e49e57b9ab7f0d1cf62b2c44b3"),
    (Opcode.STOP, "0000000000000001", "454d0111011234010203040506070810111213141516170800000000000000012a7740edff0681b56c36472332b3d168"),
    (Opcode.ACK, "01", "454d01200112340102030405060708101112131415161701013c814bd701d6f07c325f4ba9b4dc1e78"),
    (Opcode.LOCAL_TERMINATED, "0000000100000002", "454d012101123401020304050607081011121314151617080000000100000002121356d1ef2ad336af9555b7d42643fe"),
    (Opcode.REPORT_RECEIPT, "0000000100000002", "454d012201123401020304050607081011121314151617080000000100000002d421ceb42d0294d706140dca322d591a"),
]


@pytest.mark.parametrize("opcode,payload_hex,expected_hex", GOLDEN)
def test_independent_golden_frames_and_round_trip(opcode, payload_hex, expected_hex):
    frame = make_frame(opcode, bytes.fromhex(payload_hex))
    wire = encode(frame)
    assert wire.hex() == expected_hex
    assert decode(bytes.fromhex(expected_hex)) == frame


def test_rfc_4231_hmac_sha256_and_tag_truncation():
    assert hmac_sha256(bytes.fromhex("0b" * 20), b"Hi There").hex() == (
        "b0344c61d8db38535ca8afceaf0bf12b881dc200c9833da726e9376c2e32cff7"
    )
    assert hmac_sha256(b"Jefe", b"what do ya want for nothing?").hex() == (
        "5bdcc146bf60754e6a042426089575c75a003f089d2739839dec58b964ec3843"
    )
    raw = bytes.fromhex(GOLDEN[2][2])
    assert authentication_tag(KEY, raw[:-16]) == raw[-16:]
    assert len(raw[-16:]) == 16


def test_big_endian_boundaries_and_positive_bigint():
    low = encode(make_frame(command_id=1))
    high = encode(make_frame(command_id=(1 << 63) - 1))
    assert low[5:7] == bytes.fromhex("1234")
    assert low[7:15] == bytes.fromhex("0000000000000001")
    assert high[7:15] == bytes.fromhex("7fffffffffffffff")
    for invalid in (0, -1, 1 << 63, True):
        with pytest.raises(FrameError):
            make_frame(command_id=invalid)
        with pytest.raises(FrameError):
            encode_command_reference(invalid)


def test_utf8_boundaries_and_strict_message_validation():
    assert len(encode(make_frame(payload="界".encode() * 20))) == 100
    assert encode_alert_message("界" * 20) == "界".encode() * 20
    for invalid in ("", "a" * 61, "界" * 21, "\ud800"):
        with pytest.raises(FrameError):
            encode_alert_message(invalid)
    for invalid in (b"", b"a" * 61, b"\xff", b"\xc0\xaf"):
        with pytest.raises(FrameError):
            make_frame(payload=invalid)


def test_opcode_payloads_and_event_identity():
    assert encode_command_reference(0x0102030405060708).hex() == "0102030405060708"
    assert encode_event_identity(0x01020304, 0x05060708).hex() == "0102030405060708"
    assert decode_event_identity(bytes.fromhex("0102030405060708")) == (
        0x01020304, 0x05060708,
    )
    assert {int(result) for result in AckResult} == {1, 2, 3, 4}
    invalid = [
        (Opcode.CHALLENGE_REQ, b"x"), (Opcode.CHALLENGE, b"short"),
        (Opcode.ALERT, b""), (Opcode.STOP, bytes(8)),
        (Opcode.STOP, bytes.fromhex("8000000000000000")),
        (Opcode.ACK, b"\x00"), (Opcode.ACK, b"\x05"),
        (Opcode.LOCAL_TERMINATED, bytes(8)),
        (Opcode.REPORT_RECEIPT, bytes.fromhex("0000000100000000")),
    ]
    for opcode, payload in invalid:
        with pytest.raises(FrameError):
            make_frame(opcode, payload)


def test_invalid_fields_and_frame_lengths():
    valid = encode(make_frame())
    for bad in (
        valid[:1], valid[:-1], valid + b"x", valid + bytes(60),
        b"XX" + valid[2:], valid[:2] + b"\x02" + valid[3:],
        valid[:3] + b"\xff" + valid[4:],
        valid[:23] + b"\x03" + valid[24:],
        valid[:23] + b"\x01" + valid[24:],
        valid[:4] + b"\x00" + valid[5:],
        valid[:5] + b"\x00\x00" + valid[7:],
        valid[:7] + bytes(8) + valid[15:],
        valid[:15] + bytes(8) + valid[23:],
    ):
        with pytest.raises(FrameError):
            parse_unverified_frame(bad)
    for field, invalid in (
        ("key_id", 0), ("key_id", 256),
        ("radio_address", 0), ("radio_address", 65535),
        ("freshness_token", bytes(8)), ("freshness_token", b"short"),
    ):
        with pytest.raises(FrameError):
            make_frame(**{field: invalid})


def test_authentication_binds_key_device_address_header_and_payload():
    valid = encode(make_frame())
    for offset in (3, 5, 7, 15, 24, len(valid) - 1):
        altered = bytearray(valid)
        altered[offset] ^= 1
        with pytest.raises((AuthenticationError, FrameError)):
            decode(bytes(altered))
    with pytest.raises(AuthenticationError):
        decode(valid, RadioKeys({("node-1", 1): b"z" * 32}))
    with pytest.raises(AuthenticationError):
        decode(valid, RadioKeys({("other-node", 1): KEY}))
    with pytest.raises(AuthenticationError):
        decode_authenticated_frame(valid, device_id="node-1",
                                   expected_radio_address=0x1235,
                                   key_provider=RadioKeys())
    with pytest.raises(AuthenticationError):
        encode_authenticated_frame(make_frame(), device_id="node-1",
                                   expected_radio_address=0x1235,
                                   key_provider=RadioKeys())
    with pytest.raises(AuthenticationError):
        decode(valid, RadioKeys({("node-1", 2): KEY}))
    historical = replace(make_frame(), key_id=2)
    provider = RadioKeys({("node-1", 1): KEY, ("node-1", 2): b"z" * 32})
    assert decode(encode(historical, provider), provider) == historical


def test_serial_envelopes_and_canonical_base64():
    wire = encode(make_frame())
    for kind in ("TX", "RX"):
        line = encode_frame_envelope(kind, wire)
        assert parse_serial_envelope(line).frame == wire
        assert parse_serial_envelope(line + b"\r\n").kind == kind
    assert encode_tx_done(COMMAND_ID) == b"TX_DONE|0102030405060708"
    assert parse_serial_envelope(encode_tx_done(COMMAND_ID)).command_id == COMMAND_ID
    assert parse_serial_envelope(encode_tx_error(COMMAND_ID, "RADIO_TIMEOUT")).error_code == (
        "RADIO_TIMEOUT"
    )
    malformed = [
        b"RX|STATUS|1|AVAILABLE", b"TX|EM1|", b"TX|EM1|!!!!",
        b"TX|EM1|YQ==", b"TX|EM1|YQ=", b"TX|EM1|YQ==|extra",
        b"TX_DONE|0000000000000000", b"TX_DONE|8000000000000000",
        b"TX_DONE|0102030405060708|extra", b"TX_DONE|010203040506070A",
        b"TX_ERROR|0102030405060708|bad code",
        b"TX_ERROR|0102030405060708|" + b"A" * 33,
        b"TX_ERROR|0102030405060708", b"RX|EM1|" + b"A" * 200,
        b"TX_DONE|0102030405060708\nmore",
    ]
    for line in malformed:
        with pytest.raises(SerialEnvelopeError):
            parse_serial_envelope(line)
    for invalid in (0, -1, 1 << 63):
        with pytest.raises(SerialEnvelopeError):
            encode_tx_done(invalid)
    with pytest.raises(SerialEnvelopeError):
        encode_tx_error(1, "ü")
    malformed_frame = b"XX" + wire[2:]
    with pytest.raises(SerialEnvelopeError):
        encode_frame_envelope("TX", malformed_frame)
    with pytest.raises(SerialEnvelopeError):
        parse_serial_envelope(b"RX|EM1|" + base64.b64encode(malformed_frame))
