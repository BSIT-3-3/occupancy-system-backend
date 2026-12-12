"""Simulator-gated EM1 gateway contracts with authenticated dummy node frames."""

import base64
import hashlib
from datetime import UTC, datetime, timedelta

import pytest

from database.extensions import db
from database.models.emergency_broadcast import (
    EmergencyAcknowledgment,
    EmergencyBroadcastTarget,
    EmergencyCommand,
    EmergencyCommandAttempt,
    EmergencyRadioKeyVersion,
)
from database.models.room import Room
from database.models.room_device import RoomDevice
from services.emergency_command.commands import ensure_stop_command
from services.emergency_command.publication import publish_em1
from services.emergency_protocol.constants import AckResult, Opcode
from services.emergency_protocol.frames import (
    Frame,
    decode_authenticated_frame,
    encode_authenticated_frame,
)
from services.emergency_protocol.serial import encode_tx_done, encode_tx_error
from services.security.device_auth import hash_device_key

KEY = b"R" * 32
NODE_TOKEN = b"node0001"


class RadioKeys:
    def get_key(self, device_id, key_id):
        return KEY if device_id in ("EM-GW-1", "EM-GW-2") and key_id == 1 else None


class Clock:
    def __init__(self):
        self.value = datetime.now(UTC)

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += timedelta(seconds=seconds)


@pytest.fixture
def setup_em1(app, client):
    provider, clock = RadioKeys(), Clock()
    app.config.update({
        "EM1_SIMULATION_API_ENABLED": True,
        "EM1_RADIO_KEY_PROVIDER": provider,
        "EM1_CLAIM_DERIVATION_KEY": b"C" * 32,
        "EM1_CLOCK": clock,
    })
    with app.app_context():
        room_ids = []
        for number in (1, 2):
            room = Room(room_number=f"EM-GW-ROOM-{number}",
                        room_name=f"Gateway room {number}",
                        occupancy_status="AVAILABLE", is_active=True)
            db.session.add(room)
            db.session.flush()
            device_id = f"EM-GW-{number}"
            db.session.add(RoomDevice(
                device_id=device_id, room_id=room.room_id,
                device_code=f"EM-GW-CODE-{number}", registration_status="REGISTERED",
                radio_address=number, radio_key_id=1,
            ))
            db.session.flush()
            db.session.add(EmergencyRadioKeyVersion(
                device_id=device_id, key_id=1, state="ACTIVE"
            ))
            app.config["DEVICE_API_KEY_HASHES"][device_id] = hash_device_key(
                f"http-key-{number}"
            )
            room_ids.append(room.room_id)
        db.session.commit()
        broadcast = publish_em1(
            message_text="Evacuate", target_room_ids=[room_ids[0]],
            actor_id=app.config["TEST_ADMIN_ID"], idempotency_key="gateway-test-1",
            key_provider=provider,
        )
        alert = broadcast.targets[0].commands[0]
        identifiers = {"room_ids": room_ids, "alert_id": alert.command_id,
                       "target_id": broadcast.targets[0].target_id}
    return app, client, clock, provider, identifiers


def path(device_id, suffix):
    return f"/api/gateway/devices/{device_id}/{suffix}"


def headers(number=1):
    return {"X-Device-Key": f"http-key-{number}"}


def claim(client, command_id, *, number=1, expected_generation=0,
          request_id="claim-first"):
    return client.post(path(f"EM-GW-{number}",
                            f"emergency-commands/{command_id}/claim"),
                       json={"bridge_id": "bridge-one", "request_id": request_id,
                             "expected_generation": expected_generation},
                       headers=headers(number))


