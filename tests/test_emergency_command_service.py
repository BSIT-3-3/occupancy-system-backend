"""Internal EM1 publication and lifecycle tests; no live route or radio send."""

from datetime import UTC, datetime, timedelta

import pytest

from database.extensions import db
from database.models.activity_log import ActivityLog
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
from services.device.device import deactivate_device, update_device
from services.emergency_command import publication as publication_service
from services.emergency_command.commands import (
    create_alert_command,
    ensure_stop_command,
)
from services.emergency_command.publication import publish_em1
from services.emergency_command.reservations import release_target_reservation
from services.emergency_command.transitions import can_retry, transition_command
from services.emergency_notification.broadcast import (
    pending_for_device,
    record_acknowledgment,
    record_dispatch,
    record_failure,
)
from services.errors import ConfigurationError, ConflictError, InvalidReferenceError
from services.room.room import deactivate_room, update_room


class RadioKeys:
    def get_key(self, device_id, key_id):
        return b"K" * 32 if key_id == 1 and device_id.startswith("EM-NODE-") else None


def provision(number, *, registered=True, radio=True, key_version=True):
    room = Room(room_number=f"EM-ROOM-{number}", room_name=f"Emergency {number}",
                occupancy_status="AVAILABLE", is_active=True)
    db.session.add(room)
    db.session.flush()
    device = RoomDevice(
        device_id=f"EM-NODE-{number}", room_id=room.room_id,
        device_code=f"EM-CODE-{number}",
        registration_status="REGISTERED" if registered else "INACTIVE",
        radio_address=number if radio else None,
        radio_key_id=1 if radio else None,
    )
    db.session.add(device)
    if radio and key_version:
        db.session.add(EmergencyRadioKeyVersion(
            device_id=device.device_id, key_id=1, state="ACTIVE"
        ))
    db.session.commit()
    return room, device


def publish(app, room_ids, *, message="Evacuate", key="request-1", provider=None):
    return publish_em1(
        message_text=message, target_room_ids=room_ids,
        actor_id=app.config["TEST_ADMIN_ID"], idempotency_key=key,
        key_provider=provider if provider is not None else RadioKeys(),
    )


def target_and_alert(broadcast):
    target = broadcast.targets[0]
    alert = next(command for command in target.commands if command.kind == "ALERT")
    return target, alert


def add_attempt(command, ordinal, *, result=None, ack_result=None):
    now = datetime.now(UTC)
    attempt = EmergencyCommandAttempt(
        command=command, device_id=command.device_id,
        ordinal=ordinal, claim_generation=ordinal,
        freshness_token=ordinal.to_bytes(8, "big"), radio_key_id=1,
        signed_frame_sha256="a" * 64, authorized_at=now,
        permit_deadline=now + timedelta(seconds=2),
        transmission_result=result,
        transmitted_at=now if result == "SENT" else None,
        ack_frame_sha256="b" * 64 if ack_result else None,
        ack_result=ack_result,
        acknowledged_at=now if ack_result else None,
    )
    db.session.add(attempt)
    db.session.flush()
    return attempt


def test_internal_publication_is_atomic_pinned_and_idempotent(app):
    with app.app_context():
        first_room, first_device = provision(1)
        second_room, second_device = provision(2)
        broadcast = publish(app, [second_room.room_id, first_room.room_id],
                            message="界" * 20)
        assert broadcast.protocol_mode == "EM1"
        assert broadcast.schedule_state == "ACTIVE"
        assert broadcast.message_text == "界" * 20
        assert {target.recipient_device_id for target in broadcast.targets} == {
            first_device.device_id, second_device.device_id
        }
        for target in broadcast.targets:
            assert target.reservation_state == "UNRESOLVED"
            alert = target.commands[0]
            assert alert.kind == "ALERT"
            assert alert.payload_bytes == ("界" * 20).encode()
            assert alert.device_id == target.recipient_device_id
            assert alert.expires_at == broadcast.published_at + timedelta(minutes=5)
        assert publish(app, [first_room.room_id, second_room.room_id],
                       message="界" * 20).broadcast_id == broadcast.broadcast_id
        assert db.session.query(EmergencyBroadcast).filter_by(protocol_mode="EM1").count() == 1
        operation = db.session.query(EmergencyOperation).filter_by(scope="PUBLISH").one()
        assert operation.broadcast_id == broadcast.broadcast_id
        assert db.session.query(ActivityLog).filter_by(
            event_type="EMERGENCY_EM1_PUBLISHED"
        ).count() == 1
        with pytest.raises(ConflictError):
            create_alert_command(broadcast.targets[0], b"Other", broadcast.published_at)
        with pytest.raises(ConflictError):
            publish(app, [first_room.room_id], message="Different")


