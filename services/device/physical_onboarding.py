"""Local, administrator-supervised USB installation for physical Room Nodes.

The Desktop calls this through a loopback-only API. Raw keys stay in the
backend secret store and USB stream; the response contains no secret material.
"""

import hashlib
import re
import threading
import time
from pathlib import Path

from flask import current_app
from serial.tools import list_ports
from sqlalchemy import select

from database.extensions import db
from database.models.device_provisioning import DeviceEnrollment
from database.models.room_device import RoomDevice
from services.activity_log.logs import add_log
from services.device import provisioning, provisioning_verification
from services.device.physical_usb import (
    UsbDiagnosticError,
    _query,
    _serial_port,
    _write_private_manifest,
    build_config,
    require_install_ack,
)
from services.device.provisioning_secrets import DirectoryEnrollmentSecrets
from services.emergency_command.eligibility import check_exposure, require_administrator
from services.errors import ConflictError, InvalidReferenceError, NotFoundError
from simulation.development import _database_identity

_usb_lock = threading.Lock()
_gateway_presence_lock = threading.Lock()
_GATEWAY_PRESENCE_TIMEOUT_SECONDS = 20


def available_ports():
    return [{"port": item.device, "description": item.description or "USB serial device"}
            for item in sorted(list_ports.comports(), key=lambda item: item.device)]


def manifest_directory():
    path = current_app.config.get("PHYSICAL_GATEWAY_MANIFEST_DIR") or ".simulator"
    directory = Path(path)
    if directory.is_symlink():
        raise ConflictError("Gateway configuration directory is not trusted")
    return directory.resolve()


def manifest_path(device_id):
    """Keep existing private files stable and use readable names for new nodes."""
    directory = manifest_directory()
    hashed = directory / ("physical-gateway-" +
        hashlib.sha256(device_id.encode("utf-8")).hexdigest()[:32] + ".json")
    if re.fullmatch(r"[A-Za-z0-9_-]{1,20}", device_id) is None:
        return hashed
    readable = directory / f"physical-gateway-{device_id}.json"
    if readable.exists() and hashed.exists():
        raise ConflictError("Duplicate Gateway configurations exist for this Room Node")
    return hashed if hashed.exists() else readable


def _matching_manifest(path, expected):
    if path.is_symlink():
        raise ConflictError("Gateway configuration path is not trusted")
    if not path.exists():
        return False
    from tools.physical_gateway import _load_manifest
    existing = _load_manifest(path)
    if existing != expected:
        raise ConflictError("Gateway configuration already belongs to a different enrollment")
    return True


def _paired_manifest(device, enrollment, material):
    identity = _database_identity()
    running_secret = current_app.config.get("EM1_DEV_AGENT_SECRET")
    if not isinstance(running_secret, str):
        raise ConflictError("Gateway pairing does not match the running backend")
    try:
        fingerprint = hashlib.sha256(bytes.fromhex(running_secret)).hexdigest()
    except ValueError as error:
        raise ConflictError("Gateway pairing does not match the running backend") from error
    return {"version": 1, "device_id": device.device_id,
        "room_id": device.room_id, "room_number": device.room.room_number,
        "radio_address": enrollment.radio_address,
        "enrollment_id": enrollment.enrollment_id,
        "http_key": material.http_key,
        "database_identity": identity, "agent_sha256": fingerprint}


def _active_setup(device_id, actor_id):
    require_administrator(actor_id)
    device = db.session.get(RoomDevice, device_id)
    enrollment = db.session.scalar(select(DeviceEnrollment).where(
        DeviceEnrollment.device_id == device_id,
        DeviceEnrollment.device_kind == "PHYSICAL",
        DeviceEnrollment.stage == "ACTIVE").order_by(
            DeviceEnrollment.enrollment_id.desc()).limit(1))
    if device is None or enrollment is None or device.registration_status != "REGISTERED":
        raise NotFoundError("Active physical Room Node setup was not found")
    if enrollment.radio_verified_at is None or enrollment.http_verified_at is None:
        raise ConflictError("Both Room Node possession checks are required")
    material = DirectoryEnrollmentSecrets(
        current_app.config["DEVICE_PROVISIONING_SECRET_DIR"]).get(enrollment.secret_ref)
    if material is None:
        raise ConflictError("Active Room Node credentials are unavailable")
    manifest = _paired_manifest(device, enrollment, material)
    return device, manifest, manifest_path(device_id)


