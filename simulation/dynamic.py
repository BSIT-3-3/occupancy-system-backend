"""Loopback-only discovery for dynamically provisioned development Room Nodes."""

import hashlib
import hmac
import json
import os
import secrets
from functools import wraps
from pathlib import Path

from alembic.script import ScriptDirectory
from alembic.script.revision import RevisionError
from flask import Blueprint, current_app, jsonify, request
from sqlalchemy import select, text

from api.responses import error_response, service_error_response
from database.extensions import db
from database.models.device_provisioning import (
    DeviceEnrollment,
    DeviceHttpCredential,
    DeviceProvisioningProfile,
)
from database.models.emergency_broadcast import EmergencyRadioKeyVersion
from database.models.room_device import RoomDevice
from services.device.provisioning_secrets import (
    DirectoryEnrollmentSecrets,
    EnrollmentRadioKeyProvider,
)
from services.device.provisioning_verification import create_challenge
from services.errors import ServiceError

dynamic_simulator_bp = Blueprint("em1_dynamic_simulator", __name__,
                                 url_prefix="/api/em1/development")

REQUIRED_PROVISIONING_REVISION = "f4e8c2a19b67"


def has_provisioning_revision(revision):
    """Accept the approved provisioning revision and its known descendants."""
    if not isinstance(revision, str) or not revision:
        return False
    migrations = Path(__file__).resolve().parents[1] / "migrations"
    script = ScriptDirectory(str(migrations))
    try:
        return any(item.revision == REQUIRED_PROVISIONING_REVISION
                   for item in script.iterate_revisions(
                       revision, REQUIRED_PROVISIONING_REVISION, inclusive=True))
    except RevisionError:
        return False


def agent_path():
    return Path(os.getenv("EM1_DEV_AGENT_PATH", ".simulator/em1-dynamic-agent.json")).resolve()


def _validate_agent(data, identity):
    if (not isinstance(data, dict) or set(data) != {
            "version", "database_identity", "agent_secret", "claim_secret"}
            or data["version"] != 1 or data["database_identity"] != identity):
        raise ValueError("Dynamic simulator agent is paired to another database")
    for field in ("agent_secret", "claim_secret"):
        value = data[field]
        if not isinstance(value, str) or len(value) != 64:
            raise ValueError("Invalid dynamic simulator agent configuration")
        try:
            bytes.fromhex(value)
        except ValueError as error:
            raise ValueError("Invalid dynamic simulator agent configuration") from error
    return data


def load_agent(identity):
    path = agent_path()
    if path.is_symlink() or not path.is_file():
        raise ValueError("Dynamic simulator agent file is unavailable")
    return _validate_agent(json.loads(path.read_text(encoding="utf-8")), identity)


