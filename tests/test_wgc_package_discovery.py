from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from screenshot_mcp_server import gateway

_VERIFIER_PATH = Path(__file__).resolve().parents[1] / "scripts" / "verify_wgc_wheel.py"
_SPEC = importlib.util.spec_from_file_location("verify_wgc_wheel", _VERIFIER_PATH)
if _SPEC is None or _SPEC.loader is None:
    raise RuntimeError(f"Could not load wheel verifier from {_VERIFIER_PATH}")
_verifier = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_verifier)
PACKAGE_PREFIX = _verifier.PACKAGE_PREFIX
REQUIRED_FILES = _verifier.REQUIRED_FILES
has_windows_amd64_wheel_tag = _verifier.has_windows_amd64_wheel_tag
missing_wgc_files = _verifier.missing_wgc_files


class WgcPackageDiscoveryTests(unittest.TestCase):
    def test_installed_package_discovers_bundled_helper(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            package_dir = Path(directory) / "screenshot_mcp_server"
            helper = package_dir / "_native" / "WgcHelper" / "WgcHelper.exe"
            helper.parent.mkdir(parents=True)
            helper.write_bytes(b"windows helper stub")
            project_root = Path(directory) / "source-tree"

            with (
                patch.object(gateway, "_PACKAGE_DIR", package_dir),
                patch.object(gateway, "_PROJECT_ROOT", project_root),
                patch.dict(os.environ, {"SCREEN_OBSERVATION_WGC_HELPER": ""}),
            ):
                self.assertEqual(gateway._find_wgc_helper(), helper.resolve())

    def test_explicit_helper_path_precedes_bundled_helper(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            package_dir = Path(directory) / "screenshot_mcp_server"
            bundled = package_dir / "_native" / "WgcHelper" / "WgcHelper.exe"
            bundled.parent.mkdir(parents=True)
            bundled.write_bytes(b"bundled")
            configured = Path(directory) / "custom" / "WgcHelper.exe"
            configured.parent.mkdir(parents=True)
            configured.write_bytes(b"configured")

            with (
                patch.object(gateway, "_PACKAGE_DIR", package_dir),
                patch.object(gateway, "_PROJECT_ROOT", Path(directory) / "source-tree"),
                patch.dict(os.environ, {"SCREEN_OBSERVATION_WGC_HELPER": str(configured)}),
            ):
                self.assertEqual(gateway._find_wgc_helper(), configured.resolve())

    def test_wheel_verifier_accepts_complete_helper_payload(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            wheel_path = Path(directory) / "screenshot_mcp_server-test-py3-none-win_amd64.whl"
            with zipfile.ZipFile(wheel_path, "w") as wheel:
                for filename in REQUIRED_FILES:
                    wheel.writestr(f"{PACKAGE_PREFIX}{filename}", b"stub")
                wheel.writestr(
                    "screenshot_mcp_server-0.2.0.dist-info/WHEEL",
                    "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-win_amd64\n",
                )
            self.assertEqual(missing_wgc_files(wheel_path), [])
            self.assertTrue(has_windows_amd64_wheel_tag(wheel_path))

    def test_wheel_verifier_rejects_universal_wheel_tag(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            wheel_path = Path(directory) / "screenshot_mcp_server-test-py3-none-any.whl"
            with zipfile.ZipFile(wheel_path, "w") as wheel:
                wheel.writestr(
                    "screenshot_mcp_server-0.2.0.dist-info/WHEEL",
                    "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
                )
            self.assertFalse(has_windows_amd64_wheel_tag(wheel_path))

    def test_wheel_verifier_reports_missing_runtime_dependencies(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            wheel_path = Path(directory) / "screenshot_mcp_server-test.whl"
            with zipfile.ZipFile(wheel_path, "w") as wheel:
                wheel.writestr(f"{PACKAGE_PREFIX}WgcHelper.exe", b"stub")
            missing = missing_wgc_files(wheel_path)
            self.assertIn(f"{PACKAGE_PREFIX}SharpDX.dll", missing)
            self.assertIn(f"{PACKAGE_PREFIX}WgcHelper.runtimeconfig.json", missing)


if __name__ == "__main__":
    unittest.main()
