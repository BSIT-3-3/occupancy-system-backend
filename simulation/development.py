"""Explicit, paired EM1 simulation on the existing development database."""

import argparse
import getpass
import hashlib
import json
import os
import secrets
from pathlib import Path

from dotenv import load_dotenv
from flask import jsonify
from sqlalchemy import func, select

from database import create_app
from database.extensions import db
from database.models.activity_log import ActivityLog
from database.models.emergency_broadcast import (
    EmergencyBroadcastTarget,
    EmergencyLegacyBlocker,
    EmergencyRadioKeyVersion,
)
from database.models.room_device import RoomDevice
from services.activity_log.logs import add_log
from services.emergency_command.eligibility import legacy_exposures
from services.security.device_auth import hash_device_key


def enabled():
    load_dotenv(override=False)
    return os.getenv("EM1_DEV_SIMULATION_ENABLED") == "1"


def manifest_path():
    return Path(os.getenv("EM1_DEV_PROVISIONING_PATH", ".simulator/em1-development.json")).resolve()


def _database_identity():
    load_dotenv(override=False)
    name = os.getenv("DB_NAME", "")
    if (not name or os.getenv("EM1_DEV_DATABASE_NAME") != name
            or os.getenv("EM1_DEV_SIMULATION_ENABLED") != "1"):
        raise ValueError("Explicit EM1 development mode and exact database name are required")
    return {"database": name, "host": os.getenv("DB_HOST", ""),
            "port": int(os.getenv("DB_PORT", "5432"))}


def _http_key(room_number, device_id, app):
    key = os.getenv(f"DEVICE_KEY_{room_number}")
    expected = app.config["DEVICE_API_KEY_HASHES"].get(device_id)
    if not key or not expected or hash_device_key(key) != expected:
        raise ValueError(f"HTTP device credential is missing or mismatched for {device_id}")
    return key


def _device_row(device_id):
    device = db.session.get(RoomDevice, device_id)
    if (device is None or device.registration_status != "REGISTERED"
            or device.room is None or not device.room.is_active):
        raise ValueError(f"{device_id} must be registered to an active room")
    try:
        address = int(device.room.room_number)
    except (TypeError, ValueError) as error:
        raise ValueError(f"{device_id} requires a numeric simulator room number") from error
    if not 1 <= address <= 65534:
        raise ValueError(f"{device_id} simulator address is out of range")
    return device, address


def _blockers(room_id):
    return db.session.scalar(select(func.count()).select_from(
        legacy_exposures().where(EmergencyBroadcastTarget.room_id == room_id).subquery()))


def inspect_devices(app, device_ids):
    """Read-only provisioning plan; never infers NEVER_SENT from PENDING."""
    if not device_ids or len(device_ids) > 5 or len(set(device_ids)) != len(device_ids):
        raise ValueError("Select one to five distinct existing devices")
    report = []
    addresses = set()
    with app.app_context():
        occupied = dict(db.session.execute(select(RoomDevice.radio_address, RoomDevice.device_id)
                                           .where(RoomDevice.radio_address.is_not(None))).all())
        for device_id in sorted(device_ids):
            device, address = _device_row(device_id)
            _http_key(device.room.room_number, device_id, app)
            if address in addresses:
                raise ValueError("Selected simulator addresses must be unique")
            if address in occupied and occupied[address] != device_id:
                raise ValueError(f"Simulator address {address} is assigned to another device")
            addresses.add(address)
            if device.radio_address not in (None, address) or device.radio_key_id not in (None, 1):
                raise ValueError(f"{device_id} already has different radio provisioning")
            existing_version = db.session.get(EmergencyRadioKeyVersion, (device_id, 1))
            report.append({"device_id": device_id, "room_id": device.room_id,
                           "room_number": device.room.room_number, "radio_address": address,
                           "radio_key_id": 1, "legacy_exposures": _blockers(device.room_id),
                           "radio_metadata_present": device.radio_address is not None
                           or device.radio_key_id is not None,
                           "key_version_present": existing_version is not None,
                           "already_provisioned": device.radio_address == address
                           and device.radio_key_id == 1})
    return report


