"""Multiple physical nodes share one Gateway without sharing identity or telemetry state."""

import json
import queue
import sys
import threading

import pytest

from api.gateway import bridge as status_bridge
from tools import physical_gateway


def _manifest(number):
    return {"version": 1, "device_id": f"TEST-{number}", "room_id": number,
            "room_number": str(200 + number), "radio_address": number,
            "enrollment_id": number, "http_key": f"key-{number}-" + "a" * 48,
            "database_identity": {"database": "development"},
            "agent_sha256": "f" * 64}


def _write_manifests(directory, count):
    for number in range(1, count + 1):
        path = directory / f"physical-gateway-TEST-{number}.json"
        path.write_text(json.dumps(_manifest(number)), encoding="utf-8")


@pytest.mark.parametrize("count", [2, 5])
def test_manifest_directory_loads_distinct_devices(count, tmp_path):
    _write_manifests(tmp_path, count)
    loaded = physical_gateway._load_manifests(manifest_dir=tmp_path)
    assert len(loaded) == count
    assert {item["device_id"] for item in loaded} == {
        f"TEST-{number}" for number in range(1, count + 1)}
    assert physical_gateway._load_manifests(
        manifest=tmp_path / "physical-gateway-TEST-1.json") == loaded[:1]


@pytest.mark.parametrize("field", ["device_id", "room_id", "room_number",
                                   "radio_address", "enrollment_id", "http_key"])
def test_manifest_directory_rejects_conflicts(field, tmp_path):
    first, second = _manifest(1), _manifest(2)
    second[field] = first[field]
    (tmp_path / "physical-gateway-ONE.json").write_text(json.dumps(first), encoding="utf-8")
    (tmp_path / "physical-gateway-TWO.json").write_text(json.dumps(second), encoding="utf-8")
    with pytest.raises(ValueError, match=f"Conflicting Gateway manifests: {field}"):
        physical_gateway._load_manifests(manifest_dir=tmp_path)


def test_manifest_directory_rejects_wrong_backend_and_excess_devices(tmp_path):
    _write_manifests(tmp_path, 2)
    second_path = tmp_path / "physical-gateway-TEST-2.json"
    second = json.loads(second_path.read_text(encoding="utf-8"))
    second["database_identity"] = {"database": "other"}
    second_path.write_text(json.dumps(second), encoding="utf-8")
    with pytest.raises(ValueError, match="different backends"):
        physical_gateway._load_manifests(manifest_dir=tmp_path)
    second_path.write_text(json.dumps(_manifest(2)), encoding="utf-8")
    _write_manifests(tmp_path, 6)
    with pytest.raises(ValueError, match="one to five"):
        physical_gateway._load_manifests(manifest_dir=tmp_path)


def test_manifest_directory_rejects_empty_and_symlink(tmp_path):
    with pytest.raises(ValueError, match="one to five"):
        physical_gateway._load_manifests(manifest_dir=tmp_path)
    actual = tmp_path / "physical-gateway-TEST-1.json"
    actual.write_text(json.dumps(_manifest(1)), encoding="utf-8")
    link = tmp_path / "physical-gateway-LINK.json"
    try:
        link.symlink_to(actual)
    except OSError:
        pytest.skip("Symlink creation is unavailable")
    with pytest.raises(ValueError, match="unavailable"):
        physical_gateway._load_manifests(manifest_dir=tmp_path)


def test_physical_launcher_uses_one_serial_transport_and_all_devices(monkeypatch, tmp_path):
    _write_manifests(tmp_path, 2)
    opened = []
    observed = []

    class Transport:
        def close(self):
            pass

    class Runtime:
        def __init__(self, **kwargs):
            observed.append(kwargs)
            self.stop_event = threading.Event()
            self.stop_event.set()

        def start(self):
            return self

        def stop(self):
            pass

    def open_gateway(port, *, controlled):
        opened.append((port, controlled))
        return Transport()

    monkeypatch.setattr(physical_gateway, "_backend_health", lambda _item: {})
    monkeypatch.setattr(physical_gateway, "_administrator_session", lambda: object())
    monkeypatch.setattr(physical_gateway, "_check_active", lambda _session, _item: None)
    monkeypatch.setattr(physical_gateway, "_open_gateway", open_gateway)
    monkeypatch.setattr(physical_gateway, "EmergencyBridge", Runtime)
    monkeypatch.setattr(sys, "argv", ["physical_gateway", "--manifest-dir",
                                  str(tmp_path), "--port", "TEST-PORT", "--run"])
    physical_gateway.main()
    assert opened == [("TEST-PORT", False)]
    assert [(item.device_id, item.device_key, item.radio_address)
            for item in observed[0]["devices"]] == [
                (f"TEST-{number}", _manifest(number)["http_key"], number)
                for number in (1, 2)]
    assert {room: value["device_id"] for room, value in status_bridge.DEVICES.items()} == {
        "201": "TEST-1", "202": "TEST-2"}


def test_status_workers_keep_slow_room_independent_and_preserve_states(monkeypatch):
    mapping = {str(200 + number): {"room_id": number, "device_id": f"TEST-{number}",
                                   "device_key": f"key-{number}"} for number in range(1, 6)}
    monkeypatch.setattr(status_bridge, "DEVICES", mapping)
    monkeypatch.setattr(status_bridge, "last_assistance_status", {})
    monkeypatch.setattr(status_bridge, "last_occupancy_status", {})
    blocked = threading.Event()
    released = threading.Event()
    calls = queue.Queue()

    def heartbeat(device_id, key):
        calls.put(("heartbeat", device_id, key))
        if device_id == "TEST-1":
            blocked.set()
            released.wait(timeout=2)
        return True

    monkeypatch.setattr(status_bridge, "send_heartbeat", heartbeat)
    monkeypatch.setattr(status_bridge, "send_occupancy", lambda room, device, value, key:
                        calls.put(("occupancy", device, key)) or True)
    monkeypatch.setattr(status_bridge, "send_assistance", lambda room, device, key:
                        calls.put(("assistance", device, key)) or True)
    dispatcher = physical_gateway.PhysicalStatusDispatcher(mapping, status_bridge.process_message)
    dispatcher.start()
    try:
        dispatcher.handle("RX|STATUS|201|OCCUPIED|REQUESTED|0")
        assert blocked.wait(timeout=1)
        dispatcher.handle("RX|STATUS|202|AVAILABLE|REQUESTED|0")
        assert calls.get(timeout=1) == ("heartbeat", "TEST-1", "key-1")
        assert calls.get(timeout=1) == ("heartbeat", "TEST-2", "key-2")
        assert calls.get(timeout=1) == ("occupancy", "TEST-2", "key-2")
        assert calls.get(timeout=1) == ("assistance", "TEST-2", "key-2")
    finally:
        released.set()
        dispatcher.stop()
