"""Supervised local USB installer for a staged PHYSICAL Room Node enrollment.

Run on the backend laptop with the Room Node connected by USB. Raw radio keys
never enter an HTTP response, the desktop, the Gateway manifest, or logs.
"""

import argparse
import getpass
import hashlib
import json
import os
import struct
import time
from pathlib import Path

import requests
import serial
from sqlalchemy import select

from database import create_app
from database.extensions import db
from database.models.device_provisioning import DeviceEnrollment
from database.models.room_device import RoomDevice
from services.device.provisioning_secrets import DirectoryEnrollmentSecrets
from services.emergency_command.eligibility import check_exposure, require_administrator
from simulation.development import _database_identity
from simulation.dynamic import load_agent

CONFIG_FORMAT = "<4sBIH21s12sB32sB32sH"
BASE_URL = "http://127.0.0.1:5000"


def crc16(data):
    value = 0xFFFF
    for byte in data:
        value ^= byte << 8
        for _ in range(8):
            value = ((value << 1) ^ 0x1021) & 0xFFFF if value & 0x8000 else value << 1 & 0xFFFF
    return value


def _field(value, width):
    encoded = value.encode("ascii")
    if (not encoded or len(encoded) >= width or b"|" in encoded
            or not value.isprintable()):
        raise ValueError("Device ID or room number cannot fit the Nano configuration")
    return encoded.ljust(width, b"\x00")


def build_config(*, generation, device_id, room_number, address, key_id,
                 radio_key, previous_key_id=0, previous_radio_key=None):
    if not 1 <= generation <= 0xFFFFFFFF or not 1 <= address <= 65534 \
            or not 1 <= key_id <= 255 or len(radio_key) != 32:
        raise ValueError("Invalid physical configuration")
    if previous_key_id and (not 1 <= previous_key_id <= 255
                            or previous_key_id == key_id
                            or previous_radio_key is None or len(previous_radio_key) != 32):
        raise ValueError("Invalid prior radio key version")
    first_id, first_key = ((previous_key_id, previous_radio_key)
                           if previous_key_id else (key_id, radio_key))
    second_id, second_key = ((key_id, radio_key) if previous_key_id
                             else (0, bytes(32)))
    body = struct.pack(CONFIG_FORMAT, b"EM1C", 1, generation, address,
                       _field(device_id, 21), _field(room_number, 12),
                       first_id, first_key, second_id, second_key, 0)
    return body[:-2] + struct.pack("<H", crc16(body[:-2]))


def _post(session, path, *, body, headers=None):
    response = session.post(BASE_URL + path, json=body, headers=headers, timeout=8)
    if response.status_code >= 400:
        raise RuntimeError(f"Backend rejected provisioning step: HTTP {response.status_code}")
    return response.json()


def _query(node):
    node.reset_input_buffer()
    line = b""
    for _ in range(2):
        node.write(b"EM1Q")
        line = node.readline().strip()
        if line:
            break
    if not line:
        raise RuntimeError(
            "No EM1Q reply at 9600 baud. Upload the current Room Node sketch "
            "and close other serial programs before retrying the same enrollment"
        )
    try:
        line = line.decode("ascii", errors="strict")
    except UnicodeError as error:
        raise RuntimeError("Room Node USB reply is not ASCII at 9600 baud") from error
    if line == "EM1Q|UNPROVISIONED":
        return None
    parts = line.split("|")
    if len(parts) != 7 or parts[0] != "EM1Q" or parts[6] not in ("IDLE", "ACTIVE"):
        raise RuntimeError(
            "Room Node USB identity format is incompatible. Upload the current "
            "Room Node sketch before retrying the same enrollment"
        )
    key_ids = [int(item) for item in parts[5].split(",")]
    if len(key_ids) != 2:
        raise RuntimeError("Room Node key-version response is invalid")
    return {"device_id": parts[1], "room_number": parts[2],
            "address": int(parts[3]), "generation": int(parts[4]),
            "key_ids": key_ids, "state": parts[6]}


