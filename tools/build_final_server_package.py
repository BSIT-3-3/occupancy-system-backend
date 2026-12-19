"""Assemble a credential-free server package from the verified Phase 8 USB media."""

import argparse
import hashlib
import json
import shutil
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
DESKTOP = ROOT.parent / "occupancy-system-desktop" / "bin/Release"
SOURCE = ROOT / "deployment_source"
OUTPUT = ROOT / "deployment/final-server-offline-20261216"
SOURCE_DIRS = (
    "api", "communication", "database", "docs", "firmware", "migrations",
    "realtime", "security", "services", "simulation", "tools",
)
SOURCE_FILES = (
    ".env.example", "BACKEND_IMPLEMENTATION_STATUS.md", "cli.py",
    "node_simulator.py", "README.md", "requirements.txt", "server.py",
)
ORIGINAL_INSTALL = (
    "01-Install-Runtimes.ps1", "02-Install-Application.ps1",
    "05-Verify-Deployment.ps1", "Verify-Connectivity.py",
    "Verify-Installer.ps1", "Verify-Package.ps1",
)


def digest(path):
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def verify_source(source):
    manifest = source / "SHA256SUMS.json"
    expected = json.loads(manifest.read_text(encoding="utf-8"))
    actual = {p.relative_to(source).as_posix() for p in source.rglob("*")
              if p.is_file() and p != manifest}
    if actual != set(expected):
        raise RuntimeError("Original Phase 8 file inventory differs from its checksums")
    for name, record in expected.items():
        path = source / name
        if path.stat().st_size != record["bytes"] or digest(path) != record["sha256"]:
            raise RuntimeError(f"Original Phase 8 checksum differs: {name}")
    metadata = json.loads((source / "package-metadata.json").read_text(
        encoding="utf-8"))
    if (metadata.get("architecture") != "windows-x64"
            or metadata.get("python") != "3.14.0"
            or metadata.get("postgresql_major") != 18
            or metadata.get("migration_revision") != "c9d5e7f1a203"):
        raise RuntimeError("Original Phase 8 runtime or migration identity differs")
    if (ROOT / "requirements.txt").read_bytes() != (
            source / "backend/requirements.txt").read_bytes():
        raise RuntimeError("Pinned Python requirements changed since the offline wheelhouse")
    if len(list((source / "wheelhouse").glob("*.whl"))) != 63:
        raise RuntimeError("Original offline wheelhouse is incomplete")
    if len(list((source / "installers").glob("*.exe"))) != 4:
        raise RuntimeError("Original runtime installer set is incomplete")
    return digest(manifest), len(expected)


def verify_reusable_package(source):
    expected_path = ROOT / "deployment/final-server-offline-20261216-shortcuts"
    if source != expected_path.resolve():
        raise RuntimeError("Only the verified two-shortcut package may supply offline runtimes")
    inventory = json.loads((source / "SHA256SUMS.json").read_text(encoding="utf-8"))
    actual = {p.relative_to(source).as_posix() for p in source.rglob("*")
              if p.is_file() and p != source / "SHA256SUMS.json"}
    if actual != set(inventory):
        raise RuntimeError("Reusable package inventory differs")
    for name, record in inventory.items():
        path = source / name
        if path.stat().st_size != record["bytes"] or digest(path) != record["sha256"]:
            raise RuntimeError(f"Reusable package checksum differs: {name}")
    metadata = json.loads((source / "package-metadata.json").read_text(encoding="utf-8"))
    if (metadata.get("architecture") != "windows-x64"
            or metadata.get("python") != "3.14.0"
            or metadata.get("postgresql_major") != 18
            or metadata.get("migration_revision") != "c9d5e7f1a203"
            or (ROOT / "requirements.txt").read_bytes()
               != (source / "backend/requirements.txt").read_bytes()
            or len(list((source / "wheelhouse").glob("*.whl"))) != 63
            or len(list((source / "installers").glob("*.exe"))) != 4):
        raise RuntimeError("Reusable package runtime or dependency identity differs")
    return metadata["phase8_original_sha256s"], metadata["phase8_original_files_verified"]


