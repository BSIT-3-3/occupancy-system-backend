"""Local physical setup contracts and hot Gateway discovery without hardware."""

import hashlib
import hmac
import json
import sys
import threading

import pytest
from test_device_provisioning_api import _device, _enable, _proof

from api.gateway import bridge as status_bridge
from services.device import physical_onboarding
from services.device.physical_usb import require_install_ack
from tools import physical_gateway


def test_local_usb_routes_are_admin_gated_and_do_not_return_secrets(
        app, client, unauthenticated_client, monkeypatch):
    path = "/devices/TEST-NODE/physical-usb-install"
    assert unauthenticated_client.get("/devices/physical-usb-ports").status_code == 401
    assert client.get("/devices/physical-usb-ports").status_code == 503
    app.config.update(DEVICE_PROVISIONING_API_ENABLED=True,
                      EM1_PHYSICAL_TEST_PREP_ENABLED=True)
    monkeypatch.setattr("api.device_management.physical_onboarding_routes._database_identity",
                        lambda: {"database": "isolated"})
    monkeypatch.setattr(physical_onboarding, "available_ports",
                        lambda: [{"port": "COM20", "description": "USB serial"}])
    monkeypatch.setattr(physical_onboarding, "install",
                        lambda device_id, port, *, actor_id: {
                            "device_id": device_id, "radio_verified": True,
                            "gateway_configuration_ready": True})
    assert client.get("/devices/physical-usb-ports",
                      environ_overrides={"REMOTE_ADDR": "192.0.2.8"}).status_code == 403
    ports = client.get("/devices/physical-usb-ports")
    assert ports.status_code == 200 and ports.json["ports"][0]["port"] == "COM20"
    assert client.post(path, json={"port": "COM20", "secret": "no"}).status_code == 400
    installed = client.post(path, json={"port": "COM20"})
    assert installed.status_code == 200 and installed.json["radio_verified"] is True
    assert "key" not in str(installed.json).lower()


@pytest.mark.parametrize("firmware_reply,expected_code", [
    (b"EM1I|CONFIG_WRITE_FAILED", "CONFIG_WRITE_FAILED"),
    (b"EM1I|STATE_WRITE_FAILED", "STATE_WRITE_FAILED"),
    (b"EM1I|RECOVERY_REQUIRED", "RECOVERY_REQUIRED"),
    (b"untrusted-secret-serial-data", "NO_VALID_REPLY"),
])
def test_desktop_usb_route_preserves_only_safe_firmware_reasons(
        app, client, monkeypatch, firmware_reply, expected_code):
    app.config.update(DEVICE_PROVISIONING_API_ENABLED=True,
                      EM1_PHYSICAL_TEST_PREP_ENABLED=True)
    monkeypatch.setattr("api.device_management.physical_onboarding_routes._database_identity",
                        lambda: {"database": "isolated"})

    def reject(_device_id, _port, *, actor_id):
        require_install_ack(firmware_reply)

    monkeypatch.setattr(physical_onboarding, "install", reject)
    response = client.post("/devices/TEST-NODE/physical-usb-install",
                           json={"port": "COM22"})
    assert response.status_code == 409
    assert expected_code in response.json["error"]
    assert "untrusted-secret-serial-data" not in str(response.json)

    monkeypatch.setattr(physical_onboarding, "install",
                        lambda *_args, **_kwargs: (_ for _ in ()).throw(
                            RuntimeError("private material")))
    generic = client.post("/devices/TEST-NODE/physical-usb-install",
                          json={"port": "COM22"})
    assert generic.status_code == 409
    assert "private material" not in str(generic.json)


def test_remote_usb_material_requires_separate_gate_and_loopback(
        app, client, unauthenticated_client, monkeypatch):
    path = "/devices/TEST-NODE/physical-remote-usb-material"
    app.config.update(DEVICE_PROVISIONING_API_ENABLED=True,
                      EM1_PHYSICAL_TEST_PREP_ENABLED=True,
                      EM1_REMOTE_USB_PROVISIONING_ENABLED=False)
    monkeypatch.setattr("api.device_management.physical_onboarding_routes._database_identity",
                        lambda: {"database": "isolated"})
    assert unauthenticated_client.post(path, json={}).status_code == 401
    assert client.post(path, json={}).status_code == 503
    app.config["EM1_REMOTE_USB_PROVISIONING_ENABLED"] = True
    assert client.post(path, json={}, environ_overrides={
        "REMOTE_ADDR": "192.0.2.8"}).status_code == 403
    assert client.post(path, json={"unexpected": True}).status_code == 400
    monkeypatch.setattr(physical_onboarding, "remote_usb_material",
                        lambda device_id, *, actor_id: {"device_id": device_id,
                            "radio_key_hex": "a" * 64})
    response = client.post(path, json={})
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"


