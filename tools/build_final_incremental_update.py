"""Build the small, credential-free final update for the existing installation."""

import hashlib
import argparse
import json
import os
import shutil
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "deployment_source"
OUTPUT = ROOT / "deployment/final-incremental-update-20261216"
ARCHIVE = OUTPUT.with_suffix(".zip")
FILES = (
    "Apply Update.bat", "Apply-Launcher-Update.ps1", "README.md", "ACCEPTANCE.md",
    "backend/server.py",
    "backend/services/deployment_mode.py",
    "backend/services/activity_log/request_logging.py",
    "backend/services/device/physical_onboarding.py",
    "backend/tools/physical_gateway.py",
    "backend/tools/deployment_guard.py",
    "backend/tools/deployment_ports.py",
    "backend/tools/final_operational_reset.py",
)


def sha256(path):
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shortcut-only", action="store_true")
    args = parser.parse_args()
    output = (ROOT / "deployment/final-incremental-update-20261216-shortcuts"
              if args.shortcut_only else OUTPUT)
    archive_path = output.with_suffix(".zip")
    deployment = (ROOT / "deployment").resolve()
    if not output.resolve().is_relative_to(deployment):
        raise RuntimeError("Output escaped the deployment workspace")
    if output.exists():
        manifest = output / "SHA256SUMS.json"
        if not manifest.is_file():
            raise RuntimeError("Existing output lacks its checksum inventory")
        previous = json.loads(manifest.read_text(encoding="utf-8"))
        actual = {path.relative_to(output).as_posix(): sha256(path)
                  for path in output.rglob("*") if path.is_file() and path != manifest}
        if actual != previous:
            raise RuntimeError("Existing output was changed; refusing replacement")
        shutil.rmtree(output)
    output.mkdir(parents=True)
    for name in FILES:
        source = SOURCE / name if not name.startswith("backend/") else ROOT / name[8:]
        target = output / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
    shutil.copytree(SOURCE / "launchers", output / "launchers")
    inventory = {path.relative_to(output).as_posix(): sha256(path)
                 for path in sorted(output.rglob("*")) if path.is_file()}
    (output / "SHA256SUMS.json").write_text(
        json.dumps(inventory, indent=2) + "\n", encoding="utf-8")
    temporary_archive = archive_path.with_suffix(".zip.tmp")
    with ZipFile(temporary_archive, "w", compression=ZIP_DEFLATED) as archive:
        for path in sorted(output.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(output.parent))
    with ZipFile(temporary_archive) as archive:
        if archive.testzip() is not None:
            raise RuntimeError("Update archive failed integrity verification")
    os.replace(temporary_archive, archive_path)
    print("final_update_files", len(inventory))
    print("final_update_bytes", sum(path.stat().st_size for path in output.rglob("*")
                                    if path.is_file()))
    print("final_update", output)
    print("final_update_archive", archive_path)
    print("final_update_archive_sha256", sha256(archive_path))


if __name__ == "__main__":
    main()