def test_separate_devices_can_have_separate_unresolved_broadcasts(app):
    with app.app_context():
        first_room, _ = provision(18)
        second_room, _ = provision(19)
        first = publish(app, [first_room.room_id], key="request-first")
        second = publish(app, [second_room.room_id], key="request-second")
        assert first.broadcast_id != second.broadcast_id
        assert db.session.query(EmergencyBroadcastTarget).filter_by(
            reservation_state="UNRESOLVED"
        ).count() == 2


def test_publication_rejects_invalid_message_and_ineligible_devices(app):
    with app.app_context():
        room, device = provision(3)
        for message in ("", "   ", "a" * 61, "界" * 21, "\ud800"):
            with pytest.raises(InvalidReferenceError):
                publish(app, [room.room_id], message=message)
        with pytest.raises(InvalidReferenceError):
            publish(app, [room.room_id, 99999])
        device.registration_status = "INACTIVE"
        db.session.commit()
        with pytest.raises(InvalidReferenceError):
            publish(app, [room.room_id])
        device.registration_status = "REGISTERED"
        device.radio_address = None
        db.session.commit()
        with pytest.raises(ConfigurationError):
            publish(app, [room.room_id])
        device.radio_address = 3
        db.session.query(EmergencyRadioKeyVersion).filter_by(device_id=device.device_id).update(
            {"state": "RETIRED"}
        )
        db.session.commit()
        with pytest.raises(ConfigurationError):
            publish(app, [room.room_id])
        db.session.query(EmergencyRadioKeyVersion).filter_by(device_id=device.device_id).update(
            {"state": "ACTIVE"}
        )
        db.session.commit()
        with pytest.raises(ConfigurationError):
            publish(app, [room.room_id], provider=type("NoKeys", (), {"get_key": lambda *_: None})())
        assert db.session.query(EmergencyBroadcast).filter_by(protocol_mode="EM1").count() == 0


def test_reservation_and_legacy_blockers_reject_whole_publication(app):
    with app.app_context():
        first_room, first_device = provision(4)
        second_room, second_device = provision(5)
        publish(app, [first_room.room_id])
        with pytest.raises(ConflictError):
            publish(app, [second_room.room_id, first_room.room_id], key="request-2")
        assert db.session.query(EmergencyBroadcast).filter_by(protocol_mode="EM1").count() == 1

        old = EmergencyBroadcast(message_text="Legacy", created_by=app.config["TEST_ADMIN_ID"])
        db.session.add(old)
        db.session.flush()
        pinned = EmergencyBroadcastTarget(
            broadcast_id=old.broadcast_id, room_id=second_room.room_id,
            recipient_device_id=second_device.device_id,
        )
        db.session.add(pinned)
        db.session.flush()
        db.session.add(EmergencyLegacyBlocker(
            target_id=pinned.target_id, room_id=second_room.room_id,
            device_id=second_device.device_id, state="OPEN"
        ))
        db.session.commit()
        with pytest.raises(ConflictError):
            publish(app, [second_room.room_id], key="request-3")
        blocker = db.session.query(EmergencyLegacyBlocker).one()
        blocker.device_id = None
        db.session.commit()
        with pytest.raises(ConflictError):
            publish(app, [second_room.room_id], key="request-4")
        assert db.session.query(EmergencyLegacyBlocker).one().state == "OPEN"
        assert first_device.device_id != second_device.device_id


def test_publication_rolls_back_every_row_if_later_target_fails(app, monkeypatch):
    with app.app_context():
        first_room, _ = provision(15)
        second_room, _ = provision(16)
        original = publication_service.create_alert_command
        created = 0

        def fail_second(target, payload, published_at):
            nonlocal created
            created += 1
            if created == 2:
                raise ConflictError("Injected second-target failure")
            return original(target, payload, published_at)

        monkeypatch.setattr(publication_service, "create_alert_command", fail_second)
        with pytest.raises(ConflictError):
            publish(app, [first_room.room_id, second_room.room_id])
        assert db.session.query(EmergencyBroadcast).filter_by(protocol_mode="EM1").count() == 0
        assert db.session.query(EmergencyBroadcastTarget).filter_by(
            reservation_state="UNRESOLVED"
        ).count() == 0
        assert db.session.query(EmergencyCommand).count() == 0
        assert db.session.query(EmergencyOperation).count() == 0
        assert db.session.query(ActivityLog).filter_by(
            event_type="EMERGENCY_EM1_PUBLISHED"
        ).count() == 0


