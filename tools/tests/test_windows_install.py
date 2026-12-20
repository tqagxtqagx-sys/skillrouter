"""Tests for Windows support: platform-aware doctor --strict and install.ps1 installer."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

TOOLS_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = TOOLS_DIR.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import build_skillctl_zipapp  # noqa: E402
import skillctl  # noqa: E402


def _find_powershell() -> str | None:
    for candidate in ("pwsh", "powershell"):
        found = shutil.which(candidate)
        if found:
            return found
    return None


class WindowsSupportTests(unittest.TestCase):
    def test_doctor_strict_platform_aware_on_windows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            lib = base / "WinLib"
            state_dir = base / "state"
            with mock.patch.dict(os.environ, {"SKILLCTL_STATE_DIR": str(state_dir)}, clear=False):
                self.assertEqual(skillctl.main(["init", "--library", str(lib)]), 0)
                self.assertEqual(
                    skillctl.main(["--root", str(lib), "add", str(REPO_ROOT / "skills"), "--all"]),
                    0,
                )

                with mock.patch.object(skillctl.sys, "platform", "win32"):
                    # JSON doctor --strict succeeds cleanly on Windows despite unsupported schedule-updates
                    json_buf = io.StringIO()
                    with redirect_stdout(json_buf):
                        rc_json = skillctl.main(["--root", str(lib), "doctor", "--strict", "--json"])
                    self.assertEqual(rc_json, 0, msg=json_buf.getvalue())
                    rep = json.loads(json_buf.getvalue())
                    self.assertEqual(rep["status"], "ok")
                    self.assertEqual(rep["platform"], "win32")
                    self.assertFalse(rep["schedule_updates_supported"])
                    self.assertEqual(rep["errors"], [])

                    # Human doctor --strict prints OK + calm platform note (non-error)
                    human_buf = io.StringIO()
                    with redirect_stdout(human_buf):
                        rc_human = skillctl.main(["--root", str(lib), "doctor", "--strict"])
                    self.assertEqual(rc_human, 0, msg=human_buf.getvalue())
                    self.assertIn("SkillLibrary Doctor [OK]", human_buf.getvalue())
                    self.assertIn("Platform note:", human_buf.getvalue())
                    self.assertIn("schedule-updates", human_buf.getvalue())

                    # schedule-updates --status on Windows exits 0 and reports supported_auto_install=False
                    sched_buf = io.StringIO()
                    with redirect_stdout(sched_buf):
                        rc_sched = skillctl.main(["--root", str(lib), "schedule-updates", "--status", "--json"])
                    self.assertEqual(rc_sched, 0, msg=sched_buf.getvalue())
                    sched = json.loads(sched_buf.getvalue())
                    self.assertEqual(sched["platform"], "win32")
                    self.assertFalse(sched["supported_auto_install"])

    def test_install_ps1_contract_ci_matrix_and_readme_windows_note(self) -> None:
        ps1_path = REPO_ROOT / "install.ps1"
        self.assertTrue(ps1_path.is_file())
        ps1_text = ps1_path.read_text(encoding="utf-8")

        # Pinned version default (never latest), fail-closed SHA-256, %LOCALAPPDATA%\skillrouter\bin, print-only PATH + -AddToPath
        self.assertIn('[string]$Version = "v', ps1_text)
        self.assertNotIn('[string]$Version = "latest"', ps1_text)
        self.assertIn("Floating '-Version latest' is not allowed", ps1_text)
        self.assertIn("Get-FileHash", ps1_text)
        self.assertIn("checksums.txt", ps1_text)
        self.assertIn("LOCALAPPDATA", ps1_text)
        self.assertIn("[switch]$AddToPath", ps1_text)
        self.assertIn("PATH was NOT modified (print-only default)", ps1_text)
        self.assertIn('[Environment]::SetEnvironmentVariable("Path", $NewUserPath, "User")', ps1_text)
        self.assertNotIn('"Machine"', ps1_text)

        # CI runs on ubuntu-latest, macos-latest, and windows-latest with install.ps1 + doctor --strict
        ci_text = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertIn("windows-latest", ci_text)
        self.assertIn("install.ps1", ci_text)
        self.assertIn("doctor --strict", ci_text)

        # Release workflow ships install.ps1 alongside checksums.txt
        release_text = (REPO_ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
        self.assertIn("install.ps1", release_text)

        # README documents install.ps1 and clearly notes clean Windows CI does not replace real-machine testing
        readme_text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("install.ps1", readme_text)
        self.assertIn("does not replace real-machine testing", readme_text.lower())

    def test_install_ps1_end_to_end_on_windows(self) -> None:
        if os.name != "nt":
            self.skipTest("install.ps1 execution test runs natively on Windows")
        ps_bin = _find_powershell()
        if not ps_bin:
            self.skipTest("PowerShell unavailable")

        installer = REPO_ROOT / "install.ps1"
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            stage = base / "stage"
            stage.mkdir()
            rel_dir = base / "releases" / "download" / "v0.8.0"
            rel_dir.mkdir(parents=True)

            # Build real skillctl.pyz + skillctl.cmd and stage a placeholder skillrouter.exe
            build_skillctl_zipapp.build_zipapp(TOOLS_DIR / "skillctl_pkg", stage / "skillctl.pyz")
            build_skillctl_zipapp.write_windows_cmd_wrapper(stage / "skillctl.cmd", pyz_filename="skillctl.pyz")
            (stage / "skillrouter.exe").write_bytes(b"MZ-stub-skillrouter")

            asset_name = "skillrouter_windows_amd64.zip"
            zip_path = rel_dir / asset_name
            with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for fname in ("skillrouter.exe", "skillctl.pyz", "skillctl.cmd"):
                    zf.write(stage / fname, arcname=fname)

            good_sha = hashlib.sha256(zip_path.read_bytes()).hexdigest()
            sums_path = rel_dir / "checksums.txt"
            sums_path.write_text(f"{good_sha}  {asset_name}\n", encoding="utf-8")

            # Capture User PATH before install to verify default print-only PATH policy
            before_path = subprocess.run(
                [ps_bin, "-NoProfile", "-Command", "[Environment]::GetEnvironmentVariable('Path','User')"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout

            fake_local = base / "LocalAppData"
            install_dir = fake_local / "skillrouter" / "bin"
            env = {**os.environ, "LOCALAPPDATA": str(fake_local), "SKILLCTL_STATE_DIR": str(base / "state")}

            # 1. Default install uses %LOCALAPPDATA%\skillrouter\bin and does NOT modify User PATH
            res = subprocess.run(
                [
                    ps_bin,
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(installer),
                    "-Version",
                    "v0.8.0",
                    "-ReleaseBaseUrl",
                    str(base / "releases"),
                ],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, msg=f"stdout={res.stdout}\nstderr={res.stderr}")
            self.assertIn("PATH was NOT modified (print-only default)", res.stdout)
            self.assertTrue((install_dir / "skillrouter.exe").is_file())
            self.assertTrue((install_dir / "skillctl.pyz").is_file())
            self.assertTrue((install_dir / "skillctl.cmd").is_file())

            after_path = subprocess.run(
                [ps_bin, "-NoProfile", "-Command", "[Environment]::GetEnvironmentVariable('Path','User')"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout
            self.assertEqual(before_path, after_path)

            # 2. Run installed skillctl.cmd from empty cwd outside repo -> init, add, doctor --strict
            empty_cwd = base / "empty"
            empty_cwd.mkdir()
            lib = base / "WinTestLib"
            subprocess.run(
                ["cmd.exe", "/c", str(install_dir / "skillctl.cmd"), "init", "--library", str(lib)],
                cwd=str(empty_cwd),
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            subprocess.run(
                ["cmd.exe", "/c", str(install_dir / "skillctl.cmd"), "--root", str(lib), "add", str(REPO_ROOT / "skills"), "--all"],
                cwd=str(empty_cwd),
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            doc = subprocess.run(
                ["cmd.exe", "/c", str(install_dir / "skillctl.cmd"), "--root", str(lib), "doctor", "--strict", "--json"],
                cwd=str(empty_cwd),
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            doc_rep = json.loads(doc.stdout)
            self.assertEqual(doc_rep["status"], "ok")
            self.assertEqual(doc_rep["total_skills"], 2)
            self.assertFalse(doc_rep["schedule_updates_supported"])

            # 3. Floating -Version latest must fail closed
            res_latest = subprocess.run(
                [
                    ps_bin,
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(installer),
                    "-Version",
                    "latest",
                    "-ReleaseBaseUrl",
                    str(base / "releases"),
                    "-InstallDir",
                    str(base / "latest_bin"),
                ],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res_latest.returncode, 0)
            self.assertFalse((base / "latest_bin").exists())

            # 4. Tampered checksums.txt must fail closed and install nothing
            sums_path.write_text(f"{'0' * 64}  {asset_name}\n", encoding="utf-8")
            bad_bin = base / "tampered_bin"
            res_bad = subprocess.run(
                [
                    ps_bin,
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(installer),
                    "-Version",
                    "v0.8.0",
                    "-ReleaseBaseUrl",
                    str(base / "releases"),
                    "-InstallDir",
                    str(bad_bin),
                ],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res_bad.returncode, 0)
            self.assertFalse((bad_bin / "skillrouter.exe").exists())
            self.assertFalse((bad_bin / "skillctl.pyz").exists())


if __name__ == "__main__":
    unittest.main()
