"""Scheduling, correction, reconciliation and Socket.IO integration."""
import pytest
from sqlalchemy.exc import SQLAlchemyError
from test_emergency_administration import enrich
from test_emergency_broadcast_realtime import _admin_socket
from test_emergency_gateway_em1 import (
    authorize,
    claim,
    headers,
    node_ack,
    node_challenge,
    path,
)
from test_emergency_gateway_em1 import setup_em1 as setup_em1  # noqa: PLC0414

from database.extensions import db
from database.models.emergency_broadcast import (
    EmergencyBroadcast,
    EmergencyBroadcastTarget,
    EmergencyCommand,
)
from services.emergency_command.publication import publish_em1
from services.emergency_protocol.constants import AckResult
from services.errors import ConflictError

BASE = "/api/admin/em1"


def control(client, ids, action, version, key="op"):
    return client.post(f"{BASE}/broadcasts/{ids['broadcast_id']}/{action}",
        json={"expected_version": version, "reason": "Check incident"},
        headers={"Idempotency-Key": key})


def legacy(client, room):
    return client.post("/api/emergencies", json={
        "message_text": "Legacy", "target_room_ids": [room], "confirmed": True})


def test_cross_protocol_protection_and_verified_reconciliation(setup_em1):
    app, client, _, provider, ids = setup_em1
    first, second = ids["room_ids"]
    assert legacy(client, first).status_code == 409
    assert legacy(client, second).status_code == 201
    assert legacy(client, second).status_code == 409
    with app.app_context(), pytest.raises(ConflictError):
        publish_em1(message_text="Conflict", target_room_ids=[second],
            actor_id=app.config["TEST_ADMIN_ID"], idempotency_key="blocked", key_provider=provider)
    item = client.get(BASE + "/legacy-blockers").json["items"][0]
    assert item["device_id"] == "EM-GW-2"
    endpoint = f"{BASE}/legacy-targets/{item['target_id']}/reconcile"
    body = {"reason": "Reviewed dispatch ledger", "evidence_kind": "NEVER_SENT",
            "evidence_reference": "ledger-1"}
    def clear(**extra):
        return client.post(endpoint, json={**body, **extra}, headers={"Idempotency-Key":"clear"})
    assert app.test_client().get(BASE + "/legacy-blockers").status_code == 401
    assert clear(device_id="EM-GW-1").status_code == 400
    assert clear(evidence_kind="MANUAL_ACK").status_code == 400
    assert clear().status_code == 409
    app.config["EM1_LEGACY_EVIDENCE_VERIFIER"] = lambda **kw: kw == {
        "kind":"NEVER_SENT", "target_id":item["target_id"], "broadcast_id":item["broadcast_id"],
        "device_id":"EM-GW-2", "room_id":second, "reference":"ledger-1"}
    assert clear(evidence_reference="wrong").status_code == 409
    cleared = clear()
    assert cleared.status_code == 200
    assert clear().json == cleared.json
    assert clear(reason="Changed").status_code == 409
    assert client.get(f"{BASE}/rooms/{second}/eligibility").json["eligible"]
    assert not client.get(f"{BASE}/rooms/{first}/eligibility").json["eligible"]
    assert not client.get(path("EM-GW-2","emergency-broadcasts/pending"),headers=headers(2)).json["items"]
    with app.app_context():
        assert db.session.get(EmergencyBroadcastTarget, item["target_id"]).delivery_status == "PENDING"
        publish_em1(message_text="Eligible", target_room_ids=[second],
            actor_id=app.config["TEST_ADMIN_ID"], idempotency_key="eligible", key_provider=provider)


def test_untracked_unpinned_history_blocks_both_protocols(setup_em1, historical_legacy_target):
    app, client, _, provider, ids = setup_em1
    room = ids["room_ids"][1]
    historical_legacy_target(room)
    item = client.get(BASE + "/legacy-blockers").json["items"][0]
    assert item["device_id"] is None and item["scope"] == "ROOM"
    assert legacy(client, room).status_code == 409
    with app.app_context(), pytest.raises(ConflictError):
        publish_em1(message_text="Conflict", target_room_ids=[room],
            actor_id=app.config["TEST_ADMIN_ID"], idempotency_key="blocked", key_provider=provider)


def test_hold_fences_claim_version_replay_resume_and_deadline(setup_em1):
    app, client, clock, _, ids = setup_em1
    enrich(app, ids)
    claimed = claim(client, ids["alert_id"]).json
    url = f"{BASE}/broadcasts/{ids['broadcast_id']}"
    expires = client.get(url).json["targets"][0]["commands"][0]["expires_at"]
    assert control(app.test_client(), ids, "hold", 1).status_code == 401
    held = control(client, ids, "hold", 1)
    assert held.status_code == 200
    assert control(client, ids, "hold", 1).json == held.json
    assert control(client, ids, "hold", 2).status_code == 409
    assert control(client, ids, "resume", 1).status_code == 409
    assert authorize(client, ids["alert_id"], claimed).status_code == 409
    assert control(client, ids, "resume", 2).status_code == 200
    assert authorize(client, ids["alert_id"], claimed).status_code == 409
    assert control(client, ids, "hold", 3, "again").status_code == 200
    clock.advance(301)
    assert control(client, ids, "resume", 4, "late").status_code == 409
    read = client.get(url).json
    assert "RESUME" not in read["available_actions"]
    assert read["schedule_state"] == "HELD"
    assert read["targets"][0]["commands"][0]["expires_at"] == expires
    assert read["targets"][0]["reservation_state"] == "UNRESOLVED"


