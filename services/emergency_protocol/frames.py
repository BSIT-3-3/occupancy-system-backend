"""Pure EM1 frame encoding and decoding."""

from dataclasses import dataclass

from .authentication import (
    AuthenticationError,
    authentication_tag,
    verify_authentication_tag,
)
from .constants import (
    HEADER_SIZE,
    MAGIC,
    MAX_COMMAND_ID,
    MAX_FRAME_SIZE,
    MAX_KEY_ID,
    MAX_RADIO_ADDRESS,
    MIN_FRAME_SIZE,
    TAG_SIZE,
    VERSION,
    Opcode,
)
from .keys import RadioKeyProvider, load_radio_key
from .validation import (
    FrameError,
    require_freshness_token,
    require_positive,
    validate_payload,
)


@dataclass(frozen=True)
class Frame:
    opcode: Opcode
    key_id: int
    radio_address: int
    command_id: int
    freshness_token: bytes
    payload: bytes

    def __post_init__(self) -> None:
        if type(self.opcode) is not Opcode:
            raise FrameError("Unknown opcode")
        require_positive(self.key_id, MAX_KEY_ID, "radio key ID")
        require_positive(self.radio_address, MAX_RADIO_ADDRESS, "radio address")
        require_positive(self.command_id, MAX_COMMAND_ID, "command ID")
        require_freshness_token(self.freshness_token)
        validate_payload(self.opcode, self.payload)

    def header_and_payload(self) -> bytes:
        return b"".join((
            MAGIC, bytes((VERSION, self.opcode, self.key_id)),
            self.radio_address.to_bytes(2, "big"),
            self.command_id.to_bytes(8, "big"), self.freshness_token,
            bytes((len(self.payload),)), self.payload,
        ))


def parse_unverified_frame(raw: bytes) -> tuple[Frame, bytes]:
    """Return a structurally valid frame and tag; do not trust either yet."""
    if not isinstance(raw, bytes) or not MIN_FRAME_SIZE <= len(raw) <= MAX_FRAME_SIZE:
        raise FrameError("Invalid EM1 frame size")
    if raw[:2] != MAGIC:
        raise FrameError("Invalid EM1 magic")
    if raw[2] != VERSION:
        raise FrameError("Unsupported EM1 version")
    try:
        opcode = Opcode(raw[3])
    except ValueError as error:
        raise FrameError("Unknown opcode") from error
    length = raw[23]
    if len(raw) != HEADER_SIZE + length + TAG_SIZE:
        raise FrameError("EM1 payload length mismatch")
    frame = Frame(
        opcode=opcode, key_id=raw[4],
        radio_address=int.from_bytes(raw[5:7], "big"),
        command_id=int.from_bytes(raw[7:15], "big"),
        freshness_token=raw[15:23], payload=raw[24:-TAG_SIZE],
    )
    return frame, raw[-TAG_SIZE:]


def encode_authenticated_frame(
    frame: Frame, *, device_id: str, expected_radio_address: int,
    key_provider: RadioKeyProvider,
) -> bytes:
    if not isinstance(frame, Frame):
        raise FrameError("Frame is required")
    if frame.radio_address != expected_radio_address:
        raise AuthenticationError("Radio address does not match device")
    body = frame.header_and_payload()
    return body + authentication_tag(load_radio_key(key_provider, device_id, frame.key_id), body)


def decode_authenticated_frame(
    raw: bytes, *, device_id: str, expected_radio_address: int,
    key_provider: RadioKeyProvider,
) -> Frame:
    frame, tag = parse_unverified_frame(raw)
    if frame.radio_address != expected_radio_address:
        raise AuthenticationError("Radio address does not match device")
    verify_authentication_tag(
        load_radio_key(key_provider, device_id, frame.key_id), raw[:-TAG_SIZE], tag,
    )
    return frame
