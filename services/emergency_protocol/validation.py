"""EM1 field and opcode payload validation, independent of authentication."""

from .constants import MAX_ALERT_BYTES, MAX_COMMAND_ID, AckResult, Opcode


class FrameError(ValueError):
    """Malformed EM1 frame or payload."""


def require_positive(value: int, maximum: int, label: str) -> None:
    if type(value) is not int or not 1 <= value <= maximum:
        raise FrameError(f"Invalid {label}")


def require_freshness_token(value: bytes) -> None:
    if not isinstance(value, bytes) or len(value) != 8 or value == bytes(8):
        raise FrameError("Invalid freshness token")


def encode_alert_message(message: str) -> bytes:
    if not isinstance(message, str):
        raise FrameError("ALERT message must be text")
    try:
        payload = message.encode("utf-8", errors="strict")
    except UnicodeError as error:
        raise FrameError("Invalid ALERT Unicode") from error
    if not 1 <= len(payload) <= MAX_ALERT_BYTES:
        raise FrameError("ALERT message must contain 1–60 UTF-8 bytes")
    return payload


def encode_command_reference(command_id: int) -> bytes:
    require_positive(command_id, MAX_COMMAND_ID, "original ALERT command ID")
    return command_id.to_bytes(8, "big")


def encode_event_identity(boot_epoch: int, local_event_seq: int) -> bytes:
    require_positive(boot_epoch, (1 << 32) - 1, "boot epoch")
    require_positive(local_event_seq, (1 << 32) - 1, "local event sequence")
    return boot_epoch.to_bytes(4, "big") + local_event_seq.to_bytes(4, "big")


def decode_event_identity(payload: bytes) -> tuple[int, int]:
    if not isinstance(payload, bytes) or len(payload) != 8:
        raise FrameError("Invalid physical event identity")
    boot_epoch = int.from_bytes(payload[:4], "big")
    local_event_seq = int.from_bytes(payload[4:], "big")
    require_positive(boot_epoch, (1 << 32) - 1, "boot epoch")
    require_positive(local_event_seq, (1 << 32) - 1, "local event sequence")
    return boot_epoch, local_event_seq


def validate_payload(opcode: Opcode, payload: bytes) -> None:
    if not isinstance(payload, bytes):
        raise FrameError("Payload must be bytes")
    if opcode is Opcode.CHALLENGE_REQ:
        if payload:
            raise FrameError("CHALLENGE_REQ payload must be empty")
    elif opcode is Opcode.CHALLENGE:
        require_freshness_token(payload)
    elif opcode is Opcode.ALERT:
        if not 1 <= len(payload) <= MAX_ALERT_BYTES:
            raise FrameError("ALERT payload must contain 1–60 UTF-8 bytes")
        try:
            payload.decode("utf-8", errors="strict")
        except UnicodeError as error:
            raise FrameError("Malformed ALERT UTF-8") from error
    elif opcode is Opcode.STOP:
        if len(payload) != 8 or not 1 <= int.from_bytes(payload, "big") <= MAX_COMMAND_ID:
            raise FrameError("STOP requires a positive original ALERT command ID")
    elif opcode is Opcode.ACK:
        if len(payload) != 1:
            raise FrameError("ACK requires one result byte")
        try:
            AckResult(payload[0])
        except ValueError as error:
            raise FrameError("Unknown ACK result") from error
    elif opcode in (Opcode.LOCAL_TERMINATED, Opcode.REPORT_RECEIPT):
        decode_event_identity(payload)
    else:
        raise FrameError("Unknown opcode")