def test_correction_waits_for_verified_stop_even_during_hold(setup_em1):
    app, client, clock, provider, ids = setup_em1
    enrich(app, ids)
    original = ids["broadcast_id"]
    alert = ids["alert_id"]
    assert authorize(client, alert, claim(client, alert).json).status_code == 200
    assert control(client, ids, "hold", 1).status_code == 200
    prepared = control(client, ids, "prepare-correction", 2)
    assert prepared.status_code == 200 and not prepared.json["correction_ready"]
    assert control(client, ids, "prepare-correction", 2).json == prepared.json
    assert control(client, ids, "resume", 3).status_code == 409
    def replace(key="replace"):
        return publish_em1(message_text="Corrected", target_room_ids=[ids["room_ids"][0]],
            actor_id=app.config["TEST_ADMIN_ID"], idempotency_key=key,
            key_provider=provider, supersedes_broadcast_id=original)
    with app.app_context(), pytest.raises(ConflictError):
        replace()
    clock.advance(5)
    available = path("EM-GW-1","emergency-commands/available")
    stop = client.get(available,headers=headers()).json["items"][0]["command_id"]
    assert claim(client,stop).status_code == 200
    clock.advance(31)
    next_item = client.get(available,headers=headers()).json["items"][0]
    assert next_item["command_id"] == stop
    leased = claim(client,stop,expected_generation=next_item["claim_generation"],request_id="new").json
    permit = authorize(client,stop,leased,challenge=node_challenge(leased,token=b"stop0001")).json
    assert client.post(path("EM-GW-1","emergency-command-acks"),
        json={"frame_b64":node_ack(permit,AckResult.STOPPED)},headers=headers()).status_code == 200
    assert client.get(f"{BASE}/broadcasts/{original}").json["correction_ready"]
    with app.app_context():
        replacement = replace()
        assert replacement.supersedes_broadcast_id == original
        assert replace().broadcast_id == replacement.broadcast_id
        assert db.session.get(EmergencyBroadcast,original).message_text == "Evacuate"
        assert db.session.get(EmergencyCommand,alert).payload_bytes == b"Evacuate"
        with pytest.raises(ConflictError):
            replace("different")


def test_lifecycle_events_commit_only_and_delivery_compatibility(setup_em1, monkeypatch):
    app, client, _, _, ids = setup_em1
    enrich(app, ids)
    socket = _admin_socket(app,client)
    try:
        def fail():
            raise SQLAlchemyError("rollback")
        with monkeypatch.context() as m:
            m.setattr(db.session,"commit",fail)
            assert control(client,ids,"hold",1).status_code == 500
        assert socket.get_received() == []
        assert control(client,ids,"hold",1).status_code == 200
        hints = socket.get_received()
        assert len(hints) == 1 and hints[0]["name"] == "emergency.lifecycle_updated"
        assert set(hints[0]["args"][0]["data"]) == {"broadcast_id","change","target_ids"}
        assert control(client,ids,"hold",1).status_code == 200
        assert not socket.get_received()
        assert control(client,ids,"resume",2).status_code == 200
        alert = ids["alert_id"]
        permit = authorize(client,alert,claim(client,alert).json).json
        socket.get_received()
        ack = node_ack(permit,AckResult.ACTIVATED)
        assert client.post(path("EM-GW-1","emergency-command-acks"),
                           json={"frame_b64":ack},headers=headers()).status_code == 200
        assert {e["name"] for e in socket.get_received()} == {
            "emergency.lifecycle_updated","emergency.broadcast_updated"}
    finally:
        socket.disconnect()


def test_hold_preserves_attempt_and_resume_checks_keys(setup_em1):
    app, client, clock, provider, ids = setup_em1
    enrich(app, ids)
    alert = ids["alert_id"]
    claimed = claim(client, alert).json
    assert authorize(client, alert, claimed).status_code == 200
    assert control(client, ids, "hold", 1).status_code == 200
    app.config["EM1_RADIO_KEY_PROVIDER"] = None
    assert control(client, ids, "resume", 2).status_code == 409
    app.config["EM1_RADIO_KEY_PROVIDER"] = provider
    clock.advance(5)
    available = path("EM-GW-1", "emergency-commands/available")
    assert client.get(available, headers=headers()).json["items"] == []
    assert control(client, ids, "resume", 2).status_code == 200
    assert client.get(available, headers=headers()).json["items"][0]["command_id"] == alert
    with app.app_context():
        command = db.session.get(EmergencyCommand, alert)
        assert len(command.attempts) == 1 and command.attempts[0].timed_out_at
        assert command.target.reservation_state == "UNRESOLVED"


def test_correction_preserves_existing_resolve_intent(setup_em1):
    app, client, _, _, ids = setup_em1
    enrich(app, ids)
    alert = ids["alert_id"]
    assert authorize(client, alert, claim(client, alert).json).status_code == 200
    url = f"{BASE}/broadcasts/{ids['broadcast_id']}"
    assert client.post(url + "/resolve-all", json={"reason": "Safe"},
                       headers={"Idempotency-Key": "resolve"}).status_code == 200
    response = control(client, ids, "prepare-correction", 2)
    assert response.status_code == 200
    target = response.json["targets"][0]
    assert target["intent"] == "RESOLVE" and target["status"] == "CONFLICT"
    assert not response.json["correction_ready"]
    assert "PREPARE_CORRECTION" not in client.get(url).json["available_actions"]
    with app.app_context():
        assert db.session.query(EmergencyCommand).filter_by(kind="STOP").count() == 1
