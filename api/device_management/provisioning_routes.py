"""Explicitly gated Device Management API for simulated-node provisioning."""

from functools import wraps
from subprocess import CalledProcessError

from flask import current_app, request
from flask_jwt_extended import get_jwt_identity
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm.exc import NoResultFound

from api.device_management.routes import device_management_bp
from api.responses import (
    database_error_response,
    error_response,
    service_error_response,
    success_response,
    unexpected_error_response,
)
from api.security import admin_required
from database.extensions import db, limiter
from database.models.device_provisioning import DeviceProvisioningProfile
from services.device import provisioning as service
from services.device import provisioning_verification as verification
from services.device.provisioning_secrets import DirectoryEnrollmentSecrets
from services.errors import ConfigurationError, ServiceError
from services.security.rate_limits import READ, WRITE


def provisioning_enabled(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if current_app.config.get("DEVICE_PROVISIONING_API_ENABLED") is not True:
            return error_response("Device provisioning API is disabled", 503)
        return view(*args, **kwargs)
    return wrapped


def _store():
    path = current_app.config.get("DEVICE_PROVISIONING_SECRET_DIR")
    if not isinstance(path, str) or not path.strip():
        raise ConfigurationError("Development provisioning secret store is not configured")
    return DirectoryEnrollmentSecrets(path)


def _body(required, allowed):
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return None, error_response("JSON object required", 400)
    missing = set(required) - set(data)
    extra = set(data) - set(allowed)
    if missing or extra:
        return None, error_response("Invalid request fields", 400,
                                    missing=sorted(missing), unsupported=sorted(extra))
    return data, None


def _idempotency():
    key = request.headers.get("Idempotency-Key")
    if not isinstance(key, str) or not 1 <= len(key.strip()) <= 100:
        return None, error_response("Idempotency-Key header is required", 400)
    return key.strip(), None


def _admin_id():
    return int(get_jwt_identity())


def _invoke(operation, method, *args, **kwargs):
    try:
        return success_response(method(*args, **kwargs))
    except ServiceError as error:
        return service_error_response(error)
    except NoResultFound:
        return error_response("Device or enrollment not found", 404)
    except IntegrityError as error:
        return database_error_response(operation, error,
                                       conflict_message="Provisioning request conflicts with current state")
    except SQLAlchemyError as error:
        return database_error_response(operation, error)
    except (OSError, ValueError, CalledProcessError) as error:
        # External secret-store errors are deliberately opaque to API callers.
        return unexpected_error_response(operation, error)


def _invoke_with_store(operation, method, *args, **kwargs):
    try:
        kwargs["secret_store"] = _store()
    except ServiceError as error:
        return service_error_response(error)
    return _invoke(operation, method, *args, **kwargs)


def _matching(device_id, enrollment_id):
    row = service.read_enrollment(enrollment_id, actor_id=_admin_id())
    if row["device_id"] != device_id:
        return None, error_response("Enrollment not found for device", 404)
    return row, None


@device_management_bp.get("/devices/<device_id>/provisioning")
@limiter.limit(READ)
@admin_required
@provisioning_enabled
def get_provisioning_status(device_id):
    """Read non-secret status, missing requirements, eligibility, and actions.
    ---
    tags: [Device Management Provisioning]
    security: [{Bearer: []}]
    parameters: [{in: path, name: device_id, type: string, required: true}]
    responses:
      200: {description: Non-secret provisioning status and available actions}
      401: {description: Authentication required}
      403: {description: Administrator required}
      503: {description: Provisioning API disabled}
    """
    return _invoke_with_store("device.provisioning.status", service.read_provisioning_status,
                   device_id, actor_id=_admin_id())


@device_management_bp.post("/devices/<device_id>/enrollments")
@limiter.limit(WRITE)
@admin_required
@provisioning_enabled
def start_device_enrollment(device_id):
    """Start or replay an enrollment with a stable idempotency key.
    ---
    tags: [Device Management Provisioning]
    security: [{Bearer: []}]
    parameters:
      - {in: path, name: device_id, type: string, required: true}
      - {in: header, name: Idempotency-Key, type: string, required: true}
      - in: body
        name: body
        required: true
        schema:
          type: object
          required: [device_kind]
          properties:
            device_kind: {type: string, enum: [SIMULATED, PHYSICAL]}
    responses:
      200: {description: Non-secret enrollment snapshot; replay returns the same operation}
      409: {description: Lifecycle, exposure, or idempotency conflict}
    """
    data, error = _body(("device_kind",), ("device_kind",))
    if error:
        return error
    if data["device_kind"] not in ("SIMULATED", "PHYSICAL"):
        return error_response("Invalid device kind", 400)
    if (data["device_kind"] == "PHYSICAL" and
            current_app.config.get("EM1_PHYSICAL_TEST_PREP_ENABLED") is not True):
        return error_response("Physical provisioning is disabled", 409)
    key, error = _idempotency()
    if error:
        return error
    return _invoke_with_store("device.provisioning.enroll", service.start_enrollment,
                   device_id, actor_id=_admin_id(), idempotency_key=key,
                   device_kind=data["device_kind"])


@device_management_bp.post("/devices/<device_id>/credentials/rotate")
@limiter.limit(WRITE)
@admin_required
@provisioning_enabled
def rotate_device_credentials(device_id):
    """Stage fresh credential versions; retain active versions until verification.
    ---
    tags: [Device Management Provisioning]
    security: [{Bearer: []}]
    parameters:
      - {in: path, name: device_id, type: string, required: true}
      - {in: header, name: Idempotency-Key, type: string, required: true}
      - {in: body, name: body, required: true, schema: {type: object}}
    responses:
      200: {description: Non-secret staged rotation snapshot}
      409: {description: Device not active or another enrollment is open}
    """
    _data, error = _body((), ())
    if error:
        return error
    key, error = _idempotency()
    if error:
        return error
    profile = db.session.get(DeviceProvisioningProfile, device_id)
    kind = profile.device_kind if profile else "SIMULATED"
    return _invoke_with_store("device.provisioning.rotate", service.start_enrollment,
                   device_id, actor_id=_admin_id(), idempotency_key=key,
                   device_kind=kind, action="ROTATE")


@device_management_bp.post("/devices/<device_id>/enrollments/<int:enrollment_id>/resume")
@limiter.limit(WRITE)
@admin_required
@provisioning_enabled
def resume_device_enrollment(device_id, enrollment_id):
    """Resume the original durable REQUESTED operation.
    ---
    tags: [Device Management Provisioning]
    security: [{Bearer: []}]
    parameters:
      - {in: path, name: device_id, type: string, required: true}
      - {in: path, name: enrollment_id, type: integer, required: true}
    responses:
      200: {description: Non-secret enrollment snapshot}
      404: {description: Enrollment not found for device}
    """
    try:
        _, error = _matching(device_id, enrollment_id)
        if error:
            return error
    except ServiceError as error:
        return service_error_response(error)
    return _invoke_with_store("device.provisioning.resume", service.resume_enrollment,
                   enrollment_id, actor_id=_admin_id())


@device_management_bp.post("/devices/<device_id>/enrollments/<int:enrollment_id>/configuration")
@limiter.limit(WRITE)
@admin_required
@provisioning_enabled
def issue_device_configuration(device_id, enrollment_id):
    """Record trusted out-of-band configuration issuance without returning keys.
    ---
    tags: [Device Management Provisioning]
    security: [{Bearer: []}]
    parameters:
      - {in: path, name: device_id, type: string, required: true}
      - {in: path, name: enrollment_id, type: integer, required: true}
      - in: body
        name: body
        required: true
        schema:
          type: object
          required: [reference]
          properties:
            reference: {type: string, maxLength: 120}
    responses:
      200: {description: Configuration issuance recorded}
      409: {description: Enrollment not staged or secrets unavailable}
    """
    data, error = _body(("reference",), ("reference",))
    if error:
        return error
    try:
        _, error = _matching(device_id, enrollment_id)
        if error:
            return error
    except ServiceError as error:
        return service_error_response(error)
    return _invoke_with_store("device.provisioning.configuration", service.issue_configuration,
                   enrollment_id, actor_id=_admin_id(), reference=data["reference"])


@device_management_bp.post("/devices/<device_id>/enrollments/<int:enrollment_id>/challenges")
@limiter.limit(WRITE)
@admin_required
@provisioning_enabled
def create_device_challenge(device_id, enrollment_id):
    """Issue a one-use, 60-second credential possession challenge.
    ---
    tags: [Device Management Provisioning]
    security: [{Bearer: []}]
    parameters:
      - {in: path, name: device_id, type: string, required: true}
      - {in: path, name: enrollment_id, type: integer, required: true}
      - in: body
        name: body
        required: true
        schema:
          type: object
          required: [purpose]
          properties:
            purpose: {type: string, enum: [HTTP, RADIO]}
    responses:
      200: {description: Challenge ID, nonce, purpose, and expiry}
      409: {description: Configuration has not been issued}
    """
    data, error = _body(("purpose",), ("purpose",))
    if error:
        return error
    try:
        _, error = _matching(device_id, enrollment_id)
        if error:
            return error
    except ServiceError as error:
        return service_error_response(error)
    return _invoke("device.provisioning.challenge", verification.create_challenge,
                   enrollment_id, actor_id=_admin_id(), purpose=data["purpose"])


@device_management_bp.post("/devices/<device_id>/enrollments/<int:enrollment_id>/proofs")
@limiter.limit("6 per minute")
@provisioning_enabled
def submit_device_proof(device_id, enrollment_id):
    """Verify a staged device's HMAC possession proof; no JWT is required.
    ---
    tags: [Device Management Provisioning]
    security: []
    parameters:
      - {in: path, name: device_id, type: string, required: true}
      - {in: path, name: enrollment_id, type: integer, required: true}
      - in: body
        name: body
        required: true
        schema:
          type: object
          required: [challenge_id, nonce_hex, proof_hex]
          properties:
            challenge_id: {type: string}
            nonce_hex: {type: string}
            proof_hex: {type: string}
    responses:
      200: {description: Verified state or bounded rejection reason}
      404: {description: Device and enrollment do not match}
      409: {description: Challenge unavailable, expired, or already used}
    """
    data, error = _body(("challenge_id", "nonce_hex", "proof_hex"),
                        ("challenge_id", "nonce_hex", "proof_hex"))
    if error:
        return error
    return _invoke_with_store("device.provisioning.proof", verification.verify_proof,
                   device_id, enrollment_id, data["challenge_id"],
                   nonce_hex=data["nonce_hex"], proof_hex=data["proof_hex"],
                   verifier_id="device-possession-proof")


@device_management_bp.post("/devices/<device_id>/enrollments/<int:enrollment_id>/activate")
@limiter.limit(WRITE)
@admin_required
@provisioning_enabled
def activate_device_enrollment(device_id, enrollment_id):
    """Atomically activate verified simulated credentials and registration.
    ---
    tags: [Device Management Provisioning]
    security: [{Bearer: []}]
    parameters:
      - {in: path, name: device_id, type: string, required: true}
      - {in: path, name: enrollment_id, type: integer, required: true}
    responses:
      200: {description: Active enrollment snapshot}
      409: {description: Verification incomplete or unresolved exposure}
    """
    try:
        _, error = _matching(device_id, enrollment_id)
        if error:
            return error
    except ServiceError as error:
        return service_error_response(error)
    return _invoke_with_store("device.provisioning.activate", service.activate_enrollment,
                   enrollment_id, actor_id=_admin_id())


@device_management_bp.post("/devices/<device_id>/enrollments/<int:enrollment_id>/cancel")
@limiter.limit(WRITE)
@admin_required
@provisioning_enabled
def cancel_device_enrollment(device_id, enrollment_id):
    """Cancel incomplete enrollment, retaining address and historical evidence.
    ---
    tags: [Device Management Provisioning]
    security: [{Bearer: []}]
    parameters:
      - {in: path, name: device_id, type: string, required: true}
      - {in: path, name: enrollment_id, type: integer, required: true}
      - in: body
        name: body
        required: true
        schema:
          type: object
          required: [reason]
          properties:
            reason: {type: string, maxLength: 500}
    responses:
      200: {description: Cancelled enrollment snapshot}
      409: {description: Enrollment active or emergency exposure unresolved}
    """
    data, error = _body(("reason",), ("reason",))
    if error:
        return error
    return _invoke("device.provisioning.cancel", service.cancel_enrollment,
                   enrollment_id, device_id=device_id, actor_id=_admin_id(),
                   reason=data["reason"])


@device_management_bp.post("/devices/<device_id>/credentials/revoke")
@limiter.limit(WRITE)
@admin_required
@provisioning_enabled
def revoke_device_credentials(device_id):
    """Revoke live credentials and deactivate after exposure checks.
    ---
    tags: [Device Management Provisioning]
    security: [{Bearer: []}]
    parameters:
      - {in: path, name: device_id, type: string, required: true}
      - in: body
        name: body
        required: true
        schema:
          type: object
          required: [reason]
          properties:
            reason: {type: string}
    responses:
      200: {description: Credentials revoked and device deactivated}
      409: {description: Open enrollment or unresolved exposure}
    """
    data, error = _body(("reason",), ("reason",))
    if error:
        return error
    return _invoke("device.provisioning.revoke", service.revoke_credentials,
                   device_id, actor_id=_admin_id(), reason=data["reason"])