def test_remote_usb_material_matches_staged_enrollment_without_logging_keys(
        app, client, tmp_path, monkeypatch):
    _device(app, "REMOTE-USB-1")
    _enable(app, tmp_path)
    app.config.update(EM1_PHYSICAL_TEST_PREP_ENABLED=True,
                      EM1_REMOTE_USB_PROVISIONING_ENABLED=True,
                      EM1_DEV_AGENT_SECRET="a" * 64)
    monkeypatch.setattr("api.device_management.physical_onboarding_routes._database_identity",
                        lambda: {"database": "isolated", "port": 5432})
    monkeypatch.setattr(physical_onboarding, "_database_identity",
                        lambda: {"database": "isolated", "port": 5432})
    started = client.post("/devices/REMOTE-USB-1/enrollments",
        json={"device_kind": "PHYSICAL"},
        headers={"Idempotency-Key": "remote-usb-test"})
    assert started.status_code == 200
    path = "/devices/REMOTE-USB-1/physical-remote-usb-material"
    result = client.post(path, json={})
    assert result.status_code == 200
    assert result.json["enrollment_id"] == started.json["enrollment_id"]
    assert len(result.json["radio_key_hex"]) == 64
    assert len(result.json["http_key"]) >= 40
    assert result.headers["Cache-Control"] == "no-store"
    with app.app_context():
        from database.extensions import db
        from database.models.activity_log import ActivityLog
        logs = db.session.query(ActivityLog).filter_by(
            event_type="DEVICE_REMOTE_USB_MATERIAL_ACCESSED").all()
        assert len(logs) == 1
        assert result.json["radio_key_hex"] not in str(logs[0].details)
        assert result.json["http_key"] not in str(logs[0].details)


