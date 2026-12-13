"""Administrator termination and recovery contract regression tests."""
import base64
import io
import json

import pytest
from test_emergency_gateway_em1 import (
    RadioKeys,
    authorize,
    claim,
    headers,
    node_ack,
    node_challenge,
    path,
)
from test_emergency_gateway_em1 import setup_em1 as setup_em1  # noqa: PLC0414 -- pytest fixture

from database.extensions import db
from database.models.activity_log import ActivityLog
from database.models.emergency_broadcast import (
    EmergencyAcknowledgment,
    EmergencyCommand,
    EmergencyOperation,
)
from services.emergency_command.administration import DEFAULT_TERMINATION_REASON
from services.emergency_command.publication import publish_em1
from services.emergency_protocol.constants import AckResult, Opcode
from services.emergency_protocol.frames import (
    Frame,
    decode_authenticated_frame,
    encode_authenticated_frame,
)


def admin_path(ids, action):
    return f"/api/admin/em1/broadcasts/{ids['broadcast_id']}/targets/{ids['target_id']}/{action}"


def enrich(app, ids):
    with app.app_context():
        ids["broadcast_id"] = db.session.get(EmergencyCommand, ids["alert_id"]).target.broadcast_id
    return ids


def action(client, url, key="action-one", reason="Emergency addressed"):
    return client.post(url, json={"reason": reason}, headers={"Idempotency-Key": key})


def test_resolve_never_permitted_is_atomic_idempotent_and_authenticated(setup_em1):
    app, client, _, _, ids = setup_em1
    enrich(app, ids)
    url = admin_path(ids, "resolve")
    assert app.test_client().post(url, json={"reason": "done"}).status_code == 401
    first = action(client, url)
    assert first.status_code == 200, first.json
    assert first.json["targets"][0]["termination_evidence"] == "NEVER_PERMITTED"
    assert action(client, url).json == first.json
    assert action(client, url, reason="changed").status_code == 409
    with app.app_context():
        assert db.session.query(EmergencyAcknowledgment).filter_by(method="ADMIN").count() == 1
        assert db.session.query(EmergencyCommand).filter_by(kind="STOP").count() == 0
    read = client.get(f"/api/admin/em1/broadcasts/{ids['broadcast_id']}")
    assert read.json["targets"][0]["status"] == "FINALIZED"


@pytest.mark.parametrize("operation", ["resolve", "resolve-all", "cancel", "cancel-all"])
@pytest.mark.parametrize("body,expected_reason", [
    ({}, ""),
    ({"reason": ""}, ""),
    ({"reason": "   "}, ""),
    ({"reason": "  Administrator note  "}, "Administrator note"),
])
def test_termination_reason_is_optional_and_audited(setup_em1, operation, body, expected_reason):
    app, client, _, _, ids = setup_em1
    enrich(app, ids)
    url = (f"/api/admin/em1/broadcasts/{ids['broadcast_id']}/{operation}"
           if operation.endswith("-all") else admin_path(ids, operation))
    response = client.post(url, json=body, headers={"Idempotency-Key": "optional-reason"})
    assert response.status_code == 200, response.json
    target = response.json["targets"][0]
    assert target["status"] == "FINALIZED"
    assert target["termination_evidence"] == "NEVER_PERMITTED"
    assert target["intent"] == ("CANCEL" if operation.startswith("cancel") else "RESOLVE")
    assert client.post(url, json=body,
                       headers={"Idempotency-Key": "optional-reason"}).json == response.json
    with app.app_context():
        log = db.session.query(ActivityLog).filter_by(
            event_type="EMERGENCY_ADMIN_TERMINATION").one()
        assert log.details["reason"] == (expected_reason or DEFAULT_TERMINATION_REASON)
        assert log.details["reason_source"] == (
            "ADMINISTRATOR" if expected_reason else "SYSTEM_GENERATED")
        if not operation.startswith("cancel"):
            acknowledgment = db.session.query(EmergencyAcknowledgment).filter_by(
                method="ADMIN").one()
            assert acknowledgment.reason == (expected_reason or DEFAULT_TERMINATION_REASON)