def node_challenge(claim_result, *, token=NODE_TOKEN, key=KEY,
                   command_id=None, address=1, key_id=1, echo=None):
    request = base64.b64decode(claim_result["challenge_request_frame_b64"])
    request_frame = decode_authenticated_frame(
        request, device_id="EM-GW-1", expected_radio_address=1,
        key_provider=RadioKeys(),
    )
    frame = Frame(opcode=Opcode.CHALLENGE, key_id=key_id,
                  radio_address=address,
                  command_id=command_id or request_frame.command_id,
                  freshness_token=token,
                  payload=echo if echo is not None else request_frame.freshness_token)
    signed = encode_authenticated_frame(
        frame, device_id=f"EM-GW-{address}", expected_radio_address=address,
        key_provider=type("Key", (), {"get_key": lambda *_: key})(),
    )
    return base64.b64encode(signed).decode("ascii")


def authorize(client, command_id, claim_result, *, challenge=None):
    return client.post(path("EM-GW-1",
                            f"emergency-commands/{command_id}/authorize-send"),
                       json={"claim_token": claim_result["claim_token"],
                             "claim_generation": claim_result["claim_generation"],
                             "challenge_frame_b64": challenge or node_challenge(claim_result)},
                       headers=headers())


def node_ack(command_result, result):
    signed_command = base64.b64decode(command_result["command_frame_b64"])
    command = decode_authenticated_frame(
        signed_command, device_id="EM-GW-1", expected_radio_address=1,
        key_provider=RadioKeys(),
    )
    return base64.b64encode(encode_authenticated_frame(
        Frame(opcode=Opcode.ACK, key_id=1, radio_address=1,
              command_id=command.command_id,
              freshness_token=command.freshness_token,
              payload=bytes((result,))),
        device_id="EM-GW-1", expected_radio_address=1,
        key_provider=RadioKeys(),
    )).decode("ascii")


def tx_report(client, command_id, permit, *, error_code=None):
    frame_sha = hashlib.sha256(base64.b64decode(permit["command_frame_b64"])).hexdigest()
    envelope = (encode_tx_error(command_id, error_code) if error_code
                else encode_tx_done(command_id))
    return client.post(path("EM-GW-1", f"emergency-commands/{command_id}/transmissions"),
                       json={"attempt_id": permit["attempt_id"],
                             "claim_generation": permit["claim_generation"],
                             "frame_sha256": frame_sha,
                             "envelope": envelope.decode("ascii")},
                       headers=headers())


def test_simulation_gate_device_scope_and_claim_idempotency(setup_em1):
    app, client, _, _, ids = setup_em1
    command_id = ids["alert_id"]
    app.config["EM1_SIMULATION_API_ENABLED"] = False
    assert client.get(path("EM-GW-1", "emergency-commands/available"),
                      headers=headers()).status_code == 404
    app.config["EM1_SIMULATION_API_ENABLED"] = True
    assert client.get(path("EM-GW-1", "emergency-commands/available")).status_code == 401
    assert client.get(path("EM-GW-2", "emergency-commands/available"),
                      headers=headers(1)).status_code == 401
    listed = client.get(path("EM-GW-1", "emergency-commands/available"),
                        headers=headers())
    assert listed.status_code == 200
    assert listed.json["items"][0]["command_id"] == command_id
    assert client.get(path("EM-GW-2", "emergency-commands/available"),
                      headers=headers(2)).json["items"] == []
    first = claim(client, command_id)
    assert first.status_code == 200
    assert first.json["claim_generation"] == 1
    repeated = claim(client, command_id)
    assert repeated.status_code == 200
    assert repeated.json == first.json
    assert claim(client, command_id, request_id="other-bridge").status_code == 409
    assert claim(client, command_id, number=2).status_code == 404


