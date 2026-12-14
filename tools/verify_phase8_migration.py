"""Restore the packaged Phase 7 dump in a disposable DB and verify pairings."""

import hashlib
import io
import json
import os
import subprocess
from pathlib import Path
from uuid import uuid4
from zipfile import ZipFile

from dotenv import dotenv_values
from sqlalchemy import create_engine, text

from database import create_app

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "deployment/phase8-win10-x64-20261214"
PRIVATE = PACKAGE / "private-migration"
PG_BIN = Path(r"C:\Program Files\PostgreSQL\18\bin")
REVISION = "c9d5e7f1a203"


def _hash(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _verify_database(connection, archive, agent, identity):
    revision = connection.scalar(text("SELECT version_num FROM alembic_version"))
    if revision != REVISION:
        raise RuntimeError("Restored migration revision differs")
    rows = connection.execute(text(
        "SELECT d.device_id, d.room_id, d.registration_status, e.enrollment_id, "
        "e.secret_ref, e.stage, e.activated_at, e.http_verified_at, "
        "e.radio_verified_at, e.radio_address, e.radio_key_id, e.http_version, "
        "e.device_kind FROM room_device d JOIN device_enrollment e "
        "ON e.device_id=d.device_id ORDER BY d.device_id"
    )).mappings().all()
    if len(rows) != 6 or len({row["device_id"] for row in rows}) != 6:
        raise RuntimeError("Restored activated device inventory differs")
    physical = 0
    archive_names = set(archive.namelist())
    expected_secret_names = set()
    expected_manifest_names = set()
    fingerprint = hashlib.sha256(bytes.fromhex(agent["agent_secret"])).hexdigest()
    addresses = set()
    for row in rows:
        if (row["registration_status"] != "REGISTERED" or row["stage"] != "ACTIVE"
                or any(row[field] is None for field in (
                    "activated_at", "http_verified_at", "radio_verified_at"))):
            raise RuntimeError("Restored device activation evidence is incomplete")
        address = row["radio_address"]
        if address in addresses:
            raise RuntimeError("Restored radio address is duplicated")
        addresses.add(address)
        http_state = connection.scalar(text(
            "SELECT state FROM device_http_credential "
            "WHERE device_id=:device AND version=:version"
        ), {"device": row["device_id"], "version": row["http_version"]})
        radio_state = connection.scalar(text(
            "SELECT state FROM emergency_radio_key_version "
            "WHERE device_id=:device AND key_id=:key"
        ), {"device": row["device_id"], "key": row["radio_key_id"]})
        if http_state != "ACTIVE" or radio_state != "ACTIVE":
            raise RuntimeError("Restored credential metadata is incomplete")
        secret_name = f"enrollment-secrets/{row['secret_ref']}.json"
        expected_secret_names.add(secret_name)
        secret = json.loads(archive.read(secret_name))
        if (len(secret["http_key"]) < 40 or len(bytes.fromhex(secret["radio_key"])) != 32):
            raise RuntimeError("Restored private credential material is invalid")
        if row["device_kind"] == "PHYSICAL":
            physical += 1
            name = f"gateway-manifests/physical-gateway-{row['device_id']}.json"
            expected_manifest_names.add(name)
            manifest = json.loads(archive.read(name))
            if (manifest["device_id"] != row["device_id"]
                    or manifest["room_id"] != row["room_id"]
                    or manifest["enrollment_id"] != row["enrollment_id"]
                    or manifest["radio_address"] != address
                    or manifest["http_key"] != secret["http_key"]
                    or manifest["agent_sha256"] != fingerprint
                    or manifest["database_identity"] != identity):
                raise RuntimeError("Restored physical Gateway pairing differs")
    if physical != 5 or expected_secret_names != {
            name for name in archive_names if name.startswith("enrollment-secrets/")}:
        raise RuntimeError("Restored private enrollment inventory differs")
    if expected_manifest_names != {
            name for name in archive_names if name.startswith("gateway-manifests/")}:
        raise RuntimeError("Restored private Gateway inventory differs")
    counts = {table: connection.scalar(text(f"SELECT count(*) FROM {table}"))
              for table in ("room", "room_device", "users", "role",
                            "emergency_broadcast", "emergency_broadcast_target")}
    if counts != {"room": 19, "room_device": 6, "users": 6, "role": 2,
                  "emergency_broadcast": 11, "emergency_broadcast_target": 14}:
        raise RuntimeError("Restored protected record counts differ")
    return counts


def main():
    metadata = json.loads((PRIVATE / "verification.json").read_text(encoding="utf-8"))
    if (_hash(PRIVATE / "dbrooms.dump") != metadata["db_sha256"]
            or _hash(PRIVATE / "private.zip") != metadata["private_sha256"]):
        raise RuntimeError("Packaged migration checksum differs")
    with ZipFile(PRIVATE / "private.zip") as archive:
        if archive.testzip():
            raise RuntimeError("Private archive failed integrity check")
        old_env = dotenv_values(stream=io.StringIO(
            archive.read("backend.env").decode("utf-8")))
        identity = {"database": old_env["DB_NAME"], "host": old_env["DB_HOST"],
                    "port": int(old_env["DB_PORT"])}
        agent = json.loads(archive.read("agent/em1-dynamic-agent.json"))
        if agent["database_identity"] != identity:
            raise RuntimeError("Restored agent database identity differs")
        app = create_app()
        source = app.config["SQLALCHEMY_DATABASE_URI"]
        if (source.database != identity["database"] or source.host != identity["host"]
                or (source.port or 5432) != identity["port"]):
            raise RuntimeError("Local verification instance is not the paired database")
        name = "phase8_verify_" + uuid4().hex[:16]
        env = os.environ.copy()
        env["PGPASSWORD"] = source.password or ""
        maintenance = create_engine(source.set(database="postgres"),
                                    isolation_level="AUTOCOMMIT")
        restored = None
        try:
            with maintenance.connect() as connection:
                connection.execute(text(f'CREATE DATABASE "{name}"'))
            subprocess.run([str(PG_BIN / "pg_restore.exe"), "--host", source.host,
                            "--port", str(source.port or 5432), "--username",
                            source.username, "--no-owner", "--no-acl", "--exit-on-error",
                            "--dbname", name, str(PRIVATE / "dbrooms.dump")],
                           env=env, capture_output=True, check=True)
            restored = create_engine(source.set(database=name))
            with restored.connect() as connection:
                counts = _verify_database(connection, archive, agent, identity)
            print("packaged_restore_verified", REVISION, counts)
            print("paired_identity", identity, "physical_manifests", 5,
                  "private_enrollments", 6)
            print("restored_database_dropped_after_verification", name)
        finally:
            if restored is not None:
                restored.dispose()
            with maintenance.connect() as connection:
                connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
            maintenance.dispose()


if __name__ == "__main__":
    main()
