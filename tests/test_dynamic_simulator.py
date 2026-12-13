"""Dynamic discovery and incremental simulator state on isolated fixtures."""

from api.gateway.em1_bridge import BridgeDevice, EmergencyBridge
from database.extensions import db
from database.models.room import Room
from database.models.room_device import RoomDevice
from node_simulator import NodeSimulator
from services.device.provisioning import (
    activate_enrollment,
    issue_configuration,
    start_enrollment,
)
from services.device.provisioning_secrets import DirectoryEnrollmentSecrets
from services.device.provisioning_verification import proof_for_testing
from simulation.dynamic import dynamic_simulator_bp
from simulation.emergency import SimulatedGateway, SimulatedNode


def test_bridge_refresh_adds_and_rotates_without_restarting_workers():
    bridge = EmergencyBridge(transport=SimulatedGateway([]), devices=[], api=None,
                             status_handler=lambda _: None, em1_enabled=True)
    first = BridgeDevice("D1", "credential-one", 10)
    bridge.refresh_devices([first])
    assert bridge.devices["D1"] == first
    replacement = BridgeDevice("D1", "credential-two", 10)
    bridge.refresh_devices([replacement, BridgeDevice("D2", "credential-three", 11)])
    assert bridge.devices["D1"].device_key == "credential-two"
    assert set(bridge.by_address) == {10, 11}
    try:
        bridge.refresh_devices([BridgeDevice("D1", "changed", 12)])
    except ValueError:
        pass
    else:
        raise AssertionError("Existing radio identity changed without rejection")
    assert bridge.devices["D1"].radio_address == 10
    bridge.refresh_devices([])
    assert not bridge.devices


def test_incremental_node_state_and_status_workers_survive_addition(tmp_path):
    original = SimulatedNode("D1", 10, 1, b"a" * 32, tmp_path / "node-one.json")
    original.state["tombstones"] = [123]
    original.state["commands"] = {"123": ["STOP", "000000000000007b"]}
    original._save()
    before_epoch = original.state["epoch"]
    original.install_key(2, b"b" * 32, active=True)
    assert original.get_key("D1", 1) == b"a" * 32
    assert original.get_key("D1", 2) == b"b" * 32
    gateway = SimulatedGateway([original])
    added = SimulatedNode("D2", 11, 1, b"c" * 32, tmp_path / "node-two.json")
    gateway.refresh_nodes([original, added])
    assert gateway.nodes[10] is original
    assert original.state["epoch"] == before_epoch
    status = NodeSimulator({}, lambda _: None, 30)
    try:
        assert status.add_node("101")
        assert status.add_node("102")
        assert status.transmission_state("101") == "RUNNING"
        assert status.remove_node("102")
        assert status.transmission_state("101") == "RUNNING"
    finally:
        status.stop_all()
    restored = SimulatedNode("D1", 10, 1, b"a" * 32, tmp_path / "node-one.json")
    restored.install_key(2, b"b" * 32, active=True)
    assert restored.state["epoch"] == before_epoch + 1
    assert restored.state["tombstones"] == [123]
    assert restored.state["commands"] == original.state["commands"]


def test_agent_discovery_and_proof_use_private_refs(app, tmp_path):
    store = DirectoryEnrollmentSecrets(tmp_path / "private")
    app.config.update(EM1_DEV_DYNAMIC_ACTIVE=True,
                      EM1_DEV_AGENT_SECRET="a" * 64,
                      EM1_DEV_SECRET_STORE=store)
    app.register_blueprint(dynamic_simulator_bp)
    with app.app_context():
        room = Room(room_number="101", room_name="Dynamic test",
                    occupancy_status="AVAILABLE", is_active=True)
        db.session.add(room)
        db.session.flush()
        db.session.add(RoomDevice(device_id="DYNAMIC-1", room_id=room.room_id,
                                  device_code="DYNAMIC-CODE", registration_status="PENDING"))
        db.session.commit()
        enrollment = start_enrollment("DYNAMIC-1", actor_id=app.config["TEST_ADMIN_ID"],
                                      idempotency_key="dynamic-one", device_kind="SIMULATED",
                                      secret_store=store)
        issue_configuration(enrollment["enrollment_id"], actor_id=app.config["TEST_ADMIN_ID"],
                            reference="simulator-configuration", secret_store=store)
    client = app.test_client()
    path = "/api/em1/development/devices"
    assert client.get(path).status_code == 401
    assert client.get(path, headers={"X-Simulator-Agent": "a" * 64},
                      environ_overrides={"REMOTE_ADDR": "192.0.2.1"}).status_code == 404
    response = client.get(path, headers={"X-Simulator-Agent": "a" * 64})
    assert response.status_code == 200
    item = response.json["devices"][0]
    assert item["active_enrollment_id"] is None
    secret_ref = item["versions"][0]["secret_ref"]
    material = store.get(secret_ref)
    assert material.http_key not in response.get_data(as_text=True)
    assert material.radio_key.hex() not in response.get_data(as_text=True)
    for purpose in ("HTTP", "RADIO"):
        challenge = client.post(
            f"/api/em1/development/enrollments/{enrollment['enrollment_id']}/challenges",
            json={"purpose": purpose}, headers={"X-Simulator-Agent": "a" * 64})
        assert challenge.status_code == 200
        body = {"challenge_id": challenge.json["challenge_id"],
                "nonce_hex": challenge.json["nonce_hex"],
                "proof_hex": proof_for_testing(material, device_id="DYNAMIC-1",
                    enrollment_id=enrollment["enrollment_id"], purpose=purpose,
                    nonce_hex=challenge.json["nonce_hex"])}
        assert client.post(
            f"/devices/DYNAMIC-1/enrollments/{enrollment['enrollment_id']}/proofs",
            json=body).status_code == 503  # API gate remains separate.
        from services.device.provisioning_verification import verify_proof

        with app.app_context():
            assert verify_proof("DYNAMIC-1", enrollment["enrollment_id"],
                                challenge.json["challenge_id"],
                                nonce_hex=body["nonce_hex"], proof_hex=body["proof_hex"],
                                verifier_id="isolated-simulator", secret_store=store)["verified"]
    with app.app_context():
        activate_enrollment(enrollment["enrollment_id"],
                            actor_id=app.config["TEST_ADMIN_ID"], secret_store=store)
    active = client.get(path, headers={"X-Simulator-Agent": "a" * 64}).json["devices"][0]
    assert active["active_enrollment_id"] == enrollment["enrollment_id"]