@pytest.mark.parametrize("operation", ["resolve", "resolve-all", "cancel", "cancel-all"])
def test_desktop_generated_termination_reason_is_audited_as_system_generated(setup_em1, operation):
    app, client, _, _, ids = setup_em1
    enrich(app, ids)
    url = (f"/api/admin/em1/broadcasts/{ids['broadcast_id']}/{operation}"
           if operation.endswith("-all") else admin_path(ids, operation))
    response = action(client, url, reason=DEFAULT_TERMINATION_REASON)
    assert response.status_code == 200, response.json
    with app.app_context():
        log = db.session.query(ActivityLog).filter_by(
            event_type="EMERGENCY_ADMIN_TERMINATION").one()
        assert log.details["reason"] == DEFAULT_TERMINATION_REASON
        assert log.details["reason_source"] == "SYSTEM_GENERATED"


def test_cancel_suppresses_authorization_and_resolve_conflicts(setup_em1):
    app, client, clock, _, ids = setup_em1
    enrich(app, ids)
    claimed = claim(client, ids["alert_id"]).json
    permit = authorize(client, ids["alert_id"], claimed)
    assert permit.status_code == 200
    cancelled = action(client, admin_path(ids, "cancel"))
    assert cancelled.status_code == 200
    assert cancelled.json["targets"][0]["status"] == "PENDING"
    assert authorize(client, ids["alert_id"], claimed).status_code == 409
    assert action(client, admin_path(ids, "resolve")).status_code == 409
    bulk = action(client, f"/api/admin/em1/broadcasts/{ids['broadcast_id']}/resolve-all")
    assert bulk.json["targets"][0]["status"] == "CONFLICT"
    clock.advance(5)


def rejected_stop(setup):
    app, client, clock, _, ids = setup
    enrich(app, ids)
    claimed = claim(client, ids["alert_id"]).json
    assert authorize(client, ids["alert_id"], claimed).status_code == 200
    result = action(client, admin_path(ids, "resolve"))
    stop_id = next(c["command_id"] for c in result.json["targets"][0]["commands"] if c["kind"] == "STOP")
    clock.advance(5)
    claimed = claim(client, stop_id).json
    permit = authorize(client, stop_id, claimed,
                       challenge=node_challenge(claimed, token=b"stop0001")).json
    response = client.post(path("EM-GW-1", "emergency-command-acks"),
        json={"frame_b64": node_ack(permit, AckResult.REJECTED_BUSY)}, headers=headers())
    assert response.status_code == 200
    return stop_id


@pytest.mark.parametrize("finish", ["ack", "timeout"])
def test_rejected_stop_recovery_grants_exactly_one_attempt(setup_em1, finish):
    app, client, clock, _, _ids = setup_em1
    stop_id = rejected_stop(setup_em1)
    broadcast_id = _ids["broadcast_id"]
    detail_url = f"/api/admin/em1/broadcasts/{broadcast_id}"
    assert "RECOVER_STOP" in client.get(detail_url).json["targets"][0]["available_actions"]
    url = f"/api/admin/em1/commands/{stop_id}/recover"
    recovered = action(client, url, key="recovery")
    assert recovered.status_code == 200, recovered.json
    assert "RECOVER_STOP" not in client.get(detail_url).json["targets"][0]["available_actions"]
    assert action(client, url, key="recovery").json == recovered.json
    assert action(client, url, key="second-recovery").status_code == 409
    with app.app_context():
        generation = db.session.get(EmergencyCommand, stop_id).claim_generation
    claimed = claim(client, stop_id, expected_generation=generation, request_id="recovered").json
    permit = authorize(client, stop_id, claimed,
                       challenge=node_challenge(claimed, token=b"stop0002"))
    assert permit.status_code == 200, permit.json
    if finish == "ack":
        response = client.post(path("EM-GW-1", "emergency-command-acks"),
            json={"frame_b64": node_ack(permit.json, AckResult.STOPPED)}, headers=headers())
        assert response.status_code == 200
    else:
        clock.advance(5)
        assert client.get(path("EM-GW-1", "emergency-commands/available"),
                          headers=headers()).json["items"] == []
    with app.app_context():
        command = db.session.get(EmergencyCommand, stop_id)
        assert command.transmission_state == ("ACK_STOPPED" if finish == "ack" else "UNKNOWN")
        assert len(command.attempts) == 2
        assert command.attempts[0].ack_result == "REJECTED_BUSY"
        assert command.target.reservation_state == ("RELEASED" if finish == "ack" else "UNRESOLVED")
    assert ("RECOVER_STOP" in client.get(detail_url).json["targets"][0]["available_actions"]) == (finish == "timeout")