def test_staged_device_install_creates_private_manifest_only_after_radio_proof(
        app, client, tmp_path, monkeypatch):
    _device(app, "LOCAL-USB-1")
    _enable(app, tmp_path)
    app.config.update(EM1_PHYSICAL_TEST_PREP_ENABLED=True,
                      PHYSICAL_GATEWAY_MANIFEST_DIR=str(tmp_path / "manifests"),
                      EM1_DEV_AGENT_SECRET="a" * 64)
    monkeypatch.setattr("api.device_management.physical_onboarding_routes._database_identity",
                        lambda: {"database": "isolated", "port": 5432})
    monkeypatch.setattr(physical_onboarding, "_database_identity",
                        lambda: {"database": "isolated", "port": 5432})
    monkeypatch.setattr(physical_onboarding, "available_ports",
                        lambda: [{"port": "COM20", "description": "USB serial"}])
    started = client.post("/devices/LOCAL-USB-1/enrollments",
        json={"device_kind": "PHYSICAL"},
        headers={"Idempotency-Key": "local-usb-test"})
    assert started.status_code == 200 and started.json["stage"] == "STAGED"
    enrollment_id = started.json["enrollment_id"]

    def simulated_usb(_port, details):
        from services.device import provisioning
        provisioning.issue_configuration(enrollment_id, actor_id=details["actor_id"],
            reference="test-usb", secret_store=details["store"])

    monkeypatch.setattr(physical_onboarding, "_install_on_usb", simulated_usb)
    path = "/devices/LOCAL-USB-1/physical-usb-install"
    missing_proof = client.post(path, json={"port": "COM20"})
    assert missing_proof.status_code == 409
    assert not (tmp_path / "manifests").exists()
    _proof(client, app, "LOCAL-USB-1", enrollment_id, "RADIO")
    installed = client.post(path, json={"port": "COM20"})
    assert installed.status_code == 200 and installed.json["radio_verified"] is True
    manifests = list((tmp_path / "manifests").glob("physical-gateway-*.json"))
    assert len(manifests) == 1
    assert manifests[0].name == "physical-gateway-LOCAL-USB-1.json"
    assert physical_gateway._load_manifest(manifests[0])["device_id"] == "LOCAL-USB-1"
    assert client.post(path, json={"port": "COM20"}).status_code == 200
    assert len(list((tmp_path / "manifests").glob("*.json"))) == 1
    _proof(client, app, "LOCAL-USB-1", enrollment_id, "HTTP")
    activated = client.post(f"/devices/LOCAL-USB-1/enrollments/{enrollment_id}/activate",
                            json={})
    assert activated.status_code == 200
    connection_path = "/devices/LOCAL-USB-1/physical-connection"
    before = client.get(connection_path)
    assert before.status_code == 200
    assert before.json["manifest_ready"] is True
    assert before.json["gateway_reporting"] is False
    assert before.json["device_status"] == "UNKNOWN"
    assert client.post("/devices/physical-gateway/presence",
                       json={"device_ids": ["LOCAL-USB-1"]}).status_code == 200
    after = client.get(connection_path)
    assert after.json["gateway_loaded"] is True
    assert after.json["device_status"] == "UNKNOWN"
    with app.app_context():
        app.extensions["physical_gateway_presence"]["at"] = -1
    assert client.get(connection_path).json["gateway_reporting"] is False
    assert client.post("/devices/LOCAL-USB-1/physical-gateway/ensure",
                       json={}).status_code == 200
    assert len(list((tmp_path / "manifests").glob("*.json"))) == 1
    original_manifest = json.loads(manifests[0].read_text(encoding="utf-8"))
    manifests[0].unlink()
    assert client.get(connection_path).json["manifest_ready"] is False
    restored = client.post("/devices/LOCAL-USB-1/physical-gateway/ensure", json={})
    assert restored.status_code == 200 and restored.json["manifest_ready"] is True
    assert json.loads(manifests[0].read_text(encoding="utf-8")) == original_manifest


def test_manifest_retry_is_idempotent_and_conflict_safe(tmp_path):
    expected = {"version": 1, "device_id": "TEST-1", "room_id": 1,
        "room_number": "201", "radio_address": 1, "enrollment_id": 2,
        "http_key": "a" * 48, "database_identity": {"database": "test"},
        "agent_sha256": "f" * 64}
    path = tmp_path / "physical-gateway-test.json"
    assert physical_onboarding._matching_manifest(path, expected) is False
    path.write_text(json.dumps(expected), encoding="utf-8")
    assert physical_onboarding._matching_manifest(path, expected) is True
    changed = dict(expected, enrollment_id=3)
    from services.errors import ConflictError
    try:
        physical_onboarding._matching_manifest(path, changed)
    except ConflictError:
        pass
    else:
        raise AssertionError("A conflicting manifest must never be overwritten")


def test_existing_hashed_manifest_is_preserved_while_new_names_are_readable(app, tmp_path):
    app.config["PHYSICAL_GATEWAY_MANIFEST_DIR"] = str(tmp_path)
    with app.app_context():
        hashed = tmp_path / ("physical-gateway-" +
            hashlib.sha256(b"DEV011").hexdigest()[:32] + ".json")
        hashed.write_text("{}", encoding="utf-8")
        assert physical_onboarding.manifest_path("DEV011") == hashed
        assert physical_onboarding.manifest_path("DEV012").name == \
            "physical-gateway-DEV012.json"


