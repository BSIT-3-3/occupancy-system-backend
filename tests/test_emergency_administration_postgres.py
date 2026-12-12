"""PostgreSQL transaction races for administrator termination."""
import base64
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from test_emergency_administration import enrich, rejected_stop
from test_emergency_command_postgres import (
    migrated_postgres_app as migrated_postgres_app,  # noqa: PLC0414 -- pytest fixture
)
from test_emergency_gateway_em1 import (
    authorize,
    claim,
    headers,
    node_ack,
    path,
)
from test_emergency_gateway_em1 import setup_em1 as setup_em1  # noqa: PLC0414 -- pytest fixture

from api import register_blueprints
from database.extensions import db
from database.models.emergency_broadcast import (
    EmergencyBroadcastTarget,
    EmergencyCommand,
)
from database.models.role import Role
from database.models.user import User
from services.emergency_command.administration import recover_stop, terminate
from services.emergency_command.operations import schedule
from services.emergency_command.publication import publish_em1
from services.emergency_gateway.timeouts import reconcile_due_device
from services.emergency_notification.broadcast import create_broadcast
from services.emergency_protocol.constants import AckResult, Opcode
from services.emergency_protocol.frames import Frame, encode_authenticated_frame
from services.errors import ConflictError


@pytest.fixture
def app(migrated_postgres_app):
    app, _ = migrated_postgres_app
    register_blueprints(app)
    with app.app_context():
        role = db.session.query(Role).filter_by(role_name="ADMIN").one()
        user = User(username="termination-admin", password="test-only",
                    role_id=role.role_id, status="ACTIVE")
        db.session.add(user)
        db.session.commit()
        app.config["TEST_ADMIN_ID"] = user.user_id
    yield app


@pytest.mark.parametrize("race", ["ack_timeout", "intent_authorize", "intent_physical", "recovery", "hold_authorize", "protocols", "duplicate_hold"])
def test_postgres_termination_races(setup_em1, race):
    app, client, clock, provider, ids = setup_em1
    enrich(app, ids)
    actor = app.config["TEST_ADMIN_ID"]
    command_id = ids["alert_id"]
    def hold():
        return schedule(ids["broadcast_id"], action="HOLD", expected_version=1,
                        actor_id=actor, reason="Pause", idempotency_key="hold")
    if race == "protocols":
        room_id = ids["room_ids"][1]
        def left():
            return create_broadcast(message_text="Legacy", target_room_ids=[room_id],
                                    created_by=actor).broadcast_id
        def right():
            return publish_em1(message_text="EM1", target_room_ids=[room_id],
                actor_id=actor, idempotency_key="concurrent", key_provider=provider).broadcast_id
    elif race == "duplicate_hold":
        left = right = hold
    elif race == "recovery":
        command_id = rejected_stop(setup_em1)
        def left():
            return recover_stop(command_id, actor_id=actor, reason="Retry verified rejection",
                                idempotency_key="recover-a")
        def right():
            return recover_stop(command_id, actor_id=actor, reason="Retry verified rejection",
                                idempotency_key="recover-b")
    else:
        claimed = claim(client, command_id).json
        def intent():
            return terminate(ids["broadcast_id"], target_id=ids["target_id"],
                intent="RESOLVE", actor_id=actor, reason="Emergency addressed",
                idempotency_key="intent")
        if race in ("intent_authorize", "hold_authorize"):
            left = hold if race == "hold_authorize" else intent
            def right():
                return authorize(app.test_client(), command_id, claimed).status_code
        else:
            permitted = authorize(client, command_id, claimed).json
            if race == "ack_timeout":
                clock.advance(5)
                def left():
                    return reconcile_due_device("EM-GW-1")
                def right():
                    return app.test_client().post(path("EM-GW-1", "emergency-command-acks"),
                        json={"frame_b64": node_ack(permitted, AckResult.ACTIVATED)},
                        headers=headers()).status_code
            else:
                report = Frame(opcode=Opcode.LOCAL_TERMINATED, key_id=1, radio_address=1,
                    command_id=command_id, freshness_token=b"physical",
                    payload=(1).to_bytes(4, "big") + (1).to_bytes(4, "big"))
                encoded = base64.b64encode(encode_authenticated_frame(
                    report, device_id="EM-GW-1", expected_radio_address=1,
                    key_provider=provider)).decode()
                left = intent
                def right():
                    return app.test_client().post(path("EM-GW-1", "emergency-node-events"),
                        json={"frame_b64": encoded}, headers=headers()).status_code
    barrier = threading.Barrier(2)
    def run(work):
        with app.app_context():
            barrier.wait(timeout=10)
            try:
                return work()
            except ConflictError:
                return "CONFLICT"
            finally:
                db.session.remove()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(run, (left, right)))
    with app.app_context():
        command = db.session.get(EmergencyCommand, command_id)
        target = db.session.get(EmergencyBroadcastTarget, ids["target_id"])
        if race == "protocols":
            assert results.count("CONFLICT") == 1
            assert db.session.query(EmergencyBroadcastTarget).filter_by(room_id=room_id).count() == 1
        elif race == "duplicate_hold":
            assert results[0] == results[1]
            assert results[0]["version"] == 2
            assert target.broadcast.schedule_state == "HELD"
        elif race == "hold_authorize":
            assert results[0]["schedule_state"] == "HELD"
            assert results[1] in (200, 409)
            assert len(command.attempts) == int(results[1] == 200)
            assert target.reservation_state == "UNRESOLVED"
            assert authorize(client, command_id, claimed).status_code == 409
        elif race == "ack_timeout":
            assert results[1] == 200
            assert command.transmission_state == "ACK_ACTIVATED"
            assert target.reservation_state == "UNRESOLVED"
        elif race == "intent_authorize":
            assert results[1] in (200, 409)
            stops = db.session.query(EmergencyCommand).filter_by(
                target_id=target.target_id, kind="STOP").count()
            assert (stops, target.reservation_state) == (
                (1, "UNRESOLVED") if results[1] == 200 else (0, "RELEASED"))
        elif race == "intent_physical":
            assert results[1] == 200
            if target.reservation_state == "RELEASED":
                assert target.termination_evidence == "PHYSICAL_REPORT"
            else:
                assert db.session.query(EmergencyCommand).filter_by(
                    target_id=target.target_id, kind="STOP").count() == 1
        else:
            assert results.count("CONFLICT") == 1
            assert command.transmission_state == "RETRY_READY"
            assert target.reservation_state == "UNRESOLVED"

