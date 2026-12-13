"""Real backend, Bridge, duplex Gateway and node acceptance on disposable PostgreSQL."""

import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import pytest
from sqlalchemy.engine import make_url
from test_emergency_administration_postgres import app as app  # noqa: PLC0414
from test_emergency_bridge import LocalApi
from test_emergency_command_postgres import (
    migrated_postgres_app as migrated_postgres_app,  # noqa: PLC0414
)
from test_emergency_gateway_em1 import Clock

from api.gateway.em1_bridge import BridgeDevice, EmergencyBridge, GatewayHttpClient
from database.extensions import db, socketio
from database.models.emergency_broadcast import (
    EmergencyAcknowledgment,
    EmergencyBroadcastTarget,
    EmergencyCommand,
    EmergencyCommandAttempt,
    EmergencyRadioKeyVersion,
)
from database.models.room import Room
from database.models.room_device import RoomDevice
from realtime.event_names import EMERGENCY_LIFECYCLE_UPDATED
from services.emergency_command.publication import publish_em1
from services.emergency_protocol.constants import Opcode
from services.emergency_protocol.frames import parse_unverified_frame
from services.emergency_protocol.serial import (
    encode_frame_envelope,
    parse_serial_envelope,
)
from services.errors import ConflictError
from services.security.device_auth import hash_device_key
from simulation.emergency import SimulatedGateway, SimulatedNode


class Keys:
    def __init__(self, nodes):
        self.nodes = {node.device_id: node for node in nodes}

    def get_key(self, device_id, key_id):
        node = self.nodes.get(device_id)
        return node.get_key(device_id, key_id) if node else None


def until(check, seconds=5):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.01)
    assert check()


@pytest.fixture
def e2e(app, client, tmp_path):
    clock = Clock()
    nodes = [SimulatedNode(f"E2E-{i}", i, 1, bytes([i]) * 32,
                           tmp_path / f"node-{i}.json") for i in range(1, 6)]
    keys = Keys(nodes)
    app.config.update(EM1_SIMULATION_API_ENABLED=True, EM1_RADIO_KEY_PROVIDER=keys,
                      EM1_CLAIM_DERIVATION_KEY=b"C" * 32, EM1_CLOCK=clock)
    room_ids = []
    with app.app_context():
        for i, node in enumerate(nodes, 1):
            room = Room(room_number=f"E2E-{i}", room_name=f"Isolated room {i}",
                        occupancy_status="AVAILABLE", is_active=True)
            db.session.add(room)
            db.session.flush()
            room_ids.append(room.room_id)
            db.session.add(RoomDevice(device_id=node.device_id, room_id=room.room_id,
                device_code=f"E2E-CODE-{i}", registration_status="REGISTERED",
                radio_address=i, radio_key_id=1))
            db.session.flush()
            db.session.add(EmergencyRadioKeyVersion(device_id=node.device_id, key_id=1,
                                                     state="ACTIVE"))
            app.config["DEVICE_API_KEY_HASHES"][node.device_id] = hash_device_key(f"e2e-key-{i}")
        db.session.commit()
    api = LocalApi(app)
    gateway = SimulatedGateway(nodes)
    runtime = EmergencyBridge(transport=gateway,
        devices=[BridgeDevice(n.device_id, f"e2e-key-{i}", i) for i, n in enumerate(nodes, 1)],
        api=GatewayHttpClient("http://isolated.invalid", request=api.request),
        status_handler=lambda _: None, em1_enabled=True, poll_seconds=30,
        poll_jitter=0, clock=clock).start()
    yield app, client, nodes, room_ids, keys, gateway, runtime, api, clock
    runtime.stop()


def publish(e2e, rooms, key):
    app, _, _, _, provider, _, _, _, _ = e2e
    with app.app_context():
        row = publish_em1(message_text="Evacuate", target_room_ids=rooms,
            actor_id=app.config["TEST_ADMIN_ID"], idempotency_key=key, key_provider=provider)
        return row.broadcast_id, [t.target_id for t in row.targets]


