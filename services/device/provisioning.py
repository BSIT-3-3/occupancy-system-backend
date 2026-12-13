"""Staged, administrator-owned device provisioning."""

import hashlib
import json
from datetime import UTC, datetime
from uuid import uuid4

from flask import current_app
from sqlalchemy import func, select, text

from database.extensions import db
from database.models.device_provisioning import (
    DeviceEnrollment,
    DeviceEnrollmentChallenge,
    DeviceHttpCredential,
    DeviceProvisioningProfile,
)
from database.models.emergency_broadcast import EmergencyRadioKeyVersion
from database.models.room_device import RoomDevice
from services.activity_log.logs import add_log
from services.emergency_command.eligibility import (
    check_exposure,
    lock_device_row,
    require_administrator,
)
from services.emergency_protocol.authentication import AuthenticationError
from services.emergency_protocol.keys import load_radio_key
from services.errors import (
    ConfigurationError,
    ConflictError,
    InvalidReferenceError,
    NotFoundError,
)
from services.security.device_auth import hash_device_key

OPEN_STAGES = ("REQUESTED", "STAGED", "CONFIGURATION_ISSUED", "VERIFIED")


def _now():
    return datetime.now(UTC)


def _timestamp(value):
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _audit(enrollment, event, *, actor_id=None, **details):
    log = add_log(category="AUDIT", event_type=event,
                  source_key=f"device_enrollment:{enrollment.enrollment_id}:{event}",
                  actor_id=str(actor_id if actor_id is not None else enrollment.actor_id),
                  device_id=enrollment.device_id,
                  resource_type="device_enrollment", resource_id=str(enrollment.enrollment_id),
                  details=details)
    db.session.flush()
    enrollment.audit_log_id = log.log_id


def _snapshot(enrollment):
    return {"enrollment_id": enrollment.enrollment_id, "device_id": enrollment.device_id,
            "action": enrollment.action, "device_kind": enrollment.device_kind,
            "stage": enrollment.stage, "radio_address": enrollment.radio_address,
            "radio_key_id": enrollment.radio_key_id, "http_version": enrollment.http_version,
            "configuration_issued_at": _timestamp(enrollment.configuration_issued_at),
            "http_verified_at": _timestamp(enrollment.http_verified_at),
            "radio_verified_at": _timestamp(enrollment.radio_verified_at),
            "verified_at": _timestamp(enrollment.verified_at),
            "activated_at": _timestamp(enrollment.activated_at)}