def test_challenge_ack_before_tx_and_physical_receipt(setup_em1):
    app, client, _, _, ids = setup_em1
    command_id = ids["alert_id"]
    claimed = claim(client, command_id).json
    permitted = authorize(client, command_id, claimed)
    assert permitted.status_code == 200, permitted.json
    assert permitted.json["duplicate"] is False
    duplicate = authorize(client, command_id, claimed)
    assert duplicate.status_code == 200
    assert duplicate.json["attempt_id"] == permitted.json["attempt_id"]
    assert duplicate.json["permit_deadline"] == permitted.json["permit_deadline"]
    ack_frame = node_ack(permitted.json, AckResult.ACTIVATED)
    ack = client.post(path("EM-GW-1", "emergency-command-acks"),
                      json={"frame_b64": ack_frame}, headers=headers())
    assert ack.status_code == 200, ack.json
    assert ack.json["result"] == "ACTIVATED"
    assert authorize(client, command_id, claimed).status_code == 409
    assert client.post(path("EM-GW-1", "emergency-command-acks"),
                       json={"frame_b64": ack_frame}, headers=headers()).json["duplicate"]
    tx = tx_report(client, command_id, permitted.json)
    assert tx.status_code == 200, tx.json
    with app.app_context():
        assert db.session.get(EmergencyCommand, command_id).transmission_state == (
            "ACK_ACTIVATED"
        )
    report = Frame(opcode=Opcode.LOCAL_TERMINATED, key_id=1,
                   radio_address=1, command_id=command_id,
                   freshness_token=b"report01",
                   payload=(1).to_bytes(4, "big") + (2).to_bytes(4, "big"))
    signed_report = base64.b64encode(encode_authenticated_frame(
        report, device_id="EM-GW-1", expected_radio_address=1,
        key_provider=RadioKeys(),
    )).decode()
    physical = client.post(path("EM-GW-1", "emergency-node-events"),
                           json={"frame_b64": signed_report}, headers=headers())
    assert physical.status_code == 200, physical.json
    assert physical.json["resolution_pending"] is False
    receipt = decode_authenticated_frame(
        base64.b64decode(physical.json["report_receipt_frame_b64"]),
        device_id="EM-GW-1", expected_radio_address=1, key_provider=RadioKeys(),
    )
    assert receipt.opcode is Opcode.REPORT_RECEIPT
    assert receipt.command_id == command_id
    assert receipt.freshness_token == report.freshness_token
    assert receipt.payload == report.payload
    repeated = client.post(path("EM-GW-1", "emergency-node-events"),
                           json={"frame_b64": signed_report}, headers=headers())
    assert repeated.status_code == 200
    assert repeated.json["duplicate"]
    conflicting_report = Frame(
        opcode=Opcode.LOCAL_TERMINATED, key_id=1, radio_address=1,
        command_id=command_id, freshness_token=b"report03", payload=report.payload,
    )
    conflicting_signed = base64.b64encode(encode_authenticated_frame(
        conflicting_report, device_id="EM-GW-1", expected_radio_address=1,
        key_provider=RadioKeys(),
    )).decode()
    assert client.post(path("EM-GW-1", "emergency-node-events"),
                       json={"frame_b64": conflicting_signed},
                       headers=headers()).status_code == 409
    with app.app_context():
        assert db.session.query(EmergencyAcknowledgment).filter_by(method="PHYSICAL").count() == 1


