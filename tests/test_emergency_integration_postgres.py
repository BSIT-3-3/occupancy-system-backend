"""Complete EM1 backend paths against a migrated, isolated PostgreSQL schema."""

import base64

import pytest
from flask_migrate import check
from test_emergency_administration import action, admin_path, enrich
from test_emergency_administration_postgres import app as app  # noqa: PLC0414 -- pytest fixture
from test_emergency_command_postgres import (
    migrated_postgres_app as migrated_postgres_app,  # noqa: PLC0414 -- pytest fixture
)
from test_emergency_gateway_em1 import (
    RadioKeys,
    authorize,
    claim,
    headers,
    node_ack,
    node_challenge,
    path,
    tx_report,
)
from test_emergency_gateway_em1 import setup_em1 as setup_em1  # noqa: PLC0414 -- pytest fixture

from database.extensions import db
from database.models.emergency_broadcast import (
    EmergencyAcknowledgment,
    EmergencyBroadcastTarget,
    EmergencyCommand,
    EmergencyCommandAttempt,
)
from services.emergency_command.publication import publish_em1
from services.emergency_protocol.constants import AckResult, Opcode
from services.emergency_protocol.frames import (
    Frame,
    decode_authenticated_frame,
    encode_authenticated_frame,
)
from services.errors import ConflictError


def _physical_report(command_id, *, epoch=1, sequence=1):
    frame = Frame(
        opcode=Opcode.LOCAL_TERMINATED, key_id=1, radio_address=1,
        command_id=command_id, freshness_token=b"report01",
        payload=epoch.to_bytes(4, "big") + sequence.to_bytes(4, "big"),
    )
    return base64.b64encode(encode_authenticated_frame(
        frame, device_id="EM-GW-1", expected_radio_address=1,
        key_provider=RadioKeys(),
    )).decode()


def test_postgres_migration_has_no_model_drift(migrated_postgres_app):
    app, _ = migrated_postgres_app
    with app.app_context():
        check(directory="migrations")


def test_postgres_delivery_remote_stop_and_new_publication(setup_em1):
    app, client, clock, provider, ids = setup_em1
    enrich(app, ids)
    claim_result = claim(client, ids["alert_id"])
    assert claim_result.status_code == 200
    alert = authorize(client, ids["alert_id"], claim_result.json)
    assert alert.status_code == 200
    assert tx_report(client, ids["alert_id"], alert.json).status_code == 200
    activated = client.post(path("EM-GW-1", "emergency-command-acks"),
        json={"frame_b64": node_ack(alert.json, AckResult.ACTIVATED)}, headers=headers())
    assert activated.status_code == 200
    resolution = action(client, admin_path(ids, "resolve"))
    assert resolution.status_code == 200
    assert resolution.json["targets"][0]["status"] == "PENDING"
    assert authorize(client, ids["alert_id"], claim_result.json).status_code == 409
    stop_id = next(item["command_id"] for item in resolution.json["targets"][0]["commands"]
                   if item["kind"] == "STOP")
    clock.advance(5)
    stop_claim = claim(client, stop_id)
    assert stop_claim.status_code == 200
    stop_permit = authorize(client, stop_id, stop_claim.json,
                            challenge=node_challenge(stop_claim.json, token=b"stop0001"))
    assert stop_permit.status_code == 200
    assert tx_report(client, stop_id, stop_permit.json).status_code == 200
    stopped = client.post(path("EM-GW-1", "emergency-command-acks"),
        json={"frame_b64": node_ack(stop_permit.json, AckResult.STOPPED)}, headers=headers())
    assert stopped.status_code == 200
    assert client.post(path("EM-GW-1", "emergency-command-acks"),
        json={"frame_b64": node_ack(stop_permit.json, AckResult.STOPPED)},
        headers=headers()).json["duplicate"]
    with app.app_context():
        original = db.session.get(EmergencyBroadcastTarget, ids["target_id"])
        assert (original.reservation_state, original.final_outcome,
                original.termination_evidence) == ("RELEASED", "RESOLVED", "STOP_ACK")
        assert db.session.query(EmergencyAcknowledgment).filter_by(
            target_id=ids["target_id"], method="ADMIN").count() == 1
        replacement = publish_em1(message_text="Follow-up", target_room_ids=[ids["room_ids"][0]],
            actor_id=app.config["TEST_ADMIN_ID"], idempotency_key="after-verified-stop",
            key_provider=provider)
        replacement_target_id = replacement.targets[0].target_id
        assert replacement_target_id != ids["target_id"]
    late = client.post(path("EM-GW-1", "emergency-command-acks"),
        json={"frame_b64": node_ack(alert.json, AckResult.ACTIVATED)}, headers=headers())
    assert late.status_code == 200
    assert late.json["duplicate"]
    with app.app_context():
        assert db.session.get(EmergencyBroadcastTarget,
                              replacement_target_id).reservation_state == "UNRESOLVED"