def report_all_devices(app):
    """Read-only, secret-free inventory of all existing Room Nodes."""
    result = []
    try:
        provisioned = {row["device_id"] for row in load_manifest(app)["nodes"]} \
            if manifest_path().is_file() else set()
    except (ValueError, KeyError, TypeError):
        provisioned = set()
    with app.app_context():
        devices = db.session.execute(select(RoomDevice).order_by(RoomDevice.device_id)).scalars().all()
        addresses = {d.radio_address: d.device_id for d in devices if d.radio_address is not None}
        for device in devices:
            room = device.room
            try:
                proposed_address = int(room.room_number) if room else None
            except (TypeError, ValueError):
                proposed_address = None
            if proposed_address is not None and not 1 <= proposed_address <= 65534:
                proposed_address = None
            key = os.getenv(f"DEVICE_KEY_{room.room_number}") if room else None
            configured_hash = app.config["DEVICE_API_KEY_HASHES"].get(device.device_id)
            http_ready = bool(key and configured_hash and hash_device_key(key) == configured_hash)
            blockers = db.session.scalar(select(func.count()).select_from(EmergencyLegacyBlocker)
                .where(EmergencyLegacyBlocker.state == "OPEN",
                       (EmergencyLegacyBlocker.room_id == device.room_id)
                       | (EmergencyLegacyBlocker.device_id == device.device_id))) or 0
            unresolved = db.session.scalar(select(func.count()).select_from(EmergencyBroadcastTarget)
                .where(EmergencyBroadcastTarget.recipient_device_id == device.device_id,
                       EmergencyBroadcastTarget.reservation_state == "UNRESOLVED")) or 0
            version = (db.session.get(EmergencyRadioKeyVersion,
                                     (device.device_id, device.radio_key_id))
                       if device.radio_key_id is not None else None)
            missing = []
            if room is None or not room.is_active:
                missing.append("active assigned room")
            if device.registration_status != "REGISTERED":
                missing.append("registered device")
            if not http_ready:
                missing.append("matching HTTP device credential")
            if proposed_address is None:
                missing.append("numeric radio address in range")
            elif addresses.get(proposed_address, device.device_id) != device.device_id:
                missing.append("unassigned proposed radio address")
            if device.radio_address != proposed_address or device.radio_key_id is None \
                    or version is None or version.state != "ACTIVE":
                missing.append("radio address and active key version")
            if blockers:
                missing.append("trusted resolution of legacy blockers")
            if unresolved:
                missing.append("resolution of existing EM1 emergency")
            if device.device_id not in provisioned:
                missing.append("verified simulator key manifest")
            result.append({"device_id": device.device_id,
                           "room_id": device.room_id,
                           "room_number": room.room_number if room else None,
                           "room_active": bool(room and room.is_active),
                           "registration_status": device.registration_status,
                           "http_credential_available": http_ready,
                           "proposed_radio_address": proposed_address,
                           "current_radio_address": device.radio_address,
                           "proposed_radio_key_id": 1,
                           "current_radio_key_id": device.radio_key_id,
                           "current_key_version_state": version.state if version else None,
                           "open_legacy_blockers": blockers,
                           "unresolved_em1_targets": unresolved,
                           "missing_requirements": missing,
                           "currently_em1_eligible": not missing})
        db.session.rollback()
    return result


def report_legacy_blockers(app):
    """Read-only delivery evidence; absence of timestamps is not NEVER_SENT proof."""
    result = []
    with app.app_context():
        rows = db.session.execute(select(EmergencyLegacyBlocker, EmergencyBroadcastTarget)
            .join(EmergencyBroadcastTarget,
                  EmergencyBroadcastTarget.target_id == EmergencyLegacyBlocker.target_id)
            .where(EmergencyLegacyBlocker.state == "OPEN")
            .order_by(EmergencyLegacyBlocker.room_id,
                      EmergencyLegacyBlocker.blocker_id)).all()
        for blocker, target in rows:
            activity = db.session.execute(select(ActivityLog).where(
                ActivityLog.resource_type == "emergency_broadcast",
                ActivityLog.resource_id == str(target.broadcast_id),
                ActivityLog.room_id == blocker.room_id,
                ActivityLog.event_type.in_(("BROADCAST_DISPATCHED",
                                            "BROADCAST_ACKNOWLEDGED",
                                            "BROADCAST_DELIVERY_FAILED")))
                .order_by(ActivityLog.log_id)).scalars().all()
            result.append({"blocker_id": blocker.blocker_id,
                           "target_id": target.target_id,
                           "broadcast_id": target.broadcast_id,
                           "room_id": blocker.room_id,
                           "device_id": blocker.device_id,
                           "delivery_status": target.delivery_status,
                           "dispatched_at": target.dispatched_at.isoformat()
                           if target.dispatched_at else None,
                           "acknowledged_at": target.acknowledged_at.isoformat()
                           if target.acknowledged_at else None,
                           "failure_reason": target.failure_reason,
                           "stored_evidence_kind": blocker.evidence_kind,
                           "stored_evidence_reference": blocker.evidence_reference,
                           "delivery_activity": [{"log_id": log.log_id,
                                                  "event_type": log.event_type}
                                                 for log in activity]})
        db.session.rollback()
    return result