def read_provisioning_status(device_id, *, actor_id, secret_store=None):
    require_administrator(actor_id)
    device = db.session.get(RoomDevice, device_id)
    if device is None:
        raise NotFoundError("Device not found")
    enrollment = db.session.execute(select(DeviceEnrollment).where(
        DeviceEnrollment.device_id == device_id).order_by(
            DeviceEnrollment.enrollment_id.desc()).limit(1)).scalar_one_or_none()
    credential = db.session.execute(select(DeviceHttpCredential).where(
        DeviceHttpCredential.device_id == device_id,
        DeviceHttpCredential.state == "ACTIVE")).scalar_one_or_none()
    profile = db.session.get(DeviceProvisioningProfile, device_id)
    radio = (db.session.get(EmergencyRadioKeyVersion, (device_id, device.radio_key_id))
             if device.radio_key_id is not None else None)
    missing = []
    conflicts = []
    if device.room is None or not device.room.is_active:
        missing.append("ACTIVE_ROOM")
    if device.registration_status != "REGISTERED":
        missing.append("REGISTERED_DEVICE")
    if device.radio_address is None:
        missing.append("RADIO_ADDRESS")
    if credential is None:
        missing.append("ACTIVE_HTTP_CREDENTIAL")
    if radio is None or radio.state != "ACTIVE":
        missing.append("ACTIVE_RADIO_KEY")
    if enrollment is None or enrollment.stage != "ACTIVE":
        missing.append("ACTIVE_ENROLLMENT")
    if profile is not None and profile.device_kind == "PHYSICAL":
        if current_app.config.get("EM1_PHYSICAL_TEST_PREP_ENABLED") is not True:
            missing.append("PHYSICAL_ONBOARDING_DISABLED")
        elif current_app.config.get("EM1_PHYSICAL_TEST_TRANSMIT_ENABLED") is not True:
            missing.append("PHYSICAL_TEST_TRANSMIT_DISABLED")
    if current_app.config.get("DEVICE_DYNAMIC_CREDENTIALS_ENABLED") is not True:
        missing.append("DYNAMIC_HTTP_AUTH_DISABLED")
    if enrollment is not None and enrollment.stage in (
            "STAGED", "CONFIGURATION_ISSUED", "VERIFIED", "ACTIVE"):
        try:
            material = secret_store.get(enrollment.secret_ref) if secret_store else None
        except (OSError, ValueError):
            material = None
        if material is None:
            missing.append("SECRET_BUNDLE_UNAVAILABLE")
    if radio is not None and radio.state == "ACTIVE":
        provider = current_app.config.get("EM1_RADIO_KEY_PROVIDER")
        try:
            available = (provider is not None and
                         len(load_radio_key(provider, device_id, device.radio_key_id)) == 32)
        except (AuthenticationError, AttributeError, TypeError, ValueError, OSError):
            available = False
        if not available:
            missing.append("RADIO_KEY_UNAVAILABLE")
    try:
        check_exposure(device.room_id, device.device_id)
    except ConflictError as error:
        conflicts.append(str(error))
    stage = enrollment.stage if enrollment else None
    actions = []
    if (profile is None or profile.device_kind == "SIMULATED"
            or profile.device_kind == "PHYSICAL" and
            current_app.config.get("EM1_PHYSICAL_TEST_PREP_ENABLED") is True) and (
            stage in (None, "CANCELLED", "FAILED") and credential is None and
            (device.radio_address is None or stage in ("CANCELLED", "FAILED"))):
        actions.append("ENROLL")
    if stage == "REQUESTED":
        actions.append("RESUME")
    if stage == "STAGED":
        actions.append("ISSUE_CONFIGURATION")
    if stage == "CONFIGURATION_ISSUED":
        actions.append("CREATE_CHALLENGE")
    if stage == "VERIFIED":
        actions.append("ACTIVATE")
    if stage in OPEN_STAGES:
        actions.append("CANCEL")
    if credential is not None and stage not in OPEN_STAGES:
        actions.extend(("ROTATE", "REVOKE"))
    if (profile is not None and profile.device_kind == "PHYSICAL" and
            current_app.config.get("EM1_PHYSICAL_TEST_PREP_ENABLED") is not True) or conflicts:
        actions = []
    elif "SECRET_BUNDLE_UNAVAILABLE" in missing:
        actions = [action for action in actions if action in ("CANCEL", "REVOKE")]
    return {"device_id": device_id,
            "room": ({"room_id": device.room_id, "room_number": device.room.room_number,
                      "room_name": device.room.room_name} if device.room else None),
            "registration_status": device.registration_status,
            "device_kind": profile.device_kind if profile else None,
            "physical_onboarding_enabled": (
                current_app.config.get("EM1_PHYSICAL_TEST_PREP_ENABLED") is True),
            "radio_address": device.radio_address,
            "radio_key_id": device.radio_key_id,
            "active_http_version": credential.version if credential else None,
            "active_radio_key_version": radio.key_id if radio and radio.state == "ACTIVE" else None,
            "enrollment_stage": stage,
            "verification": {"http": bool(enrollment and enrollment.http_verified_at),
                             "radio": bool(enrollment and enrollment.radio_verified_at)},
            "enrollment": _snapshot(enrollment) if enrollment else None,
            "missing_requirements": missing, "conflict_reasons": conflicts,
            "em1_eligible": not missing and not conflicts,
            "available_actions": actions}