def record_gateway_presence(device_ids, *, actor_id):
    require_administrator(actor_id)
    if (not isinstance(device_ids, list) or
            any(not isinstance(value, str) or not value or len(value) > 20
                for value in device_ids) or len(set(device_ids)) != len(device_ids)):
        raise InvalidReferenceError("Invalid Gateway device report")
    with _gateway_presence_lock:
        now = time.monotonic()
        current = frozenset(device_ids)
        previous = current_app.extensions.get("physical_gateway_presence")
        prior_devices = previous["devices"] if previous else frozenset()
        if previous is None:
            event_type = "GATEWAY_PRESENCE_STARTED"
        elif now - previous["at"] >= _GATEWAY_PRESENCE_TIMEOUT_SECONDS:
            event_type = "GATEWAY_PRESENCE_RESTORED"
        elif current != prior_devices:
            event_type = "GATEWAY_ROUTING_CHANGED"
        else:
            event_type = None
        if event_type is not None:
            try:
                add_log(
                    category="AUDIT", event_type=event_type,
                    actor_id=str(actor_id), resource_type="physical_gateway",
                    details={"device_count": len(current),
                             "added_device_ids": sorted(current - prior_devices),
                             "removed_device_ids": sorted(prior_devices - current)},
                )
                db.session.commit()
            except Exception:
                db.session.rollback()
                raise
        current_app.extensions["physical_gateway_presence"] = {
            "at": now, "devices": current}
    return {"accepted": True}


def read_connection_status(device_id, *, actor_id):
    device, manifest, path = _active_setup(device_id, actor_id)
    try:
        manifest_ready = _matching_manifest(path, manifest)
        manifest_conflict = False
    except (OSError, ValueError, ConflictError):
        manifest_ready, manifest_conflict = False, True
    with _gateway_presence_lock:
        presence = current_app.extensions.get("physical_gateway_presence")
        gateway_reporting = bool(presence and time.monotonic() - presence["at"]
                                 < _GATEWAY_PRESENCE_TIMEOUT_SECONDS)
        gateway_loaded = bool(gateway_reporting and device_id in presence["devices"])
    return {"device_id": device_id, "manifest_ready": manifest_ready,
            "manifest_conflict": manifest_conflict,
            "gateway_reporting": gateway_reporting,
            "gateway_loaded": gateway_loaded,
            "device_status": device.current_status,
            "last_communication_at": (device.last_communication_at.isoformat()
                                      if device.last_communication_at else None)}


def ensure_gateway_manifest(device_id, *, actor_id):
    """Restore only the exact existing verified configuration, without new keys."""
    _device, manifest, path = _active_setup(device_id, actor_id)
    if not _matching_manifest(path, manifest):
        _write_private_manifest(path, manifest)
    db.session.rollback()
    return read_connection_status(device_id, actor_id=actor_id)


def remote_usb_material(device_id, *, actor_id):
    """Disclose staged material only over an explicitly gated admin SSH loopback.

    This development-only operation is audited. It never writes credentials to
    the response logs or database; callers must keep the material in memory.
    """
    require_administrator(actor_id)
    device = db.session.get(RoomDevice, device_id)
    enrollment = db.session.scalar(select(DeviceEnrollment).where(
        DeviceEnrollment.device_id == device_id,
        DeviceEnrollment.device_kind == "PHYSICAL").order_by(
            DeviceEnrollment.enrollment_id.desc()).limit(1))
    if device is None or enrollment is None:
        raise NotFoundError("Physical Room Node setup was not found")
    if enrollment.stage not in ("STAGED", "CONFIGURATION_ISSUED"):
        raise ConflictError("A staged physical enrollment is required")
    check_exposure(device.room_id, device.device_id)
    store = DirectoryEnrollmentSecrets(current_app.config["DEVICE_PROVISIONING_SECRET_DIR"])
    material = store.get(enrollment.secret_ref)
    if material is None:
        raise ConflictError("Staged Room Node credentials are unavailable")
    prior = db.session.scalar(select(DeviceEnrollment).where(
        DeviceEnrollment.device_id == device_id,
        DeviceEnrollment.stage == "ACTIVE").order_by(
            DeviceEnrollment.enrollment_id.desc()).limit(1))
    old = store.get(prior.secret_ref) if prior and enrollment.action == "ROTATE" else None
    if prior and enrollment.action == "ROTATE" and old is None:
        raise ConflictError("Previous radio credential is unavailable")
    paired = _paired_manifest(device, enrollment, material)
    result = {"enrollment_id": enrollment.enrollment_id,
              "device_id": device_id, "room_id": device.room_id,
              "room_number": device.room.room_number,
              "address": enrollment.radio_address,
              "key_id": enrollment.radio_key_id,
              "radio_key_hex": material.radio_key.hex(),
              "http_key": material.http_key,
              "previous_key_id": prior.radio_key_id if old else 0,
              "previous_radio_key_hex": old.radio_key.hex() if old else None,
              "stage": enrollment.stage,
              "database_identity": paired["database_identity"],
              "agent_sha256": paired["agent_sha256"]}
    add_log(category="AUDIT", event_type="DEVICE_REMOTE_USB_MATERIAL_ACCESSED",
            source_key=f"remote_usb:{enrollment.enrollment_id}:{time.time_ns()}",
            actor_id=str(actor_id), device_id=device_id,
            resource_type="device_enrollment", resource_id=str(enrollment.enrollment_id))
    db.session.commit()
    return result


