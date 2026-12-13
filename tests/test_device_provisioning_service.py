"""Provisioning behavior on disposable in-memory database fixtures."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from database.extensions import db
from database.models.activity_log import ActivityLog
from database.models.device_provisioning import (
    DeviceEnrollment,
    DeviceHttpCredential,
)
from database.models.emergency_broadcast import (
    EmergencyBroadcast,
    EmergencyBroadcastTarget,
)
from database.models.room import Room
from database.models.room_device import RoomDevice
from services.device.provisioning import (
    activate_enrollment,
    issue_configuration,
    read_provisioning_status,
    revoke_credentials,
    start_enrollment,
)
from services.device.provisioning_secrets import (
    DirectoryEnrollmentSecrets,
    EnrollmentRadioKeyProvider,
)
from services.device.provisioning_verification import (
    create_challenge,
    proof_for_testing,
    verify_proof,
)
from services.errors import (
    ConfigurationError,
    ConflictError,
    InvalidReferenceError,
    NotFoundError,
)
from services.security.device_auth import authenticate_device_key


@pytest.fixture
def device_pair(app, tmp_path):
    with app.app_context():
        room = Room(room_number="101", room_name="Provisioning room",
                    occupancy_status="AVAILABLE", is_active=True)
        other_room = Room(room_number="102", room_name="Second room",
                          occupancy_status="AVAILABLE", is_active=True)
        db.session.add_all((room, other_room))
        db.session.flush()
        db.session.add_all((
            RoomDevice(device_id="PROV-D1", device_code="PROV-C1", room_id=room.room_id,
                       registration_status="PENDING"),
            RoomDevice(device_id="PROV-D2", device_code="PROV-C2", room_id=other_room.room_id,
                       registration_status="PENDING"),
        ))
        db.session.commit()
        return (app.config["TEST_ADMIN_ID"], room.room_id, other_room.room_id,
                DirectoryEnrollmentSecrets(tmp_path / "private"))


def _begin(actor, store, device="PROV-D1", key="first", action="ENROLL"):
    return start_enrollment(device, actor_id=actor, idempotency_key=key,
                            device_kind="SIMULATED", action=action, secret_store=store)


def _issued(actor, store):
    row = _begin(actor, store)
    issue_configuration(row["enrollment_id"], actor_id=actor,
                        reference="simulator-local-install")
    return row["enrollment_id"]


def _verify(actor, store, enrollment_id, device="PROV-D1"):
    row = db.session.get(DeviceEnrollment, enrollment_id)
    material = store.get(row.secret_ref)
    for purpose in ("HTTP", "RADIO"):
        challenge = create_challenge(enrollment_id, actor_id=actor, purpose=purpose)
        proof = proof_for_testing(material, device_id=device,
                                  enrollment_id=enrollment_id, purpose=purpose,
                                  nonce_hex=challenge["nonce_hex"])
        result = verify_proof(device, enrollment_id, challenge["challenge_id"],
                              nonce_hex=challenge["nonce_hex"], proof_hex=proof,
                              verifier_id="simulator-test", secret_store=store)
        assert result["verified"] is True


def test_enroll_verify_activate_and_authentication(app, device_pair):
    actor, room_id, _, store = device_pair
    with app.app_context():
        first = _begin(actor, store)
        assert first["stage"] == "STAGED" and first["radio_address"] == 1
        assert _begin(actor, store) == first
        with pytest.raises(ConflictError):
            _begin(actor, store, key="different")
        assert db.session.scalar(select(db.func.count()).select_from(DeviceEnrollment)) == 1
        with pytest.raises(InvalidReferenceError):
            start_enrollment("PROV-D2", actor_id=-1, idempotency_key="bad",
                             device_kind="SIMULATED", secret_store=store)
        issue_configuration(first["enrollment_id"], actor_id=actor,
                            reference="simulator-local-install")
        _verify(actor, store, first["enrollment_id"])
        activated = activate_enrollment(first["enrollment_id"], actor_id=actor,
                                        secret_store=store)
        assert activated["stage"] == "ACTIVE"
        assert read_provisioning_status("PROV-D1", actor_id=actor)["active_http_version"] == 1
        material = store.get(db.session.get(DeviceEnrollment, first["enrollment_id"]).secret_ref)
        app.config["DEVICE_DYNAMIC_CREDENTIALS_ENABLED"] = True
        assert authenticate_device_key("PROV-D1", material.http_key,
                                       room_id=room_id).device_id == "PROV-D1"
        assert authenticate_device_key("PROV-D1", "wrong", room_id=room_id) is None
        assert material.http_key not in str(read_provisioning_status("PROV-D1", actor_id=actor))
        assert EnrollmentRadioKeyProvider(store).get_key("PROV-D1", 1) == material.radio_key
        logs = str([row.to_dict() for row in db.session.scalars(select(ActivityLog))])
        assert material.http_key not in logs and material.radio_key.hex() not in logs


def test_challenge_expiry_replay_cross_device_and_bounded_attempts(app, device_pair):
    actor, _, _, store = device_pair
    with app.app_context():
        enrollment_id = _issued(actor, store)
        challenge = create_challenge(enrollment_id, actor_id=actor, purpose="RADIO")
        with pytest.raises(NotFoundError):
            verify_proof("PROV-D2", enrollment_id, challenge["challenge_id"],
                         nonce_hex=challenge["nonce_hex"], proof_hex="0" * 64,
                         verifier_id="wrong-node", secret_store=store)
        for remaining in (2, 1, 0):
            result = verify_proof("PROV-D1", enrollment_id, challenge["challenge_id"],
                                  nonce_hex=challenge["nonce_hex"], proof_hex="0" * 64,
                                  verifier_id="simulator-test", secret_store=store)
            assert result["attempts_remaining"] == remaining
        with pytest.raises(ConflictError):
            verify_proof("PROV-D1", enrollment_id, challenge["challenge_id"],
                         nonce_hex=challenge["nonce_hex"], proof_hex="0" * 64,
                         verifier_id="simulator-test", secret_store=store)
        expired = create_challenge(enrollment_id, actor_id=actor, purpose="HTTP",
                                   now=datetime.now(UTC) - timedelta(minutes=2))
        result = verify_proof("PROV-D1", enrollment_id, expired["challenge_id"],
                              nonce_hex=expired["nonce_hex"], proof_hex="0" * 64,
                              verifier_id="simulator-test", secret_store=store)
        assert result == {"verified": False, "reason": "EXPIRED"}


def test_secret_store_failure_and_idempotent_recovery(app, device_pair):
    actor, _, _, store = device_pair

    class FailingStore:
        def get_or_create(self, reference):
            raise OSError("external secret store unavailable")

    with app.app_context():
        with pytest.raises(OSError):
            _begin(actor, FailingStore())
        row = db.session.scalar(select(DeviceEnrollment))
        assert row.stage == "REQUESTED"
        resumed = _begin(actor, store)
        assert resumed["enrollment_id"] == row.enrollment_id
        assert resumed["stage"] == "STAGED"
        assert _begin(actor, store) == resumed


def test_second_transaction_failure_recovers_same_secrets(app, device_pair, monkeypatch):
    actor, _, _, store = device_pair
    with app.app_context():
        original = db.session.commit
        calls = 0

        def fail_second_commit():
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("simulated stage commit failure")
            return original()

        monkeypatch.setattr(db.session, "commit", fail_second_commit)
        with pytest.raises(RuntimeError, match="stage commit failure"):
            _begin(actor, store)
        monkeypatch.setattr(db.session, "commit", original)
        row = db.session.scalar(select(DeviceEnrollment))
        assert row.stage == "REQUESTED"
        before = store.get(row.secret_ref)
        result = _begin(actor, store)
        assert result["stage"] == "STAGED"
        assert store.get(row.secret_ref) == before


def test_rotation_is_blocked_by_unresolved_emergency(app, device_pair):
    actor, room_id, _, store = device_pair
    with app.app_context():
        enrollment_id = _issued(actor, store)
        _verify(actor, store, enrollment_id)
        activate_enrollment(enrollment_id, actor_id=actor, secret_store=store)
        broadcast = EmergencyBroadcast(message_text="Test", created_by=actor,
                                       protocol_mode="EM1", schedule_state="ACTIVE")
        db.session.add(broadcast)
        db.session.flush()
        db.session.add(EmergencyBroadcastTarget(
            broadcast_id=broadcast.broadcast_id, room_id=room_id,
            recipient_device_id="PROV-D1", reservation_state="UNRESOLVED"))
        db.session.commit()
        with pytest.raises(ConflictError, match="unresolved"):
            _begin(actor, store, key="rotate", action="ROTATE")


def test_verified_rotation_retains_historical_radio_key(app, device_pair):
    actor, _, _, store = device_pair
    with app.app_context():
        original_id = _issued(actor, store)
        _verify(actor, store, original_id)
        activate_enrollment(original_id, actor_id=actor, secret_store=store)
        old_key = EnrollmentRadioKeyProvider(store).get_key("PROV-D1", 1)
        rotated = _begin(actor, store, key="rotate", action="ROTATE")
        assert rotated["radio_key_id"] == 2 and rotated["http_version"] == 2
        issue_configuration(rotated["enrollment_id"], actor_id=actor,
                            reference="simulator-key-rotation")
        _verify(actor, store, rotated["enrollment_id"])
        activate_enrollment(rotated["enrollment_id"], actor_id=actor,
                            secret_store=store)
        assert EnrollmentRadioKeyProvider(store).get_key("PROV-D1", 1) == old_key
        assert EnrollmentRadioKeyProvider(store).get_key("PROV-D1", 2) != old_key
        assert read_provisioning_status("PROV-D1", actor_id=actor)["active_http_version"] == 2


def test_revocation_denies_http_but_retains_radio_evidence_key(app, device_pair):
    actor, room_id, _, store = device_pair
    with app.app_context():
        enrollment_id = _issued(actor, store)
        _verify(actor, store, enrollment_id)
        activate_enrollment(enrollment_id, actor_id=actor, secret_store=store)
        material = store.get(db.session.get(DeviceEnrollment, enrollment_id).secret_ref)
        app.config["DEVICE_DYNAMIC_CREDENTIALS_ENABLED"] = True
        revoke_credentials("PROV-D1", actor_id=actor, reason="Retire simulator")
        assert authenticate_device_key("PROV-D1", material.http_key, room_id=room_id) is None
        assert read_provisioning_status("PROV-D1", actor_id=actor)["registration_status"] \
            == "DEACTIVATED"
        assert EnrollmentRadioKeyProvider(store).get_key("PROV-D1", 1) == material.radio_key


def test_database_enforces_credential_uniqueness(app, device_pair):
    actor, _, _, store = device_pair
    with app.app_context():
        enrollment_id = _issued(actor, store)
        _verify(actor, store, enrollment_id)
        activate_enrollment(enrollment_id, actor_id=actor, secret_store=store)
        db.session.add(DeviceHttpCredential(device_id="PROV-D1", version=2,
                                            credential_hash="a" * 64, state="ACTIVE"))
        with pytest.raises(IntegrityError):
            db.session.commit()
        db.session.rollback()


def test_physical_verification_remains_disabled(app, device_pair):
    actor, _, _, store = device_pair
    with app.app_context():
        with pytest.raises(ConfigurationError, match="Physical"):
            start_enrollment("PROV-D1", actor_id=actor, idempotency_key="physical",
                             device_kind="PHYSICAL", secret_store=store)
        app.config["EM1_PHYSICAL_TEST_PREP_ENABLED"] = True
        row = start_enrollment("PROV-D1", actor_id=actor, idempotency_key="physical",
                               device_kind="PHYSICAL", secret_store=store)
        issue_configuration(row["enrollment_id"], actor_id=actor, reference="offline-install")
        _verify(actor, store, row["enrollment_id"])
        activated = activate_enrollment(row["enrollment_id"], actor_id=actor,
                                        secret_store=store)
        assert activated["stage"] == "ACTIVE"
        from simulation.dynamic import DynamicPhysicalDeviceSet
        app.config["EM1_PHYSICAL_TEST_TRANSMIT_ENABLED"] = False
        assert "PROV-D1" not in DynamicPhysicalDeviceSet()
        status = read_provisioning_status("PROV-D1", actor_id=actor, secret_store=store)
        assert "PHYSICAL_TEST_TRANSMIT_DISABLED" in status["missing_requirements"]
        app.config["EM1_PHYSICAL_TEST_TRANSMIT_ENABLED"] = True
        assert "PROV-D1" in DynamicPhysicalDeviceSet()


def test_physical_nano_identity_rejected_before_staging(app, device_pair):
    actor, room_id, _, store = device_pair
    with app.app_context():
        app.config["EM1_PHYSICAL_TEST_PREP_ENABLED"] = True
        room = db.session.get(Room, room_id)
        room.room_number = "ROOM-NUMBER-TOO-LONG"
        db.session.commit()
        with pytest.raises(ConflictError, match="Physical Nano identity"):
            start_enrollment("PROV-D1", actor_id=actor, idempotency_key="physical",
                             device_kind="PHYSICAL", secret_store=store)
        assert db.session.scalar(select(db.func.count()).select_from(DeviceEnrollment)) == 0


def test_simulated_enrollment_respects_five_node_capacity(app, device_pair):
    actor, _, _, store = device_pair
    with app.app_context():
        for number in range(3, 7):
            room = Room(room_number=str(100 + number), room_name=f"Capacity {number}",
                        occupancy_status="AVAILABLE", is_active=True)
            db.session.add(room)
            db.session.flush()
            db.session.add(RoomDevice(device_id=f"PROV-D{number}",
                                      device_code=f"PROV-C{number}", room_id=room.room_id,
                                      registration_status="PENDING"))
        db.session.commit()
        for number in range(1, 6):
            _begin(actor, store, device=f"PROV-D{number}", key=f"capacity-{number}")
        with pytest.raises(ConflictError, match="Five Room Nodes"):
            _begin(actor, store, device="PROV-D6", key="capacity-six")
