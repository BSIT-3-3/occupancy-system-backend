"""Refresh public application files in the existing offline package."""

import shutil

from tools.build_phase8_package import (
    DESKTOP,
    OUTPUT,
    ROOT,
    SOURCE_DIRS,
    SOURCE_FILES,
    copy_source,
)


def main():
    if not (OUTPUT / "private-migration/private.zip").is_file():
        raise RuntimeError("The verified Phase 8 package is missing")
    for name in SOURCE_DIRS:
        copy_source(ROOT / name, OUTPUT / "backend" / name)
    for name in SOURCE_FILES:
        copy_source(ROOT / name, OUTPUT / "backend" / name)
    release = DESKTOP / "bin/Release"
    runtime = [path for path in release.iterdir() if path.is_file() and (
        path.name in {"OccupancyMonitor.exe", "OccupancyMonitor.exe.config"}
        or path.suffix.lower() == ".dll")]
    if len(runtime) < 3:
        raise RuntimeError("Desktop Release output is incomplete")
    for path in runtime:
        shutil.copy2(path, OUTPUT / "desktop" / path.name)
    print("backend_source_refreshed", len(list((OUTPUT / "backend").rglob("*.py"))))
    print("desktop_release_files_refreshed", len(runtime))


if __name__ == "__main__":
    main()
