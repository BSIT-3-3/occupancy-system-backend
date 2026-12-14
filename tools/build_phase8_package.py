"""Assemble the offline demonstration package without reading the live database."""

import hashlib
import json
import shutil
import sys
from pathlib import Path
from zipfile import ZipFile

from services.device.provisioning_secrets import DirectoryEnrollmentSecrets

ROOT = Path(__file__).resolve().parents[1]
DESKTOP = ROOT.parent / "occupancy-system-desktop"
BACKUP = ROOT / ".simulator/backups/phase7-post-20261214T045746Z-e5c849dd"
OUTPUT = ROOT / "deployment/phase8-win10-x64-20261214"
EXPECTED_REVISION = "c9d5e7f1a203"
SOURCE_DIRS = (
    "api", "communication", "database", "docs", "firmware", "migrations",
    "realtime", "security", "services", "simulation", "tests", "tools",
)
SOURCE_FILES = (
    ".env.example", "BACKEND_IMPLEMENTATION_STATUS.md", "cli.py",
    "node_simulator.py", "README.md", "requirements.txt",
    "server.py",
)


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def included(path):
    return not any(part in {"__pycache__", ".pytest_cache", ".ruff_cache"}
                   for part in path.parts) and path.suffix not in {".pyc", ".pyo"}


def copy_source(source, target):
    if source.is_symlink():
        raise RuntimeError("Symlinked source is not allowed in the package")
    if source.is_dir():
        for child in source.iterdir():
            if included(child):
                copy_source(child, target / child.name)
    elif source.is_file():
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)


def verify_backup():
    metadata = json.loads((BACKUP / "verification.json").read_text(encoding="utf-8"))
    if metadata["revision"] != EXPECTED_REVISION or metadata["restored_counts"] != {
            "room": 19, "room_device": 6, "users": 6, "role": 2,
            "emergency_broadcast": 11, "emergency_broadcast_target": 14,
    }:
        raise RuntimeError("Phase 7 migration backup identity changed")
    if (sha256(BACKUP / "dbrooms.dump") != metadata["db_sha256"]
            or sha256(BACKUP / "private.zip") != metadata["private_sha256"]):
        raise RuntimeError("Phase 7 migration backup checksum changed")
    with ZipFile(BACKUP / "private.zip") as archive:
        names = set(archive.namelist())
        if archive.testzip() or not {"backend.env", "agent/em1-dynamic-agent.json"} <= names:
            raise RuntimeError("Phase 7 private archive is incomplete")
        if (len([name for name in names if name.startswith("enrollment-secrets/")]) != 6
                or len([name for name in names if name.startswith("gateway-manifests/")]) != 5):
            raise RuntimeError("Phase 7 private device inventory changed")
    return metadata


def main():
    if OUTPUT.exists():
        raise SystemExit("Package directory already exists; refusing to overwrite it")
    metadata = verify_backup()
    OUTPUT.mkdir(parents=True)
    private = OUTPUT / "private-migration"
    private.mkdir()
    DirectoryEnrollmentSecrets(private)._protect_directory()
    for name in ("dbrooms.dump", "private.zip", "verification.json"):
        shutil.copy2(BACKUP / name, private / name)
    for name in SOURCE_DIRS:
        copy_source(ROOT / name, OUTPUT / "backend" / name)
    for name in SOURCE_FILES:
        copy_source(ROOT / name, OUTPUT / "backend" / name)
    release = DESKTOP / "bin/Release"
    if not (release / "OccupancyMonitor.exe").is_file():
        raise RuntimeError("Desktop Release executable is missing")
    for path in release.iterdir():
        if path.name in {"OccupancyMonitor.exe", "OccupancyMonitor.exe.config"} \
                or path.suffix.lower() == ".dll":
            copy_source(path, OUTPUT / "desktop" / path.name)
    if not (OUTPUT / "desktop/OccupancyMonitor.exe.config").is_file():
        raise RuntimeError("Desktop runtime configuration is missing")
    for name in ("install", "installers", "wheelhouse"):
        (OUTPUT / name).mkdir()
    manifest = {
        "phase": 8, "architecture": "windows-x64", "python": "3.14.0",
        "postgresql_major": 18, "migration_revision": EXPECTED_REVISION,
        "private_backup_sha256": metadata["private_sha256"],
        "database_backup_sha256": metadata["db_sha256"],
    }
    (OUTPUT / "package-metadata.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print("package_structure_created", OUTPUT)
    print("backend_source_files", len([p for p in (OUTPUT / "backend").rglob("*") if p.is_file()]))
    print("desktop_runtime_files", len([p for p in (OUTPUT / "desktop").iterdir() if p.is_file()]))
    print("private_backup_verified", metadata["revision"], metadata["restored_counts"])


if __name__ == "__main__":
    sys.exit(main())
