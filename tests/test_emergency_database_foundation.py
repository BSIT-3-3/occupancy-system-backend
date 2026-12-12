"""Schema checks on isolated SQLite; PostgreSQL locking needs separate coverage."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from database.extensions import db
from database.models.emergency_broadcast import (
    EmergencyAcknowledgment,
    EmergencyBroadcast,
    EmergencyBroadcastTarget,
    EmergencyCommand,
    EmergencyCommandAttempt,
    EmergencyLegacyBlocker,
    EmergencyOperation,
    EmergencyRadioKeyVersion,
)
from database.models.room import Room
from database.models.room_device import RoomDevice


def _seed(app, count=2):
    with app.app_context():
        db.session.execute(text("PRAGMA foreign_keys=ON"))
        for number in range(1, count + 1):
            room = Room(room_number=f"EM-{number}", room_name=f"Emergency {number}")
            db.session.add(room)
            db.session.flush()
            db.session.add(RoomDevice(
                device_id=f"EM-DEV-{number}", room_id=room.room_id,
                device_code=f"EM-CODE-{number}", registration_status="REGISTERED",
                radio_address=number, radio_key_id=1,
            ))
            db.session.flush()
            db.session.add(EmergencyRadioKeyVersion(device_id=f"EM-DEV-{number}", key_id=1,
                                                    state="ACTIVE"))
        db.session.commit()


def _broadcast(device_numbers, *, target_state="UNRESOLVED"):
    broadcast = EmergencyBroadcast(message_text="Evacuate", created_by=1,
                                   protocol_mode="EM1", schedule_state="ACTIVE")
    db.session.add(broadcast)
    db.session.flush()
    targets = []
    for number in device_numbers:
        device = db.session.get(RoomDevice, f"EM-DEV-{number}")
        target = EmergencyBroadcastTarget(
            broadcast_id=broadcast.broadcast_id, room_id=device.room_id,
            recipient_device_id=device.device_id, reservation_state=target_state,
        )
        db.session.add(target)
        targets.append(target)
    db.session.flush()
    return broadcast, targets


def _alert(target, payload=b"Evacuate"):
    command = EmergencyCommand(
        target_id=target.target_id, device_id=target.recipient_device_id,
        kind="ALERT", payload_bytes=payload,
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
    )
    db.session.add(command)
    db.session.flush()
    return command


def test_reservation_is_unique_per_device_but_allows_other_devices(app):
    _seed(app)
    with app.app_context():
        _, targets = _broadcast((1, 2))
        db.session.commit()
        assert len(targets) == 2
        with pytest.raises(IntegrityError):
            _broadcast((1,))
        db.session.rollback()
        assert db.session.query(EmergencyBroadcastTarget).count() == 2


def test_releasing_reservation_requires_matching_intent_and_evidence(app):
    _seed(app, count=1)
    with app.app_context():
        _, targets = _broadcast((1,))
        db.session.commit()
        target = targets[0]
        target.reservation_state = "RELEASED"
        target.administrative_intent = "RESOLVE"
        target.termination_evidence = "STOP_ACK"
        target.final_outcome = "CANCELLED"
        target.finalized_at = datetime.now(UTC)
        with pytest.raises(IntegrityError):
            db.session.flush()
        db.session.rollback()
        target = db.session.get(EmergencyBroadcastTarget, target.target_id)
        target.reservation_state = "RELEASED"
        target.administrative_intent = "RESOLVE"
        target.termination_evidence = "STOP_ACK"
        target.final_outcome = "RESOLVED"
        target.finalized_at = datetime.now(UTC)
        db.session.commit()
        _broadcast((1,))
        db.session.commit()
        assert db.session.query(EmergencyBroadcastTarget).count() == 2


def test_command_payload_alert_and_stop_identity_constraints(app):
    _seed(app)
    with app.app_context():
        _, targets = _broadcast((1, 2))
        alert = _alert(targets[0], payload=b"A" * 60)
        stop = EmergencyCommand(target_id=targets[0].target_id, device_id="EM-DEV-1",
                                kind="STOP", original_alert_command_id=alert.command_id)
        db.session.add(stop)
        db.session.commit()
        assert stop.original_alert_command_id == alert.command_id
        with pytest.raises(IntegrityError):
            _alert(targets[0], payload=b"again")
        db.session.rollback()
        with pytest.raises(IntegrityError):
            db.session.add(EmergencyCommand(
                target_id=targets[0].target_id, device_id="EM-DEV-1", kind="STOP",
                original_alert_command_id=alert.command_id,
            ))
            db.session.flush()
        db.session.rollback()
        with pytest.raises(IntegrityError):
            db.session.add(EmergencyCommand(
                target_id=targets[1].target_id, device_id="EM-DEV-2", kind="STOP",
                original_alert_command_id=alert.command_id,
            ))
            db.session.flush()
        db.session.rollback()


def test_oversized_payload_and_radio_address_are_rejected(app):
    _seed(app, count=2)
    with app.app_context():
        _, targets = _broadcast((1,))
        db.session.commit()
        with pytest.raises(IntegrityError):
            _alert(targets[0], payload=b"A" * 61)
        db.session.rollback()
        device = db.session.get(RoomDevice, "EM-DEV-1")
        device.radio_address = 0
        with pytest.raises(IntegrityError):
            db.session.flush()
        db.session.rollback()
        device = db.session.get(RoomDevice, "EM-DEV-1")
        device.radio_address = 65535
        with pytest.raises(IntegrityError):
            db.session.flush()
        db.session.rollback()
        device = db.session.get(RoomDevice, "EM-DEV-2")
        device.radio_address = 1
        with pytest.raises(IntegrityError):
            db.session.flush()
        db.session.rollback()
        with pytest.raises(IntegrityError):
            db.session.add(EmergencyCommand(
                command_id=0, target_id=targets[0].target_id,
                device_id="EM-DEV-1", kind="ALERT", payload_bytes=b"A",
                expires_at=datetime.now(UTC) + timedelta(minutes=5),
            ))
            db.session.flush()
        db.session.rollback()


def test_attempt_identity_and_freshness_token_uniqueness(app):
    _seed(app, count=2)
    with app.app_context():
        _, targets = _broadcast((1,))
        alert = _alert(targets[0])
        now = datetime.now(UTC)

        def attempt(ordinal, token):
            return EmergencyCommandAttempt(
                command_id=alert.command_id, device_id="EM-DEV-1", ordinal=ordinal,
                claim_generation=1, freshness_token=token, radio_key_id=1,
                signed_frame_sha256="a" * 64, authorized_at=now,
                permit_deadline=now + timedelta(seconds=2),
            )

        db.session.add(attempt(1, b"12345678"))
        db.session.commit()
        with pytest.raises(IntegrityError):
            db.session.add(attempt(1, b"abcdefgh"))
            db.session.flush()
        db.session.rollback()
        with pytest.raises(IntegrityError):
            db.session.add(attempt(2, b"12345678"))
            db.session.flush()
        db.session.rollback()
        wrong_device_attempt = attempt(2, b"abcdefgh")
        wrong_device_attempt.device_id = "EM-DEV-2"
        with pytest.raises(IntegrityError):
            db.session.add(wrong_device_attempt)
            db.session.flush()
        db.session.rollback()


def test_admin_and_physical_evidence_are_distinct_and_deduplicated(app):
    _seed(app, count=2)
    with app.app_context():
        _, targets = _broadcast((1, 2))
        alert = _alert(targets[0])
        admin = EmergencyAcknowledgment(
            target_id=targets[0].target_id, method="ADMIN",
            administrator_id=app.config["TEST_ADMIN_ID"], administrator_at=datetime.now(UTC),
            reason="Incident addressed",
        )
        physical = EmergencyAcknowledgment(
            target_id=targets[0].target_id, method="PHYSICAL",
            device_id="EM-DEV-1", alert_command_id=alert.command_id,
            boot_epoch=1, local_event_seq=1, radio_key_id=1,
            authenticated_frame_sha256="b" * 64,
        )
        db.session.add_all((admin, physical))
        db.session.commit()
        assert len(targets[0].acknowledgments) == 2
        with pytest.raises(IntegrityError):
            db.session.add(EmergencyAcknowledgment(
                target_id=targets[0].target_id, method="ADMIN",
                administrator_id=app.config["TEST_ADMIN_ID"],
                administrator_at=datetime.now(UTC), reason="Different reason",
            ))
            db.session.flush()
        db.session.rollback()
        with pytest.raises(IntegrityError):
            db.session.add(EmergencyAcknowledgment(
                target_id=targets[1].target_id, method="PHYSICAL",
                device_id="EM-DEV-1", alert_command_id=alert.command_id,
                boot_epoch=1, local_event_seq=1, radio_key_id=1,
                authenticated_frame_sha256="b" * 64,
            ))
            db.session.flush()
        db.session.rollback()
        with pytest.raises(IntegrityError):
            db.session.add(EmergencyAcknowledgment(
                target_id=targets[1].target_id, method="ADMIN",
                administrator_id=app.config["TEST_ADMIN_ID"],
                administrator_at=datetime.now(UTC), reason="",
            ))
            db.session.flush()
        db.session.rollback()


def test_legacy_blocker_clearance_and_operation_idempotency(app):
    _seed(app)
    with app.app_context():
        legacy = EmergencyBroadcast(message_text="Historical", created_by=1)
        db.session.add(legacy)
        db.session.flush()
        room_id = db.session.get(RoomDevice, "EM-DEV-1").room_id
        target = EmergencyBroadcastTarget(broadcast_id=legacy.broadcast_id, room_id=room_id)
        db.session.add(target)
        db.session.flush()
        blocker = EmergencyLegacyBlocker(target_id=target.target_id, room_id=room_id)
        operation = EmergencyOperation(
            scope="PUBLISH", actor_id=app.config["TEST_ADMIN_ID"],
            idempotency_key="request-1", request_fingerprint="c" * 64,
            broadcast_id=legacy.broadcast_id,
        )
        db.session.add_all((blocker, operation))
        db.session.commit()
        assert legacy.protocol_mode == "LEGACY"
        assert target.reservation_state is None
        assert blocker.device_id is None
        blocker.state = "CLEARED"
        with pytest.raises(IntegrityError):
            db.session.flush()
        db.session.rollback()
        with pytest.raises(IntegrityError):
            db.session.add(EmergencyOperation(
                scope="PUBLISH", actor_id=app.config["TEST_ADMIN_ID"],
                idempotency_key="request-1", request_fingerprint="d" * 64,
            ))
            db.session.flush()
        db.session.rollback()