def start_enrollment(device_id, *, actor_id, idempotency_key, device_kind,
                     action="ENROLL", secret_store):
    """Commit REQUESTED first, then idempotently stage external secrets.

    A secret-store or second-transaction failure leaves REQUESTED durable.
    Retrying with the same actor/key resumes with the same secret reference.
    """
    if (not isinstance(idempotency_key, str) or not 1 <= len(idempotency_key) <= 100
            or not idempotency_key.strip() or device_kind not in ("SIMULATED", "PHYSICAL")
            or action not in ("ENROLL", "ROTATE")):
        raise InvalidReferenceError("Invalid enrollment request")
    if (device_kind == "PHYSICAL" and
            current_app.config.get("EM1_PHYSICAL_TEST_PREP_ENABLED") is not True):
        raise ConfigurationError("Physical onboarding is disabled")
    fingerprint = hashlib.sha256(json.dumps(
        {"device_id": device_id, "device_kind": device_kind, "action": action},
        sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    try:
        require_administrator(actor_id)
        device = lock_device_row(device_id)
        existing = db.session.execute(select(DeviceEnrollment).where(
            DeviceEnrollment.actor_id == actor_id,
            DeviceEnrollment.idempotency_key == idempotency_key)).scalar_one_or_none()
        if existing is not None:
            if existing.request_fingerprint != fingerprint:
                raise ConflictError("Idempotency key was used for another enrollment")
            enrollment_id = existing.enrollment_id
            db.session.rollback()
            return resume_enrollment(enrollment_id, actor_id=actor_id,
                                     secret_store=secret_store)
        if device.room is None or not device.room.is_active \
                or device.registration_status not in ("PENDING", "REGISTERED"):
            raise ConflictError("Device must be assigned to an active room")
        # The Nano EEPROM and existing ASCII STATUS uplink have fixed
        # identity fields. Fail before creating a durable enrollment.
        if device_kind == "PHYSICAL" and (
                not isinstance(device.device_id, str)
                or not 1 <= len(device.device_id) <= 20
                or not device.device_id.isascii() or not device.device_id.isprintable()
                or "|" in device.device_id
                or not isinstance(device.room.room_number, str)
                or not 1 <= len(device.room.room_number) <= 11
                or not device.room.room_number.isascii()
                or not device.room.room_number.isprintable()
                or "|" in device.room.room_number):
            raise ConflictError("Physical Nano identity exceeds the supported ASCII format")
        profile = db.session.get(DeviceProvisioningProfile, device_id)
        if profile is not None and profile.device_kind != device_kind:
            raise ConflictError("Device kind cannot change during enrollment")
        check_exposure(device.room_id, device.device_id)
        if db.session.execute(select(DeviceEnrollment.enrollment_id).where(
                DeviceEnrollment.device_id == device_id,
                DeviceEnrollment.stage.in_(OPEN_STAGES))).first():
            raise ConflictError("Device already has an open enrollment")
        active_http = db.session.execute(select(DeviceHttpCredential).where(
            DeviceHttpCredential.device_id == device_id,
            DeviceHttpCredential.state == "ACTIVE")).scalar_one_or_none()
        if action == "ENROLL" and (device.radio_key_id is not None or active_http is not None):
            raise ConflictError("Existing credentials require rotation or matching recovery")
        if action == "ENROLL" and device.radio_address is not None:
            prior = db.session.execute(select(DeviceEnrollment).where(
                DeviceEnrollment.device_id == device_id,
                DeviceEnrollment.radio_address == device.radio_address,
                DeviceEnrollment.stage.in_(("CANCELLED", "FAILED")))
                .limit(1)).scalar_one_or_none()
            if prior is None:
                raise ConflictError("Existing radio address requires matching recovery")
        if action == "ROTATE" and (device.registration_status != "REGISTERED"
                                    or device.radio_address is None
                                    or device.radio_key_id is None or active_http is None):
            raise ConflictError("Rotation requires active provisioned credentials")
        if db.session.get_bind().dialect.name == "postgresql":
            db.session.execute(text("SELECT pg_advisory_xact_lock(4261701)"))
        if action == "ENROLL":
            allocated = db.session.scalar(select(func.count(func.distinct(
                DeviceEnrollment.device_id))).where(
                    DeviceEnrollment.stage.in_((*OPEN_STAGES, "ACTIVE")))) or 0
            if allocated >= 5:
                raise ConflictError("Five Room Nodes are already enrolled")
        if action == "ROTATE" or device.radio_address is not None:
            address = device.radio_address
        else:
            occupied = set(db.session.scalars(select(RoomDevice.radio_address).where(
                RoomDevice.radio_address.is_not(None))).all())
            address = next((number for number in range(1, 65535)
                            if number not in occupied), None)
            if address is None:
                raise ConfigurationError("No radio address remains")
            device.radio_address = address
        radio_version = max(
            db.session.scalar(select(func.max(EmergencyRadioKeyVersion.key_id)).where(
                EmergencyRadioKeyVersion.device_id == device_id)) or 0,
            db.session.scalar(select(func.max(DeviceEnrollment.radio_key_id)).where(
                DeviceEnrollment.device_id == device_id)) or 0,
        ) + 1
        http_version = max(
            db.session.scalar(select(func.max(DeviceHttpCredential.version)).where(
                DeviceHttpCredential.device_id == device_id)) or 0,
            db.session.scalar(select(func.max(DeviceEnrollment.http_version)).where(
                DeviceEnrollment.device_id == device_id)) or 0,
        ) + 1
        if radio_version > 255 or http_version > 255:
            raise ConfigurationError("Device credential version limit reached")
        if profile is None:
            db.session.add(DeviceProvisioningProfile(device_id=device_id, device_kind=device_kind))
        enrollment = DeviceEnrollment(
            device_id=device_id, actor_id=actor_id, action=action, device_kind=device_kind,
            stage="REQUESTED", idempotency_key=idempotency_key,
            request_fingerprint=fingerprint, radio_address=address,
            radio_key_id=radio_version, http_version=http_version,
            secret_ref=str(uuid4()))
        db.session.add(enrollment)
        db.session.flush()
        _audit(enrollment, "DEVICE_ENROLLMENT_REQUESTED", action=action,
               radio_address=address, radio_key_id=radio_version,
               http_version=http_version)
        enrollment_id = enrollment.enrollment_id
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return resume_enrollment(enrollment_id, actor_id=actor_id,
                             secret_store=secret_store)


def resume_enrollment(enrollment_id, *, actor_id, secret_store):
    """External get-or-create is stable across process and transaction failure."""
    require_administrator(actor_id)
    enrollment = db.session.get(DeviceEnrollment, enrollment_id)
    if enrollment is None:
        raise NotFoundError("Enrollment not found")
    reference = enrollment.secret_ref
    stage = enrollment.stage
    db.session.rollback()
    if stage != "REQUESTED":
        return read_enrollment(enrollment_id, actor_id=actor_id)
    material = secret_store.get_or_create(reference)
    if (material is None or not isinstance(material.http_key, str)
            or len(material.http_key) < 40 or not isinstance(material.radio_key, bytes)
            or len(material.radio_key) != 32):
        raise ConfigurationError("External enrollment secret store returned invalid material")
    try:
        enrollment = db.session.get(DeviceEnrollment, enrollment_id)
        device = lock_device_row(enrollment.device_id)
        enrollment = db.session.execute(select(DeviceEnrollment).where(
            DeviceEnrollment.enrollment_id == enrollment_id).with_for_update()
            .execution_options(populate_existing=True)).scalar_one()
        if enrollment.stage != "REQUESTED":
            result = _snapshot(enrollment)
            db.session.rollback()
            return result
        if device.radio_address != enrollment.radio_address:
            raise ConflictError("Device radio address changed during staging")
        check_exposure(device.room_id, device.device_id)
        db.session.add(DeviceHttpCredential(
            device_id=device.device_id, version=enrollment.http_version,
            credential_hash=hash_device_key(material.http_key), state="STAGED"))
        db.session.add(EmergencyRadioKeyVersion(
            device_id=device.device_id, key_id=enrollment.radio_key_id, state="STAGED"))
        enrollment.stage = "STAGED"
        _audit(enrollment, "DEVICE_ENROLLMENT_STAGED")
        result = _snapshot(enrollment)
        db.session.commit()
        return result
    except Exception:
        db.session.rollback()
        raise


def read_enrollment(enrollment_id, *, actor_id):
    require_administrator(actor_id)
    enrollment = db.session.get(DeviceEnrollment, enrollment_id)
    if enrollment is None:
        raise NotFoundError("Enrollment not found")
    return _snapshot(enrollment)


def issue_configuration(enrollment_id, *, actor_id, reference, secret_store=None):
    require_administrator(actor_id)
    if not isinstance(reference, str) or not 1 <= len(reference.strip()) <= 120:
        raise InvalidReferenceError("Configuration reference is required")
    try:
        row = db.session.get(DeviceEnrollment, enrollment_id)
        device = lock_device_row(row.device_id) if row else None
        if device is None:
            raise NotFoundError("Enrollment not found")
        row = db.session.execute(select(DeviceEnrollment).where(
            DeviceEnrollment.enrollment_id == enrollment_id).with_for_update()
            .execution_options(populate_existing=True)).scalar_one()
        check_exposure(device.room_id, device.device_id)
        if row.stage == "CONFIGURATION_ISSUED" and row.configuration_reference == reference:
            result = _snapshot(row)
            db.session.rollback()
            return result
        if row.stage != "STAGED":
            raise ConflictError("Enrollment must be staged before configuration issuance")
        if secret_store is not None and secret_store.get(row.secret_ref) is None:
            raise ConflictError("Staged enrollment secrets are unavailable")
        row.stage = "CONFIGURATION_ISSUED"
        row.configuration_reference = reference.strip()
        row.configuration_issued_at = _now()
        _audit(row, "DEVICE_CONFIGURATION_ISSUED", actor_id=actor_id)
        result = _snapshot(row)
        db.session.commit()
        return result
    except Exception:
        db.session.rollback()
        raise


def activate_enrollment(enrollment_id, *, actor_id, secret_store):
    require_administrator(actor_id)
    try:
        row = db.session.get(DeviceEnrollment, enrollment_id)
        device = lock_device_row(row.device_id) if row else None
        if device is None:
            raise NotFoundError("Enrollment not found")
        row = db.session.execute(select(DeviceEnrollment).where(
            DeviceEnrollment.enrollment_id == enrollment_id).with_for_update()
            .execution_options(populate_existing=True)).scalar_one()
        if row.stage == "ACTIVE":
            result = _snapshot(row)
            db.session.rollback()
            return result
        if (row.device_kind == "PHYSICAL" and
                current_app.config.get("EM1_PHYSICAL_TEST_PREP_ENABLED") is not True):
            raise ConfigurationError("Physical node activation is disabled")
        if row.stage != "VERIFIED" or secret_store.get(row.secret_ref) is None:
            raise ConflictError("Verified enrollment and external keys are required")
        check_exposure(device.room_id, device.device_id)
        old_http = db.session.execute(select(DeviceHttpCredential).where(
            DeviceHttpCredential.device_id == device.device_id,
            DeviceHttpCredential.state == "ACTIVE").with_for_update()).scalar_one_or_none()
        old_radio = db.session.execute(select(EmergencyRadioKeyVersion).where(
            EmergencyRadioKeyVersion.device_id == device.device_id,
            EmergencyRadioKeyVersion.state == "ACTIVE").with_for_update()).scalar_one_or_none()
        if old_http is not None:
            old_http.state, old_http.revoked_at = "REVOKED", _now()
        if old_radio is not None:
            old_radio.state, old_radio.retired_at = "RETIRED", _now()
        db.session.flush()
        new_http = db.session.get(DeviceHttpCredential, (device.device_id, row.http_version))
        new_radio = db.session.get(EmergencyRadioKeyVersion, (device.device_id, row.radio_key_id))
        if new_http is None or new_radio is None \
                or new_http.state != "STAGED" or new_radio.state != "STAGED":
            raise ConflictError("Staged credential versions are unavailable")
        new_http.state, new_http.activated_at = "ACTIVE", _now()
        new_radio.state = "ACTIVE"
        device.radio_key_id = row.radio_key_id
        device.registration_status = "REGISTERED"
        row.stage, row.activated_at = "ACTIVE", _now()
        _audit(row, "DEVICE_ENROLLMENT_ACTIVATED", actor_id=actor_id)
        result = _snapshot(row)
        db.session.commit()
        return result
    except Exception:
        db.session.rollback()
        raise


def revoke_credentials(device_id, *, actor_id, reason):
    require_administrator(actor_id)
    if not isinstance(reason, str) or not reason.strip():
        raise InvalidReferenceError("Revocation reason is required")
    try:
        device = lock_device_row(device_id)
        if db.session.get(DeviceProvisioningProfile, device_id) is None:
            raise ConflictError("Device has no dynamic provisioning profile")
        check_exposure(device.room_id, device.device_id)
        if db.session.execute(select(DeviceEnrollment.enrollment_id).where(
                DeviceEnrollment.device_id == device_id,
                DeviceEnrollment.stage.in_(OPEN_STAGES))).first():
            raise ConflictError("Cancel open enrollment before revoking credentials")
        http = db.session.execute(select(DeviceHttpCredential).where(
            DeviceHttpCredential.device_id == device_id,
            DeviceHttpCredential.state == "ACTIVE").with_for_update()).scalar_one_or_none()
        radio = db.session.execute(select(EmergencyRadioKeyVersion).where(
            EmergencyRadioKeyVersion.device_id == device_id,
            EmergencyRadioKeyVersion.state == "ACTIVE").with_for_update()).scalar_one_or_none()
        if device.registration_status == "DEACTIVATED" and http is None and radio is None:
            db.session.rollback()
            return
        now = _now()
        if http is not None:
            http.state, http.revoked_at = "REVOKED", now
        if radio is not None:
            radio.state, radio.retired_at = "RETIRED", now
        device.registration_status = "DEACTIVATED"
        add_log(category="AUDIT", event_type="DEVICE_CREDENTIALS_REVOKED",
                source_key=f"device_revoke:{device_id}:{uuid4()}",
                actor_id=str(actor_id), device_id=device_id,
                resource_type="room_device", resource_id=device_id,
                details={"reason": reason.strip()[:500]})
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise


def cancel_enrollment(enrollment_id, *, device_id, actor_id, reason):
    """Retain the allocated address and all evidence; retire staged versions."""
    require_administrator(actor_id)
    if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 500:
        raise InvalidReferenceError("Cancellation reason is required (1-500 characters)")
    try:
        device = lock_device_row(device_id)
        row = db.session.execute(select(DeviceEnrollment).where(
            DeviceEnrollment.enrollment_id == enrollment_id,
            DeviceEnrollment.device_id == device_id).with_for_update()
            .execution_options(populate_existing=True)).scalar_one_or_none()
        if row is None:
            raise NotFoundError("Enrollment not found for device")
        if row.stage == "CANCELLED":
            result = _snapshot(row)
            db.session.rollback()
            return result
        if row.stage not in OPEN_STAGES:
            raise ConflictError("Only an incomplete enrollment can be cancelled")
        check_exposure(device.room_id, device.device_id)
        now = _now()
        for challenge in db.session.scalars(select(DeviceEnrollmentChallenge).where(
                DeviceEnrollmentChallenge.enrollment_id == enrollment_id,
                DeviceEnrollmentChallenge.used_at.is_(None),
                DeviceEnrollmentChallenge.invalidated_at.is_(None)).with_for_update()):
            challenge.invalidated_at = now
        http = db.session.get(DeviceHttpCredential, (device_id, row.http_version))
        radio = db.session.get(EmergencyRadioKeyVersion, (device_id, row.radio_key_id))
        if http is not None and http.state == "STAGED":
            http.state, http.revoked_at = "REVOKED", now
        if radio is not None and radio.state == "STAGED":
            radio.state, radio.retired_at = "RETIRED", now
        row.stage = "CANCELLED"
        _audit(row, "DEVICE_ENROLLMENT_CANCELLED", actor_id=actor_id,
               reason=reason.strip())
        result = _snapshot(row)
        db.session.commit()
        return result
    except Exception:
        db.session.rollback()
        raise