@pytest.mark.parametrize("reason", [
    "System-generated by Emergency Control: administrator confirmed STOP recovery without an optional reason.",
    "Administrator requested another STOP attempt",
])
def test_stop_recovery_requires_and_audits_a_nonempty_reason(setup_em1, reason):
    app, client, _, _, _ = setup_em1
    stop_id = rejected_stop(setup_em1)
    url = f"/api/admin/em1/commands/{stop_id}/recover"
    assert action(client, url, key="blank-recovery", reason="   ").status_code == 400
    recovered = action(client, url, key="reasoned-recovery", reason=reason)
    assert recovered.status_code == 200, recovered.json
    with app.app_context():
        log = db.session.query(ActivityLog).filter_by(
            event_type="EMERGENCY_STOP_RECOVERY_REQUESTED").one()
        assert log.details["reason"] == reason
        assert log.actor_id == str(app.config["TEST_ADMIN_ID"])


def test_stop_timeouts_retry_three_times_then_require_admin_recovery(setup_em1):
    app, client, clock, _, ids = setup_em1
    enrich(app, ids)
    alert_claim = claim(client, ids["alert_id"]).json
    assert authorize(client, ids["alert_id"], alert_claim).status_code == 200
    terminated = action(client, admin_path(ids, "cancel"))
    assert terminated.status_code == 200
    stop_id = next(c["command_id"] for c in terminated.json["targets"][0]["commands"]
                   if c["kind"] == "STOP")
    clock.advance(5)
    generation = 0
    for ordinal in (1, 2, 3):
        claimed = claim(client, stop_id, expected_generation=generation,
                        request_id=f"stop-timeout-{ordinal}").json
        permitted = authorize(client, stop_id, claimed,
                              challenge=node_challenge(
                                  claimed, token=f"stop{ordinal:04d}".encode()))
        assert permitted.status_code == 200, permitted.json
        clock.advance(5)
        available = client.get(path("EM-GW-1", "emergency-commands/available"),
                               headers=headers())
        assert available.status_code == 200
        if ordinal < 3:
            assert available.json["items"][0]["command_id"] == stop_id
            generation = available.json["items"][0]["claim_generation"]
        else:
            assert available.json["items"] == []
    detail_url = f"/api/admin/em1/broadcasts/{ids['broadcast_id']}"
    target = client.get(detail_url).json["targets"][0]
    assert target["reservation_state"] == "UNRESOLVED"
    assert target["intent"] == "CANCEL"
    assert "RECOVER_STOP" in target["available_actions"]
    recovered = action(client, f"/api/admin/em1/commands/{stop_id}/recover",
                       key="cancel-recovery", reason="Retry confirmed termination")
    assert recovered.status_code == 200
    assert recovered.json["command_id"] == stop_id
    assert recovered.json["attempt_limit"] == 4
    assert action(client, f"/api/admin/em1/commands/{stop_id}/recover",
                  key="another-recovery").status_code == 409
    with app.app_context():
        assert db.session.query(EmergencyCommand).filter_by(
            target_id=ids["target_id"], kind="STOP").count() == 1
        assert db.session.get(EmergencyCommand, stop_id).target.reservation_state == "UNRESOLVED"


def test_unknown_length_gateway_body_is_bounded(setup_em1):
    _, client, _, _, ids = setup_em1
    raw = json.dumps({"padding": "x" * 1500}).encode()
    response = client.open(path("EM-GW-1", f"emergency-commands/{ids['alert_id']}/claim"),
        method="POST", content_type="application/json", headers=headers(),
        environ_overrides={"CONTENT_LENGTH": "", "wsgi.input_terminated": True,
                           "wsgi.input": io.BytesIO(raw)})
    assert response.status_code == 413

def test_bulk_results_preserve_final_targets_and_cancel_outcome(setup_em1):
    app, client, _, provider, ids = setup_em1
    enrich(app, ids)
    assert action(client, admin_path(ids, "cancel")).json["targets"][0]["final_outcome"] == "CANCELLED"
    from services.emergency_command.publication import publish_em1
    with app.app_context():
        broadcast = publish_em1(message_text="Evacuate", target_room_ids=ids["room_ids"],
            actor_id=app.config["TEST_ADMIN_ID"], idempotency_key="bulk",
            key_provider=provider)
        broadcast_id = broadcast.broadcast_id
        target_id = broadcast.targets[0].target_id
    cancel_url = f"/api/admin/em1/broadcasts/{broadcast_id}/targets/{target_id}/cancel"
    assert action(client, cancel_url, key="bulk-cancel").status_code == 200
    result = action(client, f"/api/admin/em1/broadcasts/{broadcast_id}/resolve-all",
                    key="bulk-resolve")
    assert result.status_code == 200
    assert {t["final_outcome"] for t in result.json["targets"]} == {"CANCELLED", "RESOLVED"}
    assert all(t["status"] == "FINALIZED" for t in result.json["targets"])
    history = client.get("/api/admin/em1/broadcasts").json["items"]
    assert next(item for item in history if item["broadcast_id"] == broadcast_id)[
        "lifecycle_status"] == "Completed"