def target_state(app, target_id):
    with app.app_context():
        db.session.expire_all()
        t = db.session.get(EmergencyBroadcastTarget, target_id)
        return t.delivery_status, t.reservation_state, t.final_outcome, t.termination_evidence


def command_state(app, target_id, kind):
    with app.app_context():
        command = db.session.query(EmergencyCommand).filter_by(
            target_id=target_id, kind=kind).one()
        return command.command_id, command.transmission_state, len(command.attempts)


def admin(client, broadcast_id, suffix, key):
    return client.post(f"/api/admin/em1/broadcasts/{broadcast_id}/{suffix}",
        json={"reason": "Acceptance test"}, headers={"Idempotency-Key": key})


def test_five_node_delivery_remote_stop_and_republication(e2e):
    app, client, nodes, rooms, _, _, runtime, _, _ = e2e
    bid, targets = publish(e2e, rooms[:3], "e2e-multi")
    duplicate_id, duplicate_targets = publish(e2e, rooms[:3], "e2e-multi")
    assert (duplicate_id, duplicate_targets) == (bid, targets)
    for i in range(3):
        runtime.poll_once(nodes[i].device_id)
    until(lambda: all(n.alarm for n in nodes[:3]))
    until(lambda: all(target_state(app, t)[0] == "ACKNOWLEDGED" for t in targets))
    assert not any(n.alarm for n in nodes[3:])
    with app.app_context(), pytest.raises(ConflictError):
        publish_em1(message_text="Conflict", target_room_ids=[rooms[0]],
            actor_id=app.config["TEST_ADMIN_ID"], idempotency_key="conflict", key_provider=Keys(nodes))
    other_id, other_targets = publish(e2e, [rooms[4]], "disjoint")
    runtime.poll_once(nodes[4].device_id)
    until(lambda: nodes[4].alarm)
    assert other_id != bid and target_state(app, other_targets[0])[1] == "UNRESOLVED"
    response = admin(client, bid, "resolve-all", "resolve-all")
    assert response.status_code == 200
    for node in nodes[:3]:
        runtime.poll_once(node.device_id)
    until(lambda: all(not n.alarm for n in nodes[:3]))
    until(lambda: all(target_state(app, t)[1] == "RELEASED" for t in targets))
    assert all(target_state(app, t)[2:] == ("RESOLVED", "STOP_ACK") for t in targets)
    newer, _ = publish(e2e, [rooms[0]], "new-after-stop")
    assert newer != bid


def test_assistance_button_cannot_terminate_and_cancel_paths(e2e):
    app, client, nodes, rooms, _, _, runtime, _, _ = e2e
    bid, targets = publish(e2e, [rooms[0]], "button")
    runtime.poll_once(nodes[0].device_id)
    until(lambda: nodes[0].alarm)
    assert nodes[0].press_button() == "REQUESTED"
    assert nodes[0].alarm
    assert target_state(app, targets[0])[1] == "UNRESOLVED"
    assert admin(client, bid, f"targets/{targets[0]}/resolve", "desktop-resolve").status_code == 200
    runtime.poll_once(nodes[0].device_id)
    until(lambda: target_state(app, targets[0])[1] == "RELEASED")
    assert target_state(app, targets[0])[2:] == ("RESOLVED", "STOP_ACK")
    assert client.get(f"/api/admin/em1/broadcasts/{bid}").status_code == 200
    pending_id, pending_targets = publish(e2e, [rooms[1]], "never-sent")
    cancelled = admin(client, pending_id, f"targets/{pending_targets[0]}/cancel", "cancel-before")
    assert cancelled.status_code == 200
    assert target_state(app, pending_targets[0])[2:] == ("CANCELLED", "NEVER_PERMITTED")
    exposed_id, exposed_targets = publish(e2e, [rooms[2]], "exposed")
    runtime.poll_once(nodes[2].device_id)
    until(lambda: nodes[2].alarm)
    cancelled = admin(client, exposed_id, f"targets/{exposed_targets[0]}/cancel", "cancel-after")
    assert cancelled.status_code == 200
    assert target_state(app, exposed_targets[0])[1] == "UNRESOLVED"
    runtime.poll_once(nodes[2].device_id)
    until(lambda: target_state(app, exposed_targets[0])[1] == "RELEASED")
    assert target_state(app, exposed_targets[0])[2:] == ("CANCELLED", "STOP_ACK")


