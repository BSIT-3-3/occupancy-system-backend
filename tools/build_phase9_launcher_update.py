"""Build a credential-free update bundle for the existing school installation."""

import hashlib
import json
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "deployment_source"
OUTPUT = ROOT / "deployment/phase9-launcher-update"
FILES = (
    "Apply Update.bat",
    "Apply-Launcher-Update.ps1",
    "README.md",
    "backend/server.py",
    "backend/tools/physical_gateway.py",
    "backend/tools/deployment_guard.py",
    "backend/tools/deployment_ports.py",
    "backend/services/deployment_mode.py",
)


def sha256(path):
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def main():
    if OUTPUT.exists():
        deployment = (ROOT / "deployment").resolve()
        if not OUTPUT.resolve().is_relative_to(deployment):
            raise RuntimeError("Update output escaped the deployment workspace")
        manifest = OUTPUT / "SHA256SUMS.json"
        if not manifest.is_file():
            raise RuntimeError("Existing update output lacks its checksum inventory")
        previous = json.loads(manifest.read_text(encoding="utf-8"))
        actual = {
            path.relative_to(OUTPUT).as_posix(): sha256(path)
            for path in OUTPUT.rglob("*") if path.is_file() and path != manifest
        }
        if actual != previous:
            raise RuntimeError("Existing update output was changed; refusing replacement")
        shutil.rmtree(OUTPUT)
    OUTPUT.mkdir(parents=True)
    for name in FILES:
        source = SOURCE / name if not name.startswith("backend/") else ROOT / name.removeprefix("backend/")
        target = OUTPUT / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
    shutil.copytree(SOURCE / "launchers", OUTPUT / "launchers")
    inventory = {
        path.relative_to(OUTPUT).as_posix(): sha256(path)
        for path in sorted(OUTPUT.rglob("*")) if path.is_file()
    }
    (OUTPUT / "SHA256SUMS.json").write_text(
        json.dumps(inventory, indent=2) + "\n", encoding="utf-8")
    print("launcher_update_files", len(inventory))
    print("launcher_update_bytes", sum(path.stat().st_size for path in OUTPUT.rglob("*") if path.is_file()))
    print("launcher_update", OUTPUT)


if __name__ == "__main__":
    main()