def _permit_for_device(client, command_id, number, token, *, generation=0):
    response = claim(client, command_id, number=number,
                     expected_generation=generation,
                     request_id=f"multi-{number}-{command_id}-{generation}")
    assert response.status_code == 200, response.json
    claimed = response.json
    request_frame = decode_authenticated_frame(
        base64.b64decode(claimed["challenge_request_frame_b64"]),
        device_id=f"EM-GW-{number}", expected_radio_address=number,
        key_provider=RadioKeys())
    challenge = encode_authenticated_frame(
        Frame(opcode=Opcode.CHALLENGE, key_id=1, radio_address=number,
              command_id=command_id, freshness_token=token,
              payload=request_frame.freshness_token),
        device_id=f"EM-GW-{number}", expected_radio_address=number,
        key_provider=RadioKeys())
    response = client.post(path(f"EM-GW-{number}",
        f"emergency-commands/{command_id}/authorize-send"),
        json={"claim_token": claimed["claim_token"],
              "claim_generation": claimed["claim_generation"],
              "challenge_frame_b64": base64.b64encode(challenge).decode("ascii")},
        headers=headers(number))
    assert response.status_code == 200, response.json
    return response.json


def _ack_for_device(client, permit, number, result):
    command = decode_authenticated_frame(
        base64.b64decode(permit["command_frame_b64"]),
        device_id=f"EM-GW-{number}", expected_radio_address=number,
        key_provider=RadioKeys())
    frame = encode_authenticated_frame(
        Frame(opcode=Opcode.ACK, key_id=1, radio_address=number,
              command_id=command.command_id,
              freshness_token=command.freshness_token,
              payload=bytes((result,))),
        device_id=f"EM-GW-{number}", expected_radio_address=number,
        key_provider=RadioKeys())
    return client.post(path(f"EM-GW-{number}", "emergency-command-acks"),
        json={"frame_b64": base64.b64encode(frame).decode("ascii")},
        headers=headers(number))