def test_hold_resume_expiry_and_full_broadcast_correction(e2e):
    app, client, nodes, rooms, keys, _, runtime, _, clock = e2e
    held_id, held_targets = publish(e2e, [rooms[0]], "held")
    held = client.post(f"/api/admin/em1/broadcasts/{held_id}/hold",
        json={"reason": "Pause", "expected_version": 1},
        headers={"Idempotency-Key": "hold-e2e"})
    assert held.status_code == 200
    assert not runtime.poll_once(nodes[0].device_id)
    assert not nodes[0].alarm
    resumed = client.post(f"/api/admin/em1/broadcasts/{held_id}/resume",
        json={"reason": "Resume", "expected_version": 2},
        headers={"Idempotency-Key": "resume-e2e"})
    assert resumed.status_code == 200
    assert runtime.poll_once(nodes[0].device_id)
    until(lambda: nodes[0].alarm)
    assert client.post(f"/api/admin/em1/broadcasts/{held_id}/hold",
        json={"reason": "Pause again", "expected_version": 3},
        headers={"Idempotency-Key": "hold-again"}).status_code == 200
    assert nodes[0].alarm
    assert admin(client, held_id, f"targets/{held_targets[0]}/resolve", "resolve-held").status_code == 200
    assert runtime.poll_once(nodes[0].device_id)
    until(lambda: target_state(app, held_targets[0])[1] == "RELEASED")
    exp_id, exp_targets = publish(e2e, [rooms[1]], "expiry")
    assert client.post(f"/api/admin/em1/broadcasts/{exp_id}/hold",
        json={"reason": "Pause", "expected_version": 1},
        headers={"Idempotency-Key": "expiry-hold"}).status_code == 200
    clock.advance(301)
    runtime.poll_once(nodes[1].device_id)
    assert client.post(f"/api/admin/em1/broadcasts/{exp_id}/resume",
        json={"reason": "Too late", "expected_version": 2},
        headers={"Idempotency-Key": "expiry-resume"}).status_code == 409
    assert not nodes[1].alarm
    assert admin(client, exp_id, f"targets/{exp_targets[0]}/cancel", "expiry-cancel").status_code == 200
    clock.value = datetime.now(UTC)
    original, targets = publish(e2e, rooms[2:4], "original-correction")
    runtime.poll_once(nodes[2].device_id)
    until(lambda: nodes[2].alarm)
    prepared = client.post(f"/api/admin/em1/broadcasts/{original}/prepare-correction",
        json={"reason": "Correct", "expected_version": 1},
        headers={"Idempotency-Key": "prepare-e2e"})
    assert prepared.status_code == 200 and not prepared.json["correction_ready"]
    with app.app_context(), pytest.raises(ConflictError):
        publish_em1(message_text="Replacement", target_room_ids=[rooms[2]],
            actor_id=app.config["TEST_ADMIN_ID"], idempotency_key="too-early",
            key_provider=keys, supersedes_broadcast_id=original)
    assert runtime.poll_once(nodes[2].device_id)
    until(lambda: all(target_state(app, t)[1] == "RELEASED" for t in targets))
    with app.app_context():
        replacement = publish_em1(message_text="Replacement", target_room_ids=[rooms[2]],
            actor_id=app.config["TEST_ADMIN_ID"], idempotency_key="after-correction",
            key_provider=keys, supersedes_broadcast_id=original)
        assert replacement.supersedes_broadcast_id == original


