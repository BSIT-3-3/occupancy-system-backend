"""Bounded JSON-safe transport encoding for authenticated EM1 frames."""

import base64
import binascii

from services.emergency_protocol.constants import MAX_FRAME_SIZE, MIN_FRAME_SIZE
from services.errors import InvalidReferenceError


def frame_to_base64(frame: bytes) -> str:
    if not isinstance(frame, bytes) or not MIN_FRAME_SIZE <= len(frame) <= MAX_FRAME_SIZE:
        raise InvalidReferenceError("Invalid EM1 frame size")
    return base64.b64encode(frame).decode("ascii")


def frame_from_base64(encoded: str) -> bytes:
    if not isinstance(encoded, str) or not 1 <= len(encoded) <= 136:
        raise InvalidReferenceError("Invalid EM1 frame encoding")
    try:
        ascii_data = encoded.encode("ascii")
        frame = base64.b64decode(ascii_data, validate=True)
    except (UnicodeError, binascii.Error) as error:
        raise InvalidReferenceError("Invalid EM1 frame encoding") from error
    if (base64.b64encode(frame) != ascii_data
            or not MIN_FRAME_SIZE <= len(frame) <= MAX_FRAME_SIZE):
        raise InvalidReferenceError("Invalid EM1 frame encoding")
    return frame
