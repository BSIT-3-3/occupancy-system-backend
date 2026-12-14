"""Supervised USB installer for a staged PHYSICAL Room Node enrollment.

Local mode reads backend secrets directly. Explicit remote mode uses an
administrator-authenticated SSH loopback tunnel; keys remain in memory and
the Room Node USB stream, never in logs or the Gateway manifest.
"""

import argparse
import getpass
import hashlib
import os
from pathlib import Path

import requests
from sqlalchemy import select

from database import create_app
from database.extensions import db
from database.models.device_provisioning import DeviceEnrollment
from database.models.room_device import RoomDevice
from services.device.physical_usb import (
    _query,
    _serial_port,
    _write_private_manifest,
    build_config,
    require_install_ack,
)
from services.device.provisioning_secrets import DirectoryEnrollmentSecrets
from services.emergency_command.eligibility import check_exposure, require_administrator
from simulation.development import _database_identity
from simulation.dynamic import load_agent

BASE_URL = "http://127.0.0.1:5000"


def _post(session, path, *, body, headers=None):
    response = session.post(BASE_URL + path, json=body, headers=headers, timeout=8)
    if response.status_code >= 400:
        raise RuntimeError(f"Backend rejected provisioning step: HTTP {response.status_code}")
    return response.json()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device-id", required=True)
    parser.add_argument("--port", required=True, help="Room Node USB port, e.g. COM4")
    parser.add_argument("--manifest", required=True, type=Path,
                        help="New private Gateway manifest path under .simulator")
    parser.add_argument("--remote-usb", action="store_true",
                        help="Install over an authenticated SSH loopback tunnel without local PostgreSQL")
    parser.add_argument("--database-name",
                        help="Expected backend database identity; required with --remote-usb")
    args = parser.parse_args()
    if args.remote_usb and not args.database_name:
        parser.error("--remote-usb requires --database-name")
    if args.manifest.resolve().parent != Path(".simulator").resolve():
        raise SystemExit("Manifest must be a new file directly under the private .simulator directory")
    if not args.remote_usb:
        app = create_app()
        url = app.config["SQLALCHEMY_DATABASE_URI"]
        if (url.database != os.getenv("EM1_DEV_DATABASE_NAME")
                or url.host not in ("localhost", "127.0.0.1")
                or app.config.get("EM1_PHYSICAL_TEST_PREP_ENABLED") is not True):
            raise SystemExit("Explicit local development database and physical preparation are required")
        identity = _database_identity()
        agent = load_agent(identity)
        local_fingerprint = hashlib.sha256(
            bytes.fromhex(agent["agent_secret"])).hexdigest()
    session = requests.Session()
    health = session.get(BASE_URL + "/api/em1/development-health", timeout=5)
    if health.status_code != 200 or health.json().get("mode") != "development_simulation_dynamic":
        raise SystemExit("The loopback tunnel does not reach development EM1")
    if args.remote_usb:
        if (health.json().get("database_identity", {}).get("database") != args.database_name
                or health.json().get("physical_test_prep_enabled") is not True):
            raise SystemExit("Backend database identity or physical preparation gate does not match")
    elif (health.json().get("database_identity") != identity
            or health.json().get("agent_sha256") != local_fingerprint):
        raise SystemExit("Running backend does not match the local development database")
    username = input("Existing administrator username: ").strip()
    password = getpass.getpass("Administrator password: ")
    login = _post(session, "/api/auth/login",
                  body={"username": username, "password": password})
    if login.get("user", {}).get("role_name") != "ADMIN":
        raise SystemExit("An active administrator account is required")
    actor_id = login["user"]["user_id"]
    session.headers["Authorization"] = "Bearer " + login["access_token"]
    status = session.get(BASE_URL + f"/devices/{args.device_id}/provisioning", timeout=5)
    if status.status_code != 200 or not status.json().get("physical_onboarding_enabled"):
        raise SystemExit("Physical provisioning is not enabled for this device")
    if args.remote_usb:
        remote = _post(session, f"/devices/{args.device_id}/physical-remote-usb-material",
                       body={})
        if (remote.get("device_id") != args.device_id
                or remote.get("database_identity") != health.json()["database_identity"]
                or remote.get("agent_sha256") != health.json()["agent_sha256"]
                or remote.get("stage") not in ("STAGED", "CONFIGURATION_ISSUED")):
            raise SystemExit("Remote staged material does not match the paired backend")
        details = {"enrollment_id": remote["enrollment_id"],
                   "device_id": remote["device_id"], "room_number": remote["room_number"],
                   "room_id": remote["room_id"], "address": remote["address"],
                   "key_id": remote["key_id"],
                   "radio_key": bytes.fromhex(remote["radio_key_hex"]),
                   "http_key": remote["http_key"],
                   "previous_key_id": remote["previous_key_id"],
                   "previous_radio_key": (bytes.fromhex(remote["previous_radio_key_hex"])
                                          if remote["previous_radio_key_hex"] else None),
                   "stage": remote["stage"]}
    else:
        with app.app_context():
            details = _local_details(app, args.device_id, actor_id)
    with _serial_port(args.port) as node:
        identity = _query(node)
        if identity is not None and (identity["device_id"] != args.device_id
                                     or identity["room_number"] != details["room_number"]
                                     or identity["address"] != details["address"]
                                     or identity["state"] != "IDLE"):
            raise SystemExit("USB node identity conflicts with the staged enrollment")
        installed = identity is not None and details["key_id"] in identity["key_ids"]
        if not installed:
            if details["stage"] != "STAGED":
                raise SystemExit("Issued configuration is absent from the physical node")
            generation = 1 if identity is None else identity["generation"] + 1
            payload = build_config(generation=generation, device_id=args.device_id,
                room_number=details["room_number"], address=details["address"],
                key_id=details["key_id"], radio_key=details["radio_key"],
                previous_key_id=details["previous_key_id"],
                previous_radio_key=details["previous_radio_key"])
            node.write(b"EM1I" + payload)
            try:
                require_install_ack(node.readline())
            except RuntimeError as error:
                raise SystemExit(str(error)) from error
    with _serial_port(args.port) as node:
        identity = _query(node)
        if (identity is None or identity["device_id"] != args.device_id
                or identity["room_number"] != details["room_number"]
                or identity["address"] != details["address"]
                or details["key_id"] not in identity["key_ids"]
                or identity["state"] != "IDLE"):
            raise SystemExit("Room Node did not reboot with the staged identity")
        base = f"/devices/{args.device_id}/enrollments/{details['enrollment_id']}"
        if details["stage"] == "STAGED":
            _post(session, base + "/configuration",
                  body={"reference": f"usb-nano-{args.port}-{details['enrollment_id']}"})
        challenge = _post(session, base + "/challenges", body={"purpose": "RADIO"})
        node.write(b"EM1P" + bytes([details["key_id"]])
                   + details["enrollment_id"].to_bytes(8, "big")
                   + bytes.fromhex(challenge["nonce_hex"]))
        reply = node.readline().decode("ascii", errors="strict").strip()
        if not reply.startswith("EM1P|") or len(reply) != 69:
            raise SystemExit("Room Node did not return a radio-key proof")
        verified = _post(session, base + "/proofs", body={
            "challenge_id": challenge["challenge_id"],
            "nonce_hex": challenge["nonce_hex"], "proof_hex": reply[5:]})
        if verified.get("verified") is not True:
            raise SystemExit("Backend rejected the physical radio proof")
    manifest = _write_private_manifest(args.manifest, {
        "version": 1, "device_id": args.device_id, "room_id": details["room_id"],
        "room_number": details["room_number"],
        "radio_address": details["address"], "enrollment_id": details["enrollment_id"],
        "http_key": details["http_key"],
        "database_identity": health.json()["database_identity"],
        "agent_sha256": health.json()["agent_sha256"]})
    print("Radio proof verified. Private Gateway manifest:", manifest)
    print("Verify Gateway HTTP possession, then Activate in Device Management.")