def test_console_uses_migrations_in_isolated_postgres(migrated_postgres_app, tmp_path,
                                                       monkeypatch):
    from simulation.console import run
    _, schema_url = migrated_postgres_app
    monkeypatch.setenv("EM1_SIM_POSTGRES_DB", make_url(schema_url).database)
    monkeypatch.setenv("EM1_SIM_POSTGRES_ISOLATED", "1")
    monkeypatch.setattr("builtins.input", lambda _: "quit")
    run(tmp_path)
    assert len(list(tmp_path.glob("node-*.json"))) == 5


def test_faults_retries_and_node_restart_preserve_reservation(e2e):
    app, client, nodes, rooms, _, gateway, runtime, _, clock = e2e
    gateway.drop.add("ALERT")
    bid, targets = publish(e2e, [rooms[0]], "fault-alert")
    alert_id, _, _ = command_state(app, targets[0], "ALERT")
    assert runtime.poll_once(nodes[0].device_id)
    until(lambda: command_state(app, targets[0], "ALERT")[2] == 1)
    assert not nodes[0].alarm
    assert target_state(app, targets[0])[1] == "UNRESOLVED"
    clock.advance(5)
    assert runtime.poll_once(nodes[0].device_id)
    until(lambda: nodes[0].alarm)
    until(lambda: target_state(app, targets[0])[0] == "ACKNOWLEDGED")
    restarted = SimulatedNode(nodes[0].device_id, 1, 1, bytes([1]) * 32, nodes[0].path)
    gateway.nodes[1] = restarted
    assert restarted.alarm and restarted.state["active"] == alert_id
    gateway.drop.add("ACK")
    assert admin(client, bid, f"targets/{targets[0]}/resolve", "fault-resolve").status_code == 200
    assert runtime.poll_once(restarted.device_id)
    until(lambda: not restarted.alarm)
    assert target_state(app, targets[0])[1] == "UNRESOLVED"
    stop_id, _, count = command_state(app, targets[0], "STOP")
    assert count == 1
    clock.advance(5)
    assert runtime.poll_once(restarted.device_id)
    until(lambda: target_state(app, targets[0])[1] == "RELEASED")
    assert command_state(app, targets[0], "STOP") == (stop_id, "ACK_STOPPED", 2)
    after_stop = SimulatedNode(restarted.device_id, 1, 1, bytes([1]) * 32, restarted.path)
    assert not after_stop.alarm and alert_id in after_stop.state["tombstones"]


def test_assistance_button_and_admin_termination_race_is_idempotent(e2e):
    app, client, nodes, rooms, _, _, runtime, _, _ = e2e
    bid, targets = publish(e2e, [rooms[0]], "race")
    assert runtime.poll_once(nodes[0].device_id)
    until(lambda: nodes[0].alarm)
    with ThreadPoolExecutor(max_workers=2) as executor:
        assistance = executor.submit(nodes[0].press_button)
        remote = executor.submit(admin, client, bid,
            f"targets/{targets[0]}/resolve", "race-resolve")
        assert assistance.result() == "REQUESTED"
        assert remote.result().status_code == 200
    runtime.poll_once(nodes[0].device_id)
    until(lambda: target_state(app, targets[0])[1] == "RELEASED")
    assert not nodes[0].alarm
    with app.app_context():
        rows = db.session.query(EmergencyAcknowledgment).filter_by(
            target_id=targets[0]).all()
        assert len([r for r in rows if r.method == "ADMIN"]) == 1
        assert len([r for r in rows if r.method == "PHYSICAL"]) == 0
        assert db.session.query(EmergencyCommand).filter_by(
            target_id=targets[0], kind="STOP").count() <= 1
        assert db.session.query(EmergencyCommandAttempt).filter_by(
            command_id=command_state(app, targets[0], "ALERT")[0]).count() == 1


