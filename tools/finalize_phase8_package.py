"""Write and verify a complete checksum inventory for the offline package."""

import hashlib
import json
import shutil
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1] / "deployment/phase8-win10-x64-20261214"
MANIFEST = PACKAGE / "SHA256SUMS.json"


def digest(path):
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def inventory():
    return {
        path.relative_to(PACKAGE).as_posix(): {
            "bytes": path.stat().st_size,
            "sha256": digest(path),
        }
        for path in sorted(PACKAGE.rglob("*"))
        if path.is_file() and path != MANIFEST
    }


def main():
    package_root = PACKAGE.resolve()
    for cache in PACKAGE.rglob("*"):
        if cache.is_dir() and cache.name in {"__pycache__", ".pytest_cache", ".ruff_cache"}:
            if not cache.resolve().is_relative_to(package_root):
                raise RuntimeError("Cache path escaped the package")
            shutil.rmtree(cache)
    assert (PACKAGE / "desktop/OccupancyMonitor.exe").is_file()
    assert (PACKAGE / "launchers/Start System.bat").is_file()
    assert (PACKAGE / "launchers/Stop System.bat").is_file()
    assert (PACKAGE / "backend/tools/deployment_guard.py").is_file()
    assert (PACKAGE / "backend/tests/test_room_permanent_delete.py").is_file()
    assert len(list((PACKAGE / "wheelhouse").glob("*.whl"))) == 63
    assert len(list((PACKAGE / "installers").glob("*.exe"))) == 4
    assert not (PACKAGE / "backend/.env").exists()
    assert not (PACKAGE / "backend/.venv").exists()
    assert not list((PACKAGE / "backend").rglob("inventory.yaml"))
    files = inventory()
    assert len(files) > 350
    MANIFEST.write_text(json.dumps(files, indent=2) + "\n", encoding="utf-8")
    actual = inventory()
    if actual != json.loads(MANIFEST.read_text(encoding="utf-8")):
        raise RuntimeError("Package checksum verification failed")
    print("package_files_verified", len(actual))
    print("package_bytes", sum(item["bytes"] for item in actual.values()) + MANIFEST.stat().st_size)


if __name__ == "__main__":
    main()