class DevelopmentKeys:
    def __init__(self, manifest):
        self.keys = {(row["device_id"], row["radio_key_id"]): bytes.fromhex(row["radio_key"])
                     for row in manifest["nodes"]}

    def get_key(self, device_id, key_id):
        return self.keys.get((device_id, key_id))


def load_manifest(app):
    identity = _database_identity()
    path = manifest_path()
    if not path.is_file():
        raise ValueError("EM1 development provisioning is missing; run the dry-run command first")
    manifest = json.loads(path.read_text(encoding="utf-8"))
    rows = manifest.get("nodes") if isinstance(manifest, dict) else None
    if (not isinstance(manifest, dict)
            or manifest.get("version") != 1 or manifest.get("database_identity") != identity
            or not isinstance(rows, list) or not 1 <= len(rows) <= 5
            or not isinstance(manifest.get("claim_secret"), str)
            or len(manifest["claim_secret"]) != 64):
        raise ValueError("EM1 development provisioning identity is invalid")
    try:
        bytes.fromhex(manifest["claim_secret"])
        if any(not isinstance(row, dict) or set(row) != {
                "device_id", "room_id", "room_number", "radio_address", "radio_key_id", "radio_key"}
                or not isinstance(row["radio_key"], str) or len(row["radio_key"]) != 64
                or len(bytes.fromhex(row["radio_key"])) != 32 for row in rows):
            raise ValueError("Invalid radio key manifest")
    except (TypeError, ValueError) as error:
        raise ValueError("Invalid EM1 development secrets") from error
    if len({r["device_id"] for r in rows}) != len(rows) or len({r["radio_address"] for r in rows}) != len(rows):
        raise ValueError("Duplicate EM1 development device or address")
    with app.app_context():
        for row in rows:
            device, address = _device_row(row["device_id"])
            if (device.room_id != row["room_id"] or device.room.room_number != row["room_number"]
                    or address != row["radio_address"] or device.radio_address != address
                    or device.radio_key_id != row["radio_key_id"]):
                raise ValueError("EM1 development device/database pairing changed")
            key = db.session.get(EmergencyRadioKeyVersion,
                                 (row["device_id"], row["radio_key_id"]))
            if key is None or key.state != "ACTIVE":
                raise ValueError("EM1 development radio key version is not active")
            _http_key(row["room_number"], row["device_id"], app)
    return manifest


def configure_app(app):
    """Only server.py calls this; normal application factories stay closed."""
    if not enabled():
        return False
    if app.testing:
        raise ValueError("Normal development simulation must keep Flask TESTING disabled")
    if os.getenv("EM1_DEV_DYNAMIC_ENABLED") == "1":
        from simulation.dynamic import configure_dynamic_app
        from simulation.routes import simulator_publication_bp

        identity = _database_identity()
        fingerprint = configure_dynamic_app(app, identity)
        app.register_blueprint(simulator_publication_bp)

        @app.get("/api/em1/development-health")
        def dynamic_development_health():
            return jsonify({"mode": "development_simulation_dynamic",
                            "database_identity": identity,
                            "agent_sha256": fingerprint})

        return True
    manifest = load_manifest(app)
    from simulation.routes import simulator_publication_bp

    app.config.update(EM1_SIMULATION_API_ENABLED=True, EM1_DEV_SIMULATION_ACTIVE=True,
                      EM1_RADIO_KEY_PROVIDER=DevelopmentKeys(manifest),
                      EM1_CLAIM_DERIVATION_KEY=bytes.fromhex(manifest["claim_secret"]),
                      EM1_DEV_PROVISIONED_DEVICE_IDS=frozenset(
                          row["device_id"] for row in manifest["nodes"]))
    app.register_blueprint(simulator_publication_bp)
    digest = hashlib.sha256(manifest_path().read_bytes()).hexdigest()

    @app.get("/api/em1/development-health")
    def development_health():
        return jsonify({"mode": "development_simulation", "provisioning_sha256": digest})

    return True