def test_challenge_rejections_lease_recovery_and_timeout(setup_em1):
    app, client, clock, _, ids = setup_em1
    command_id = ids["alert_id"]
    claimed = claim(client, command_id).json
    bad = node_challenge(claimed, key=b"W" * 32)
    assert authorize(client, command_id, claimed, challenge=bad).status_code == 401
    bad_id = node_challenge(claimed, command_id=command_id + 1)
    assert authorize(client, command_id, claimed, challenge=bad_id).status_code == 409
    bad_echo = node_challenge(claimed, echo=b"wrong123")
    assert authorize(client, command_id, claimed, challenge=bad_echo).status_code == 409
    wrong_address = node_challenge(claimed, address=2)
    assert authorize(client, command_id, claimed, challenge=wrong_address).status_code == 401
    wrong_version = node_challenge(claimed, key_id=2)
    assert authorize(client, command_id, claimed, challenge=wrong_version).status_code == 401
    clock.advance(31)
    listed = client.get(path("EM-GW-1", "emergency-commands/available"),
                        headers=headers())
    assert listed.status_code == 200, listed.json
    generation = listed.json["items"][0]["claim_generation"]
    assert generation > claimed["claim_generation"]
    assert authorize(client, command_id, claimed).status_code == 409
    recovered = claim(client, command_id, expected_generation=generation,
                      request_id="claim-second")
    assert recovered.status_code == 200, recovered.json
    permitted = authorize(client, command_id, recovered.json)
    assert permitted.status_code == 200, permitted.json
    clock.advance(5)
    listed = client.get(path("EM-GW-1", "emergency-commands/available"),
                        headers=headers())
    assert listed.status_code == 200
    assert listed.json["items"][0]["command_id"] == command_id
    with app.app_context():
        command = db.session.get(EmergencyCommand, command_id)
        assert command.transmission_state == "RETRY_READY"
        assert db.session.query(EmergencyCommandAttempt).filter_by(command_id=command_id).count() == 1
    late_ack = client.post(path("EM-GW-1", "emergency-command-acks"),
                           json={"frame_b64": node_ack(permitted.json, AckResult.ACTIVATED)},
                           headers=headers())
    assert late_ack.status_code == 200, late_ack.json
    assert late_ack.json["result"] == "ACTIVATED"


def test_replayed_challenge_and_expired_permit_are_rejected(setup_em1):
    app, client, clock, _, ids = setup_em1
    command_id = ids["alert_id"]
    first_claim = claim(client, command_id).json
    first = authorize(client, command_id, first_claim)
    assert first.status_code == 200
    clock.advance(5)
    assert authorize(client, command_id, first_claim).status_code == 409
    listed = client.get(path("EM-GW-1", "emergency-commands/available"),
                        headers=headers()).json["items"]
    second_claim = claim(client, command_id,
                         expected_generation=listed[0]["claim_generation"],
                         request_id="second-claim").json
    replay = node_challenge(second_claim, token=NODE_TOKEN)
    assert authorize(client, command_id, second_claim, challenge=replay).status_code == 409
    second = authorize(client, command_id, second_claim,
                       challenge=node_challenge(second_claim, token=b"node0002"))
    assert second.status_code == 200, second.json
    assert second.json["command_id"] == first.json["command_id"]
    with app.app_context():
        attempts = db.session.query(EmergencyCommandAttempt).filter_by(
            command_id=command_id
        ).order_by(EmergencyCommandAttempt.ordinal).all()
        assert [attempt.freshness_token for attempt in attempts] == [
            NODE_TOKEN, b"node0002"
        ]


def test_tx_error_then_late_ack_and_conflicting_report(setup_em1):
    app, client, _, _, ids = setup_em1
    command_id = ids["alert_id"]
    claimed = claim(client, command_id).json
    permit = authorize(client, command_id, claimed).json
    failed = tx_report(client, command_id, permit, error_code="RADIO_TIMEOUT")
    assert failed.status_code == 200, failed.json
    assert failed.json["status"] == "ERROR"
    assert tx_report(client, command_id, permit, error_code="RADIO_TIMEOUT").json["duplicate"]
    conflicting = tx_report(client, command_id, permit)
    assert conflicting.status_code == 409
    late_ack = client.post(path("EM-GW-1", "emergency-command-acks"),
                           json={"frame_b64": node_ack(permit, AckResult.ACTIVATED)},
                           headers=headers())
    assert late_ack.status_code == 200, late_ack.json
    with app.app_context():
        attempt = db.session.get(EmergencyCommandAttempt, permit["attempt_id"])
        assert attempt.transmission_result == "ERROR"
        assert attempt.ack_result == "ACTIVATED"
        assert db.session.get(EmergencyCommand, command_id).transmission_state == (
            "ACK_ACTIVATED"
        )