def test_authenticated_realtime_hints_follow_persisted_lifecycle(e2e):
    app, client, nodes, rooms, _, _, runtime, _, _ = e2e
    token = client.environ_base["HTTP_AUTHORIZATION"].removeprefix("Bearer ")
    socket = socketio.test_client(app, auth={"access_token": token})
    assert socket.is_connected()
    received = []

    def lifecycle_events():
        received.extend(socket.get_received())
        return [event["args"][0] for event in received
                if event["name"] == EMERGENCY_LIFECYCLE_UPDATED]

    try:
        bid, targets = publish(e2e, [rooms[0]], "realtime")
        assert runtime.poll_once(nodes[0].device_id)
        until(lambda: target_state(app, targets[0])[0] == "ACKNOWLEDGED")
        until(lambda: sum(event["data"]["change"] == "ACK_VERIFIED"
                          for event in lifecycle_events()) >= 1)
        assert admin(client, bid, f"targets/{targets[0]}/resolve", "realtime-resolve").status_code == 200
        assert runtime.poll_once(nodes[0].device_id)
        until(lambda: target_state(app, targets[0])[1] == "RELEASED")
        until(lambda: sum(event["data"]["change"] == "ACK_VERIFIED"
                          for event in lifecycle_events()) >= 2)
        projection = client.get(f"/api/admin/em1/broadcasts/{bid}")
        assert projection.status_code == 200
        assert target_state(app, targets[0])[2:] == ("RESOLVED", "STOP_ACK")
        for event in lifecycle_events():
            assert event["schema_version"] == 1
            assert set(event["data"]) == {"broadcast_id", "change", "target_ids"}
            assert event["data"]["broadcast_id"] == bid
            assert event["data"]["target_ids"] == [targets[0]]
    finally:
        socket.disconnect()


def test_offline_claim_expiry_and_dropped_stop_keep_reservation(e2e):
    app, client, nodes, rooms, _, gateway, runtime, _, clock = e2e
    bid, targets = publish(e2e, [rooms[0]], "offline")
    nodes[0].online = False
    assert runtime.poll_once(nodes[0].device_id)
    assert not nodes[0].alarm
    assert target_state(app, targets[0])[1] == "UNRESOLVED"
    nodes[0].online = True
    clock.advance(31)
    assert runtime.poll_once(nodes[0].device_id)
    until(lambda: nodes[0].alarm)
    gateway.drop.add("STOP")
    assert admin(client, bid, f"targets/{targets[0]}/resolve", "offline-resolve").status_code == 200
    assert runtime.poll_once(nodes[0].device_id)
    until(lambda: command_state(app, targets[0], "STOP")[2] == 1)
    assert nodes[0].alarm
    assert target_state(app, targets[0])[1] == "UNRESOLVED"
    clock.advance(5)
    until(lambda: runtime.poll_once(nodes[0].device_id))
    until(lambda: target_state(app, targets[0])[1] == "RELEASED")
    assert not nodes[0].alarm


