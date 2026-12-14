"""USB configuration format and Gateway manifest gates without real hardware."""

import struct
import subprocess
import sys

import pytest

from services.device.physical_usb import (
    CONFIG_FORMAT,
    _query,
    build_config,
    crc16,
    require_install_ack,
)
from tools.physical_gateway import _load_manifest


def test_manual_cli_starts_in_fresh_interpreter_without_side_effects():
    result = subprocess.run(
        [sys.executable, "-m", "tools.provision_physical_node", "--help"],
        capture_output=True, text=True, timeout=15, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "--device-id" in result.stdout and "--manifest" in result.stdout


def test_backend_imports_in_fresh_interpreter_without_side_effects():
    result = subprocess.run(
        [sys.executable, "-c", ("from database import create_app; "
         "from api import register_blueprints; "
         "app = create_app(); register_blueprints(app); "
         "assert 'device_management' in app.blueprints; "
         "assert any(rule.rule == '/devices/<device_id>/physical-usb-install' "
         "for rule in app.url_map.iter_rules())")],
        capture_output=True, text=True, timeout=15, check=False,
    )
    assert result.returncode == 0, result.stderr


def test_usb_config_matches_packed_nano_layout():
    payload = build_config(generation=1, device_id="TEST-NODE", room_number="101",
                           address=327, key_id=4, radio_key=b"A" * 32)
    assert len(payload) == struct.calcsize(CONFIG_FORMAT) == 112
    assert payload[:4] == b"EM1C"
    assert payload[5:9] == b"\x01\x00\x00\x00"
    assert payload[9:11] == b"G\x01"
    assert payload[-2:] == struct.pack("<H", crc16(payload[:-2]))
    assert payload[11:32].rstrip(b"\0") == b"TEST-NODE"
    assert payload[32:44].rstrip(b"\0") == b"101"
    assert payload[44] == 4 and payload[77] == 0


def test_usb_config_rotation_and_invalid_inputs():
    payload = build_config(generation=2, device_id="TEST-NODE", room_number="101",
                           address=327, key_id=5, radio_key=b"B" * 32,
                           previous_key_id=4, previous_radio_key=b"A" * 32)
    assert payload[44] == 4 and payload[77] == 5
    with pytest.raises(ValueError):
        build_config(generation=1, device_id="TOO-LONG-IDENTITY-1234",
                     room_number="101", address=1, key_id=1, radio_key=b"A" * 32)


@pytest.mark.parametrize("status,reason", [
    (b"EM1I|INVALID", "INVALID"),
    (b"EM1I|CONFLICT", "CONFLICT"),
    (b"EM1I|RECOVERY_REQUIRED", "RECOVERY_REQUIRED"),
    (b"EM1I|WRITE_FAILED", "WRITE_FAILED"),
    (b"EM1I|CONFIG_WRITE_FAILED", "CONFIG_WRITE_FAILED"),
    (b"EM1I|STATE_WRITE_FAILED", "STATE_WRITE_FAILED"),
    (b"", "NO_VALID_REPLY"),
    (b"secret-material", "NO_VALID_REPLY"),
])
def test_usb_install_reports_only_known_firmware_codes(status, reason):
    with pytest.raises(RuntimeError, match=reason) as error:
        require_install_ack(status)
    assert b"secret-material".decode() not in str(error.value)
    assert "no backend issuance was recorded" in str(error.value)
    assert require_install_ack(b"EM1I|OK\r\n") is None


def test_gateway_manifest_rejects_radio_keys(tmp_path):
    import json
    payload = {"version": 1, "device_id": "A", "room_id": 1,
               "room_number": "101", "radio_address": 1, "enrollment_id": 1,
               "http_key": "a" * 48, "database_identity": {"database": "dev"},
               "agent_sha256": "f" * 64, "radio_key": "secret"}
    path = tmp_path / "gateway.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid private Gateway manifest"):
        _load_manifest(path)


def test_usb_identity_includes_room_and_never_returns_keys():
    class Node:
        def reset_input_buffer(self):
            pass

        def write(self, payload):
            assert payload == b"EM1Q"

        def readline(self):
            return b"EM1Q|TEST-NODE|101|327|2|4,5|IDLE\r\n"

    assert _query(Node()) == {"device_id": "TEST-NODE", "room_number": "101",
                               "address": 327, "generation": 2,
                               "key_ids": [4, 5], "state": "IDLE"}


def test_usb_identity_distinguishes_missing_and_old_firmware():
    class Node:
        def __init__(self, reply):
            self.reply = reply
            self.writes = 0

        def reset_input_buffer(self):
            pass

        def write(self, payload):
            assert payload == b"EM1Q"
            self.writes += 1

        def readline(self):
            return self.reply

    silent = Node(b"")
    with pytest.raises(RuntimeError, match="No EM1Q reply"):
        _query(silent)
    assert silent.writes == 2
    with pytest.raises(RuntimeError, match="format is incompatible"):
        _query(Node(b"EM1Q|DEV009|1|1|1,0|IDLE\n"))
