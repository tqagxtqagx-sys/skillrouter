"""Tests for `tools/skillctl_pkg/` package split, shim compatibility, and zipapp/Windows packaging."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.dont_write_bytecode = True

TOOLS_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = TOOLS_DIR.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import build_skillctl_zipapp  # noqa: E402
import skillctl  # noqa: E402
import skillctl_pkg  # noqa: E402


class SkillCtlZipappPackagingTests(unittest.TestCase):
    def test_package_layout_shim_and_module_entrypoint(self) -> None:
        pkg_dir = TOOLS_DIR / "skillctl_pkg"
        expected_modules = {
            "__init__.py",
            "__main__.py",
            "cli.py",
            "connect.py",
            "constants.py",
            "git_ops.py",
            "installer.py",
            "maintenance.py",
            "metadata.py",
            "migrate.py",
            "scanner.py",
            "state.py",
            "updates.py",
        }
        actual_modules = {p.name for p in pkg_dir.glob("*.py")}
        self.assertTrue(expected_modules.issubset(actual_modules))

        # Shim stays thin and re-exports every exported symbol from skillctl_pkg
        shim_lines = (TOOLS_DIR / "skillctl.py").read_text(encoding="utf-8").splitlines()
        self.assertLessEqual(len(shim_lines), 100)
        for sym in skillctl_pkg._EXPORTED_SYMBOLS:
            self.assertTrue(hasattr(skillctl, sym), msg=f"shim missing symbol {sym}")

        # `python3 -m skillctl_pkg --help` works cleanly with PYTHONPATH=tools
        env = os.environ.copy()
        env["PYTHONPATH"] = str(TOOLS_DIR)
        res = subprocess.run(
            [sys.executable, "-B", "-m", "skillctl_pkg", "--help"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("doctor", res.stdout)
        self.assertIn("pull", res.stdout)

    def test_zipapp_deterministic_standalone_and_entrypoint_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            pyz1 = base / "skillctl.pyz"
            pyz2 = base / "skillctl-copy.pyz"
            cmd_path = base / "skillctl.cmd"

            build_skillctl_zipapp.build_zipapp(TOOLS_DIR / "skillctl_pkg", pyz1)
            build_skillctl_zipapp.build_zipapp(TOOLS_DIR / "skillctl_pkg", pyz2)
            build_skillctl_zipapp.write_windows_cmd_wrapper(cmd_path, pyz_filename="skillctl.pyz")

            # Deterministic output across builds
            self.assertEqual(
                hashlib.sha256(pyz1.read_bytes()).hexdigest(),
                hashlib.sha256(pyz2.read_bytes()).hexdigest(),
            )
            self.assertTrue(pyz1.read_bytes().startswith(b"#!/usr/bin/env python3\n"))
            if os.name != "nt":
                self.assertEqual(pyz1.stat().st_mode & 0o777, 0o755)

            # Zip archive contains __main__.py + skillctl_pkg/*.py and zero bytecode/pycache
            with zipfile.ZipFile(pyz1, "r") as zf:
                names = set(zf.namelist())
                self.assertIn("__main__.py", names)
                self.assertIn("skillctl_pkg/__init__.py", names)
                self.assertIn("skillctl_pkg/cli.py", names)
                self.assertFalse(any("__pycache__" in n or n.endswith(".pyc") for n in names))

            # Windows .cmd wrapper uses CRLF and invokes sibling skillctl.pyz without file-association dependence
            cmd_bytes = cmd_path.read_bytes()
            self.assertIn(b"\r\n", cmd_bytes)
            cmd_text = cmd_bytes.decode("ascii")
            self.assertIn('py -3 -B "%~dp0skillctl.pyz" %*', cmd_text)
            self.assertIn('python -B "%~dp0skillctl.pyz" %*', cmd_text)
            self.assertIn('python3 -B "%~dp0skillctl.pyz" %*', cmd_text)

            # Execute zipapp directly from an empty directory with isolated env (no PYTHONPATH, no repo)
            empty_cwd = base / "empty"
            empty_cwd.mkdir()
            lib = base / "Lib"
            state_dir = base / "state"
            clean_env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": str(base),
                "USERPROFILE": str(base),
                "SKILLCTL_STATE_DIR": str(state_dir),
            }
            if os.name == "nt":
                clean_env["SYSTEMROOT"] = os.environ.get("SYSTEMROOT", r"C:\Windows")
                run_prefix = [sys.executable, "-B", str(pyz1)]
            else:
                run_prefix = [str(pyz1)]

            r_init = subprocess.run(
                [*run_prefix, "init", "--library", str(lib)],
                cwd=str(empty_cwd),
                env=clean_env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("Initialized SkillLibrary", r_init.stdout)

            # _resolve_self_entrypoint inside zipapp must resolve to the real .pyz file on disk
            r_entry = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-c",
                    "import sys; sys.path.insert(0, sys.argv[1]); "
                    "from skillctl_pkg.updates import _resolve_self_entrypoint; "
                    "print(_resolve_self_entrypoint())",
                    str(pyz1),
                ],
                cwd=str(empty_cwd),
                env=clean_env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(Path(r_entry.stdout.strip()).resolve(), pyz1.resolve())

            r_sched = subprocess.run(
                [*run_prefix, "--root", str(lib), "schedule-updates", "--status", "--json"],
                cwd=str(empty_cwd),
                env=clean_env,
                capture_output=True,
                text=True,
                check=True,
            )
            sched_data = json.loads(r_sched.stdout)
            self.assertEqual(sched_data["status"], "ok")
            if "crontab_line" in sched_data:
                self.assertIn(str(pyz1), sched_data["crontab_line"])
                self.assertNotIn("skillctl.pyz/", sched_data["crontab_line"])

            r_doc = subprocess.run(
                [*run_prefix, "--root", str(lib), "doctor", "--strict"],
                cwd=str(empty_cwd),
                env=clean_env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("SkillLibrary Doctor [OK]", r_doc.stdout)

    def test_install_sh_windows_zip_and_posix_from_source_zipapp(self) -> None:
        if os.name == "nt":
            self.skipTest("install.sh tests run on POSIX; Windows uses install.ps1")
        installer = REPO_ROOT / "install.sh"
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            stage = base / "stage"
            stage.mkdir()

            pyz_path = stage / "skillctl.pyz"
            cmd_path = stage / "skillctl.cmd"
            build_skillctl_zipapp.build_zipapp(TOOLS_DIR / "skillctl_pkg", pyz_path)
            build_skillctl_zipapp.write_windows_cmd_wrapper(cmd_path, pyz_filename="skillctl.pyz")

            # 1. Windows prebuilt .zip archive installs skillrouter.exe + skillctl.pyz + skillctl.cmd + skillctl
            win_rel = base / "releases" / "download" / "v0.8.0"
            win_rel.mkdir(parents=True)
            fake_exe = stage / "skillrouter.exe"
            fake_exe.write_text("#!/usr/bin/env sh\necho 0.8.0\n", encoding="utf-8")
            fake_exe.chmod(0o755)
            win_asset = "skillrouter_windows_amd64.zip"
            win_zip = win_rel / win_asset
            with zipfile.ZipFile(win_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for fname in ("skillrouter.exe", "skillctl.pyz", "skillctl.cmd"):
                    zf.write(stage / fname, arcname=fname)
            win_sha = hashlib.sha256(win_zip.read_bytes()).hexdigest()
            (win_rel / "checksums.txt").write_text(f"{win_sha}  {win_asset}\n", encoding="utf-8")

            win_bin = base / "win_bin"
            env_win = {
                **os.environ,
                "SKILLROUTER_OS": "windows",
                "SKILLROUTER_ARCH": "amd64",
                "SKILLROUTER_RELEASE_BASE_URL": (base / "releases").resolve().as_uri(),
            }
            res_win = subprocess.run(
                ["sh", str(installer), "--version", "v0.8.0", "--bin-dir", str(win_bin)],
                env=env_win,
                capture_output=True,
                text=True,
            )
            self.assertEqual(res_win.returncode, 0, msg=f"stdout={res_win.stdout}\nstderr={res_win.stderr}")
            self.assertTrue((win_bin / "skillrouter.exe").is_file())
            self.assertTrue((win_bin / "skillctl.pyz").is_file())
            self.assertTrue((win_bin / "skillctl.cmd").is_file())
            self.assertIn('"%~dp0skillctl.pyz"', (win_bin / "skillctl.cmd").read_text(encoding="ascii"))

            # Run installed skillctl.pyz from an empty cwd with zero repo context
            empty_cwd = base / "empty_win"
            empty_cwd.mkdir()
            help_res = subprocess.run(
                [sys.executable, "-B", str(win_bin / "skillctl.pyz"), "--help"],
                cwd=str(empty_cwd),
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("doctor", help_res.stdout)

            # 2. POSIX prebuilt .tar.gz with skillctl.pyz installs standalone executable ~/.local/bin/skillctl
            posix_asset = "skillrouter_linux_amd64.tar.gz"
            posix_tar = win_rel / posix_asset
            fake_bin = stage / "skillrouter"
            fake_bin.write_text("#!/usr/bin/env sh\necho 0.8.0\n", encoding="utf-8")
            fake_bin.chmod(0o755)
            with tarfile.open(posix_tar, "w:gz") as tf:
                for fname in ("skillrouter", "skillctl.pyz"):
                    tf.add(stage / fname, arcname=fname)
            posix_sha = hashlib.sha256(posix_tar.read_bytes()).hexdigest()
            (win_rel / "checksums.txt").write_text(
                f"{win_sha}  {win_asset}\n{posix_sha}  {posix_asset}\n",
                encoding="utf-8",
            )
            posix_bin = base / "posix_bin"
            env_posix = {
                **os.environ,
                "SKILLROUTER_OS": "linux",
                "SKILLROUTER_ARCH": "amd64",
                "SKILLROUTER_RELEASE_BASE_URL": (base / "releases").resolve().as_uri(),
            }
            res_posix = subprocess.run(
                ["sh", str(installer), "--version", "v0.8.0", "--bin-dir", str(posix_bin)],
                env=env_posix,
                capture_output=True,
                text=True,
            )
            self.assertEqual(res_posix.returncode, 0, msg=f"stdout={res_posix.stdout}\nstderr={res_posix.stderr}")
            self.assertTrue((posix_bin / "skillctl").is_file())
            self.assertTrue(os.access(posix_bin / "skillctl", os.X_OK))
            self.assertTrue(zipfile.is_zipfile(posix_bin / "skillctl"))

            # 3. --from-source builds and installs standalone zipapp (works from empty cwd with no pip/venv)
            fake_go_dir = base / "fake_go_bin"
            fake_go_dir.mkdir()
            fake_go = fake_go_dir / "go"
            fake_go.write_text(
                "#!/usr/bin/env sh\n"
                "out=\"\"\n"
                "while [ \"$#\" -gt 0 ]; do\n"
                "  if [ \"$1\" = \"-o\" ]; then out=\"$2\"; shift 2; continue; fi\n"
                "  shift\n"
                "done\n"
                "printf '#!/usr/bin/env sh\\necho 0.8.0-src\\n' > \"$out\"\n"
                "chmod 0755 \"$out\"\n",
                encoding="utf-8",
            )
            fake_go.chmod(0o755)
            src_bin = base / "src_bin"
            env_src = {
                **os.environ,
                "PATH": f"{fake_go_dir}:{os.environ.get('PATH', '')}",
                "SKILLCTL_STATE_DIR": str(base / "src_state"),
            }
            res_src = subprocess.run(
                ["sh", str(installer), "--from-source", "--bin-dir", str(src_bin)],
                env=env_src,
                capture_output=True,
                text=True,
            )
            self.assertEqual(res_src.returncode, 0, msg=f"stdout={res_src.stdout}\nstderr={res_src.stderr}")
            self.assertTrue((src_bin / "skillctl").is_file())
            self.assertTrue(zipfile.is_zipfile(src_bin / "skillctl"))
            src_lib = base / "SrcLib"
            subprocess.run(
                [str(src_bin / "skillctl"), "init", "--library", str(src_lib)],
                cwd=str(empty_cwd),
                env=env_src,
                capture_output=True,
                text=True,
                check=True,
            )
            src_doc = subprocess.run(
                [str(src_bin / "skillctl"), "--root", str(src_lib), "doctor", "--strict"],
                cwd=str(empty_cwd),
                env=env_src,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("SkillLibrary Doctor [OK]", src_doc.stdout)

            # Verify release workflow packages skillctl.pyz and Windows skillctl.cmd
            release_yml = (REPO_ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
            self.assertIn("tools/build_skillctl_zipapp.py", release_yml)
            self.assertIn("skillctl.pyz", release_yml)
            self.assertIn("skillctl.cmd", release_yml)


if __name__ == "__main__":
    unittest.main()