def test_postgres_physical_termination_receipt_and_duplicate(setup_em1):
    app, client, _, provider, ids = setup_em1
    permitted = authorize(client, ids["alert_id"], claim(client, ids["alert_id"]).json)
    assert permitted.status_code == 200
    assert client.post(path("EM-GW-1", "emergency-command-acks"),
        json={"frame_b64": node_ack(permitted.json, AckResult.ACTIVATED)},
        headers=headers()).status_code == 200
    frame = _physical_report(ids["alert_id"])
    report = client.post(path("EM-GW-1", "emergency-node-events"),
        json={"frame_b64": frame}, headers=headers())
    assert report.status_code == 200
    assert report.json["resolution_pending"] is False
    receipt = decode_authenticated_frame(
        base64.b64decode(report.json["report_receipt_frame_b64"]),
        device_id="EM-GW-1", expected_radio_address=1, key_provider=provider)
    assert receipt.opcode is Opcode.REPORT_RECEIPT
    assert receipt.command_id == ids["alert_id"]
    repeated = client.post(path("EM-GW-1", "emergency-node-events"),
        json={"frame_b64": frame}, headers=headers())
    assert repeated.status_code == 200
    assert repeated.json["duplicate"]
    with app.app_context():
        target = db.session.get(EmergencyBroadcastTarget, ids["target_id"])
        assert (target.reservation_state, target.termination_evidence) == (
            "RELEASED", "PHYSICAL_REPORT")
        assert db.session.query(EmergencyAcknowledgment).filter_by(
            target_id=ids["target_id"], method="PHYSICAL").count() == 1
        next_broadcast = publish_em1(message_text="Follow-up", target_room_ids=[ids["room_ids"][0]],
            actor_id=app.config["TEST_ADMIN_ID"], idempotency_key="after-physical",
            key_provider=provider)
        assert next_broadcast.targets[0].reservation_state == "UNRESOLVED"


def test_postgres_first_late_alert_ack_cannot_reverse_stop_release(setup_em1):
    app, client, clock, provider, ids = setup_em1
    enrich(app, ids)
    alert = authorize(client, ids["alert_id"], claim(client, ids["alert_id"]).json)
    assert alert.status_code == 200
    resolution = action(client, admin_path(ids, "resolve"), key="late-ack-resolve")
    assert resolution.status_code == 200
    stop_id = next(item["command_id"] for item in resolution.json["targets"][0]["commands"]
                   if item["kind"] == "STOP")
    clock.advance(5)
    stop_claim = claim(client, stop_id)
    stop = authorize(client, stop_id, stop_claim.json,
                     challenge=node_challenge(stop_claim.json, token=b"stop0004"))
    assert stop.status_code == 200
    assert client.post(path("EM-GW-1", "emergency-command-acks"),
        json={"frame_b64": node_ack(stop.json, AckResult.STOPPED)},
        headers=headers()).status_code == 200
    with app.app_context():
        newer = publish_em1(message_text="Follow-up", target_room_ids=[ids["room_ids"][0]],
            actor_id=app.config["TEST_ADMIN_ID"], idempotency_key="after-old-stop",
            key_provider=provider)
        newer_target_id = newer.targets[0].target_id
    late = client.post(path("EM-GW-1", "emergency-command-acks"),
        json={"frame_b64": node_ack(alert.json, AckResult.ACTIVATED)}, headers=headers())
    assert late.status_code == 200
    assert late.json["historical"] is True
    with app.app_context():
        old = db.session.get(EmergencyBroadcastTarget, ids["target_id"])
        newer = db.session.get(EmergencyBroadcastTarget, newer_target_id)
        assert (old.reservation_state, old.termination_evidence, old.final_outcome) == (
            "RELEASED", "STOP_ACK", "RESOLVED")
        assert newer.reservation_state == "UNRESOLVED"
        assert db.session.get(EmergencyCommandAttempt, alert.json["attempt_id"]).ack_result == (
            "ACTIVATED")


