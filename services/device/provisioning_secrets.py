"""External enrollment secret store; no raw credential is stored in SQL."""

import json
import os
import secrets
import subprocess
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from sqlalchemy import select

from database.extensions import db
from database.models.device_provisioning import DeviceEnrollment


@dataclass(frozen=True)
class EnrollmentSecrets:
    http_key: str
    radio_key: bytes


class DirectoryEnrollmentSecrets:
    """Development-only private directory adapter, injected into provisioning.

    Production physical-node onboarding needs a separately reviewed secret
    manager and configuration channel. Never expose this directory to Bridge.
    """

    def __init__(self, root):
        self.root = Path(root).resolve()

    def _path(self, reference):
        try:
            reference = str(UUID(reference))
        except (TypeError, ValueError, AttributeError) as error:
            raise ValueError("Invalid enrollment secret reference") from error
        return self.root / f"{reference}.json"

    def get(self, reference):
        path = self._path(reference)
        if path.is_symlink():
            raise OSError("Symlinked enrollment secret bundles are not allowed")
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        if set(data) != {"http_key", "radio_key"}:
            raise ValueError("Invalid enrollment secret bundle")
        key = bytes.fromhex(data["radio_key"])
        if not isinstance(data["http_key"], str) or len(data["http_key"]) < 40 \
                or len(key) != 32:
            raise ValueError("Invalid enrollment secret bundle")
        return EnrollmentSecrets(data["http_key"], key)

    def get_or_create(self, reference):
        path = self._path(reference)
        existing = self.get(reference)
        if existing is not None:
            return existing
        self.root.mkdir(parents=True, exist_ok=True)
        self._protect_directory()
        material = EnrollmentSecrets(secrets.token_urlsafe(32), secrets.token_bytes(32))
        try:
            with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
                           "w", encoding="utf-8") as stream:
                json.dump({"http_key": material.http_key,
                           "radio_key": material.radio_key.hex()}, stream)
                stream.flush()
                os.fsync(stream.fileno())
        except FileExistsError:
            return self.get(reference)
        return material

    def _protect_directory(self):
        """Remove inherited broad Windows access before writing raw keys."""
        if os.name != "nt":
            os.chmod(self.root, 0o700)
            return
        identity = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"],
                                  capture_output=True, text=True, check=True)
        import csv
        import io

        rows = list(csv.reader(io.StringIO(identity.stdout)))
        if len(rows) != 1 or len(rows[0]) != 2 or not rows[0][1].startswith("S-1-"):
            raise OSError("Cannot identify Windows secret-store owner")
        sid = rows[0][1]
        subprocess.run(["icacls", str(self.root), "/inheritance:r", "/grant:r",
                        f"*{sid}:(OI)(CI)F", "/remove:g", "*S-1-1-0",
                        "*S-1-5-11", "*S-1-5-32-545"],
                       capture_output=True, text=True, check=True)


class EnrollmentRadioKeyProvider:
    """Adapter for the existing EM1 RadioKeyProvider contract.

    Retired versions remain available for authenticated historical evidence;
    send authorization still requires the current ACTIVE metadata version.
    """

    def __init__(self, secret_store):
        self.secret_store = secret_store

    def get_key(self, device_id, key_id):
        row = db.session.execute(select(DeviceEnrollment).where(
            DeviceEnrollment.device_id == device_id,
            DeviceEnrollment.radio_key_id == key_id,
            DeviceEnrollment.stage == "ACTIVE")).scalar_one_or_none()
        material = self.secret_store.get(row.secret_ref) if row else None
        return material.radio_key if material else None