def _serial_port(port):
    connection = serial.Serial(port=port, baudrate=9600, timeout=3, write_timeout=3)
    time.sleep(2.5)  # A Nano normally resets when the USB serial port opens.
    return connection


def _write_private_manifest(path, data):
    path = Path(path)
    if path.is_symlink() or path.exists() or path.parent.is_symlink():
        raise ValueError("Choose a new private manifest path; existing files are not overwritten")
    path = path.parent.resolve() / path.name
    private = DirectoryEnrollmentSecrets(path.parent)
    private.root.mkdir(parents=True, exist_ok=True)
    private._protect_directory()
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
                   "w", encoding="utf-8") as stream:
        json.dump(data, stream, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device-id", required=True)
    parser.add_argument("--port", required=True, help="Room Node USB port, e.g. COM4")
    parser.add_argument("--manifest", required=True, type=Path,
                        help="New private Gateway manifest path under .simulator")
    args = parser.parse_args()
    app = create_app()
    url = app.config["SQLALCHEMY_DATABASE_URI"]
    if (url.database != os.getenv("EM1_DEV_DATABASE_NAME")
            or url.host not in ("localhost", "127.0.0.1")
            or app.config.get("EM1_PHYSICAL_TEST_PREP_ENABLED") is not True):
        raise SystemExit("Explicit local development database and physical preparation are required")
    if args.manifest.resolve().parent != Path(".simulator").resolve():
        raise SystemExit("Manifest must be a new file directly under the private .simulator directory")
    identity = _database_identity()
    agent = load_agent(identity)
    local_fingerprint = hashlib.sha256(
        bytes.fromhex(agent["agent_secret"])).hexdigest()
    session = requests.Session()
    health = session.get(BASE_URL + "/api/em1/development-health", timeout=5)
    if (health.status_code != 200
            or health.json().get("database_identity") != identity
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
    with app.app_context():
        require_administrator(actor_id)
        enrollment = db.session.scalar(select(DeviceEnrollment).where(
            DeviceEnrollment.device_id == args.device_id,
            DeviceEnrollment.device_kind == "PHYSICAL").order_by(
                DeviceEnrollment.enrollment_id.desc()).limit(1))
        device = db.session.get(RoomDevice, args.device_id)
        if enrollment is None or device is None or enrollment.stage not in (
                "STAGED", "CONFIGURATION_ISSUED"):
            raise SystemExit("A staged physical enrollment is required")
        check_exposure(device.room_id, device.device_id)
        store = DirectoryEnrollmentSecrets(app.config["DEVICE_PROVISIONING_SECRET_DIR"])
        material = store.get(enrollment.secret_ref)
        if material is None:
            raise SystemExit("Staged secret bundle is missing")
        prior = db.session.scalar(select(DeviceEnrollment).where(
            DeviceEnrollment.device_id == args.device_id,
            DeviceEnrollment.stage == "ACTIVE").order_by(
                DeviceEnrollment.enrollment_id.desc()).limit(1))
        old_material = store.get(prior.secret_ref) if prior and enrollment.action == "ROTATE" else None
        details = {"enrollment_id": enrollment.enrollment_id,
                   "device_id": args.device_id, "room_number": device.room.room_number,
                   "room_id": device.room_id,
                   "address": enrollment.radio_address, "key_id": enrollment.radio_key_id,
                   "radio_key": material.radio_key, "http_key": material.http_key,
                   "previous_key_id": prior.radio_key_id if old_material else 0,
                   "previous_radio_key": old_material.radio_key if old_material else None,
                   "stage": enrollment.stage}
        db.session.rollback()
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
            if node.readline().strip() != b"EM1I|OK":
                raise SystemExit("Room Node rejected configuration; no backend issuance was recorded")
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
    print("Transfer it securely to the Gateway laptop, verify HTTP possession there, then Activate in Device Management.")


if __name__ == "__main__":
    main()