def test_delayed_alert_and_old_stop_cannot_reactivate_or_stop_successor(e2e):
    app, client, nodes, rooms, _, gateway, runtime, _, clock = e2e
    frames = {}
    original_write = gateway.write

    def capture(data):
        envelope = parse_serial_envelope(data)
        frame, _ = parse_unverified_frame(envelope.frame)
        if frame.opcode in (Opcode.ALERT, Opcode.STOP):
            frames[frame.opcode] = envelope.frame
        return original_write(data)

    gateway.write = capture
    gateway.drop.add("ALERT")
    bid, targets = publish(e2e, [rooms[0]], "delayed-old")
    assert runtime.poll_once(nodes[0].device_id)
    until(lambda: Opcode.ALERT in frames)
    assert not nodes[0].alarm
    response = admin(client, bid, f"targets/{targets[0]}/resolve", "delayed-resolve")
    assert response.status_code == 200
    clock.advance(5)
    until(lambda: runtime.poll_once(nodes[0].device_id))
    until(lambda: target_state(app, targets[0])[1] == "RELEASED")
    assert Opcode.STOP in frames
    old_alert, old_stop = frames[Opcode.ALERT], frames[Opcode.STOP]
    gateway.write(encode_frame_envelope("TX", old_alert))
    assert not nodes[0].alarm
    newer, newer_targets = publish(e2e, [rooms[0]], "after-delayed")
    assert newer != bid
    assert runtime.poll_once(nodes[0].device_id)
    until(lambda: nodes[0].alarm)
    gateway.write(encode_frame_envelope("TX", old_stop))
    assert nodes[0].alarm
    assert target_state(app, newer_targets[0])[1] == "UNRESOLVED"


def test_authenticated_stop_rejection_requires_administrator_recovery(e2e):
    app, client, nodes, rooms, _, _, runtime, _, _ = e2e
    bid, targets = publish(e2e, [rooms[0]], "stop-rejection")
    assert runtime.poll_once(nodes[0].device_id)
    until(lambda: nodes[0].alarm)
    nodes[0].reject_next_stop()
    assert admin(client, bid, f"targets/{targets[0]}/resolve", "reject-resolve").status_code == 200
    assert runtime.poll_once(nodes[0].device_id)
    until(lambda: command_state(app, targets[0], "STOP")[1] == "REJECTED")
    stop_id, _, attempts_before = command_state(app, targets[0], "STOP")
    assert attempts_before == 1
    assert nodes[0].alarm and target_state(app, targets[0])[1] == "UNRESOLVED"
    recovery = client.post(f"/api/admin/em1/commands/{stop_id}/recover",
        json={"reason": "Verified simulated rejection"},
        headers={"Idempotency-Key": "recover-rejected-stop"})
    assert recovery.status_code == 200
    assert recovery.json["command_id"] == stop_id
    assert target_state(app, targets[0])[1] == "UNRESOLVED"
    assert runtime.poll_once(nodes[0].device_id)
    until(lambda: target_state(app, targets[0])[1] == "RELEASED")
    assert not nodes[0].alarm
    assert command_state(app, targets[0], "STOP") == (stop_id, "ACK_STOPPED", 2)
    with app.app_context():
        attempts = db.session.query(EmergencyCommandAttempt).filter_by(
            command_id=stop_id).order_by(EmergencyCommandAttempt.ordinal).all()
        assert [a.ack_result for a in attempts] == ["REJECTED_BUSY", "STOPPED"]
        assert attempts[0].freshness_token != attempts[1].freshness_token


def test_delayed_duplicate_ack_before_tx_report_is_consistent(e2e):
    app, _, nodes, rooms, _, gateway, runtime, api, _ = e2e
    gateway.delay = 0.05
    gateway.duplicate = True
    gateway.ack_before_tx = True
    _, targets = publish(e2e, [rooms[0]], "ack-before-tx")
    assert runtime.poll_once(nodes[0].device_id)
    until(lambda: target_state(app, targets[0])[0] == "ACKNOWLEDGED")
    until(lambda: any(path.endswith("/transmissions") for _, path in api.completed))
    routes = [path for _, path in api.completed if path.endswith((
        "/emergency-command-acks", "/transmissions"))]
    assert routes[0].endswith("/emergency-command-acks")
    assert target_state(app, targets[0])[1] == "UNRESOLVED"
    with app.app_context():
        alert_id = command_state(app, targets[0], "ALERT")[0]
        attempt = db.session.query(EmergencyCommandAttempt).filter_by(command_id=alert_id).one()
        assert attempt.ack_result == "ACTIVATED"
        assert attempt.transmission_result == "SENT"