def test_tx_before_ack_invalid_ack_and_conflicting_evidence(setup_em1):
    app, client, _, _, ids = setup_em1
    command_id = ids["alert_id"]
    claim_result = claim(client, command_id).json
    permit = authorize(client, command_id, claim_result).json
    assert tx_report(client, command_id, permit).status_code == 200
    with app.app_context():
        assert db.session.get(EmergencyCommand, command_id).transmission_state == (
            "SENT_UNCONFIRMED"
        )
    wrong_token = Frame(opcode=Opcode.ACK, key_id=1, radio_address=1,
                        command_id=command_id, freshness_token=b"wrongtok",
                        payload=bytes((AckResult.ACTIVATED,)))
    wrong_token_b64 = base64.b64encode(encode_authenticated_frame(
        wrong_token, device_id="EM-GW-1", expected_radio_address=1,
        key_provider=RadioKeys(),
    )).decode()
    assert client.post(path("EM-GW-1", "emergency-command-acks"),
                       json={"frame_b64": wrong_token_b64},
                       headers=headers()).status_code == 409
    valid = node_ack(permit, AckResult.ACTIVATED)
    tampered = bytearray(base64.b64decode(valid))
    tampered[-1] ^= 1
    assert client.post(path("EM-GW-1", "emergency-command-acks"),
                       json={"frame_b64": base64.b64encode(tampered).decode()},
                       headers=headers()).status_code == 401
    assert client.post(path("EM-GW-1", "emergency-command-acks"),
                       json={"frame_b64": valid}, headers=headers()).status_code == 200
    conflict = node_ack(permit, AckResult.REJECTED_BUSY)
    assert client.post(path("EM-GW-1", "emergency-command-acks"),
                       json={"frame_b64": conflict}, headers=headers()).status_code == 409
    with app.app_context():
        attempt = db.session.get(EmergencyCommandAttempt, permit["attempt_id"])
        assert attempt.ack_result == "ACTIVATED"


def test_tx_report_correlation_and_request_bounds(setup_em1):
    _, client, _, _, ids = setup_em1
    command_id = ids["alert_id"]
    permit = authorize(client, command_id, claim(client, command_id).json).json
    frame_sha = hashlib.sha256(base64.b64decode(permit["command_frame_b64"])).hexdigest()
    endpoint = path("EM-GW-1", f"emergency-commands/{command_id}/transmissions")
    body = {"attempt_id": permit["attempt_id"],
            "claim_generation": permit["claim_generation"],
            "frame_sha256": frame_sha,
            "envelope": encode_tx_done(command_id).decode()}
    assert client.post(endpoint, json={**body, "attempt_id": 999},
                       headers=headers()).status_code == 409
    assert client.post(endpoint, json={**body, "frame_sha256": "0" * 64},
                       headers=headers()).status_code == 409
    assert client.post(endpoint,
                       json={**body, "envelope": encode_tx_done(command_id + 1).decode()},
                       headers=headers()).status_code == 409
    assert client.post(endpoint, json={**body, "padding": "x" * 2000},
                       headers=headers()).status_code == 413


@pytest.mark.parametrize("change", ["hold", "intent"])
def test_hold_or_termination_intent_blocks_authorization(setup_em1, change):
    app, client, _, _, ids = setup_em1
    claim_result = claim(client, ids["alert_id"]).json
    with app.app_context():
        target = db.session.get(EmergencyBroadcastTarget, ids["target_id"])
        if change == "hold":
            target.broadcast.schedule_state = "HELD"
        else:
            target.administrative_intent = "RESOLVE"
            target.intent_at = datetime.now(UTC)
        db.session.commit()
    rejected = authorize(client, ids["alert_id"], claim_result)
    assert rejected.status_code == 409, rejected.json
    with app.app_context():
        assert db.session.query(EmergencyCommandAttempt).count() == 0