def test_usb_install_rejects_wrong_identity_and_retries_without_rewriting(monkeypatch):
    from services.device import provisioning_verification
    from services.errors import ConflictError

    class Serial:
        def __init__(self):
            self.writes = []

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def write(self, data):
            self.writes.append(data)

        def readline(self):
            if self.writes[-1].startswith(b"EM1I"):
                return b"EM1I|OK\n"
            challenge_nonce = self.writes[-1][-32:]
            body = (b"DEV-PROV-RADIO-v1\0TEST-1\0"
                    + (2).to_bytes(8, "big") + challenge_nonce)
            proof = hmac.new(b"a" * 32, body, hashlib.sha256).hexdigest()
            return ("EM1P|" + proof + "\n").encode("ascii")

    serials = []
    def open_port(_port):
        serial = Serial()
        serials.append(serial)
        return serial

    monkeypatch.setattr(physical_onboarding, "_serial_port", open_port)
    identities = iter([{"device_id": "OTHER", "room_number": "201",
                        "address": 1, "state": "IDLE", "generation": 1,
                        "key_ids": [1, 0]}])
    monkeypatch.setattr(physical_onboarding, "_query", lambda _node: next(identities))
    details = {"actor_id": 1, "device_id": "TEST-1", "enrollment_id": 2,
               "room_number": "201", "address": 1, "key_id": 1,
               "radio_key": b"a" * 32, "stage": "STAGED",
               "radio_verified": False, "store": object()}
    with pytest.raises(ConflictError, match="different identity"):
        physical_onboarding._install_on_usb("COM20", details)
    assert serials[0].writes == []

    identities = iter([{"device_id": "TEST-1", "room_number": "201",
                        "address": 1, "state": "IDLE", "generation": 1,
                        "key_ids": [1, 0]}] * 2)
    monkeypatch.setattr(physical_onboarding, "_query", lambda _node: next(identities))
    issued, verified = [], []
    monkeypatch.setattr(physical_onboarding.provisioning, "issue_configuration",
                        lambda *args, **kwargs: issued.append(args))
    monkeypatch.setattr(provisioning_verification, "create_challenge",
                        lambda *_args, **_kwargs: {
                            "challenge_id": "challenge", "nonce_hex": "b" * 64})
    monkeypatch.setattr(provisioning_verification, "verify_proof",
                        lambda *_args, **_kwargs: verified.append(True) or {"verified": True})
    physical_onboarding._install_on_usb("COM20", details)
    assert len(issued) == 1 and verified == [True]
    assert all(not value.startswith(b"EM1I") for serial in serials[1:]
               for value in serial.writes)


def test_gateway_discovers_staged_then_activated_node_without_restart(monkeypatch):
    manifest = {"version": 1, "device_id": "TEST-1", "room_id": 1,
        "room_number": "201", "radio_address": 1, "enrollment_id": 2,
        "http_key": "a" * 48, "database_identity": {"database": "test"},
        "agent_sha256": "f" * 64}
    health = {"database_identity": manifest["database_identity"],
              "agent_sha256": manifest["agent_sha256"]}
    stage = {"value": "CONFIGURATION_ISSUED", "http": False}
    verified = []

    def status(_session, _manifest):
        return {"device_kind": "PHYSICAL", "enrollment": {"enrollment_id": 2},
                "enrollment_stage": stage["value"],
                "verification": {"radio": True, "http": stage["http"]}}

    monkeypatch.setattr(physical_gateway, "_provisioning_status", status)
    monkeypatch.setattr(physical_gateway, "_verify_http",
                        lambda _session, _manifest: (verified.append(True), stage.update(http=True)))
    monkeypatch.setattr(physical_gateway, "_check_active", lambda _session, _manifest: None)
    monkeypatch.setattr(status_bridge, "DEVICES", {})

    class Runtime:
        def __init__(self):
            self.devices = {}
            self.lock = threading.RLock()

        def refresh_devices(self, devices):
            self.devices = {item.device_id: item for item in devices}

    class Dispatcher:
        def __init__(self):
            self.rooms = []

        def add_room(self, room):
            self.rooms.append(room)

    runtime, dispatcher = Runtime(), Dispatcher()
    assert physical_gateway._discover([manifest], object(), health, runtime, dispatcher) == []
    assert verified == [True] and not runtime.devices
    stage["value"] = "ACTIVE"
    assert physical_gateway._discover([manifest], object(), health, runtime, dispatcher) == ["TEST-1"]
    assert physical_gateway._discover([manifest], object(), health, runtime, dispatcher) == []
    assert list(runtime.devices) == ["TEST-1"] and dispatcher.rooms == ["201"]
    assert status_bridge.DEVICES["201"]["device_id"] == "TEST-1"
    changed = dict(manifest, http_key="b" * 48)
    deferred = set()
    assert physical_gateway._discover([changed], object(), health, runtime,
                                      dispatcher, deferred) == []
    assert deferred == {"TEST-1"}
    assert runtime.devices["TEST-1"].device_key == manifest["http_key"]


