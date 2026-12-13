"""Bounded, domain-separated credential possession proofs for simulated nodes."""

import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from flask import current_app
from sqlalchemy import select

from database.extensions import db
from database.models.device_provisioning import (
    DeviceEnrollment,
    DeviceEnrollmentChallenge,
)
from services.activity_log.logs import add_log
from services.emergency_command.eligibility import (
    check_exposure,
    lock_device_row,
    require_administrator,
)
from services.errors import (
    ConfigurationError,
    ConflictError,
    InvalidReferenceError,
    NotFoundError,
)


def _utc(value):
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def proof_for_testing(material, *, device_id, enrollment_id, purpose, nonce_hex):
    """Shared proof formula for a trusted simulator adapter; never an admin API."""
    key = material.http_key.encode("ascii") if purpose == "HTTP" else material.radio_key
    body = (b"DEV-PROV-" + purpose.encode("ascii") + b"-v1\x00"
            + device_id.encode("utf-8") + b"\x00"
            + enrollment_id.to_bytes(8, "big") + bytes.fromhex(nonce_hex))
    return hmac.new(key, body, hashlib.sha256).hexdigest()


def create_challenge(enrollment_id, *, actor_id, purpose, now=None):
    require_administrator(actor_id)
    if purpose not in ("HTTP", "RADIO"):
        raise InvalidReferenceError("Invalid verification purpose")
    now = _utc(now or datetime.now(UTC))
    try:
        enrollment = db.session.get(DeviceEnrollment, enrollment_id)
        if enrollment is None:
            raise NotFoundError("Enrollment not found")
        device = lock_device_row(enrollment.device_id)
        enrollment = db.session.execute(select(DeviceEnrollment).where(
            DeviceEnrollment.enrollment_id == enrollment_id).with_for_update()
            .execution_options(populate_existing=True)).scalar_one()
        if (enrollment.device_kind == "PHYSICAL" and
                current_app.config.get("EM1_PHYSICAL_TEST_PREP_ENABLED") is not True):
            raise ConfigurationError("Physical provisioning verification is disabled")
        if enrollment.stage != "CONFIGURATION_ISSUED":
            raise ConflictError("Configuration must be issued before verification")
        check_exposure(device.room_id, device.device_id)
        prior = db.session.execute(select(DeviceEnrollmentChallenge).where(
            DeviceEnrollmentChallenge.enrollment_id == enrollment_id,
            DeviceEnrollmentChallenge.purpose == purpose,
            DeviceEnrollmentChallenge.used_at.is_(None),
            DeviceEnrollmentChallenge.invalidated_at.is_(None)).with_for_update()).scalar_one_or_none()
        if prior is not None:
            prior.invalidated_at = now
            db.session.flush()
        nonce = secrets.token_bytes(32)
        challenge = DeviceEnrollmentChallenge(
            challenge_id=str(uuid4()), enrollment_id=enrollment_id, purpose=purpose,
            nonce_hash=hashlib.sha256(nonce).hexdigest(),
            expires_at=now + timedelta(seconds=60), attempts=0)
        db.session.add(challenge)
        add_log(category="AUDIT", event_type="DEVICE_VERIFICATION_CHALLENGE_ISSUED",
                source_key=f"device_challenge:{challenge.challenge_id}",
                actor_id=str(actor_id), device_id=device.device_id,
                resource_type="device_enrollment", resource_id=str(enrollment_id),
                details={"purpose": purpose})
        db.session.commit()
        return {"challenge_id": challenge.challenge_id, "device_id": device.device_id,
                "enrollment_id": enrollment_id, "purpose": purpose,
                "nonce_hex": nonce.hex(), "expires_at": challenge.expires_at}
    except Exception:
        db.session.rollback()
        raise