@pytest.mark.parametrize("change", ["hold", "intent"])
def test_duplicate_permit_is_not_returned_after_lifecycle_change(setup_em1, change):
    app, client, _, _, ids = setup_em1
    claim_result = claim(client, ids["alert_id"]).json
    assert authorize(client, ids["alert_id"], claim_result).status_code == 200
    with app.app_context():
        target = db.session.get(EmergencyBroadcastTarget, ids["target_id"])
        if change == "hold":
            target.broadcast.schedule_state = "HELD"
        else:
            target.administrative_intent = "RESOLVE"
            target.intent_at = datetime.now(UTC)
        db.session.commit()
    assert authorize(client, ids["alert_id"], claim_result).status_code == 409
    with app.app_context():
        assert db.session.query(EmergencyCommandAttempt).count() == 1


def test_unpermitted_claim_expiring_during_hold_remains_resumable(setup_em1):
    app, client, clock, _, ids = setup_em1
    command_id = ids["alert_id"]
    claimed = claim(client, command_id).json
    with app.app_context():
        target = db.session.get(EmergencyBroadcastTarget, ids["target_id"])
        target.broadcast.schedule_state = "HELD"
        db.session.commit()
    clock.advance(31)
    listed = client.get(path("EM-GW-1", "emergency-commands/available"),
                        headers=headers())
    assert listed.status_code == 200
    assert listed.json["items"] == []
    with app.app_context():
        command = db.session.get(EmergencyCommand, command_id)
        assert command.transmission_state == "RETRY_READY"
        assert command.claim_generation > claimed["claim_generation"]
        target = db.session.get(EmergencyBroadcastTarget, ids["target_id"])
        target.broadcast.schedule_state = "ACTIVE"
        db.session.commit()
    listed = client.get(path("EM-GW-1", "emergency-commands/available"),
                        headers=headers())
    assert listed.status_code == 200
    assert listed.json["items"][0]["command_id"] == command_id


def test_three_timeouts_exhaust_retries_without_releasing_device(setup_em1):
    app, client, clock, _, ids = setup_em1
    command_id = ids["alert_id"]
    generation = 0
    for ordinal in (1, 2, 3):
        claimed = claim(client, command_id, expected_generation=generation,
                        request_id=f"try-{ordinal}")
        assert claimed.status_code == 200, claimed.json
        permit = authorize(client, command_id, claimed.json,
                           challenge=node_challenge(
                               claimed.json, token=f"node{ordinal:04d}".encode()
                           ))
        assert permit.status_code == 200, permit.json
        clock.advance(5)
        available = client.get(path("EM-GW-1", "emergency-commands/available"),
                               headers=headers())
        assert available.status_code == 200
        if ordinal < 3:
            generation = available.json["items"][0]["claim_generation"]
        else:
            assert available.json["items"] == []
    with app.app_context():
        command = db.session.get(EmergencyCommand, command_id)
        target = db.session.get(EmergencyBroadcastTarget, ids["target_id"])
        assert command.transmission_state == "UNKNOWN"
        assert target.reservation_state == "UNRESOLVED"
        assert db.session.query(EmergencyCommandAttempt).filter_by(
            command_id=command_id
        ).count() == 3