def test_stop_is_unique_pinned_and_requires_permit_and_intent(app):
    with app.app_context():
        room, device = provision(6)
        target, alert = target_and_alert(publish(app, [room.room_id]))
        with pytest.raises(ConflictError):
            ensure_stop_command(target.target_id, actor_id=app.config["TEST_ADMIN_ID"])
        target.administrative_intent = "RESOLVE"
        target.intent_at = datetime.now(UTC)
        db.session.commit()
        with pytest.raises(ConflictError):
            ensure_stop_command(target.target_id, actor_id=app.config["TEST_ADMIN_ID"])
        alert.last_permit_at = datetime.now(UTC)
        db.session.commit()
        stop = ensure_stop_command(target.target_id, actor_id=app.config["TEST_ADMIN_ID"])
        db.session.commit()
        assert stop.kind == "STOP"
        assert stop.original_alert_command_id == alert.command_id
        assert stop.device_id == device.device_id
        assert stop.expires_at is None
        assert ensure_stop_command(
            target.target_id, actor_id=app.config["TEST_ADMIN_ID"]
        ).command_id == stop.command_id
        assert db.session.query(EmergencyCommand).filter_by(kind="STOP").count() == 1


def test_transition_retry_and_verified_late_ack_preserve_history(app):
    with app.app_context():
        room, _ = provision(7)
        target, alert = target_and_alert(publish(app, [room.room_id]))
        now = datetime.now(UTC)
        with pytest.raises(ConflictError):
            transition_command(alert, target, "ACK_ACTIVATED", now=now)
        alert.claim_generation = 1
        alert.claim_token_hash = "a" * 64
        alert.lease_owner = "gateway-test"
        alert.lease_expires_at = now + timedelta(seconds=30)
        transition_command(alert, target, "LEASED", now=now)
        attempt = add_attempt(alert, 1)
        alert.last_permit_at = now
        alert.last_permit_deadline = attempt.permit_deadline
        transition_command(alert, target, "PERMITTED", now=now)
        with pytest.raises(ConflictError):
            transition_command(alert, target, "CANCELLED", now=now)
        attempt.transmission_result = "SENT"
        attempt.transmitted_at = now
        alert.sent_at = now
        transition_command(alert, target, "SENT_UNCONFIRMED", now=now)
        attempt.timed_out_at = now + timedelta(seconds=4)
        transition_command(alert, target, "RETRY_READY", now=now + timedelta(seconds=4))
        assert alert.last_permit_at == now
        assert len(alert.attempts) == 1
        assert can_retry(alert, target, now=now + timedelta(seconds=4))
        attempt.ack_result = "ACTIVATED"
        attempt.ack_frame_sha256 = "b" * 64
        attempt.acknowledged_at = now + timedelta(seconds=5)
        transition_command(alert, target, "ACK_ACTIVATED", verified_attempt=attempt,
                           now=now + timedelta(seconds=5))
        assert alert.acknowledged_at == attempt.acknowledged_at
        assert len(alert.attempts) == 1
        assert alert.payload_bytes == b"Evacuate"


def test_attempt_exhaustion_and_expiry_do_not_release_reservation(app):
    with app.app_context():
        room, _ = provision(8)
        target, alert = target_and_alert(publish(app, [room.room_id]))
        now = datetime.now(UTC)
        alert.transmission_state = "PERMITTED"
        alert.claim_generation = 3
        alert.last_permit_at = now
        for ordinal in (1, 2, 3):
            attempt = add_attempt(alert, ordinal, result="ERROR")
            attempt.timed_out_at = now
        transition_command(alert, target, "UNKNOWN", now=now)
        assert not can_retry(alert, target, now=now)
        assert target.reservation_state == "UNRESOLVED"
        with pytest.raises(ConflictError):
            release_target_reservation(target.target_id, "NEVER_PERMITTED")
        recovery = EmergencyOperation(
            scope="COMMAND_RECOVERY", actor_id=app.config["TEST_ADMIN_ID"],
            idempotency_key="recovery-1", request_fingerprint="d" * 64,
            result_command_id=alert.command_id,
        )
        db.session.add(recovery)
        db.session.flush()
        transition_command(alert, target, "RETRY_READY", now=now,
                           recovery_operation=recovery)
        assert can_retry(alert, target, now=now)
        assert len(alert.attempts) == 3
        assert db.session.query(ActivityLog).filter_by(
            event_type="EMERGENCY_COMMAND_RECOVERED"
        ).count() == 1
        alert.expires_at = now - timedelta(seconds=1)
        transition_command(alert, target, "EXPIRED", now=now)
        assert target.reservation_state == "UNRESOLVED"