def ensure_agent(identity):
    """Create once, with a private directory, or validate the existing pairing."""
    path = agent_path()
    if path.exists() or path.is_symlink():
        return load_agent(identity)
    path.parent.mkdir(parents=True, exist_ok=True)
    DirectoryEnrollmentSecrets(path.parent)._protect_directory()
    data = {"version": 1, "database_identity": identity,
            "agent_secret": secrets.token_hex(32), "claim_secret": secrets.token_hex(32)}
    try:
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
                       "w", encoding="utf-8") as stream:
            json.dump(data, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError:
        return load_agent(identity)
    return data


class DynamicDeviceSet:
    """Membership adapter for existing cross-protocol publication and gateway gates."""

    def __contains__(self, device_id):
        return db.session.execute(select(DeviceEnrollment.enrollment_id).where(
            DeviceEnrollment.device_id == device_id,
            DeviceEnrollment.device_kind == "SIMULATED",
            DeviceEnrollment.stage == "ACTIVE").limit(1)).first() is not None


class DynamicPhysicalDeviceSet:
    """Only activated physical enrollments can use controlled EM1 gateway APIs."""

    def __contains__(self, device_id):
        if current_app.config.get("EM1_PHYSICAL_TEST_TRANSMIT_ENABLED") is not True:
            return False
        return db.session.execute(select(DeviceEnrollment.enrollment_id).where(
            DeviceEnrollment.device_id == device_id,
            DeviceEnrollment.device_kind == "PHYSICAL",
            DeviceEnrollment.stage == "ACTIVE").limit(1)).first() is not None


def _agent_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if (current_app.config.get("EM1_DEV_DYNAMIC_ACTIVE") is not True
                or request.remote_addr not in ("127.0.0.1", "::1")):
            return error_response("Development simulator is unavailable", 404)
        supplied = request.headers.get("X-Simulator-Agent")
        expected = current_app.config.get("EM1_DEV_AGENT_SECRET")
        if (not isinstance(supplied, str) or not isinstance(expected, str)
                or not hmac.compare_digest(supplied, expected)):
            return error_response("Invalid simulator agent", 401)
        return view(*args, **kwargs)
    return wrapped


@dynamic_simulator_bp.get("/devices")
@_agent_required
def discover_devices():
    """Return routing and secret references, never raw keys or HTTP credentials."""
    store = current_app.config["EM1_DEV_SECRET_STORE"]
    rows = db.session.scalars(select(DeviceProvisioningProfile).where(
        DeviceProvisioningProfile.device_kind == "SIMULATED").order_by(
            DeviceProvisioningProfile.device_id)).all()
    devices = []
    addresses = set()
    room_numbers = set()
    for profile in rows:
        device = db.session.get(RoomDevice, profile.device_id)
        if device is None or device.room is None or not device.room.is_active:
            continue
        enrollments = db.session.scalars(select(DeviceEnrollment).where(
            DeviceEnrollment.device_id == device.device_id,
            DeviceEnrollment.stage.in_(("ACTIVE", "CONFIGURATION_ISSUED", "VERIFIED")))
            .order_by(DeviceEnrollment.enrollment_id)).all()
        if not enrollments:
            continue
        if device.registration_status not in ("PENDING", "REGISTERED"):
            continue
        room_number = device.room.room_number
        if (not isinstance(room_number, str) or not room_number or "|" in room_number
                or not room_number.isascii() or device.radio_address is None):
            return error_response("Invalid dynamic simulator routing", 409)
        if device.radio_address in addresses or room_number in room_numbers:
            return error_response("Duplicate dynamic simulator routing", 409)
        addresses.add(device.radio_address)
        room_numbers.add(room_number)
        active_http = db.session.scalar(select(DeviceHttpCredential).where(
            DeviceHttpCredential.device_id == device.device_id,
            DeviceHttpCredential.state == "ACTIVE"))
        active_radio = (db.session.get(EmergencyRadioKeyVersion,
                                      (device.device_id, device.radio_key_id))
                        if device.radio_key_id is not None else None)
        active = (next((row for row in enrollments
                        if row.stage == "ACTIVE" and active_http is not None
                        and row.http_version == active_http.version
                        and row.radio_key_id == device.radio_key_id), None)
                  if device.registration_status == "REGISTERED" and active_radio is not None
                  and active_radio.state == "ACTIVE" else None)
        versions = []
        for row in enrollments:
            try:
                material = store.get(row.secret_ref)
            except (OSError, ValueError):
                return error_response("Dynamic simulator secrets are unavailable", 409)
            if material is None:
                return error_response("Dynamic simulator secrets are unavailable", 409)
            versions.append({"enrollment_id": row.enrollment_id,
                             "stage": row.stage, "radio_key_id": row.radio_key_id,
                             "secret_ref": row.secret_ref,
                             "http_verified": row.http_verified_at is not None,
                             "radio_verified": row.radio_verified_at is not None})
        devices.append({"device_id": device.device_id, "room_id": device.room_id,
                        "room_number": room_number, "radio_address": device.radio_address,
                        "active_enrollment_id": active.enrollment_id if active else None,
                        "versions": versions})
    if len(devices) > 5:
        return error_response("Five-node simulator capacity exceeded", 409)
    return jsonify({"version": 1, "devices": devices})


@dynamic_simulator_bp.post("/enrollments/<int:enrollment_id>/challenges")
@_agent_required
def agent_challenge(enrollment_id):
    """Issue proof challenge only after admin-authorized configuration issuance."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or set(data) != {"purpose"}:
        return error_response("Purpose is required", 400)
    row = db.session.get(DeviceEnrollment, enrollment_id)
    if row is None or row.device_kind != "SIMULATED":
        return error_response("Enrollment not found", 404)
    try:
        return jsonify(create_challenge(enrollment_id, actor_id=row.actor_id,
                                        purpose=data["purpose"]))
    except ServiceError as error:
        return service_error_response(error)


def configure_dynamic_app(app, identity):
    """Fail closed before registering simulator routes or writing agent material."""
    if app.testing:
        raise ValueError("Normal development simulation must keep Flask TESTING disabled")
    if (app.config.get("DEVICE_PROVISIONING_API_ENABLED") is not True
            or app.config.get("DEVICE_DYNAMIC_CREDENTIALS_ENABLED") is not True):
        raise ValueError("Dynamic provisioning API and HTTP authentication must be explicitly enabled")
    url = app.config["SQLALCHEMY_DATABASE_URI"]
    if (url.database != identity["database"] or url.host != identity["host"]
            or (url.port or 5432) != identity["port"]):
        raise ValueError("Dynamic simulator database identity does not match configuration")
    with app.app_context():
        revision = db.session.scalar(text("SELECT version_num FROM alembic_version"))
        db.session.rollback()
    if not has_provisioning_revision(revision):
        raise ValueError("Dynamic simulator requires the approved provisioning migration")
    path = app.config.get("DEVICE_PROVISIONING_SECRET_DIR")
    if not isinstance(path, str) or not path.strip():
        raise ValueError("Dynamic simulator secret directory is required")
    store = DirectoryEnrollmentSecrets(path)
    agent = ensure_agent(identity)
    app.config.update(EM1_SIMULATION_API_ENABLED=True, EM1_DEV_SIMULATION_ACTIVE=True,
                      EM1_DEV_DYNAMIC_ACTIVE=True, EM1_DEV_AGENT_SECRET=agent["agent_secret"],
                      EM1_DEV_SECRET_STORE=store,
                      EM1_CLAIM_DERIVATION_KEY=bytes.fromhex(agent["claim_secret"]),
                      EM1_RADIO_KEY_PROVIDER=EnrollmentRadioKeyProvider(store),
                      EM1_DEV_PROVISIONED_DEVICE_IDS=DynamicDeviceSet(),
                      EM1_DEV_PHYSICAL_DEVICE_IDS=DynamicPhysicalDeviceSet())
    app.register_blueprint(dynamic_simulator_bp)
    return hashlib.sha256(bytes.fromhex(agent["agent_secret"])).hexdigest()
