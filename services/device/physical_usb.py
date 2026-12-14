"""Shared Nano USB configuration and private Gateway manifest operations.

This module has no CLI, Flask route, or simulation imports so both the manual
installer and Desktop onboarding service can use the same wire implementation.
"""

import json
import os
import struct
import time
from pathlib import Path

import serial

from services.device.provisioning_secrets import DirectoryEnrollmentSecrets

CONFIG_FORMAT = "<4sBIH21s12sB32sB32sH"
_INSTALL_FAILURES = {
    b"EM1I|INVALID": "INVALID: incomplete or invalid configuration frame",
    b"EM1I|CONFLICT": "CONFLICT: existing node identity, generation, or emergency state conflicts",
    b"EM1I|RECOVERY_REQUIRED":
        "RECOVERY_REQUIRED: EEPROM emergency state is not blank or generation is invalid",
    b"EM1I|WRITE_FAILED": "WRITE_FAILED: EEPROM verification failed",
    b"EM1I|CONFIG_WRITE_FAILED":
        "CONFIG_WRITE_FAILED: EEPROM configuration slot read-back differs from what was written",
    b"EM1I|STATE_WRITE_FAILED":
        "STATE_WRITE_FAILED: EEPROM emergency state slot read-back differs from what was written",
}


class UsbDiagnosticError(RuntimeError):
    """A fixed USB/firmware explanation safe for administrator-facing errors."""


class UsbInstallRejectedError(UsbDiagnosticError):
    """A firmware installation failure with a fixed, non-secret explanation."""

    def __init__(self, reason):
        super().__init__(f"Room Node rejected configuration: {reason}; no backend issuance was recorded")


def crc16(data):
    value = 0xFFFF
    for byte in data:
        value ^= byte << 8
        for _ in range(8):
            value = ((value << 1) ^ 0x1021) & 0xFFFF if value & 0x8000 else value << 1 & 0xFFFF
    return value


def _field(value, width):
    encoded = value.encode("ascii")
    if (not encoded or len(encoded) >= width or b"|" in encoded
            or not value.isprintable()):
        raise ValueError("Device ID or room number cannot fit the Nano configuration")
    return encoded.ljust(width, b"\x00")


def build_config(*, generation, device_id, room_number, address, key_id,
                 radio_key, previous_key_id=0, previous_radio_key=None):
    if not 1 <= generation <= 0xFFFFFFFF or not 1 <= address <= 65534 \
            or not 1 <= key_id <= 255 or len(radio_key) != 32:
        raise ValueError("Invalid physical configuration")
    if previous_key_id and (not 1 <= previous_key_id <= 255
                            or previous_key_id == key_id
                            or previous_radio_key is None or len(previous_radio_key) != 32):
        raise ValueError("Invalid prior radio key version")
    first_id, first_key = ((previous_key_id, previous_radio_key)
                           if previous_key_id else (key_id, radio_key))
    second_id, second_key = ((key_id, radio_key) if previous_key_id
                             else (0, bytes(32)))
    body = struct.pack(CONFIG_FORMAT, b"EM1C", 1, generation, address,
                       _field(device_id, 21), _field(room_number, 12),
                       first_id, first_key, second_id, second_key, 0)
    return body[:-2] + struct.pack("<H", crc16(body[:-2]))


def _query(node):
    node.reset_input_buffer()
    line = b""
    for _ in range(2):
        node.write(b"EM1Q")
        line = node.readline().strip()
        if line:
            break
    if not line:
        raise UsbDiagnosticError(
            "NO_IDENTITY_REPLY: No EM1Q reply at 9600 baud. Upload the current Room Node sketch "
            "and close other serial programs before retrying the same enrollment"
        )
    try:
        line = line.decode("ascii", errors="strict")
    except UnicodeError as error:
        raise UsbDiagnosticError("NON_ASCII_REPLY: Room Node USB reply is not ASCII at 9600 baud") from error
    if line == "EM1Q|UNPROVISIONED":
        return None
    parts = line.split("|")
    if len(parts) != 7 or parts[0] != "EM1Q" or parts[6] not in ("IDLE", "ACTIVE"):
        raise UsbDiagnosticError(
            "INCOMPATIBLE_IDENTITY: Room Node USB identity format is incompatible. Upload the current "
            "Room Node sketch before retrying the same enrollment"
        )
    try:
        address, generation = int(parts[3]), int(parts[4])
        key_ids = [int(item) for item in parts[5].split(",")]
    except ValueError as error:
        raise UsbDiagnosticError("INVALID_IDENTITY_VALUES: Room Node USB identity has invalid numeric fields") from error
    if len(key_ids) != 2:
        raise UsbDiagnosticError("INVALID_KEY_VERSION_REPLY: Room Node key-version response is invalid")
    return {"device_id": parts[1], "room_number": parts[2],
            "address": address, "generation": generation,
            "key_ids": key_ids, "state": parts[6]}


def _serial_port(port):
    try:
        connection = serial.Serial(port=port, baudrate=9600, timeout=3, write_timeout=3)
    except (serial.SerialException, OSError) as error:
        raise UsbDiagnosticError(
            "PORT_UNAVAILABLE: the selected USB port could not be opened. Close other serial programs and check the cable"
        ) from error
    time.sleep(2.5)  # A Nano normally resets when the USB serial port opens.
    return connection


def require_install_ack(reply):
    """Report only documented firmware status codes, never arbitrary serial data."""
    status = reply.strip()
    if status == b"EM1I|OK":
        return
    reason = _INSTALL_FAILURES.get(status)
    if reason is None:
        reason = "NO_VALID_REPLY: timeout, unexpected firmware response, or serial framing error"
    raise UsbInstallRejectedError(reason)


def _write_private_manifest(path, data):
    path = Path(path)
    if path.is_symlink() or path.exists() or path.parent.is_symlink():
        raise ValueError("Choose a new private manifest path; existing files are not overwritten")
    path = path.parent.resolve() / path.name
    private = DirectoryEnrollmentSecrets(path.parent)
    private.root.mkdir(parents=True, exist_ok=True)
    private._protect_directory()
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
                   "w", encoding="utf-8") as stream:
        json.dump(data, stream, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    return path