def _local_details(app, device_id, actor_id):
    require_administrator(actor_id)
    enrollment = db.session.scalar(select(DeviceEnrollment).where(
        DeviceEnrollment.device_id == device_id,
        DeviceEnrollment.device_kind == "PHYSICAL").order_by(
            DeviceEnrollment.enrollment_id.desc()).limit(1))
    device = db.session.get(RoomDevice, device_id)
    if enrollment is None or device is None or enrollment.stage not in (
            "STAGED", "CONFIGURATION_ISSUED"):
        raise SystemExit("A staged physical enrollment is required")
    check_exposure(device.room_id, device.device_id)
    store = DirectoryEnrollmentSecrets(app.config["DEVICE_PROVISIONING_SECRET_DIR"])
    material = store.get(enrollment.secret_ref)
    if material is None:
        raise SystemExit("Staged secret bundle is missing")
    prior = db.session.scalar(select(DeviceEnrollment).where(
        DeviceEnrollment.device_id == device_id,
        DeviceEnrollment.stage == "ACTIVE").order_by(
            DeviceEnrollment.enrollment_id.desc()).limit(1))
    old = store.get(prior.secret_ref) if prior and enrollment.action == "ROTATE" else None
    if prior and enrollment.action == "ROTATE" and old is None:
        raise SystemExit("Previous radio credential is missing")
    details = {"enrollment_id": enrollment.enrollment_id,
               "device_id": device_id, "room_number": device.room.room_number,
               "room_id": device.room_id, "address": enrollment.radio_address,
               "key_id": enrollment.radio_key_id, "radio_key": material.radio_key,
               "http_key": material.http_key,
               "previous_key_id": prior.radio_key_id if old else 0,
               "previous_radio_key": old.radio_key if old else None,
               "stage": enrollment.stage}
    db.session.rollback()
    return details


if __name__ == "__main__":
    main()