def test_postgres_hold_expiry_and_never_permitted_cancel(setup_em1):
    app, client, clock, _, ids = setup_em1
    enrich(app, ids)
    hold = client.post(f"/api/admin/em1/broadcasts/{ids['broadcast_id']}/hold",
        json={"reason": "Pause", "expected_version": 1},
        headers={"Idempotency-Key": "hold-integration"})
    assert hold.status_code == 200
    assert claim(client, ids["alert_id"]).status_code == 409
    clock.advance(301)
    listed = client.get(path("EM-GW-1", "emergency-commands/available"), headers=headers())
    assert listed.status_code == 200
    assert listed.json["items"] == []
    with app.app_context():
        command = db.session.get(EmergencyCommand, ids["alert_id"])
        assert command.transmission_state == "EXPIRED"
        assert db.session.query(EmergencyCommandAttempt).count() == 0
    cancelled = action(client, admin_path(ids, "cancel"), key="cancel-expired")
    assert cancelled.status_code == 200
    assert cancelled.json["targets"][0]["termination_evidence"] == "NEVER_PERMITTED"


def test_postgres_full_broadcast_correction_waits_for_all_releases(setup_em1):
    app, client, clock, provider, ids = setup_em1
    enrich(app, ids)
    assert action(client, admin_path(ids, "cancel"), key="clear-fixture").status_code == 200
    with app.app_context():
        original = publish_em1(message_text="Correct this message",
            target_room_ids=ids["room_ids"], actor_id=app.config["TEST_ADMIN_ID"],
            idempotency_key="correction-original", key_provider=provider)
        original_id = original.broadcast_id
        first = next(t for t in original.targets if t.recipient_device_id == "EM-GW-1")
        alert_id = next(c.command_id for c in first.commands if c.kind == "ALERT")
    permit = authorize(client, alert_id, claim(client, alert_id).json)
    assert permit.status_code == 200
    prepared = client.post(f"/api/admin/em1/broadcasts/{original_id}/prepare-correction",
        json={"reason": "Incorrect instruction", "expected_version": 1},
        headers={"Idempotency-Key": "prepare-correction"})
    assert prepared.status_code == 200
    assert prepared.json["correction_ready"] is False
    assert sorted(t["status"] for t in prepared.json["targets"]) == ["FINALIZED", "PENDING"]
    with app.app_context(), pytest.raises(ConflictError):
        publish_em1(message_text="Corrected message", target_room_ids=[ids["room_ids"][0]],
            actor_id=app.config["TEST_ADMIN_ID"], idempotency_key="replacement-early",
            key_provider=provider, supersedes_broadcast_id=original_id)
    stop_id = next(item["command_id"] for target in prepared.json["targets"]
                   for item in target["commands"] if item["kind"] == "STOP")
    clock.advance(5)
    stop_claim = claim(client, stop_id)
    assert stop_claim.status_code == 200
    stop_permit = authorize(client, stop_id, stop_claim.json,
                            challenge=node_challenge(stop_claim.json, token=b"stop0003"))
    assert stop_permit.status_code == 200
    stopped = client.post(path("EM-GW-1", "emergency-command-acks"),
        json={"frame_b64": node_ack(stop_permit.json, AckResult.STOPPED)}, headers=headers())
    assert stopped.status_code == 200
    projection = client.get(f"/api/admin/em1/broadcasts/{original_id}")
    assert projection.json["correction_ready"] is True
    with app.app_context():
        replacement = publish_em1(message_text="Corrected message",
            target_room_ids=[ids["room_ids"][0]], actor_id=app.config["TEST_ADMIN_ID"],
            idempotency_key="replacement", key_provider=provider,
            supersedes_broadcast_id=original_id)
        assert replacement.supersedes_broadcast_id == original_id
        assert db.session.get(EmergencyCommand, alert_id).payload_bytes == b"Correct this message"
        with pytest.raises(ConflictError):
            publish_em1(message_text="Another correction", target_room_ids=[ids["room_ids"][1]],
                actor_id=app.config["TEST_ADMIN_ID"], idempotency_key="second-replacement",
                key_provider=provider, supersedes_broadcast_id=original_id)