def provision(device_ids, *, apply=False):
    identity = _database_identity()
    app = create_app()
    report = inspect_devices(app, device_ids)
    print(json.dumps({"database_identity": identity, "devices": report,
                      "mode": "APPLY" if apply else "DRY_RUN"}, indent=2))
    if not apply:
        return report
    path = manifest_path()
    if path.exists():
        existing = load_manifest(app)
        if {row["device_id"] for row in existing["nodes"]} != set(device_ids):
            raise ValueError("Existing EM1 development provisioning targets different devices")
        print("Existing matching EM1 development provisioning verified; no records changed")
        return report
    if any(row["radio_metadata_present"] or row["key_version_present"] for row in report):
        raise ValueError("Existing radio provisioning requires its matching manifest; keys will not be replaced")
    nodes = [{"device_id": row["device_id"], "room_id": row["room_id"],
              "room_number": row["room_number"], "radio_address": row["radio_address"],
              "radio_key_id": 1, "radio_key": secrets.token_hex(32)} for row in report]
    manifest = {"version": 1, "database_identity": identity,
                "claim_secret": secrets.token_hex(32), "nodes": nodes}
    path.parent.mkdir(parents=True, exist_ok=True)
    created = False
    commit_started = False
    try:
        with app.app_context():
            devices = db.session.execute(select(RoomDevice).where(
                RoomDevice.device_id.in_(device_ids)).order_by(RoomDevice.device_id)
                .with_for_update().execution_options(populate_existing=True)).scalars().all()
            # Re-check all mutable facts under locks before any write.
            if len(devices) != len(report):
                raise ValueError("Selected device set changed")
            for device, row in zip(devices, report, strict=True):
                _, address = _device_row(device.device_id)
                if (device.device_id != row["device_id"] or device.room_id != row["room_id"]
                        or address != row["radio_address"]
                        or device.radio_address is not None
                        or device.radio_key_id is not None):
                    raise ValueError("Device provisioning changed since dry-run")
                _http_key(row["room_number"], device.device_id, app)
                device.radio_address = address
                device.radio_key_id = 1
                version = db.session.get(EmergencyRadioKeyVersion, (device.device_id, 1))
                if version is not None:
                    raise ValueError("Existing radio key version requires its matching manifest")
                db.session.add(EmergencyRadioKeyVersion(device_id=device.device_id,
                                                        key_id=1, state="ACTIVE"))
            add_log(category="AUDIT", event_type="EM1_DEV_DEVICE_PROVISIONED",
                    source_key="em1_dev_provision:" + secrets.token_hex(16),
                    actor_id="local:" + getpass.getuser()[:44],
                    resource_type="emergency_simulation", resource_id=identity["database"],
                    details={"devices": [{k: r[k] for k in ("device_id", "room_id", "radio_address")}
                                         for r in report]})
            db.session.flush()
            with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
                           "w", encoding="utf-8") as stream:
                json.dump(manifest, stream, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            created = True
            commit_started = True
            db.session.commit()
    except BaseException:
        with app.app_context():
            db.session.rollback()
        # Once COMMIT starts, its outcome can be unknown. Keep the same private
        # keys so a successful commit can be verified on the next invocation.
        if created and not commit_started:
            path.unlink(missing_ok=True)
        raise
    print("EM1 development provisioning applied; keep the private manifest and node state together")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument("--devices", nargs="+")
    selection.add_argument("--report-all", action="store_true")
    selection.add_argument("--report-blockers", action="store_true")
    parser.add_argument("--apply", action="store_true")
    arguments = parser.parse_args()
    if arguments.report_all:
        if arguments.apply:
            parser.error("--report-all is read-only")
        _database_identity()
        print(json.dumps({"mode": "READ_ONLY", "devices": report_all_devices(create_app())},
                         indent=2))
    elif arguments.report_blockers:
        if arguments.apply:
            parser.error("--report-blockers is read-only")
        _database_identity()
        print(json.dumps({"mode": "READ_ONLY", "blockers": report_legacy_blockers(create_app())},
                         indent=2))
    else:
        provision(arguments.devices, apply=arguments.apply)