def test_stop_preempts_unpermitted_alert_retry_claim(setup_em1):
    app, client, clock, _, ids = setup_em1
    alert_id = ids["alert_id"]
    first_claim = claim(client, alert_id).json
    assert authorize(client, alert_id, first_claim).status_code == 200
    clock.advance(5)
    available = client.get(path("EM-GW-1", "emergency-commands/available"),
                           headers=headers()).json["items"]
    retry_claim = claim(client, alert_id,
                        expected_generation=available[0]["claim_generation"],
                        request_id="alert-retry").json
    with app.app_context():
        target = db.session.get(EmergencyBroadcastTarget, ids["target_id"])
        target.administrative_intent = "RESOLVE"
        target.intent_at = datetime.now(UTC)
        db.session.commit()
        stop_id = ensure_stop_command(
            target.target_id, actor_id=app.config["TEST_ADMIN_ID"]
        ).command_id
        db.session.commit()
    available = client.get(path("EM-GW-1", "emergency-commands/available"),
                           headers=headers())
    assert available.status_code == 200
    assert available.json["items"][0]["command_id"] == stop_id
    stop_claim = claim(client, stop_id)
    assert stop_claim.status_code == 200, stop_claim.json
    assert authorize(client, alert_id, retry_claim).status_code == 409
    with app.app_context():
        alert = db.session.get(EmergencyCommand, alert_id)
        assert alert.transmission_state == "RETRY_READY"
        assert alert.claim_token_hash is None
        assert alert.claim_generation > retry_claim["claim_generation"]


def test_stop_ack_releases_after_physical_report_is_held(setup_em1):
    app, client, clock, provider, ids = setup_em1
    alert_id = ids["alert_id"]
    alert_claim = claim(client, alert_id).json
    alert_permit = authorize(client, alert_id, alert_claim).json
    with app.app_context():
        target = db.session.get(EmergencyBroadcastTarget, ids["target_id"])
        target.administrative_intent = "RESOLVE"
        target.intent_at = datetime.now(UTC)
        db.session.commit()
        stop_id = ensure_stop_command(
            target.target_id, actor_id=app.config["TEST_ADMIN_ID"]
        ).command_id
        db.session.commit()
    report = Frame(opcode=Opcode.LOCAL_TERMINATED, key_id=1, radio_address=1,
                   command_id=alert_id, freshness_token=b"report02",
                   payload=(2).to_bytes(4, "big") + (1).to_bytes(4, "big"))
    signed_report = base64.b64encode(encode_authenticated_frame(
        report, device_id="EM-GW-1", expected_radio_address=1,
        key_provider=provider,
    )).decode()
    physical = client.post(path("EM-GW-1", "emergency-node-events"),
                           json={"frame_b64": signed_report}, headers=headers())
    assert physical.status_code == 200, physical.json
    assert physical.json["resolution_pending"] is True
    clock.advance(5)
    listed = client.get(path("EM-GW-1", "emergency-commands/available"),
                        headers=headers())
    assert listed.status_code == 200, listed.json
    assert listed.json["items"][0]["command_id"] == stop_id
    stop_claim = claim(client, stop_id).json
    stop_permit = authorize(client, stop_id, stop_claim,
                            challenge=node_challenge(stop_claim, token=b"stop0001"))
    assert stop_permit.status_code == 200, stop_permit.json
    stopped = client.post(path("EM-GW-1", "emergency-command-acks"),
                          json={"frame_b64": node_ack(stop_permit.json, AckResult.STOPPED)},
                          headers=headers())
    assert stopped.status_code == 200, stopped.json
    with app.app_context():
        target = db.session.get(EmergencyBroadcastTarget, ids["target_id"])
        assert target.reservation_state == "RELEASED"
        assert target.termination_evidence == "STOP_ACK"
        newer = publish_em1(
            message_text="New alert", target_room_ids=[ids["room_ids"][0]],
            actor_id=app.config["TEST_ADMIN_ID"], idempotency_key="new-after-stop",
            key_provider=provider,
        )
        newer_target_id = newer.targets[0].target_id
    late_alert = client.post(path("EM-GW-1", "emergency-command-acks"),
                             json={"frame_b64": node_ack(alert_permit, AckResult.ACTIVATED)},
                             headers=headers())
    assert late_alert.status_code == 200, late_alert.json
    assert late_alert.json["historical"] is True
    with app.app_context():
        assert db.session.get(EmergencyBroadcastTarget, newer_target_id).reservation_state == (
            "UNRESOLVED"
        )