def test_device_and_room_changes_cannot_break_unresolved_pin(app):
    with app.app_context():
        room, device = provision(13)
        other_room, _ = provision(14)
        target, _ = target_and_alert(publish(app, [room.room_id]))
        update_device(device, {"room_id": room.room_id,
                               "registration_status": "REGISTERED",
                               "device_name": "Still assigned"})
        assert device.device_name == "Still assigned"
        with pytest.raises(ConflictError):
            update_device(device, {"room_id": other_room.room_id})
        with pytest.raises(ConflictError):
            deactivate_device(device)
        with pytest.raises(ConflictError):
            update_room(room, {"is_active": False})
        with pytest.raises(ConflictError):
            deactivate_room(room)
        assert db.session.get(RoomDevice, device.device_id).room_id == room.room_id
        assert db.session.get(RoomDevice, device.device_id).registration_status == "REGISTERED"
        assert db.session.get(Room, room.room_id).is_active is True
        assert db.session.get(EmergencyBroadcastTarget, target.target_id).reservation_state == (
            "UNRESOLVED"
        )


def test_existing_deactivation_routes_return_reservation_conflict(app, client):
    with app.app_context():
        room, device = provision(17)
        publish(app, [room.room_id])
        room_id, device_id = room.room_id, device.device_id
    assert client.delete(f"/devices/{device_id}").status_code == 409
    assert client.delete(f"/api/rooms/{room_id}").status_code == 409


def test_never_permitted_release_fences_claim_and_late_evidence(app):
    with app.app_context():
        room, _ = provision(9)
        target, alert = target_and_alert(publish(app, [room.room_id]))
        target.administrative_intent = "CANCEL"
        target.intent_at = datetime.now(UTC)
        alert.transmission_state = "LEASED"
        alert.claim_generation = 1
        alert.claim_token_hash = "a" * 64
        alert.lease_owner = "gateway-test"
        alert.lease_expires_at = datetime.now(UTC) + timedelta(seconds=30)
        db.session.commit()
        released = release_target_reservation(target.target_id, "NEVER_PERMITTED")
        db.session.commit()
        assert released.final_outcome == "CANCELLED"
        assert released.termination_evidence == "NEVER_PERMITTED"
        assert alert.transmission_state == "CANCELLED"
        assert alert.claim_generation == 2
        assert alert.claim_token_hash is None
        assert release_target_reservation(target.target_id, "NEVER_PERMITTED").target_id == target.target_id
        with pytest.raises(ConflictError):
            transition_command(alert, target, "ACK_ACTIVATED")


def test_physical_and_stop_ack_release_require_persisted_evidence(app):
    with app.app_context():
        first_room, first_device = provision(10)
        second_room, _ = provision(11)
        first_target, first_alert = target_and_alert(publish(app, [first_room.room_id]))
        first_alert.last_permit_at = datetime.now(UTC)
        db.session.commit()
        with pytest.raises(ConflictError):
            release_target_reservation(first_target.target_id, "PHYSICAL_REPORT")
        db.session.add(EmergencyAcknowledgment(
            target_id=first_target.target_id, method="PHYSICAL",
            device_id=first_device.device_id, alert_command_id=first_alert.command_id,
            boot_epoch=1, local_event_seq=1, radio_key_id=1,
            authenticated_frame_sha256="c" * 64,
        ))
        db.session.commit()
        release_target_reservation(first_target.target_id, "PHYSICAL_REPORT")
        db.session.commit()
        assert first_target.final_outcome == "RESOLVED"
        assert first_target.administrative_intent == "RESOLVE"

        second_target, second_alert = target_and_alert(
            publish(app, [second_room.room_id], key="request-2")
        )
        second_target.administrative_intent = "RESOLVE"
        second_target.intent_at = datetime.now(UTC)
        second_alert.last_permit_at = datetime.now(UTC)
        db.session.commit()
        stop = ensure_stop_command(second_target.target_id, actor_id=app.config["TEST_ADMIN_ID"])
        db.session.commit()
        with pytest.raises(ConflictError):
            release_target_reservation(second_target.target_id, "STOP_ACK")
        stop.transmission_state = "ACK_STOPPED"
        stop.acknowledged_at = datetime.now(UTC)
        add_attempt(stop, 1, ack_result="STOPPED")
        db.session.commit()
        release_target_reservation(second_target.target_id, "STOP_ACK")
        db.session.commit()
        assert second_target.final_outcome == "RESOLVED"


def test_legacy_mutation_services_ignore_em1_targets(app):
    with app.app_context():
        room, device = provision(12)
        target, _ = target_and_alert(publish(app, [room.room_id]))
        assert pending_for_device(device) == []
        assert record_dispatch(broadcast_id=target.broadcast_id,
                               room_id=room.room_id, device_id=device.device_id) is None
        assert record_failure(broadcast_id=target.broadcast_id, room_id=room.room_id,
                              device_id=device.device_id, reason="test") is None
        assert record_acknowledgment(
            broadcast_id=target.broadcast_id, room_id=room.room_id,
            device_id=device.device_id, allowed_prior_statuses={"PENDING", "DISPATCHED"}
        ) is None
        assert target.delivery_status == "PENDING"
        assert target.reservation_state == "UNRESOLVED"