def _install_on_usb(port, details):
    with _serial_port(port) as node:
        identity = _query(node)
        if identity is not None and (identity["device_id"] != details["device_id"]
                or identity["room_number"] != details["room_number"]
                or identity["address"] != details["address"]
                or identity["state"] != "IDLE"):
            raise ConflictError("The selected USB Room Node has a different identity or an active emergency")
        installed = identity is not None and details["key_id"] in identity["key_ids"]
        if not installed:
            if details["stage"] != "STAGED":
                raise ConflictError("The Room Node does not contain the issued configuration")
            generation = 1 if identity is None else identity["generation"] + 1
            payload = build_config(generation=generation,
                device_id=details["device_id"], room_number=details["room_number"],
                address=details["address"], key_id=details["key_id"],
                radio_key=details["radio_key"])
            node.write(b"EM1I" + payload)
            require_install_ack(node.readline())
    with _serial_port(port) as node:
        identity = _query(node)
        if (identity is None or identity["device_id"] != details["device_id"]
                or identity["room_number"] != details["room_number"]
                or identity["address"] != details["address"]
                or details["key_id"] not in identity["key_ids"]
                or identity["state"] != "IDLE"):
            raise UsbDiagnosticError(
                "IDENTITY_AFTER_RESTART_MISMATCH: Room Node did not restart with the expected identity")
        if details["stage"] == "STAGED":
            provisioning.issue_configuration(details["enrollment_id"],
                actor_id=details["actor_id"],
                reference=f"local-usb-{details['enrollment_id']}",
                secret_store=details["store"])
        if not details["radio_verified"]:
            challenge = provisioning_verification.create_challenge(
                details["enrollment_id"], actor_id=details["actor_id"], purpose="RADIO")
            node.write(b"EM1P" + bytes([details["key_id"]])
                       + details["enrollment_id"].to_bytes(8, "big")
                       + bytes.fromhex(challenge["nonce_hex"]))
            reply = node.readline().decode("ascii", errors="strict").strip()
            if not reply.startswith("EM1P|") or len(reply) != 69:
                raise UsbDiagnosticError(
                    "RADIO_PROOF_UNAVAILABLE: Room Node did not return a valid radio credential proof")
            result = provisioning_verification.verify_proof(
                details["device_id"], details["enrollment_id"],
                challenge["challenge_id"], nonce_hex=challenge["nonce_hex"],
                proof_hex=reply[5:], verifier_id="local-physical-usb",
                secret_store=details["store"])
            if result.get("verified") is not True:
                raise UsbDiagnosticError(
                    "RADIO_PROOF_REJECTED: Room Node radio credential verification failed")


def install(device_id, port, *, actor_id):
    require_administrator(actor_id)
    if not isinstance(port, str) or not port or len(port) > 128 \
            or port not in {item["port"] for item in available_ports()}:
        raise InvalidReferenceError("Select a detected USB serial port")
    if not _usb_lock.acquire(blocking=False):
        raise ConflictError("Another Room Node USB setup is in progress")
    try:
        device = db.session.get(RoomDevice, device_id)
        enrollment = db.session.scalar(select(DeviceEnrollment).where(
            DeviceEnrollment.device_id == device_id,
            DeviceEnrollment.device_kind == "PHYSICAL").order_by(
                DeviceEnrollment.enrollment_id.desc()).limit(1))
        if device is None or enrollment is None:
            raise NotFoundError("Physical Room Node setup was not found")
        if enrollment.stage not in ("STAGED", "CONFIGURATION_ISSUED", "VERIFIED"):
            raise ConflictError("Room Node credentials are not ready for USB setup")
        check_exposure(device.room_id, device.device_id)
        store = DirectoryEnrollmentSecrets(current_app.config["DEVICE_PROVISIONING_SECRET_DIR"])
        material = store.get(enrollment.secret_ref)
        if material is None:
            raise ConflictError("Staged Room Node credentials are unavailable")
        details = {"actor_id": actor_id, "device_id": device_id,
                   "enrollment_id": enrollment.enrollment_id,
                   "room_id": device.room_id, "room_number": device.room.room_number,
                   "address": enrollment.radio_address, "key_id": enrollment.radio_key_id,
                   "radio_key": material.radio_key, "http_key": material.http_key,
                   "stage": enrollment.stage,
                   "radio_verified": enrollment.radio_verified_at is not None,
                   "store": store}
        db.session.rollback()
        manifest = _paired_manifest(device, enrollment, material)
        path = manifest_path(device_id)
        existed = _matching_manifest(path, manifest)
        _install_on_usb(port, details)
        confirmed = db.session.get(DeviceEnrollment, details["enrollment_id"])
        if (confirmed is None or confirmed.radio_verified_at is None or
                confirmed.stage not in ("CONFIGURATION_ISSUED", "VERIFIED")):
            raise ConflictError("Room Node radio verification is not complete")
        db.session.rollback()
        if not existed:
            _write_private_manifest(path, manifest)
        return {"device_id": device_id, "enrollment_id": details["enrollment_id"],
                "radio_verified": True, "gateway_configuration_ready": True,
                "next_step": "Waiting for Gateway credential verification"}
    finally:
        db.session.rollback()
        _usb_lock.release()