def verify_proof(device_id, enrollment_id, challenge_id, *, nonce_hex, proof_hex,
                 verifier_id, secret_store, now=None):
    """Called only by a trusted simulator adapter in this phase.

    A future physical adapter needs firmware-backed proof and its own transport
    authentication. Ordinary administrator status updates cannot call this.
    """
    if (not isinstance(verifier_id, str) or not verifier_id.strip()
            or not isinstance(nonce_hex, str) or len(nonce_hex) != 64
            or not isinstance(proof_hex, str) or len(proof_hex) != 64):
        raise InvalidReferenceError("Invalid verification proof")
    try:
        nonce = bytes.fromhex(nonce_hex)
        bytes.fromhex(proof_hex)
    except ValueError as error:
        raise InvalidReferenceError("Invalid verification proof") from error
    now = _utc(now or datetime.now(UTC))
    try:
        device = lock_device_row(device_id)
        enrollment = db.session.execute(select(DeviceEnrollment).where(
            DeviceEnrollment.enrollment_id == enrollment_id).with_for_update()
            .execution_options(populate_existing=True)).scalar_one_or_none()
        if enrollment is None or enrollment.device_id != device_id:
            raise NotFoundError("Enrollment does not belong to device")
        if (enrollment.device_kind == "PHYSICAL" and
                current_app.config.get("EM1_PHYSICAL_TEST_PREP_ENABLED") is not True):
            raise ConfigurationError("Physical provisioning verification is disabled")
        if enrollment.stage != "CONFIGURATION_ISSUED":
            raise ConflictError("Enrollment is not awaiting verification")
        check_exposure(device.room_id, device.device_id)
        challenge = db.session.execute(select(DeviceEnrollmentChallenge).where(
            DeviceEnrollmentChallenge.challenge_id == challenge_id,
            DeviceEnrollmentChallenge.enrollment_id == enrollment_id).with_for_update()
            .execution_options(populate_existing=True)).scalar_one_or_none()
        if challenge is None or challenge.used_at is not None or challenge.invalidated_at is not None:
            raise ConflictError("Challenge is unavailable or already used")
        if _utc(challenge.expires_at) <= now:
            challenge.invalidated_at = now
            db.session.commit()
            return {"verified": False, "reason": "EXPIRED"}
        material = secret_store.get(enrollment.secret_ref)
        if material is None:
            raise ConfigurationError("External enrollment secrets are unavailable")
        expected = proof_for_testing(material, device_id=device_id,
                                     enrollment_id=enrollment_id,
                                     purpose=challenge.purpose, nonce_hex=nonce_hex)
        valid = (hashlib.sha256(nonce).hexdigest() == challenge.nonce_hash
                 and hmac.compare_digest(proof_hex.lower(), expected))
        if not valid:
            challenge.attempts += 1
            if challenge.attempts >= 3:
                challenge.invalidated_at = now
            add_log(category="AUDIT", event_type="DEVICE_VERIFICATION_REJECTED",
                    source_key=f"device_proof_rejected:{uuid4()}", device_id=device_id,
                    resource_type="device_enrollment", resource_id=str(enrollment_id),
                    details={"purpose": challenge.purpose, "verifier": verifier_id[:50]})
            remaining = 3 - challenge.attempts
            db.session.commit()
            return {"verified": False, "reason": "INVALID_PROOF",
                    "attempts_remaining": remaining}
        challenge.used_at = now
        if challenge.purpose == "HTTP":
            enrollment.http_verified_at = now
        else:
            enrollment.radio_verified_at = now
        if enrollment.http_verified_at is not None and enrollment.radio_verified_at is not None:
            enrollment.stage, enrollment.verified_at = "VERIFIED", now
        add_log(category="AUDIT", event_type="DEVICE_CREDENTIAL_VERIFIED",
                source_key=f"device_proof:{challenge.challenge_id}", device_id=device_id,
                resource_type="device_enrollment", resource_id=str(enrollment_id),
                details={"purpose": challenge.purpose, "verifier": verifier_id[:50]})
        stage = enrollment.stage
        db.session.commit()
        return {"verified": True, "stage": stage}
    except Exception:
        db.session.rollback()
        raise
