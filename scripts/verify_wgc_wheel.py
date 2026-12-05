"""Verify that a Python wheel contains the complete Windows WGC helper payload."""

from __future__ import annotations

import argparse
from pathlib import Path
import zipfile

PACKAGE_PREFIX = "screenshot_mcp_server/_native/WgcHelper/"
REQUIRED_FILES = (
    "WgcHelper.exe",
    "WgcHelper.dll",
    "WgcHelper.deps.json",
    "WgcHelper.runtimeconfig.json",
    "SharpDX.Direct3D11.dll",
    "SharpDX.DXGI.dll",
    "SharpDX.dll",
)


def missing_wgc_files(wheel_path: Path) -> list[str]:
    """Return required WGC files absent from a wheel archive."""
    with zipfile.ZipFile(wheel_path) as wheel:
        members = set(wheel.namelist())
    return [
        f"{PACKAGE_PREFIX}{filename}"
        for filename in REQUIRED_FILES
        if f"{PACKAGE_PREFIX}{filename}" not in members
    ]


def has_windows_amd64_wheel_tag(wheel_path: Path) -> bool:
    """Return whether the archive is tagged for Python 3 on Windows x64 only."""
    if not wheel_path.name.lower().endswith("-win_amd64.whl"):
        return False
    with zipfile.ZipFile(wheel_path) as wheel:
        metadata_paths = [name for name in wheel.namelist() if name.endswith(".dist-info/WHEEL")]
        if len(metadata_paths) != 1:
            return False
        metadata = wheel.read(metadata_paths[0]).decode("utf-8")
    return "Tag: py3-none-win_amd64" in metadata.splitlines()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wheel", required=True, type=Path, help="Path to the wheel to inspect")
    args = parser.parse_args()

    if not args.wheel.is_file():
        parser.error(f"wheel does not exist: {args.wheel}")

    if not has_windows_amd64_wheel_tag(args.wheel):
        print("Wheel is not marked as a Python 3 / Windows x64 distribution.")
        return 1

    missing = missing_wgc_files(args.wheel)
    if missing:
        print("Wheel is missing required WGC files:")
        for name in missing:
            print(f"- {name}")
        return 1

    print(f"Verified WGC helper payload in {args.wheel.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