def test_gateway_starts_empty_and_adds_a_room_worker(tmp_path):
    assert physical_gateway._load_manifests(manifest_dir=tmp_path / "missing",
                                            allow_empty=True) == []
    received = []
    signal = threading.Event()
    dispatcher = physical_gateway.PhysicalStatusDispatcher({},
        lambda message: (received.append(message), signal.set()))
    dispatcher.start()
    try:
        dispatcher.add_room("201")
        dispatcher.handle("RX|STATUS|201|AVAILABLE|NONE|0")
        assert signal.wait(timeout=1)
        assert received == ["RX|STATUS|201|AVAILABLE|NONE|0"]
    finally:
        dispatcher.stop()


def test_gateway_administrator_session_refreshes_without_storing_password(monkeypatch):
    class Response:
        status_code = 200

        def json(self):
            return {"access_token": "new-access", "refresh_token": "new-refresh",
                    "access_token_expires_in": 900}

    class Session:
        def __init__(self):
            self.headers = {"Authorization": "Bearer old-access"}
            self._gateway_refresh_token = "old-refresh"
            self._gateway_refresh_at = 0
            self.sent = []

        def post(self, url, headers, timeout):
            self.sent.append((url, headers["Authorization"], timeout))
            return Response()

    session = Session()
    physical_gateway._refresh_administrator_session(session)
    assert session.sent == [("http://127.0.0.1:5000/api/auth/refresh",
                             "Bearer old-refresh", 8)]
    assert session.headers["Authorization"] == "Bearer new-access"
    assert session._gateway_refresh_token == "new-refresh"


def test_gateway_reopens_shared_serial_after_disconnect(monkeypatch, tmp_path):
    manifest = {"version": 1, "device_id": "TEST-1", "room_id": 1,
        "room_number": "201", "radio_address": 1, "enrollment_id": 1,
        "http_key": "a" * 48, "database_identity": {"database": "test"},
        "agent_sha256": "f" * 64}
    (tmp_path / "physical-gateway-TEST-1.json").write_text(
        json.dumps(manifest), encoding="utf-8")
    opens, sleeps = [], []

    class Transport:
        def close(self):
            pass

    class Runtime:
        def __init__(self, **_kwargs):
            self.stop_event = threading.Event()
            self.stop_event.set()  # The serial reader reported a disconnect.

        def start(self):
            return self

        def stop(self):
            pass

    def open_gateway(port, *, controlled):
        opens.append((port, controlled))
        return Transport()

    def pause(_seconds):
        sleeps.append(True)
        if len(sleeps) == 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(physical_gateway, "SerialDuplexTransport", Transport)
    monkeypatch.setattr(physical_gateway, "_backend_health", lambda _manifest: {})
    monkeypatch.setattr(physical_gateway, "_administrator_session", lambda: object())
    monkeypatch.setattr(physical_gateway, "_check_active", lambda *_args: None)
    monkeypatch.setattr(physical_gateway, "_open_gateway", open_gateway)
    monkeypatch.setattr(physical_gateway, "EmergencyBridge", Runtime)
    monkeypatch.setattr(physical_gateway.time, "sleep", pause)
    monkeypatch.setattr(sys, "argv", ["physical_gateway", "--manifest-dir",
        str(tmp_path), "--port", "COM19", "--run"])
    with pytest.raises(KeyboardInterrupt):
        physical_gateway.main()
    assert opens == [("COM19", False), ("COM19", False)]


def test_gateway_presence_reports_only_loaded_device_ids():
    sent = []

    class Response:
        status_code = 200

    class Session:
        def post(self, url, json, timeout):
            sent.append((url, json, timeout))
            return Response()

    class Runtime:
        def __init__(self):
            self.lock = threading.RLock()
            self.devices = {"DEV010": object(), "DEV009": object()}

    assert physical_gateway._report_presence(Session(), Runtime()) is True
    assert sent == [("http://127.0.0.1:5000/devices/physical-gateway/presence",
                     {"device_ids": ["DEV009", "DEV010"]}, 3)]