def test_cancel_all_two_targets_preserves_independent_stop_evidence(setup_em1):
    app, client, clock, provider, initial = setup_em1
    enrich(app, initial)
    assert action(client, admin_path(initial, "cancel"), key="clear-initial").status_code == 200
    with app.app_context():
        broadcast = publish_em1(
            message_text="Two rooms", target_room_ids=initial["room_ids"],
            actor_id=app.config["TEST_ADMIN_ID"], idempotency_key="multi-cancel",
            key_provider=provider)
        broadcast_id = broadcast.broadcast_id
        targets = {target.recipient_device_id: target.target_id for target in broadcast.targets}
        alerts = {target.recipient_device_id: next(
            command.command_id for command in target.commands if command.kind == "ALERT")
            for target in broadcast.targets}
    assert "CANCEL_ALL" in client.get(
        f"/api/admin/em1/broadcasts/{broadcast_id}").json["available_actions"]
    _permit_for_device(client, alerts["EM-GW-1"], 1, b"node0001")
    _permit_for_device(client, alerts["EM-GW-2"], 2, b"node0002")
    selected = action(client,
        f"/api/admin/em1/broadcasts/{broadcast_id}/targets/{targets['EM-GW-1']}/cancel",
        key="selected-cancel", reason="")
    assert selected.status_code == 200, selected.json
    detail = client.get(f"/api/admin/em1/broadcasts/{broadcast_id}").json
    by_device = {target["device_id"]: target for target in detail["targets"]}
    assert by_device["EM-GW-1"]["intent"] == "CANCEL"
    assert by_device["EM-GW-2"]["intent"] is None
    url = f"/api/admin/em1/broadcasts/{broadcast_id}/cancel-all"
    assert app.test_client().post(url, json={"reason": ""}).status_code == 401
    result = action(client, url, key="all-cancel", reason="   ")
    assert result.status_code == 200, result.json
    assert action(client, url, key="all-cancel", reason="   ").json == result.json
    assert action(client, url, key="all-cancel", reason="changed").status_code == 409
    assert all(target["intent"] == "CANCEL" and target["status"] == "PENDING"
               for target in result.json["targets"])
    stop_ids = {target["device_id"]: next(command["command_id"]
                for command in target["commands"] if command["kind"] == "STOP")
                for target in result.json["targets"]}
    assert len(set(stop_ids.values())) == 2
    conflicting = action(client, f"/api/admin/em1/broadcasts/{broadcast_id}/resolve-all",
                         key="conflicting-bulk")
    assert conflicting.status_code == 200
    assert all(target["status"] == "CONFLICT" for target in conflicting.json["targets"])
    with app.app_context():
        assert db.session.query(EmergencyOperation).filter_by(
            scope="CANCEL_ALL", broadcast_id=broadcast_id).count() == 1
        assert db.session.query(EmergencyCommand).filter(
            EmergencyCommand.command_id.in_(stop_ids.values())).count() == 2
        assert db.session.query(EmergencyAcknowledgment).filter(
            EmergencyAcknowledgment.target_id.in_(targets.values()),
            EmergencyAcknowledgment.method == "ADMIN").count() == 0
    clock.advance(5)
    stop_one = _permit_for_device(client, stop_ids["EM-GW-1"], 1, b"stop0001")
    stop_two = _permit_for_device(client, stop_ids["EM-GW-2"], 2, b"stop0002")
    assert _ack_for_device(client, stop_one, 1, AckResult.STOPPED).status_code == 200
    assert _ack_for_device(client, stop_two, 2, AckResult.REJECTED_BUSY).status_code == 200
    detail = client.get(f"/api/admin/em1/broadcasts/{broadcast_id}").json
    by_device = {target["device_id"]: target for target in detail["targets"]}
    assert by_device["EM-GW-1"]["status"] == "FINALIZED"
    assert by_device["EM-GW-1"]["final_outcome"] == "CANCELLED"
    assert by_device["EM-GW-2"]["status"] == "PENDING"
    assert by_device["EM-GW-2"]["reservation_state"] == "UNRESOLVED"
    assert "RECOVER_STOP" in by_device["EM-GW-2"]["available_actions"]
    repeated = action(client, url, key="all-cancel-again", reason="Still pending")
    assert repeated.status_code == 200, repeated.json
    assert next(target for target in repeated.json["targets"]
                if target["device_id"] == "EM-GW-1")["status"] == "FINALIZED"
    with app.app_context():
        assert db.session.query(EmergencyCommand).filter(
            EmergencyCommand.command_id.in_(stop_ids.values())).count() == 2
    recovery = action(client, f"/api/admin/em1/commands/{stop_ids['EM-GW-2']}/recover",
        key="bulk-second-recovery",
        reason="System-generated by Emergency Control: administrator confirmed STOP recovery without an optional reason.")
    assert recovery.status_code == 200, recovery.json
    assert recovery.json["command_id"] == stop_ids["EM-GW-2"]
    assert client.get(f"/api/admin/em1/broadcasts/{broadcast_id}").json[
        "targets"][1]["reservation_state"] == "UNRESOLVED"
    with app.app_context():
        generation = db.session.get(EmergencyCommand, stop_ids["EM-GW-2"]).claim_generation
    clock.advance(5)
    retry = _permit_for_device(client, stop_ids["EM-GW-2"], 2, b"stop0003",
                               generation=generation)
    assert _ack_for_device(client, retry, 2, AckResult.STOPPED).status_code == 200
    assert all(target["status"] == "FINALIZED" for target in client.get(
        f"/api/admin/em1/broadcasts/{broadcast_id}").json["targets"])


def test_admin_validation_and_inactive_administrator(setup_em1):
    app, client, _, _, ids = setup_em1
    enrich(app, ids)
    url = admin_path(ids, "resolve")
    assert action(client, url, reason=42).status_code == 400
    assert client.post(url, json={"reason": "done"}).status_code == 400
    assert action(client, url.replace(str(ids["target_id"]) + "/resolve",
                                      "999999/resolve")).status_code == 404
    from database.models.user import User
    with app.app_context():
        db.session.get(User, app.config["TEST_ADMIN_ID"]).status = "INACTIVE"
        db.session.commit()
    assert action(client, url).status_code == 403


