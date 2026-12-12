"""Pure EM1 serial envelope codec; no bridge or serial port integration."""

import base64
import binascii
import re
from dataclasses import dataclass

from .constants import MAX_COMMAND_ID, MAX_FRAME_SIZE, MAX_SERIAL_LINE, MIN_FRAME_SIZE
from .frames import FrameError, parse_unverified_frame


class SerialEnvelopeError(ValueError):
    """Malformed or oversized EM1 serial envelope."""


_HEX_ID = re.compile(rb"[0-9a-f]{16}\Z")
_ERROR_CODE = re.compile(rb"[A-Z][A-Z0-9_]{0,31}\Z")
_BASE64 = re.compile(rb"[A-Za-z0-9+/]+={0,2}\Z")


@dataclass(frozen=True)
class SerialEnvelope:
    kind: str
    frame: bytes | None = None
    command_id: int | None = None
    error_code: str | None = None


def _command_id(value: int) -> bytes:
    if type(value) is not int or not 1 <= value <= MAX_COMMAND_ID:
        raise SerialEnvelopeError("Invalid command ID")
    return f"{value:016x}".encode("ascii")


def _line(value: bytes) -> bytes:
    if len(value) > MAX_SERIAL_LINE:
        raise SerialEnvelopeError("EM1 serial line exceeds limit")
    return value


def encode_frame_envelope(kind: str, frame: bytes) -> bytes:
    if kind not in ("TX", "RX") or not isinstance(frame, bytes):
        raise SerialEnvelopeError("Invalid EM1 frame envelope")
    if not MIN_FRAME_SIZE <= len(frame) <= MAX_FRAME_SIZE:
        raise SerialEnvelopeError("Invalid EM1 frame size")
    try:
        parse_unverified_frame(frame)
    except FrameError as error:
        raise SerialEnvelopeError("Invalid embedded EM1 frame") from error
    return _line(kind.encode("ascii") + b"|EM1|" + base64.b64encode(frame))


def encode_tx_done(command_id: int) -> bytes:
    return _line(b"TX_DONE|" + _command_id(command_id))


def encode_tx_error(command_id: int, error_code: str) -> bytes:
    if not isinstance(error_code, str):
        raise SerialEnvelopeError("Invalid TX_ERROR code")
    try:
        code = error_code.encode("ascii")
    except UnicodeError as error:
        raise SerialEnvelopeError("Invalid TX_ERROR code") from error
    if not _ERROR_CODE.fullmatch(code):
        raise SerialEnvelopeError("Invalid TX_ERROR code")
    return _line(b"TX_ERROR|" + _command_id(command_id) + b"|" + code)


def parse_serial_envelope(line: bytes) -> SerialEnvelope:
    if not isinstance(line, bytes):
        raise SerialEnvelopeError("EM1 serial line must be bytes")
    if line.endswith(b"\r\n"):
        line = line[:-2]
    elif line.endswith(b"\n"):
        line = line[:-1]
    if not line or len(line) > MAX_SERIAL_LINE or b"\r" in line or b"\n" in line:
        raise SerialEnvelopeError("Invalid EM1 serial line")
    parts = line.split(b"|")
    if len(parts) == 3 and parts[0] in (b"TX", b"RX") and parts[1] == b"EM1":
        encoded = parts[2]
        if not _BASE64.fullmatch(encoded) or len(encoded) % 4:
            raise SerialEnvelopeError("Invalid EM1 Base64")
        try:
            frame = base64.b64decode(encoded, validate=True)
        except binascii.Error as error:
            raise SerialEnvelopeError("Invalid EM1 Base64") from error
        if base64.b64encode(frame) != encoded or not MIN_FRAME_SIZE <= len(frame) <= MAX_FRAME_SIZE:
            raise SerialEnvelopeError("Invalid EM1 frame encoding")
        try:
            parse_unverified_frame(frame)
        except FrameError as error:
            raise SerialEnvelopeError("Invalid embedded EM1 frame") from error
        return SerialEnvelope(kind=parts[0].decode("ascii"), frame=frame)
    if len(parts) in (2, 3) and parts[0] in (b"TX_DONE", b"TX_ERROR"):
        if (parts[0] == b"TX_DONE" and len(parts) != 2
                or parts[0] == b"TX_ERROR" and len(parts) != 3):
            raise SerialEnvelopeError("Invalid TX result envelope")
        if not _HEX_ID.fullmatch(parts[1]):
            raise SerialEnvelopeError("Invalid command ID encoding")
        command_id = int(parts[1], 16)
        _command_id(command_id)
        if parts[0] == b"TX_DONE":
            return SerialEnvelope(kind="TX_DONE", command_id=command_id)
        if not _ERROR_CODE.fullmatch(parts[2]):
            raise SerialEnvelopeError("Invalid TX_ERROR code")
        return SerialEnvelope(kind="TX_ERROR", command_id=command_id,
                              error_code=parts[2].decode("ascii"))
    raise SerialEnvelopeError("Unknown EM1 serial envelope")