def copy_source(path, destination):
    if path.is_symlink():
        raise RuntimeError("Symlinked source is not allowed in the package")
    if path.is_dir():
        for child in path.iterdir():
            if child.name not in {"__pycache__", ".pytest_cache", ".ruff_cache"}:
                copy_source(child, destination / child.name)
    elif path.is_file() and path.suffix not in {".pyc", ".pyo"}:
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, destination)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source_group = parser.add_mutually_exclusive_group(required=True)
    source_group.add_argument("--phase8", type=Path)
    source_group.add_argument("--reuse-package", type=Path)
    parser.add_argument("--shortcut-only", action="store_true")
    parser.add_argument("--branded", action="store_true",
                        help="Build the branded two-shortcut package without replacing its fallback")
    parser.add_argument("--user-management", action="store_true",
                        help="Build the branded User Management update as a separate package")
    parser.add_argument("--reviewed", action="store_true",
                        help="Build the regression-reviewed package with a complete incremental update")
    args = parser.parse_args()
    if sum((args.branded, args.user_management, args.reviewed)) > 1:
        parser.error("Choose only one update package name")
    if (args.branded or args.user_management or args.reviewed) and not args.shortcut_only:
        parser.error("Named update packages require --shortcut-only")
    output = (ROOT / "deployment/final-server-offline-20261216-reviewed"
              if args.reviewed else
              ROOT / "deployment/final-server-offline-20261216-users"
              if args.user_management else
              ROOT / "deployment/final-server-offline-20261216-branded"
              if args.branded else
              ROOT / "deployment/final-server-offline-20261216-shortcuts"
              if args.shortcut_only else OUTPUT)
    source = (args.phase8 or args.reuse_package).resolve()
    if args.phase8 is not None:
        if not source.is_dir() or source.name != "phase8-win10-x64-20261214":
            raise SystemExit("Provide the original Phase 8 folder, not an installation")
        original_hash, original_count = verify_source(source)
    else:
        original_hash, original_count = verify_reusable_package(source)
    if not output.resolve().is_relative_to((ROOT / "deployment").resolve()):
        raise RuntimeError("Package output escaped the deployment workspace")
    if output.is_symlink():
        raise RuntimeError("Package output must not be a symlink")
    if output.exists():
        previous_manifest = output / "SHA256SUMS.json"
        if not previous_manifest.is_file():
            raise RuntimeError("Existing output lacks a checksum inventory")
        previous = json.loads(previous_manifest.read_text(encoding="utf-8"))
        actual = {p.relative_to(output).as_posix(): {
            "bytes": p.stat().st_size, "sha256": digest(p)}
            for p in output.rglob("*") if p.is_file() and p != previous_manifest}
        # The first build omitted only the nested updater's manifest.
        legacy = {name: record for name, record in actual.items()
                  if "__pycache__" not in Path(name).parts
                  and ".pytest_cache" not in Path(name).parts}
        if "update/SHA256SUMS.json" not in previous:
            legacy.pop("update/SHA256SUMS.json", None)
        if (any(actual.get(name) != record for name, record in previous.items())
                or (actual != previous and legacy != previous)):
            raise RuntimeError("Existing output changed; refusing replacement")
        shutil.rmtree(output)
    output.mkdir(parents=True)
    for directory in ("installers", "wheelhouse"):
        shutil.copytree(source / directory, output / directory)
    (output / "install").mkdir()
    for name in ORIGINAL_INSTALL:
        shutil.copy2(source / "install" / name, output / "install" / name)
    for name in ("03-Configure-Private.ps1", "04-Restore-Database.ps1"):
        shutil.copy2(SOURCE / "install" / name, output / "install" / name)
    for name in SOURCE_DIRS:
        copy_source(ROOT / name, output / "backend" / name)
    for name in SOURCE_FILES:
        copy_source(ROOT / name, output / "backend" / name)
    if not (DESKTOP / "OccupancyMonitor.exe").is_file():
        raise RuntimeError("Desktop Release build is missing")
    for path in DESKTOP.iterdir():
        if path.name in {"OccupancyMonitor.exe", "OccupancyMonitor.exe.config"} \
                or path.suffix.lower() == ".dll":
            copy_source(path, output / "desktop" / path.name)
    shutil.copytree(SOURCE / "launchers", output / "launchers")
    update = ("final-incremental-update-20261216-shortcuts" if args.shortcut_only
              else "final-incremental-update-20261216")
    shutil.copytree(ROOT / "deployment" / update, output / "update")
    if args.reviewed:
        update_root = output / "update"
        for staged in (update_root / "backend").rglob("*"):
            if staged.is_file():
                relative = staged.relative_to(update_root / "backend")
                copy_source(ROOT / relative, staged)
        for relative in ("api/users/routes.py", "services/authentication/user.py"):
            copy_source(ROOT / relative, update_root / "backend" / relative)
        copy_source(DESKTOP / "OccupancyMonitor.exe",
                    update_root / "desktop/OccupancyMonitor.exe")
        for name in ("Apply-Launcher-Update.ps1", "README.md"):
            copy_source(SOURCE / "update" / name, update_root / name)
        update_inventory = {
            path.relative_to(update_root).as_posix(): digest(path)
            for path in sorted(update_root.rglob("*")) if path.is_file()
            and path != update_root / "SHA256SUMS.json"
        }
        (update_root / "SHA256SUMS.json").write_text(
            json.dumps(update_inventory, indent=2) + "\n", encoding="utf-8")
    shutil.copy2(SOURCE / "FINAL_SERVER_INSTALL.md", output / "INSTALL.md")
    shutil.copy2(SOURCE / "ACCEPTANCE.md", output / "ACCEPTANCE.md")
    metadata = {"architecture": "windows-x64", "python": "3.14.0",
                "postgresql_major": 18, "migration_revision": "c9d5e7f1a203",
                "phase8_original_sha256s": original_hash,
                "phase8_original_files_verified": original_count,
                "private_migration_included": False, "physical_em1_mode": "supervised_only"}
    (output / "package-metadata.json").write_text(
        json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    if (output / "private-migration").exists() or (output / "backend/.env").exists():
        raise RuntimeError("Private migration material entered the public package")
    inventory = {p.relative_to(output).as_posix(): {
        "bytes": p.stat().st_size, "sha256": digest(p)}
        for p in sorted(output.rglob("*")) if p.is_file()
        and p != output / "SHA256SUMS.json"}
    (output / "SHA256SUMS.json").write_text(
        json.dumps(inventory, indent=2) + "\n", encoding="utf-8")
    archive = output.with_suffix(".zip")
    with ZipFile(archive, "w", compression=ZIP_DEFLATED) as zipped:
        for path in sorted(output.rglob("*")):
            if path.is_file():
                zipped.write(path, path.relative_to(output.parent))
    with ZipFile(archive) as zipped:
        if zipped.testzip() is not None:
            raise RuntimeError("Final archive failed CRC verification")
    print("original_phase8_files_verified", original_count)
    print("final_package_files", len(inventory))
    print("final_package_directory", output)
    print("final_package_zip", archive)
    print("final_package_zip_sha256", digest(archive))


if __name__ == "__main__":
    main()
