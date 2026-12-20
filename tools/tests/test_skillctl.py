import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

sys.dont_write_bytecode = True

TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import skillctl  # noqa: E402


def write_skill(folder: Path, name: str, description: str = "Test skill description", body: str = "# Body\n") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    smd = folder / "SKILL.md"
    smd.write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n\n{body}",
        encoding="utf-8",
    )
    return smd


class SkillCtlUnitTests(unittest.TestCase):
    def test_egg_info_does_not_change_lock_or_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skill = root / "demo-skill"
            write_skill(skill, "demo-skill")
            skillctl.write_lockfile(root)
            original_lock = skillctl.load_lockfile(root)
            original_inventory = skillctl.generate_inventory_markdown(root)

            metadata = skill / "skills" / "demo_skill.egg-info"
            write_skill(metadata, "generated-nested")
            (metadata / "PKG-INFO").write_text("Name: demo-skill\n", encoding="utf-8")
            write_skill(root / "another_skill.egg-info", "generated-top-level")

            self.assertFalse(skillctl.write_lockfile(root))
            self.assertEqual(skillctl.load_lockfile(root), original_lock)
            self.assertEqual(skillctl.generate_inventory_markdown(root), original_inventory)
            self.assertEqual(skillctl.discover_skills(root), [("demo-skill", skill)])
            self.assertEqual(skillctl.discover_skills(metadata), [])

    def test_parse_frontmatter_single_and_block_scalars(self) -> None:
        txt = (
            "---\n"
            "name: demo-skill\n"
            "description: >-\n"
            "  First line of folded\n"
            "  second line of folded.\n"
            "---\n"
            "# Title\n"
        )
        ok, fm = skillctl.parse_frontmatter(txt)
        self.assertTrue(ok)
        self.assertEqual(fm["name"], "demo-skill")
        self.assertEqual(fm["description"], "First line of folded second line of folded.")

        ok_bad, _ = skillctl.parse_frontmatter("# No frontmatter here\n")
        self.assertFalse(ok_bad)

    def test_broken_links_ignores_code_and_smiles_catches_real_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            body = (
                "Valid ref: [guide](references/guide.md)\n"
                "SMILES in prose: [atom](=O) and [atom2](=[O:2])\n"
                "Template placeholder: [shot](path/to/screenshot) and [api](url)\n"
                "Inline code: `[bad](missing_inline.md)`\n"
                "```python\n"
                "res = fn['k'](a, '/tmp/x.fbx')\n"
                "# [bad_fenced](missing_fenced.md)\n"
                "```\n"
                "Broken ref: [broken](references/does_not_exist.md)\n"
            )
            sdir = root / "chem-skill"
            write_skill(sdir, "chem-skill", body=body)
            (sdir / "references").mkdir()
            (sdir / "references" / "guide.md").write_text("# Guide\n", encoding="utf-8")

            records, errs = skillctl.scan_library(root)
            self.assertEqual(errs, [])
            broken = skillctl.find_broken_relative_links(records)
            self.assertEqual(broken, [("chem-skill/SKILL.md", "references/does_not_exist.md")])

    def test_lifecycle_add_collision_doctor_remove(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            lib = base / "SkillLibrary"
            lib.mkdir()

            # Seed a plugin skill
            write_skill(lib / "_plugins" / "firebase" / "auth-skill", "auth-skill", "Firebase auth")
            skillctl.sync_metadata_files(lib)

            # Prepare external local skill source
            src_ok = base / "ext" / "cool-skill"
            write_skill(src_ok, "cool-skill", "Cool utility skill")

            rc = skillctl.main(["--root", str(lib), "add", str(src_ok)])
            self.assertEqual(rc, 0)
            self.assertTrue((lib / "cool-skill" / "SKILL.md").is_file())

            lock = json.loads((lib / "skills.lock.json").read_text(encoding="utf-8"))
            self.assertIn("cool-skill", lock["skills"])
            self.assertIn("auth-skill", lock["skills"])

            # Doctor strict passes
            self.assertEqual(skillctl.main(["--root", str(lib), "doctor", "--strict"]), 0)
            self.assertEqual(skillctl.main(["--root", str(lib), "sync-inventory", "--check"]), 0)
            self.assertEqual(skillctl.main(["--root", str(lib), "sync-lock", "--check"]), 0)

            # Collision against plugin skill is blocked
            src_collide = base / "ext" / "dup-folder"
            write_skill(src_collide, "auth-skill", "Colliding skill name")
            rc_col = skillctl.main(["--root", str(lib), "add", str(src_collide), "--name", "custom-auth"])
            self.assertEqual(rc_col, 1)
            self.assertFalse((lib / "custom-auth").exists())

            # Injecting __pycache__ fails strict doctor
            (lib / "cool-skill" / "__pycache__").mkdir()
            self.assertEqual(skillctl.main(["--root", str(lib), "doctor", "--strict"]), 1)
            (lib / "cool-skill" / "__pycache__").rmdir()
            self.assertEqual(skillctl.main(["--root", str(lib), "doctor", "--strict"]), 0)

            # Removing plugin skill without --allow-plugin is blocked
            self.assertEqual(skillctl.main(["--root", str(lib), "remove", "auth-skill"]), 1)

            # Removing personal skill succeeds and keeps metadata in sync
            self.assertEqual(skillctl.main(["--root", str(lib), "remove", "cool-skill"]), 0)
            self.assertFalse((lib / "cool-skill").exists())
            self.assertEqual(skillctl.main(["--root", str(lib), "doctor", "--strict"]), 0)

    def test_update_from_git_upstream(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=(os.name == "nt")) as tmp:
            base = Path(tmp)
            upstream = base / "upstream-repo"
            upstream.mkdir()
            subprocess.run(["git", "-C", str(upstream), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(upstream), "config", "user.name", "tester"], check=True)
            subprocess.run(["git", "-C", str(upstream), "config", "user.email", "tester@example.com"], check=True)

            write_skill(upstream / "my-git-skill", "my-git-skill", "Version 1", "# v1\n")
            subprocess.run(["git", "-C", str(upstream), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(upstream), "commit", "-m", "v1"], check=True, capture_output=True)
            sha1 = subprocess.run(
                ["git", "-C", str(upstream), "rev-parse", "HEAD"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()

            lib = base / "SkillLibrary"
            lib.mkdir()
            write_skill(lib / "my-git-skill", "my-git-skill", "Version 1", "# v1\n")
            skillctl.sync_metadata_files(
                lib,
                overrides={
                    "my-git-skill": {
                        "source_type": "github",
                        "source": "owner/upstream-repo",
                        "repo_url": str(upstream),
                        "branch": "main",
                        "subpath": "my-git-skill",
                        "commit_sha": sha1,
                    }
                },
            )

            with mock.patch.dict(os.environ, {"SKILLCTL_ALLOW_LOCAL_GIT_REPOS": "1"}):
                # Up-to-date check
                self.assertEqual(skillctl.main(["--root", str(lib), "update", "--all"]), 0)

                # Commit v2 in upstream
                write_skill(upstream / "my-git-skill", "my-git-skill", "Version 2", "# v2 updated\n")
                subprocess.run(["git", "-C", str(upstream), "add", "-A"], check=True)
                subprocess.run(["git", "-C", str(upstream), "commit", "-m", "v2"], check=True, capture_output=True)
                sha2 = subprocess.run(
                    ["git", "-C", str(upstream), "rev-parse", "HEAD"],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.strip()

                captured: list[tuple[list[str], dict[str, str], object]] = []
                real_run = subprocess.run

                def _spy(cmd, *a, **kw):
                    if isinstance(cmd, list) and cmd and cmd[0] == "git":
                        captured.append((list(cmd), dict(kw.get("env") or {}), kw.get("timeout")))
                    return real_run(cmd, *a, **kw)

                with mock.patch.object(skillctl.subprocess, "run", side_effect=_spy):
                    self.assertEqual(skillctl.main(["--root", str(lib), "update", "--all"]), 0)

                clone_calls = [entry for entry in captured if "clone" in entry[0]]
                self.assertEqual(len(clone_calls), 1)
                c_cmd, c_env, c_timeout = clone_calls[0]
                self.assertIn("--no-recurse-submodules", c_cmd)
                self.assertIn("core.hooksPath=/dev/null", c_cmd)
                self.assertIn("core.fsmonitor=false", c_cmd)
                self.assertIn("--", c_cmd)
                self.assertEqual(c_env.get("GIT_TERMINAL_PROMPT"), "0")
                self.assertEqual(c_env.get("GIT_LFS_SKIP_SMUDGE"), "1")
                self.assertIsNotNone(c_timeout)

            installed_txt = (lib / "my-git-skill" / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn("# v2 updated", installed_txt)
            lock = json.loads((lib / "skills.lock.json").read_text(encoding="utf-8"))
            self.assertEqual(lock["skills"]["my-git-skill"]["commit_sha"], sha2)
            self.assertEqual(skillctl.main(["--root", str(lib), "doctor", "--strict"]), 0)

    def test_broken_symlinks_and_corrupt_skill_diagnostics(self) -> None:
        import io
        from contextlib import redirect_stderr, redirect_stdout, redirect_stderr

        with tempfile.TemporaryDirectory() as tmp:
            lib = Path(tmp) / "SkillLibrary"
            lib.mkdir()

            # 1. Healthy skill + broken resource symlink + broken dir symlink
            write_skill(lib / "good-skill", "good-skill", "Valid skill")
            (lib / "good-skill" / "dangling-ref.md").symlink_to(lib / "does-not-exist.md")
            (lib / "dangling-dir").symlink_to(lib / "missing-folder", target_is_directory=True)

            # 2. Broken SKILL.md symlink (must NOT crash list or doctor)
            (lib / "broken-skill").mkdir()
            (lib / "broken-skill" / "SKILL.md").symlink_to(lib / "missing-target-skill.md")

            # 3. Malformed SKILL.md (missing frontmatter)
            (lib / "malformed-skill").mkdir()
            (lib / "malformed-skill" / "SKILL.md").write_text("# No frontmatter\n", encoding="utf-8")

            # list must succeed without crashing and flag INVALID entries explicitly
            out_buf, err_buf = io.StringIO(), io.StringIO()
            with redirect_stdout(out_buf), redirect_stderr(err_buf):
                rc_list = skillctl.main(["--root", str(lib), "list"])
            self.assertEqual(rc_list, 0)
            self.assertIn("good-skill\tpersonal\tgood-skill", out_buf.getvalue())
            self.assertIn("broken-skill\tINVALID\tbroken-skill\tbroken symlink", out_buf.getvalue())
            self.assertIn("malformed-skill\tINVALID\tmalformed-skill\tmissing YAML frontmatter", out_buf.getvalue())
            self.assertIn("invalid skill(s) detected", err_buf.getvalue())

            # list --json includes valid/error fields
            json_buf = io.StringIO()
            with redirect_stdout(json_buf):
                skillctl.main(["--root", str(lib), "list", "--json"])
            parsed = {item["name"]: item for item in json.loads(json_buf.getvalue())}
            self.assertTrue(parsed["good-skill"]["valid"])
            self.assertFalse(parsed["broken-skill"]["valid"])
            self.assertFalse(parsed["malformed-skill"]["valid"])

            # doctor --strict must NOT crash and must report all 3 broken symlinks + malformed skill
            doc_buf = io.StringIO()
            with redirect_stdout(doc_buf):
                rc_doc = skillctl.main(["--root", str(lib), "doctor", "--strict", "--json"])
            self.assertEqual(rc_doc, 1)
            report = json.loads(doc_buf.getvalue())
            self.assertEqual(report["broken_symlinks"], 3)
            self.assertTrue(any("good-skill/dangling-ref.md" in e for e in report["errors"]))
            self.assertTrue(any("dangling-dir" in e for e in report["errors"]))
            self.assertTrue(any("broken-skill/SKILL.md" in e for e in report["errors"]))
            self.assertTrue(any("malformed-skill/SKILL.md" in e for e in report["errors"]))

    def test_classifier_routing_fence_backups_and_pinned_large_files(self) -> None:
        import os

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            state_dir = base / "state"
            old_state = os.environ.get("SKILLCTL_STATE_DIR")
            os.environ["SKILLCTL_STATE_DIR"] = str(state_dir)
            try:
                lib = base / "SkillLibrary"
                lib.mkdir()

                # Curated ROUTING.md header preserved across sync-all
                (lib / "ROUTING.md").write_text(
                    "# SkillLibrary Domain Routing Guide\n\n"
                    "## 1. Curated\n\n"
                    "| Intent | Primary Skill |\n|---|---|\n"
                    "| Manim animation | `manim-composer` |\n",
                    encoding="utf-8",
                )

                write_skill(lib / "manim-composer", "manim-composer", "Mathematical animations with Manim CE")
                write_skill(lib / "earshot-sfx", "earshot-sfx", "Foley sound effects and audio loudness mixer")
                skillctl.sync_metadata_files(lib)

                rout_txt = (lib / "ROUTING.md").read_text(encoding="utf-8")
                self.assertIn("## 1. Curated", rout_txt)
                self.assertIn("`earshot-sfx`", rout_txt)
                self.assertIn(skillctl.ROUTING_FENCE_BEGIN, rout_txt)

                inv_txt = (lib / "INVENTORY.md").read_text(encoding="utf-8")
                self.assertIn("Short-Form, Character & Code-Driven Video (`1`)", inv_txt)
                self.assertIn("Audio, Voice, Music & DAW Production (`1`)", inv_txt)

                # External symlink inside candidate skill must be rejected without touching existing library
                bad_src = base / "bad-ext"
                write_skill(bad_src, "bad-ext", "Tries to exfiltrate host secret")
                outside = base / "secret.txt"
                outside.write_text("top-secret", encoding="utf-8")
                (bad_src / "leak.txt").symlink_to(outside)
                self.assertEqual(skillctl.main(["--root", str(lib), "add", str(bad_src)]), 1)
                self.assertFalse((lib / "bad-ext").exists())

                # >25MB file fails strict doctor until pinned via approve-file, and fails again if mutated
                big_file = lib / "manim-composer" / "sample.mp4"
                big_file.write_bytes(b"x" * (skillctl.MAX_SINGLE_FILE_BYTES + 1024))
                skillctl.sync_metadata_files(lib)
                self.assertEqual(skillctl.main(["--root", str(lib), "doctor", "--strict"]), 1)

                self.assertEqual(
                    skillctl.main(
                        ["--root", str(lib), "approve-file", "manim-composer/sample.mp4", "--reason", "test fixture"]
                    ),
                    0,
                )
                self.assertEqual(skillctl.main(["--root", str(lib), "doctor", "--strict"]), 0)

                # Mutating pinned large file triggers drift failure
                big_file.write_bytes(b"y" * (skillctl.MAX_SINGLE_FILE_BYTES + 1024))
                self.assertEqual(skillctl.main(["--root", str(lib), "doctor", "--strict"]), 1)

                # Verify automatic off-tree backups were created
                broot = skillctl.state_backup_root(lib)
                snaps = [d for d in broot.iterdir() if d.is_dir() and (d / "manifest.json").is_file()]
                self.assertGreaterEqual(len(snaps), 1)
            finally:
                if old_state is None:
                    os.environ.pop("SKILLCTL_STATE_DIR", None)
                else:
                    os.environ["SKILLCTL_STATE_DIR"] = old_state

    def test_init_creates_clean_library_and_passes_strict_doctor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            state_dir = base / "state"
            old_state = os.environ.get("SKILLCTL_STATE_DIR")
            os.environ["SKILLCTL_STATE_DIR"] = str(state_dir)
            try:
                lib = base / "NewLibrary"
                out_buf = io.StringIO()
                with redirect_stdout(out_buf):
                    rc = skillctl.main(["init", "--library", str(lib), "--json"])
                self.assertEqual(rc, 0)
                payload = json.loads(out_buf.getvalue())
                self.assertEqual(Path(payload["library_root"]), lib.resolve())
                for fname in ("INVENTORY.md", "ROUTING.md", "skills.lock.json", ".gitignore"):
                    self.assertTrue((lib / fname).is_file(), f"missing {fname}")

                # Freshly initialized empty library passes strict doctor immediately
                self.assertEqual(skillctl.main(["--root", str(lib), "doctor", "--strict"]), 0)

                # Bundled examples/ use SKILL.md.example (so skill installers skip them),
                # and once staged as SKILL.md they install cleanly and pass strict doctor.
                examples_dir = Path(__file__).resolve().parents[2] / "examples"
                if examples_dir.is_dir():
                    self.assertEqual(list(examples_dir.rglob("SKILL.md")), [])
                    staged_examples = base / "staged_examples"
                    shutil.copytree(examples_dir, staged_examples)
                    staged_files = list(staged_examples.rglob("SKILL.md.example"))
                    self.assertGreaterEqual(len(staged_files), 2)
                    for ex_file in staged_files:
                        ex_file.rename(ex_file.with_name("SKILL.md"))
                    self.assertEqual(
                        skillctl.main(["--root", str(lib), "add", str(staged_examples), "--all"]),
                        0,
                    )
                    self.assertEqual(skillctl.main(["--root", str(lib), "doctor", "--strict"]), 0)

                # Re-running init preserves custom .gitignore and existing skills
                (lib / ".gitignore").write_text("# custom\n*.log\n", encoding="utf-8")
                self.assertEqual(skillctl.main(["init", "--library", str(lib)]), 0)
                self.assertIn("*.log", (lib / ".gitignore").read_text(encoding="utf-8"))
                self.assertEqual(skillctl.main(["--root", str(lib), "doctor", "--strict"]), 0)
            finally:
                if old_state is None:
                    os.environ.pop("SKILLCTL_STATE_DIR", None)
                else:
                    os.environ["SKILLCTL_STATE_DIR"] = old_state

    def test_migrate_dry_run_and_apply_unique_duplicates_conflicts_and_system(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            state_dir = base / "state"
            old_state = os.environ.get("SKILLCTL_STATE_DIR")
            os.environ["SKILLCTL_STATE_DIR"] = str(state_dir)
            try:
                lib = base / "CentralLibrary"
                self.assertEqual(skillctl.main(["init", "--library", str(lib)]), 0)

                # Pre-populate library with two existing skills
                write_skill(lib / "dup-in-lib", "dup-in-lib", "Identical existing skill", "# Same v1\n")
                write_skill(lib / "conflict-lib", "conflict-lib", "Library version", "# Library v1\n")
                skillctl.sync_metadata_files(lib, take_backup=False)

                # Create two simulated native skill directories in /tmp
                codex_dir = base / "fake_home" / ".codex" / "skills"
                claude_dir = base / "fake_home" / ".claude" / "skills"

                # 1. Unique skill (only in codex)
                write_skill(codex_dir / "unique-tool", "unique-tool", "Unique skill only in codex", "# Unique\n")

                # 2. Identical duplicate matching existing library skill
                write_skill(codex_dir / "dup-in-lib", "dup-in-lib", "Identical existing skill", "# Same v1\n")

                # 3. Identical skill duplicated across two legacy dirs (not yet in library)
                write_skill(codex_dir / "shared-pair", "shared-pair", "Shared identical skill", "# Shared\n")
                write_skill(claude_dir / "shared-pair", "shared-pair", "Shared identical skill", "# Shared\n")

                # 4. Conflict against existing library (same name, different content)
                write_skill(claude_dir / "conflict-lib", "conflict-lib", "Claude modified version", "# Claude v2\n")

                # 5. Conflict across two legacy dirs (same name, different content, not yet in library)
                write_skill(codex_dir / "dual-conflict", "dual-conflict", "Codex variant", "# Codex version\n")
                write_skill(claude_dir / "dual-conflict", "dual-conflict", "Claude variant", "# Claude version\n")

                # 6. Protected .system and _system directories (MUST NEVER be copied or deleted)
                write_skill(codex_dir / ".system" / "sys-core", "sys-core", "Internal harness system skill", "# System\n")
                write_skill(claude_dir / "_system" / "sys-extra", "sys-extra", "Internal system helper", "# System 2\n")

                # 7. Protected bootstrap skill (find-skills)
                write_skill(claude_dir / "find-skills", "find-skills", "Bootstrap SkillRouter discovery", "# Bootstrap\n")

                # --- Phase 1: --dry-run must NOT mutate any file or create archives ---
                dry_buf = io.StringIO()
                with redirect_stdout(dry_buf):
                    rc_dry = skillctl.main(
                        [
                            "migrate",
                            "--library",
                            str(lib),
                            "--dry-run",
                            "--source",
                            str(codex_dir),
                            "--source",
                            str(claude_dir),
                            "--json",
                        ]
                    )
                self.assertEqual(rc_dry, 0)
                dry_report = json.loads(dry_buf.getvalue())
                self.assertEqual(dry_report["mode"], "dry-run")
                self.assertEqual([x["name"] for x in dry_report["unique"]], ["shared-pair", "unique-tool"])
                self.assertEqual(
                    sorted(x["name"] for x in dry_report["identical_duplicates"]),
                    ["dup-in-lib", "shared-pair"],
                )
                self.assertEqual(
                    sorted(x["name"] for x in dry_report["conflicts"]),
                    ["conflict-lib", "dual-conflict"],
                )
                self.assertTrue(any(".system" in p for p in dry_report["skipped_system"]))
                self.assertTrue(any("_system" in p for p in dry_report["skipped_system"]))
                self.assertEqual([x["name"] for x in dry_report["skipped_bootstrap"]], ["find-skills"])

                # Verify zero disk mutations during --dry-run
                self.assertFalse((lib / "unique-tool").exists())
                self.assertFalse((lib / "shared-pair").exists())
                self.assertTrue((codex_dir / "dup-in-lib").is_dir())
                self.assertFalse((state_dir / "archives").exists())

                # --- Phase 2: --apply (default --on-conflict skip) ---
                app_buf = io.StringIO()
                with redirect_stdout(app_buf):
                    rc_app = skillctl.main(
                        [
                            "migrate",
                            "--library",
                            str(lib),
                            "--apply",
                            "--source",
                            str(codex_dir),
                            "--source",
                            str(claude_dir),
                            "--json",
                        ]
                    )
                self.assertEqual(rc_app, 0)
                app_report = json.loads(app_buf.getvalue())
                actions = app_report["actions_taken"]

                # Unique skills were copied accurately
                self.assertTrue((lib / "unique-tool" / "SKILL.md").is_file())
                self.assertTrue((lib / "shared-pair" / "SKILL.md").is_file())
                self.assertEqual(
                    skillctl.compute_dir_sha256(lib / "unique-tool"),
                    skillctl.compute_dir_sha256(codex_dir / "unique-tool"),
                )

                # Identical duplicates were archived into a verified .tar.gz BEFORE removal
                archive_path = Path(actions["archive_path"])
                self.assertTrue(archive_path.is_file())
                with tarfile.open(archive_path, "r:gz") as tf:
                    member_names = tf.getnames()
                    self.assertIn("migrate-archive-manifest.json", member_names)
                    mf = json.loads(tf.extractfile("migrate-archive-manifest.json").read().decode("utf-8"))
                    self.assertEqual(mf["item_count"], 2)
                    archived_names = sorted(it["name"] for it in mf["items"])
                    self.assertEqual(archived_names, ["dup-in-lib", "shared-pair"])
                self.assertFalse((codex_dir / "dup-in-lib").exists())
                # One copy of shared-pair was primary (copied), the duplicate copy was archived & removed
                removed_paths = {x["removed_path"] for x in actions["archived_and_removed"]}
                self.assertIn(str((codex_dir / "dup-in-lib").resolve()), removed_paths)
                self.assertEqual(len(removed_paths), 2)

                # Conflicts were NOT deleted and library copy was NOT overwritten
                self.assertIn("# Library v1", (lib / "conflict-lib" / "SKILL.md").read_text(encoding="utf-8"))
                self.assertTrue((claude_dir / "conflict-lib" / "SKILL.md").is_file())
                self.assertTrue((codex_dir / "dual-conflict" / "SKILL.md").is_file())
                self.assertTrue((claude_dir / "dual-conflict" / "SKILL.md").is_file())
                self.assertFalse((lib / "dual-conflict").exists())

                # Protected .system, _system, and find-skills were completely untouched
                self.assertTrue((codex_dir / ".system" / "sys-core" / "SKILL.md").is_file())
                self.assertTrue((claude_dir / "_system" / "sys-extra" / "SKILL.md").is_file())
                self.assertTrue((claude_dir / "find-skills" / "SKILL.md").is_file())
                self.assertFalse((lib / "sys-core").exists())
                self.assertFalse((lib / "sys-extra").exists())
                self.assertFalse((lib / "find-skills").exists())

                # Direct --source pointing at .system is ALSO rejected/skipped
                sys_buf = io.StringIO()
                with redirect_stdout(sys_buf):
                    self.assertEqual(
                        skillctl.main(
                            [
                                "migrate",
                                "--library",
                                str(lib),
                                "--apply",
                                "--source",
                                str(codex_dir / ".system"),
                                "--json",
                            ]
                        ),
                        0,
                    )
                sys_report = json.loads(sys_buf.getvalue())
                self.assertEqual(sys_report["unique"], [])
                self.assertTrue(any(".system" in p for p in sys_report["skipped_system"]))
                self.assertTrue((codex_dir / ".system" / "sys-core" / "SKILL.md").is_file())

                # Library remains 100% healthy under strict doctor
                self.assertEqual(skillctl.main(["--root", str(lib), "doctor", "--strict"]), 0)
            finally:
                if old_state is None:
                    os.environ.pop("SKILLCTL_STATE_DIR", None)
                else:
                    os.environ["SKILLCTL_STATE_DIR"] = old_state

    def test_migrate_keep_both_prune_migrated_and_backup_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            state_dir = base / "state"
            old_state = os.environ.get("SKILLCTL_STATE_DIR")
            os.environ["SKILLCTL_STATE_DIR"] = str(state_dir)
            try:
                lib = base / "Lib"
                self.assertEqual(skillctl.main(["init", "--library", str(lib)]), 0)
                write_skill(lib / "shared-conflict", "shared-conflict", "Base version", "# Base\n")
                skillctl.sync_metadata_files(lib, take_backup=False)

                claude_dir = base / "home" / ".claude" / "skills"
                codex_dir = base / "home" / ".codex" / "skills"

                write_skill(claude_dir / "shared-conflict", "shared-conflict", "Alt version", "# Alt\n")
                write_skill(codex_dir / "brand-new", "brand-new", "Unique to prune", "# Prune me\n")
                write_skill(codex_dir / ".system" / "keep-sys", "keep-sys", "Must stay", "# Sys\n")

                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = skillctl.main(
                        [
                            "migrate",
                            "--library",
                            str(lib),
                            "--apply",
                            "--on-conflict",
                            "keep-both",
                            "--prune-migrated",
                            "--source",
                            str(claude_dir),
                            "--source",
                            str(codex_dir),
                            "--json",
                        ]
                    )
                self.assertEqual(rc, 0)
                rep = json.loads(buf.getvalue())
                actions = rep["actions_taken"]

                # Conflict variant was saved under disambiguated name, original legacy conflict NOT deleted
                self.assertEqual(len(actions["conflict_variants_saved"]), 1)
                saved = actions["conflict_variants_saved"][0]
                self.assertEqual(saved["saved_as"], "shared-conflict-claude")
                self.assertTrue((lib / "shared-conflict-claude" / "SKILL.md").is_file())
                self.assertIn("name: shared-conflict-claude", (lib / "shared-conflict-claude" / "SKILL.md").read_text(encoding="utf-8"))
                self.assertTrue((claude_dir / "shared-conflict" / "SKILL.md").is_file())

                # Unique skill was copied AND pruned after verified .tar.gz archival
                self.assertTrue((lib / "brand-new" / "SKILL.md").is_file())
                self.assertFalse((codex_dir / "brand-new").exists())
                self.assertTrue(Path(actions["archive_path"]).is_file())

                # .system still untouched
                self.assertTrue((codex_dir / ".system" / "keep-sys" / "SKILL.md").is_file())

                # Strict doctor passes with 0 duplicate-name collisions
                self.assertEqual(skillctl.main(["--root", str(lib), "doctor", "--strict"]), 0)

                # backup-config creates verified timestamped backup
                cfg = base / "mcp.json"
                cfg.write_text('{"mcpServers":{}}\n', encoding="utf-8")
                b_buf = io.StringIO()
                with redirect_stdout(b_buf):
                    self.assertEqual(skillctl.main(["backup-config", str(cfg), "--json"]), 0)
                b_res = json.loads(b_buf.getvalue())
                bak_path = Path(b_res["backup"])
                self.assertTrue(bak_path.is_file())
                self.assertEqual(bak_path.read_text(encoding="utf-8"), '{"mcpServers":{}}\n')
            finally:
                if old_state is None:
                    os.environ.pop("SKILLCTL_STATE_DIR", None)
                else:
                    os.environ["SKILLCTL_STATE_DIR"] = old_state

    def test_migrate_source_vs_source_keep_both_and_human_dry_run_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            state_dir = base / "state"
            old_state = os.environ.get("SKILLCTL_STATE_DIR")
            old_env_root = os.environ.get("SKILL_LIBRARY_ROOT")
            os.environ["SKILLCTL_STATE_DIR"] = str(state_dir)
            lib = base / "EnvLib"
            os.environ["SKILL_LIBRARY_ROOT"] = str(lib)
            try:
                # Dynamic SKILL_LIBRARY_ROOT picked up by init without --root/--library
                self.assertEqual(skillctl.main(["init"]), 0)
                self.assertTrue((lib / "skills.lock.json").is_file())

                agents_dir = base / "home" / ".agents" / "skills"
                gemini_dir = base / "home" / ".gemini" / "skills"
                write_skill(agents_dir / "deploy-app", "deploy-app", "Agents deploy workflow", "# Agents v1\n")
                write_skill(gemini_dir / "deploy-app", "deploy-app", "Gemini deploy workflow", "# Gemini v2\n")
                write_skill(agents_dir / ".system" / "protected", "protected", "System built-in", "# Protected\n")

                # Human-readable dry-run prints clear sections and touches nothing
                dry_txt = io.StringIO()
                with redirect_stdout(dry_txt):
                    self.assertEqual(
                        skillctl.main(
                            [
                                "migrate",
                                "--dry-run",
                                "--source",
                                str(agents_dir),
                                "--source",
                                str(gemini_dir),
                            ]
                        ),
                        0,
                    )
                rendered = dry_txt.getvalue()
                self.assertIn("SkillRouter Migration [DRY-RUN]", rendered)
                self.assertIn("Protected system dirs (always skipped", rendered)
                self.assertIn("Conflicts — same name, different content (1) [NEVER auto-deleted]", rendered)
                self.assertIn("Dry-run complete: 0 files modified", rendered)

                # Apply with --on-conflict keep-both preserves both variants & deletes neither source
                app_txt = io.StringIO()
                with redirect_stdout(app_txt):
                    self.assertEqual(
                        skillctl.main(
                            [
                                "migrate",
                                "--apply",
                                "--on-conflict",
                                "keep-both",
                                "--source",
                                str(agents_dir),
                                "--source",
                                str(gemini_dir),
                                "--json",
                            ]
                        ),
                        0,
                    )
                rep = json.loads(app_txt.getvalue())
                saved_names = sorted(x["saved_as"] for x in rep["actions_taken"]["conflict_variants_saved"])
                self.assertEqual(saved_names, ["deploy-app-agents", "deploy-app-gemini"])
                self.assertTrue((lib / "deploy-app-agents" / "SKILL.md").is_file())
                self.assertTrue((lib / "deploy-app-gemini" / "SKILL.md").is_file())
                # Original conflicting legacy folders are NEVER deleted
                self.assertTrue((agents_dir / "deploy-app" / "SKILL.md").is_file())
                self.assertTrue((gemini_dir / "deploy-app" / "SKILL.md").is_file())
                # Protected .system untouched
                self.assertTrue((agents_dir / ".system" / "protected" / "SKILL.md").is_file())
                self.assertEqual(skillctl.main(["doctor", "--strict"]), 0)
            finally:
                if old_state is None:
                    os.environ.pop("SKILLCTL_STATE_DIR", None)
                else:
                    os.environ["SKILLCTL_STATE_DIR"] = old_state
                if old_env_root is None:
                    os.environ.pop("SKILL_LIBRARY_ROOT", None)
                else:
                    os.environ["SKILL_LIBRARY_ROOT"] = old_env_root

    def test_install_sh_prebuilt_sha256_verification_and_tamper_rejection(self) -> None:
        if os.name == "nt":
            self.skipTest("install.sh tests run on POSIX; Windows uses install.ps1")
        repo_root = Path(__file__).resolve().parents[2]
        installer = repo_root / "install.sh"
        if not installer.is_file():
            self.skipTest("install.sh not present")

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            rel_dir = base / "releases" / "latest" / "download"
            rel_dir.mkdir(parents=True)

            # Create a mock prebuilt binary + bundled skillctl.py inside skillrouter_linux_amd64.tar.gz
            stage = base / "stage"
            stage.mkdir()
            fake_bin = stage / "skillrouter"
            fake_bin.write_text("#!/usr/bin/env sh\necho 0.5.0\n", encoding="utf-8")
            fake_bin.chmod(0o755)
            fake_skillctl = stage / "skillctl.py"
            fake_skillctl.write_text("#!/usr/bin/env python3\n# BUNDLED_ARCHIVE_SKILLCTL_0_5_0\n", encoding="utf-8")
            fake_skillctl.chmod(0o755)

            asset_name = "skillrouter_linux_amd64.tar.gz"
            asset_path = rel_dir / asset_name
            with tarfile.open(asset_path, "w:gz") as tf:
                tf.add(fake_bin, arcname="skillrouter")
                tf.add(fake_skillctl, arcname="skillctl.py")

            good_sha = skillctl.compute_file_sha256(asset_path)
            installer_sha = skillctl.compute_file_sha256(installer)
            sums_path = rel_dir / "checksums.txt"
            sums_path.write_text(
                f"{installer_sha}  install.sh\n{good_sha}  {asset_name}\n",
                encoding="utf-8",
            )

            bin_out = base / "bin_ok"
            env = {
                **os.environ,
                "SKILLROUTER_OS": "linux",
                "SKILLROUTER_ARCH": "amd64",
                "SKILLROUTER_RELEASE_BASE_URL": (base / "releases").resolve().as_uri(),
            }
            res_ok = subprocess.run(
                ["sh", str(installer), "--bin-dir", str(bin_out)],
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(res_ok.returncode, 0, msg=res_ok.stderr)
            self.assertTrue((bin_out / "skillrouter").is_file())
            self.assertTrue((bin_out / "skillctl").is_file())
            self.assertTrue(os.access(bin_out / "skillctl", os.X_OK))
            # Prebuilt release install MUST use the skillctl.py bundled inside the release archive, not local tools/skillctl.py
            self.assertIn("BUNDLED_ARCHIVE_SKILLCTL_0_5_0", (bin_out / "skillctl").read_text(encoding="utf-8"))
            self.assertIn("Installed prebuilt SkillRouter", res_ok.stdout)
            self.assertIn("Installed skillctl CLI", res_ok.stdout)
            self.assertIn("version 0.5.0", res_ok.stdout)
            self.assertIn("skillctl connect --client auto --dry-run", res_ok.stdout)

            # Explicit --version install MUST install the matching release archive's skillctl.py
            v_rel_dir = base / "releases" / "download" / "v0.6.1"
            v_rel_dir.mkdir(parents=True)
            fake_bin_v = stage / "skillrouter_v"
            fake_bin_v.write_text("#!/usr/bin/env sh\necho 0.6.1\n", encoding="utf-8")
            fake_bin_v.chmod(0o755)
            fake_skillctl_v = stage / "skillctl_v.py"
            fake_skillctl_v.write_text("#!/usr/bin/env python3\n# BUNDLED_ARCHIVE_SKILLCTL_0_6_1\n", encoding="utf-8")
            fake_skillctl_v.chmod(0o755)
            v_asset_path = v_rel_dir / asset_name
            with tarfile.open(v_asset_path, "w:gz") as tf:
                tf.add(fake_bin_v, arcname="skillrouter")
                tf.add(fake_skillctl_v, arcname="skillctl.py")
            v_sha = skillctl.compute_file_sha256(v_asset_path)
            (v_rel_dir / "checksums.txt").write_text(f"{v_sha}  {asset_name}\n", encoding="utf-8")

            bin_ver = base / "bin_ver"
            res_ver = subprocess.run(
                ["sh", str(installer), "--version", "v0.6.1", "--bin-dir", str(bin_ver)],
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(res_ver.returncode, 0, msg=res_ver.stderr)
            self.assertIn("version 0.6.1", res_ver.stdout)
            self.assertIn("BUNDLED_ARCHIVE_SKILLCTL_0_6_1", (bin_ver / "skillctl").read_text(encoding="utf-8"))

            # Archive without bundled skillctl.py MUST NOT mix in unrelated local tools/skillctl.py
            v_no_ctl_dir = base / "releases" / "download" / "v0.4.0"
            v_no_ctl_dir.mkdir(parents=True)
            v_no_ctl_asset = v_no_ctl_dir / asset_name
            with tarfile.open(v_no_ctl_asset, "w:gz") as tf:
                tf.add(fake_bin, arcname="skillrouter")
            (v_no_ctl_dir / "checksums.txt").write_text(
                f"{skillctl.compute_file_sha256(v_no_ctl_asset)}  {asset_name}\n",
                encoding="utf-8",
            )
            bin_no_ctl = base / "bin_no_ctl"
            res_no_ctl = subprocess.run(
                ["sh", str(installer), "--version", "v0.4.0", "--bin-dir", str(bin_no_ctl)],
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(res_no_ctl.returncode, 0, msg=res_no_ctl.stderr)
            self.assertTrue((bin_no_ctl / "skillrouter").is_file())
            self.assertFalse((bin_no_ctl / "skillctl").exists())

            # Tamper with checksums.txt -> installer MUST abort and NOT install binary or skillctl
            sums_path.write_text(f"{'0' * 64}  {asset_name}\n", encoding="utf-8")
            bin_bad = base / "bin_bad"
            res_bad = subprocess.run(
                ["sh", str(installer), "--bin-dir", str(bin_bad)],
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertNotEqual(res_bad.returncode, 0)
            self.assertIn("SHA-256 checksum mismatch", res_bad.stderr)
            self.assertFalse((bin_bad / "skillrouter").exists())
            self.assertFalse((bin_bad / "skillctl").exists())

    def test_connect_auto_detects_only_installed_clients_and_preserves_settings(self) -> None:
        import tomllib

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_home = base / "home"
            fake_home.mkdir()
            state_dir = base / "state"
            lib = base / "MySkillLibrary"
            lib.mkdir()
            bin_name = "skillrouter.exe" if os.name == "nt" else "skillrouter"
            fake_bin = fake_home / ".local" / "bin" / bin_name
            fake_bin.parent.mkdir(parents=True)
            fake_bin.write_text("#!/usr/bin/env sh\necho 0.5.0\n", encoding="utf-8")
            fake_bin.chmod(0o755)

            # Populate ONLY Claude Code, Codex, and Antigravity (intentionally NO Cursor and NO Gemini CLI settings.json)
            claude_cfg = fake_home / ".claude.json"
            claude_orig = json.dumps(
                {
                    "numStartups": 42,
                    "projects": {"/demo/proj": {"hasTrustDialogAccepted": True}},
                    "mcpServers": {"existing": {"command": "npx", "args": ["-y", "demo-mcp"]}},
                },
                indent=2,
            ) + "\n"
            claude_cfg.write_text(claude_orig, encoding="utf-8")

            codex_cfg = fake_home / ".codex" / "config.toml"
            codex_cfg.parent.mkdir(parents=True)
            codex_orig = (
                '# User Codex config\n'
                'model = "gpt-5"\n'
                '\n'
                '[features]\n'
                'shell_snapshot = true\n'
                '\n'
                '[mcp_servers.context7]\n'
                'command = "npx"\n'
                'args = ["-y", "@upstash/context7-mcp"]\n'
            )
            codex_cfg.write_text(codex_orig, encoding="utf-8")

            ag_cfg = fake_home / ".gemini" / "antigravity" / "mcp_config.json"
            ag_cfg.parent.mkdir(parents=True)
            ag_orig = json.dumps(
                {"mcpServers": {"graphify": {"command": "python3", "args": ["-m", "graphify.serve"]}}},
                indent=2,
            ) + "\n"
            ag_cfg.write_text(ag_orig, encoding="utf-8")

            old_home = os.environ.get("HOME")
            old_userprofile = os.environ.get("USERPROFILE")
            old_state = os.environ.get("SKILLCTL_STATE_DIR")
            os.environ["HOME"] = str(fake_home)
            os.environ["USERPROFILE"] = str(fake_home)
            os.environ["SKILLCTL_STATE_DIR"] = str(state_dir)
            try:
                # 1. Dry-run detects only Claude, Codex, Antigravity (NOT Cursor, NOT Gemini CLI!)
                dry_buf = io.StringIO()
                with redirect_stdout(dry_buf):
                    rc = skillctl.main(
                        ["connect", "--client", "auto", "--dry-run", "--root", str(lib), "--json"]
                    )
                self.assertEqual(rc, 0)
                dry_rep = json.loads(dry_buf.getvalue())
                self.assertEqual(dry_rep["mode"], "dry-run")
                self.assertEqual(
                    [t["client"] for t in dry_rep["targets"]],
                    ["claude", "codex", "antigravity"],
                )
                self.assertEqual(sorted(dry_rep["skipped_clients"]), ["cursor", "gemini"])
                self.assertEqual(dry_rep["binary"], str(fake_bin.resolve()))
                self.assertEqual(dry_rep["library_root"], str(lib.resolve()))
                self.assertNotIn("/ABSOLUTE/PATH/TO/", dry_rep["binary"])
                self.assertNotIn("/ABSOLUTE/PATH/TO/", dry_rep["library_root"])
                # Dry-run must not modify any file or create backups
                self.assertEqual(claude_cfg.read_text(encoding="utf-8"), claude_orig)
                self.assertEqual(codex_cfg.read_text(encoding="utf-8"), codex_orig)
                self.assertEqual(ag_cfg.read_text(encoding="utf-8"), ag_orig)
                self.assertFalse((state_dir / "external-configs").exists())

                # 2. Apply takes timestamped backups and updates all 3 safely
                app_buf = io.StringIO()
                with redirect_stdout(app_buf):
                    rc = skillctl.main(
                        ["connect", "--client", "auto", "--apply", "--root", str(lib), "--json"]
                    )
                self.assertEqual(rc, 0)
                app_rep = json.loads(app_buf.getvalue())
                self.assertEqual(app_rep["mode"], "apply")
                self.assertEqual(app_rep["errors"], [])

                by_client = {t["client"]: t for t in app_rep["targets"]}
                for cid, orig_txt in (("claude", claude_orig), ("codex", codex_orig), ("antigravity", ag_orig)):
                    self.assertEqual(by_client[cid]["action"], "add")
                    bak = Path(by_client[cid]["backup_path"])
                    self.assertTrue(bak.is_file(), f"missing backup for {cid}")
                    self.assertEqual(bak.read_text(encoding="utf-8"), orig_txt)

                # Claude JSON preserved existing keys & added skillrouter with real paths
                claude_new = json.loads(claude_cfg.read_text(encoding="utf-8"))
                self.assertEqual(claude_new["numStartups"], 42)
                self.assertIn("/demo/proj", claude_new["projects"])
                self.assertIn("existing", claude_new["mcpServers"])
                self.assertEqual(
                    claude_new["mcpServers"]["skillrouter"],
                    {"command": str(fake_bin.resolve()), "args": ["--skills-dir", str(lib.resolve())]},
                )

                # Codex TOML preserved comments, model, features, context7, and added skillrouter
                codex_text = codex_cfg.read_text(encoding="utf-8")
                self.assertIn("# User Codex config", codex_text)
                codex_parsed = tomllib.loads(codex_text)
                self.assertEqual(codex_parsed["model"], "gpt-5")
                self.assertTrue(codex_parsed["features"]["shell_snapshot"])
                self.assertEqual(codex_parsed["mcp_servers"]["context7"]["command"], "npx")
                self.assertEqual(
                    codex_parsed["mcp_servers"]["skillrouter"],
                    {"command": str(fake_bin.resolve()), "args": ["--skills-dir", str(lib.resolve())]},
                )

                # Antigravity JSON preserved graphify & added skillrouter
                ag_new = json.loads(ag_cfg.read_text(encoding="utf-8"))
                self.assertIn("graphify", ag_new["mcpServers"])
                self.assertEqual(
                    ag_new["mcpServers"]["skillrouter"],
                    {"command": str(fake_bin.resolve()), "args": ["--skills-dir", str(lib.resolve())]},
                )

                # Uninstalled clients must NOT be touched or created
                self.assertFalse((fake_home / ".cursor").exists())
                self.assertFalse((fake_home / ".gemini" / "settings.json").exists())

                # 3. Second --apply is idempotent (unchanged, no extra backups)
                again_buf = io.StringIO()
                with redirect_stdout(again_buf):
                    rc = skillctl.main(
                        ["connect", "--client", "auto", "--apply", "--root", str(lib), "--json"]
                    )
                self.assertEqual(rc, 0)
                again_rep = json.loads(again_buf.getvalue())
                for item in again_rep["targets"]:
                    self.assertEqual(item["action"], "unchanged")
                    self.assertIsNone(item["backup_path"])
            finally:
                if old_home is None:
                    os.environ.pop("HOME", None)
                else:
                    os.environ["HOME"] = old_home
                if old_userprofile is None:
                    os.environ.pop("USERPROFILE", None)
                else:
                    os.environ["USERPROFILE"] = old_userprofile
                if old_state is None:
                    os.environ.pop("SKILLCTL_STATE_DIR", None)
                else:
                    os.environ["SKILLCTL_STATE_DIR"] = old_state

    def test_connect_individual_clients_cursor_gemini_antigravity_and_codex_toml_updates(self) -> None:
        import tomllib

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_home = base / "home"
            fake_home.mkdir()
            state_dir = base / "state"
            lib1 = base / "LibOne"
            lib2 = base / "LibTwo"
            lib1.mkdir()
            lib2.mkdir()
            bin1 = base / "bin" / "skillrouter-v1"
            bin2 = base / "bin" / "skillrouter-v2"
            bin1.parent.mkdir(parents=True)
            bin1.write_text("#!/usr/bin/env sh\necho 0.5.0\n", encoding="utf-8")
            bin2.write_text("#!/usr/bin/env sh\necho 0.5.0\n", encoding="utf-8")

            old_home = os.environ.get("HOME")
            old_userprofile = os.environ.get("USERPROFILE")
            old_state = os.environ.get("SKILLCTL_STATE_DIR")
            os.environ["HOME"] = str(fake_home)
            os.environ["USERPROFILE"] = str(fake_home)
            os.environ["SKILLCTL_STATE_DIR"] = str(state_dir)
            try:
                # 0. Claude Code: explicit create when missing, then update while preserving top-level keys
                cl_buf = io.StringIO()
                with redirect_stdout(cl_buf):
                    rc = skillctl.main(
                        [
                            "connect",
                            "--client",
                            "claude",
                            "--root",
                            str(lib1),
                            "--binary",
                            str(bin1),
                            "--apply",
                            "--json",
                        ]
                    )
                self.assertEqual(rc, 0)
                cl_rep = json.loads(cl_buf.getvalue())
                self.assertEqual(cl_rep["targets"][0]["action"], "create")
                cl_cfg = fake_home / ".claude.json"
                cl_data = json.loads(cl_cfg.read_text(encoding="utf-8"))
                self.assertEqual(
                    cl_data["mcpServers"]["skillrouter"],
                    {"command": str(bin1.resolve()), "args": ["--skills-dir", str(lib1.resolve())]},
                )

                # 1. Cursor: explicit create when missing, then update while preserving extra 'env' key
                c_buf = io.StringIO()
                with redirect_stdout(c_buf):
                    rc = skillctl.main(
                        [
                            "--root",
                            str(lib1),
                            "connect",
                            "--client",
                            "cursor",
                            "--binary",
                            str(bin1),
                            "--apply",
                            "--json",
                        ]
                    )
                self.assertEqual(rc, 0)
                c_rep = json.loads(c_buf.getvalue())
                self.assertEqual(c_rep["targets"][0]["action"], "create")
                self.assertIsNone(c_rep["targets"][0]["backup_path"])

                cursor_cfg = fake_home / ".cursor" / "mcp.json"
                cursor_data = json.loads(cursor_cfg.read_text(encoding="utf-8"))
                self.assertEqual(cursor_data["mcpServers"]["skillrouter"]["command"], str(bin1.resolve()))
                self.assertEqual(cursor_data["mcpServers"]["skillrouter"]["args"], ["--skills-dir", str(lib1.resolve())])

                # Inject custom env field on skillrouter and verify update preserves it + backs up first
                cursor_data["mcpServers"]["skillrouter"]["env"] = {"SKILLROUTER_EMBEDDING_MODEL": "nomic-embed-text"}
                cursor_cfg.write_text(json.dumps(cursor_data, indent=2) + "\n", encoding="utf-8")

                c_upd = io.StringIO()
                with redirect_stdout(c_upd):
                    rc = skillctl.main(
                        [
                            "connect",
                            "--client",
                            "cursor",
                            "--root",
                            str(lib2),
                            "--binary",
                            str(bin2),
                            "--apply",
                            "--json",
                        ]
                    )
                self.assertEqual(rc, 0)
                c_upd_rep = json.loads(c_upd.getvalue())
                self.assertEqual(c_upd_rep["targets"][0]["action"], "update")
                self.assertTrue(Path(c_upd_rep["targets"][0]["backup_path"]).is_file())
                cursor_after = json.loads(cursor_cfg.read_text(encoding="utf-8"))
                self.assertEqual(cursor_after["mcpServers"]["skillrouter"]["command"], str(bin2.resolve()))
                self.assertEqual(cursor_after["mcpServers"]["skillrouter"]["args"], ["--skills-dir", str(lib2.resolve())])
                self.assertEqual(
                    cursor_after["mcpServers"]["skillrouter"]["env"],
                    {"SKILLROUTER_EMBEDDING_MODEL": "nomic-embed-text"},
                )

                # 2. Gemini CLI: existing settings.json preserves theme + other mcpServers
                gemini_cfg = fake_home / ".gemini" / "settings.json"
                gemini_cfg.parent.mkdir(parents=True)
                gemini_cfg.write_text(
                    json.dumps(
                        {
                            "theme": "Default",
                            "mcpServers": {"fetch": {"command": "uvx", "args": ["mcp-server-fetch"]}},
                        },
                        indent=2,
                    )
                    + "\n",
                    encoding="utf-8",
                )
                g_buf = io.StringIO()
                with redirect_stdout(g_buf):
                    rc = skillctl.main(
                        [
                            "connect",
                            "--client",
                            "gemini",
                            "--root",
                            str(lib1),
                            "--binary",
                            str(bin1),
                            "--apply",
                            "--json",
                        ]
                    )
                self.assertEqual(rc, 0)
                g_rep = json.loads(g_buf.getvalue())
                self.assertEqual(g_rep["targets"][0]["action"], "add")
                self.assertTrue(Path(g_rep["targets"][0]["backup_path"]).is_file())
                gemini_after = json.loads(gemini_cfg.read_text(encoding="utf-8"))
                self.assertEqual(gemini_after["theme"], "Default")
                self.assertIn("fetch", gemini_after["mcpServers"])
                self.assertEqual(gemini_after["mcpServers"]["skillrouter"]["command"], str(bin1.resolve()))

                # 3. Antigravity: explicit create and update
                ag_buf = io.StringIO()
                with redirect_stdout(ag_buf):
                    rc = skillctl.main(
                        [
                            "connect",
                            "--client",
                            "antigravity",
                            "--root",
                            str(lib2),
                            "--binary",
                            str(bin2),
                            "--apply",
                            "--json",
                        ]
                    )
                self.assertEqual(rc, 0)
                ag_cfg = fake_home / ".gemini" / "antigravity" / "mcp_config.json"
                self.assertTrue(ag_cfg.is_file())
                ag_data = json.loads(ag_cfg.read_text(encoding="utf-8"))
                self.assertEqual(
                    ag_data["mcpServers"]["skillrouter"],
                    {"command": str(bin2.resolve()), "args": ["--skills-dir", str(lib2.resolve())]},
                )

                # 4. Codex TOML: update complex existing section with multiline args, subtable, and fake header in multiline string
                codex_cfg = fake_home / ".codex" / "config.toml"
                codex_cfg.parent.mkdir(parents=True)
                complex_toml = (
                    'model = "o3"\n'
                    '\n'
                    '[notes]\n'
                    'text = """\n'
                    '[mcp_servers.skillrouter]\n'
                    'command = "decoy"\n'
                    '"""\n'
                    '\n'
                    '[mcp_servers.skillrouter]\n'
                    '# Keep this comment\n'
                    'command = "/old/path/skillrouter"\n'
                    'args = [\n'
                    '  "--skills-dir",\n'
                    '  "/old/skills",\n'
                    ']\n'
                    'startup_timeout_sec = 25\n'
                    '\n'
                    '[mcp_servers.skillrouter.env]\n'
                    'SKILLROUTER_EMBEDDING_URL = "http://localhost:11434/v1/embeddings"\n'
                    '\n'
                    '[mcp_servers.other]\n'
                    'command = "other-bin"\n'
                    'args = ["--flag"]\n'
                )
                codex_cfg.write_text(complex_toml, encoding="utf-8")

                cx_buf = io.StringIO()
                with redirect_stdout(cx_buf):
                    rc = skillctl.main(
                        [
                            "connect",
                            "--client",
                            "codex",
                            "--root",
                            str(lib2),
                            "--binary",
                            str(bin2),
                            "--apply",
                            "--json",
                        ]
                    )
                self.assertEqual(rc, 0)
                cx_rep = json.loads(cx_buf.getvalue())
                self.assertEqual(cx_rep["targets"][0]["action"], "update")
                self.assertTrue(Path(cx_rep["targets"][0]["backup_path"]).is_file())

                updated_toml = codex_cfg.read_text(encoding="utf-8")
                self.assertIn("# Keep this comment", updated_toml)
                parsed = tomllib.loads(updated_toml)
                self.assertIn('command = "decoy"', parsed["notes"]["text"])
                self.assertEqual(parsed["mcp_servers"]["skillrouter"]["command"], str(bin2.resolve()))
                self.assertEqual(parsed["mcp_servers"]["skillrouter"]["args"], ["--skills-dir", str(lib2.resolve())])
                self.assertEqual(parsed["mcp_servers"]["skillrouter"]["startup_timeout_sec"], 25)
                self.assertEqual(
                    parsed["mcp_servers"]["skillrouter"]["env"]["SKILLROUTER_EMBEDDING_URL"],
                    "http://localhost:11434/v1/embeddings",
                )
                self.assertEqual(parsed["mcp_servers"]["other"]["command"], "other-bin")

                # 5. Codex TOML inline table upgrade inside [mcp_servers]
                inline_toml = (
                    '[mcp_servers]\n'
                    'skillrouter = { command = "/old/bin", args = ["--skills-dir", "/old/lib"], startup_timeout_sec = 15 }\n'
                    'other = { command = "keep-me", args = [] }\n'
                )
                codex_cfg.write_text(inline_toml, encoding="utf-8")
                cx_inl = io.StringIO()
                with redirect_stdout(cx_inl):
                    rc = skillctl.main(
                        [
                            "connect",
                            "--client",
                            "codex",
                            "--root",
                            str(lib1),
                            "--binary",
                            str(bin1),
                            "--apply",
                            "--json",
                        ]
                    )
                self.assertEqual(rc, 0)
                parsed_inl = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
                self.assertEqual(parsed_inl["mcp_servers"]["skillrouter"]["command"], str(bin1.resolve()))
                self.assertEqual(parsed_inl["mcp_servers"]["skillrouter"]["args"], ["--skills-dir", str(lib1.resolve())])
                self.assertEqual(parsed_inl["mcp_servers"]["skillrouter"]["startup_timeout_sec"], 15)
                self.assertEqual(parsed_inl["mcp_servers"]["other"]["command"], "keep-me")
            finally:
                if old_home is None:
                    os.environ.pop("HOME", None)
                else:
                    os.environ["HOME"] = old_home
                if old_userprofile is None:
                    os.environ.pop("USERPROFILE", None)
                else:
                    os.environ["USERPROFILE"] = old_userprofile
                if old_state is None:
                    os.environ.pop("SKILLCTL_STATE_DIR", None)
                else:
                    os.environ["SKILLCTL_STATE_DIR"] = old_state

    def test_connect_fails_closed_on_corrupt_configs_and_handles_empty_auto(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_home = base / "home"
            fake_home.mkdir()
            state_dir = base / "state"
            lib = base / "Lib"
            lib.mkdir()

            old_home = os.environ.get("HOME")
            old_userprofile = os.environ.get("USERPROFILE")
            old_state = os.environ.get("SKILLCTL_STATE_DIR")
            os.environ["HOME"] = str(fake_home)
            os.environ["USERPROFILE"] = str(fake_home)
            os.environ["SKILLCTL_STATE_DIR"] = str(state_dir)
            try:
                # Auto mode on clean home prints helpful human output and returns 0
                empty_buf = io.StringIO()
                with redirect_stdout(empty_buf):
                    rc = skillctl.main(["connect", "--client", "auto", "--dry-run", "--root", str(lib)])
                self.assertEqual(rc, 0)
                self.assertIn("Detected clients:  none found", empty_buf.getvalue())

                # Corrupt JSON fails closed without modifying file
                bad_cursor = fake_home / ".cursor" / "mcp.json"
                bad_cursor.parent.mkdir(parents=True)
                bad_cursor.write_text("{not valid json", encoding="utf-8")
                err_json = io.StringIO()
                with redirect_stdout(err_json):
                    rc = skillctl.main(["connect", "--client", "cursor", "--apply", "--root", str(lib), "--json"])
                self.assertEqual(rc, 1)
                self.assertEqual(bad_cursor.read_text(encoding="utf-8"), "{not valid json")
                self.assertEqual(json.loads(err_json.getvalue())["targets"][0]["action"], "error")

                # Corrupt TOML fails closed without modifying file
                bad_codex = fake_home / ".codex" / "config.toml"
                bad_codex.parent.mkdir(parents=True)
                bad_codex.write_text("[mcp_servers\nbroken = \n", encoding="utf-8")
                err_toml = io.StringIO()
                with redirect_stdout(err_toml):
                    rc = skillctl.main(["connect", "--client", "codex", "--apply", "--root", str(lib), "--json"])
                self.assertEqual(rc, 1)
                self.assertEqual(bad_codex.read_text(encoding="utf-8"), "[mcp_servers\nbroken = \n")
                self.assertEqual(json.loads(err_toml.getvalue())["targets"][0]["action"], "error")
            finally:
                if old_home is None:
                    os.environ.pop("HOME", None)
                else:
                    os.environ["HOME"] = old_home
                if old_userprofile is None:
                    os.environ.pop("USERPROFILE", None)
                else:
                    os.environ["USERPROFILE"] = old_userprofile
                if old_state is None:
                    os.environ.pop("SKILLCTL_STATE_DIR", None)
                else:
                    os.environ["SKILLCTL_STATE_DIR"] = old_state

    def test_connect_auto_ingest_toggle_across_all_five_clients(self) -> None:
        import tomllib

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_home = base / "home"
            fake_home.mkdir()
            state_dir = base / "state"
            lib = base / "CentralLib"
            lib.mkdir()
            bin_name = "skillrouter.exe" if os.name == "nt" else "skillrouter"
            fake_bin = fake_home / ".local" / "bin" / bin_name
            fake_bin.parent.mkdir(parents=True)
            fake_bin.write_text("#!/usr/bin/env sh\necho 0.5.0\n", encoding="utf-8")
            fake_bin.chmod(0o755)

            # Seed all 5 clients so --client auto detects every single one
            (fake_home / ".claude.json").write_text('{"numStartups": 1}\n', encoding="utf-8")
            (fake_home / ".codex").mkdir(parents=True)
            (fake_home / ".codex" / "config.toml").write_text('model = "gpt-5"\n', encoding="utf-8")
            (fake_home / ".cursor").mkdir(parents=True)
            (fake_home / ".cursor" / "mcp.json").write_text('{"mcpServers": {}}\n', encoding="utf-8")
            (fake_home / ".gemini").mkdir(parents=True)
            (fake_home / ".gemini" / "settings.json").write_text('{"theme": "Default"}\n', encoding="utf-8")
            (fake_home / ".gemini" / "antigravity").mkdir(parents=True)
            (fake_home / ".gemini" / "antigravity" / "mcp_config.json").write_text(
                '{"mcpServers": {}}\n', encoding="utf-8"
            )

            old_home = os.environ.get("HOME")
            old_userprofile = os.environ.get("USERPROFILE")
            old_state = os.environ.get("SKILLCTL_STATE_DIR")
            os.environ["HOME"] = str(fake_home)
            os.environ["USERPROFILE"] = str(fake_home)
            os.environ["SKILLCTL_STATE_DIR"] = str(state_dir)
            try:
                # 1. Dry-run clearly displays auto_ingest status (disabled vs enabled)
                dry_off = io.StringIO()
                with redirect_stdout(dry_off):
                    rc = skillctl.main(["connect", "--client", "auto", "--dry-run", "--root", str(lib)])
                self.assertEqual(rc, 0)
                self.assertIn("Auto-ingest:       disabled (default)", dry_off.getvalue())

                dry_on = io.StringIO()
                with redirect_stdout(dry_on):
                    rc = skillctl.main(
                        ["connect", "--client", "auto", "--dry-run", "--auto-ingest", "--root", str(lib)]
                    )
                self.assertEqual(rc, 0)
                self.assertIn("Auto-ingest:       enabled (--auto-ingest)", dry_on.getvalue())

                # 2. Apply WITH --auto-ingest writes --auto-ingest to all 5 clients
                app_on = io.StringIO()
                with redirect_stdout(app_on):
                    rc = skillctl.main(
                        ["connect", "--client", "auto", "--apply", "--auto-ingest", "--root", str(lib), "--json"]
                    )
                self.assertEqual(rc, 0)
                rep_on = json.loads(app_on.getvalue())
                self.assertTrue(rep_on["auto_ingest"])
                self.assertEqual(
                    [t["client"] for t in rep_on["targets"]],
                    ["claude", "codex", "cursor", "gemini", "antigravity"],
                )

                expected_on_args = ["--skills-dir", str(lib.resolve()), "--auto-ingest"]
                json_clients = [
                    fake_home / ".claude.json",
                    fake_home / ".cursor" / "mcp.json",
                    fake_home / ".gemini" / "settings.json",
                    fake_home / ".gemini" / "antigravity" / "mcp_config.json",
                ]
                for cfg_path in json_clients:
                    data = json.loads(cfg_path.read_text(encoding="utf-8"))
                    self.assertEqual(data["mcpServers"]["skillrouter"]["args"], expected_on_args, msg=str(cfg_path))
                codex_on = tomllib.loads((fake_home / ".codex" / "config.toml").read_text(encoding="utf-8"))
                self.assertEqual(codex_on["mcp_servers"]["skillrouter"]["args"], expected_on_args)

                # 3. Re-running WITH --auto-ingest is idempotent
                idem = io.StringIO()
                with redirect_stdout(idem):
                    rc = skillctl.main(
                        ["connect", "--client", "auto", "--apply", "--auto-ingest", "--root", str(lib), "--json"]
                    )
                self.assertEqual(rc, 0)
                for t in json.loads(idem.getvalue())["targets"]:
                    self.assertEqual(t["action"], "unchanged")

                # 4. Re-running WITHOUT --auto-ingest cleanly removes --auto-ingest (with backups) across all 5 clients
                app_off = io.StringIO()
                with redirect_stdout(app_off):
                    rc = skillctl.main(
                        ["connect", "--client", "auto", "--apply", "--root", str(lib), "--json"]
                    )
                self.assertEqual(rc, 0)
                rep_off = json.loads(app_off.getvalue())
                self.assertFalse(rep_off["auto_ingest"])
                for t in rep_off["targets"]:
                    self.assertEqual(t["action"], "update")
                    self.assertTrue(Path(t["backup_path"]).is_file())

                expected_off_args = ["--skills-dir", str(lib.resolve())]
                for cfg_path in json_clients:
                    data = json.loads(cfg_path.read_text(encoding="utf-8"))
                    self.assertEqual(data["mcpServers"]["skillrouter"]["args"], expected_off_args, msg=str(cfg_path))
                codex_off = tomllib.loads((fake_home / ".codex" / "config.toml").read_text(encoding="utf-8"))
                self.assertEqual(codex_off["mcp_servers"]["skillrouter"]["args"], expected_off_args)
            finally:
                if old_home is None:
                    os.environ.pop("HOME", None)
                else:
                    os.environ["HOME"] = old_home
                if old_userprofile is None:
                    os.environ.pop("USERPROFILE", None)
                else:
                    os.environ["USERPROFILE"] = old_userprofile
                if old_state is None:
                    os.environ.pop("SKILLCTL_STATE_DIR", None)
                else:
                    os.environ["SKILLCTL_STATE_DIR"] = old_state

    def test_add_on_conflict_skip_rename_and_json_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            state_dir = base / "state"
            lib = base / "Lib"
            old_state = os.environ.get("SKILLCTL_STATE_DIR")
            os.environ["SKILLCTL_STATE_DIR"] = str(state_dir)
            try:
                self.assertEqual(skillctl.main(["init", "--library", str(lib)]), 0)
                s1 = base / "s1" / "alpha"
                s2 = base / "s2" / "alpha"
                write_skill(s1, "alpha", "Alpha v1", "# V1\n")
                write_skill(s2, "alpha", "Alpha v2", "# V2\n")

                # First install with --json
                b1 = io.StringIO()
                with redirect_stdout(b1):
                    self.assertEqual(skillctl.main(["--root", str(lib), "add", str(s1), "--json"]), 0)
                r1 = json.loads(b1.getvalue())
                self.assertEqual(r1["status"], "ok")
                self.assertEqual(r1["installed"][0]["name"], "alpha")

                # Conflict with --on-conflict skip preserves v1
                b2 = io.StringIO()
                with redirect_stdout(b2):
                    self.assertEqual(
                        skillctl.main(["--root", str(lib), "add", str(s2), "--on-conflict", "skip", "--json"]),
                        0,
                    )
                r2 = json.loads(b2.getvalue())
                self.assertEqual(r2["status"], "skipped")
                self.assertEqual(len(r2["skipped"]), 1)
                self.assertIn("# V1", (lib / "alpha" / "SKILL.md").read_text(encoding="utf-8"))

                # Conflict with --on-conflict rename installs alpha-2 with rewritten frontmatter
                b3 = io.StringIO()
                with redirect_stdout(b3):
                    self.assertEqual(
                        skillctl.main(["--root", str(lib), "add", str(s2), "--on-conflict", "rename", "--json"]),
                        0,
                    )
                r3 = json.loads(b3.getvalue())
                self.assertEqual(r3["status"], "ok")
                self.assertEqual(r3["installed"][0]["name"], "alpha-2")
                self.assertTrue(r3["installed"][0]["renamed"])
                self.assertIn("name: alpha-2", (lib / "alpha-2" / "SKILL.md").read_text(encoding="utf-8"))
                self.assertEqual(skillctl.main(["--root", str(lib), "doctor", "--strict"]), 0)
            finally:
                if old_state is None:
                    os.environ.pop("SKILLCTL_STATE_DIR", None)
                else:
                    os.environ["SKILLCTL_STATE_DIR"] = old_state

    def test_add_github_subpath_via_symlinked_tempdir(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=(os.name == "nt")) as tmp:
            base = Path(tmp)
            state_dir = base / "state"
            lib = base / "Lib"

            # Create a local git repo with a skill inside a nested subpath.
            upstream = base / "upstream-repo"
            upstream.mkdir()
            subprocess.run(["git", "-C", str(upstream), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(upstream), "config", "user.name", "tester"], check=True)
            subprocess.run(["git", "-C", str(upstream), "config", "user.email", "tester@example.com"], check=True)
            write_skill(upstream / "skills" / "nested-skill", "nested-skill", "Nested skill in repo", "# Nested\n")
            subprocess.run(["git", "-C", str(upstream), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(upstream), "commit", "-m", "init"], check=True, capture_output=True)
            sha = subprocess.run(
                ["git", "-C", str(upstream), "rev-parse", "HEAD"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()

            # Simulate macOS /var -> /private/var symlinked tempdir so repo_dir starts unresolved.
            real_tmp = base / "real_tmp"
            real_tmp.mkdir()
            sym_tmp = base / "sym_tmp"
            sym_tmp.symlink_to(real_tmp, target_is_directory=True)

            class _SymlinkedTempDir:
                def __init__(self, prefix: str = "") -> None:
                    target = sym_tmp / f"{prefix}sim"
                    target.mkdir(parents=True, exist_ok=True)
                    self.name = str(target)

                def cleanup(self) -> None:
                    pass

            old_state = os.environ.get("SKILLCTL_STATE_DIR")
            os.environ["SKILLCTL_STATE_DIR"] = str(state_dir)
            try:
                self.assertEqual(skillctl.main(["init", "--library", str(lib)]), 0)
                source_url = "https://github.com/example-org/skills-repo/tree/main/skills/nested-skill"
                out_buf = io.StringIO()
                with (
                    mock.patch.object(
                        skillctl,
                        "parse_github_source",
                        return_value=(str(upstream), "main", "skills/nested-skill", None),
                    ),
                    mock.patch.object(skillctl.tempfile, "TemporaryDirectory", _SymlinkedTempDir),
                    redirect_stdout(out_buf),
                ):
                    rc = skillctl.main(["--root", str(lib), "add", source_url, "--json"])
                self.assertEqual(rc, 0, msg=out_buf.getvalue())
                rep = json.loads(out_buf.getvalue())
                self.assertEqual(rep["status"], "ok")
                self.assertEqual(rep["installed"][0]["name"], "nested-skill")

                lock = json.loads((lib / "skills.lock.json").read_text(encoding="utf-8"))
                self.assertEqual(lock["skills"]["nested-skill"]["subpath"], "skills/nested-skill")
                self.assertEqual(lock["skills"]["nested-skill"]["commit_sha"], sha)
                self.assertEqual(skillctl.main(["--root", str(lib), "doctor", "--strict"]), 0)
            finally:
                if old_state is None:
                    os.environ.pop("SKILLCTL_STATE_DIR", None)
                else:
                    os.environ["SKILLCTL_STATE_DIR"] = old_state

    def test_check_updates_unchanged_subpath_monorepo_json_and_readonly(self) -> None:
        from unittest import mock

        def _init_git_repo(repo_dir: Path) -> None:
            repo_dir.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "-C", str(repo_dir), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "tester"], check=True)
            subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "tester@example.com"], check=True)

        def _commit_all(repo_dir: Path, message: str) -> str:
            subprocess.run(["git", "-C", str(repo_dir), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(repo_dir), "commit", "-m", message], check=True, capture_output=True)
            return subprocess.run(
                ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=(os.name == "nt")) as tmp:
            base = Path(tmp)
            state_dir = base / "state"
            old_state = os.environ.get("SKILLCTL_STATE_DIR")
            os.environ["SKILLCTL_STATE_DIR"] = str(state_dir)
            old_local_git = os.environ.get("SKILLCTL_ALLOW_LOCAL_GIT_REPOS")
            os.environ["SKILLCTL_ALLOW_LOCAL_GIT_REPOS"] = "1"
            try:
                # Repo 1: single skill at repo root (remains unchanged)
                steady_repo = base / "steady-repo"
                _init_git_repo(steady_repo)
                write_skill(steady_repo, "steady-skill", "Steady root skill", "# Steady v1\n")
                steady_sha1 = _commit_all(steady_repo, "initial steady skill")

                # Repo 2: monorepo with two skills (only alpha-skill subpath will change)
                mono_repo = base / "mono-repo"
                _init_git_repo(mono_repo)
                write_skill(mono_repo / "skills" / "alpha-skill", "alpha-skill", "Alpha v1", "# Alpha\nLine 1\n")
                write_skill(mono_repo / "skills" / "beta-skill", "beta-skill", "Beta v1", "# Beta\nStable\n")
                mono_sha1 = _commit_all(mono_repo, "initial monorepo skills")

                # Populate SkillLibrary with the 3 GitHub skills + 1 local-only skill
                lib = base / "SkillLibrary"
                lib.mkdir()
                write_skill(lib / "steady-skill", "steady-skill", "Steady root skill", "# Steady v1\n")
                write_skill(lib / "alpha-skill", "alpha-skill", "Alpha v1", "# Alpha\nLine 1\n")
                write_skill(lib / "beta-skill", "beta-skill", "Beta v1", "# Beta\nStable\n")
                write_skill(lib / "local-only", "local-only", "Local skill", "# Local\n")
                skillctl.sync_metadata_files(
                    lib,
                    overrides={
                        "steady-skill": {
                            "source_type": "github",
                            "source": "example/steady-repo",
                            "repo_url": str(steady_repo),
                            "branch": "main",
                            "subpath": None,
                            "commit_sha": steady_sha1,
                        },
                        "alpha-skill": {
                            "source_type": "github",
                            "source": "example/mono-repo",
                            "repo_url": str(mono_repo),
                            "branch": "main",
                            "subpath": "skills/alpha-skill",
                            "commit_sha": mono_sha1,
                        },
                        "beta-skill": {
                            "source_type": "github",
                            "source": "example/mono-repo",
                            "repo_url": str(mono_repo),
                            "branch": "main",
                            "subpath": "skills/beta-skill",
                            "commit_sha": mono_sha1,
                        },
                    },
                    take_backup=False,
                )

                def _snapshot_library() -> tuple[str, dict[str, bytes]]:
                    files = {
                        p.relative_to(lib).as_posix(): p.read_bytes()
                        for p in sorted(lib.rglob("*"))
                        if p.is_file()
                    }
                    return skillctl.compute_dir_sha256(lib), files

                before_digest, before_files = _snapshot_library()

                # 1. No updates anywhere -> ls-remote fast path skips cloning completely
                buf1 = io.StringIO()
                with (
                    mock.patch.object(
                        skillctl, "_clone_history_safely", wraps=skillctl._clone_history_safely
                    ) as spy_clone,
                    redirect_stdout(buf1),
                ):
                    rc1 = skillctl.main(["--root", str(lib), "check-updates", "--json"])
                self.assertEqual(rc1, 0)
                self.assertEqual(spy_clone.call_count, 0)
                rep1 = json.loads(buf1.getvalue())
                self.assertEqual(rep1["status"], "ok")
                self.assertTrue(rep1["read_only"])
                self.assertEqual(rep1["checked_skills"], 3)
                self.assertEqual(rep1["checked_repos"], 2)
                self.assertEqual(rep1["repos_unchanged"], 2)
                self.assertEqual(rep1["repos_changed"], 0)
                self.assertEqual(rep1["updates_available"], 0)
                self.assertEqual(rep1["up_to_date_count"], 3)
                self.assertEqual(rep1["updates"], [])

                # 2. Commit 2 changes to alpha-skill subpath ONLY (beta-skill & steady-repo untouched)
                write_skill(
                    mono_repo / "skills" / "alpha-skill",
                    "alpha-skill",
                    "Alpha v2",
                    "# Alpha\nLine 1\nAdded guidance line\n",
                )
                _commit_all(mono_repo, "update alpha SKILL.md guidance")
                (mono_repo / "skills" / "alpha-skill" / "references").mkdir(parents=True, exist_ok=True)
                (mono_repo / "skills" / "alpha-skill" / "references" / "guide.md").write_text(
                    "# Guide\nDetails\n", encoding="utf-8"
                )
                mono_sha3 = _commit_all(mono_repo, "add alpha reference guide")

                buf2 = io.StringIO()
                with (
                    mock.patch.object(
                        skillctl, "_clone_history_safely", wraps=skillctl._clone_history_safely
                    ) as spy_clone,
                    redirect_stdout(buf2),
                ):
                    rc2 = skillctl.main(["--root", str(lib), "check-updates", "--json"])
                self.assertEqual(rc2, 0)
                # Only mono-repo was cloned; steady-repo was skipped via ls-remote
                self.assertEqual(spy_clone.call_count, 1)
                self.assertEqual(spy_clone.call_args[0][0], str(mono_repo))

                rep2 = json.loads(buf2.getvalue())
                self.assertEqual(rep2["status"], "ok")
                self.assertEqual(rep2["checked_skills"], 3)
                self.assertEqual(rep2["repos_unchanged"], 1)
                self.assertEqual(rep2["repos_changed"], 1)
                self.assertEqual(rep2["updates_available"], 1)
                self.assertEqual(rep2["up_to_date_count"], 2)

                # Only alpha-skill is flagged as an update
                self.assertEqual([u["name"] for u in rep2["updates"]], ["alpha-skill"])
                upd = rep2["updates"][0]
                self.assertEqual(upd["old_sha"], mono_sha1)
                self.assertEqual(upd["latest_sha"], mono_sha3)
                self.assertEqual(upd["history_status"], "ok")
                self.assertIsNone(upd["history_note"])
                self.assertFalse(upd["local_conflict"])
                self.assertEqual(upd["commit_count"], 2)
                subjects = [c["subject"] for c in upd["commits"]]
                self.assertEqual(subjects, ["add alpha reference guide", "update alpha SKILL.md guidance"])
                changed_map = {f["path"]: f["status"] for f in upd["changed_files"]}
                self.assertEqual(changed_map, {"SKILL.md": "M", "references/guide.md": "A"})
                self.assertTrue(upd["skill_md_changed"])
                self.assertGreaterEqual(upd["skill_md_diff_stats"]["added"], 2)
                self.assertIn("+Added guidance line", upd["skill_md_diff_snippet"])

                # beta-skill is NOT counted as an update despite monorepo moving to mono_sha3
                up_by_name = {u["name"]: u for u in rep2["up_to_date"]}
                self.assertEqual(set(up_by_name.keys()), {"beta-skill", "steady-skill"})
                self.assertTrue(up_by_name["beta-skill"]["repo_changed_outside_subpath"])
                self.assertFalse(up_by_name["steady-skill"]["repo_changed_outside_subpath"])

                # 3. Specific skill targeting (human output + beta-skill JSON + non-github error)
                txt_buf = io.StringIO()
                with redirect_stdout(txt_buf):
                    rc3 = skillctl.main(["--root", str(lib), "check-updates", "alpha-skill"])
                self.assertEqual(rc3, 0)
                rendered = txt_buf.getvalue()
                self.assertIn("SkillLibrary Update Check (read-only)", rendered)
                self.assertIn("alpha-skill", rendered)
                self.assertIn(mono_sha1[:8], rendered)
                self.assertIn(mono_sha3[:8], rendered)
                self.assertIn("add alpha reference guide", rendered)
                self.assertIn("references/guide.md", rendered)
                self.assertIn("+Added guidance line", rendered)
                self.assertIn("skillctl update alpha-skill", rendered)

                beta_buf = io.StringIO()
                with redirect_stdout(beta_buf):
                    rc_beta = skillctl.main(["--root", str(lib), "check-updates", "beta-skill", "--json"])
                self.assertEqual(rc_beta, 0)
                beta_rep = json.loads(beta_buf.getvalue())
                self.assertEqual(beta_rep["checked_skills"], 1)
                self.assertEqual(beta_rep["updates_available"], 0)
                self.assertEqual(beta_rep["up_to_date_count"], 1)
                self.assertTrue(beta_rep["up_to_date"][0]["repo_changed_outside_subpath"])

                # Non-github skill returns error
                from contextlib import redirect_stderr

                err_buf = io.StringIO()
                with redirect_stderr(err_buf):
                    rc_err = skillctl.main(["--root", str(lib), "check-updates", "local-only"])
                self.assertEqual(rc_err, 1)
                self.assertIn("no GitHub repo_url recorded", err_buf.getvalue())

                # 4. Library must be 100% untouched; state_dir records only update_check_state.json (no backups/archives)
                after_digest, after_files = _snapshot_library()
                self.assertEqual(after_digest, before_digest)
                self.assertEqual(after_files, before_files)
                self.assertEqual(
                    sorted(p.name for p in state_dir.iterdir()),
                    [skillctl.UPDATE_CHECK_STATE_FILENAME],
                )
            finally:
                if old_state is None:
                    os.environ.pop("SKILLCTL_STATE_DIR", None)
                else:
                    os.environ["SKILLCTL_STATE_DIR"] = old_state
                if old_local_git is None:
                    os.environ.pop("SKILLCTL_ALLOW_LOCAL_GIT_REPOS", None)
                else:
                    os.environ["SKILLCTL_ALLOW_LOCAL_GIT_REPOS"] = old_local_git

    def test_check_updates_missing_old_commit_local_conflict_and_bounded_diff(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=(os.name == "nt")) as tmp:
            base = Path(tmp)
            state_dir = base / "state"
            old_state = os.environ.get("SKILLCTL_STATE_DIR")
            os.environ["SKILLCTL_STATE_DIR"] = str(state_dir)
            old_local_git = os.environ.get("SKILLCTL_ALLOW_LOCAL_GIT_REPOS")
            os.environ["SKILLCTL_ALLOW_LOCAL_GIT_REPOS"] = "1"
            try:
                repo = base / "upstream-repo"
                repo.mkdir()
                subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
                subprocess.run(["git", "-C", str(repo), "config", "user.name", "tester"], check=True)
                subprocess.run(["git", "-C", str(repo), "config", "user.email", "tester@example.com"], check=True)

                write_skill(repo / "skills" / "forced-skill", "forced-skill", "Forced v1", "# Forced v1\n")
                write_skill(repo / "skills" / "conflict-skill", "conflict-skill", "Conflict v1", "# Conflict v1\n")
                subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
                subprocess.run(["git", "-C", str(repo), "commit", "-m", "v1"], check=True, capture_output=True)
                sha1 = subprocess.run(
                    ["git", "-C", str(repo), "rev-parse", "HEAD"],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.strip()

                # Commit v2 with large SKILL.md diff for conflict-skill + update to forced-skill
                write_skill(repo / "skills" / "forced-skill", "forced-skill", "Forced v2", "# Forced v2\nRewritten\n")
                long_body = "# Conflict v2\n" + "".join(f"Rule line {i}\n" for i in range(1, 90))
                write_skill(repo / "skills" / "conflict-skill", "conflict-skill", "Conflict v2", long_body)
                subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
                subprocess.run(["git", "-C", str(repo), "commit", "-m", "v2 large update"], check=True, capture_output=True)
                sha2 = subprocess.run(
                    ["git", "-C", str(repo), "rev-parse", "HEAD"],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.strip()

                lib = base / "SkillLibrary"
                lib.mkdir()
                write_skill(lib / "forced-skill", "forced-skill", "Forced v1", "# Forced v1\n")
                write_skill(lib / "conflict-skill", "conflict-skill", "Conflict v1", "# Conflict v1\n")
                fake_missing_sha = "deadbeef" * 5
                skillctl.sync_metadata_files(
                    lib,
                    overrides={
                        "forced-skill": {
                            "source_type": "github",
                            "source": "example/upstream-repo",
                            "repo_url": str(repo),
                            "branch": "main",
                            "subpath": "skills/forced-skill",
                            "commit_sha": fake_missing_sha,
                        },
                        "conflict-skill": {
                            "source_type": "github",
                            "source": "example/upstream-repo",
                            "repo_url": str(repo),
                            "branch": "main",
                            "subpath": "skills/conflict-skill",
                            "commit_sha": sha1,
                        },
                    },
                    take_backup=False,
                )

                # Introduce an unsynced local modification to conflict-skill
                (lib / "conflict-skill" / "SKILL.md").write_text(
                    "---\nname: conflict-skill\ndescription: Conflict v1\n---\n\n# Local custom tweak\n",
                    encoding="utf-8",
                )
                lock_before = (lib / "skills.lock.json").read_bytes()
                local_before = (lib / "conflict-skill" / "SKILL.md").read_bytes()

                json_buf = io.StringIO()
                with redirect_stdout(json_buf):
                    rc = skillctl.main(["--root", str(lib), "check-updates", "--json"])
                self.assertEqual(rc, 0)
                rep = json.loads(json_buf.getvalue())
                self.assertEqual(rep["updates_available"], 2)
                self.assertEqual(rep["local_conflicts_count"], 1)
                by_name = {u["name"]: u for u in rep["updates"]}

                # forced-skill: old commit missing from upstream history
                forced = by_name["forced-skill"]
                self.assertEqual(forced["old_sha"], fake_missing_sha)
                self.assertEqual(forced["latest_sha"], sha2)
                self.assertEqual(forced["history_status"], "old_commit_missing")
                self.assertIn("not found in upstream history", forced["history_note"])
                self.assertIsNone(forced["commit_count"])
                self.assertGreaterEqual(len(forced["commits"]), 1)
                self.assertTrue(forced["skill_md_changed"])
                self.assertIn("+Rewritten", forced["skill_md_diff_snippet"])

                # conflict-skill: local conflict detected + bounded diff snippet
                conflict = by_name["conflict-skill"]
                self.assertEqual(conflict["history_status"], "ok")
                self.assertTrue(conflict["local_conflict"])
                self.assertIn("content_sha256", conflict["local_conflict_reason"])
                self.assertTrue(conflict["skill_md_diff_truncated"])
                self.assertGreaterEqual(conflict["skill_md_diff_stats"]["added"], 80)
                self.assertIn("... (diff truncated)", conflict["skill_md_diff_snippet"])
                self.assertLessEqual(
                    len(conflict["skill_md_diff_snippet"].splitlines()),
                    skillctl.CHECK_UPDATES_MAX_DIFF_LINES + 1,
                )

                # Human output surfaces both history note and local conflict clearly
                human_buf = io.StringIO()
                with redirect_stdout(human_buf):
                    rc_h = skillctl.main(["--root", str(lib), "check-updates"])
                self.assertEqual(rc_h, 0)
                human_txt = human_buf.getvalue()
                self.assertIn("History note:", human_txt)
                self.assertIn("Local conflict:", human_txt)

                # Confirm library strictly read-only; state_dir contains only update_check_state.json
                self.assertEqual((lib / "skills.lock.json").read_bytes(), lock_before)
                self.assertEqual((lib / "conflict-skill" / "SKILL.md").read_bytes(), local_before)
                self.assertEqual(
                    sorted(p.name for p in state_dir.iterdir()),
                    [skillctl.UPDATE_CHECK_STATE_FILENAME],
                )
            finally:
                if old_state is None:
                    os.environ.pop("SKILLCTL_STATE_DIR", None)
                else:
                    os.environ["SKILLCTL_STATE_DIR"] = old_state
                if old_local_git is None:
                    os.environ.pop("SKILLCTL_ALLOW_LOCAL_GIT_REPOS", None)
                else:
                    os.environ["SKILLCTL_ALLOW_LOCAL_GIT_REPOS"] = old_local_git

    def test_check_updates_safe_git_flags_symref_and_empty_lock(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=(os.name == "nt")) as tmp:
            base = Path(tmp)
            state_dir = base / "state"
            old_state = os.environ.get("SKILLCTL_STATE_DIR")
            os.environ["SKILLCTL_STATE_DIR"] = str(state_dir)
            old_local_git = os.environ.get("SKILLCTL_ALLOW_LOCAL_GIT_REPOS")
            os.environ["SKILLCTL_ALLOW_LOCAL_GIT_REPOS"] = "1"
            try:
                # 1. Library with zero GitHub-tracked skills succeeds cleanly
                empty_lib = base / "EmptyLib"
                empty_lib.mkdir()
                write_skill(empty_lib / "local-skill", "local-skill", "Local only")
                skillctl.sync_metadata_files(empty_lib, take_backup=False)
                out_empty = io.StringIO()
                with redirect_stdout(out_empty):
                    rc_empty = skillctl.main(["--root", str(empty_lib), "check-updates", "--json"])
                self.assertEqual(rc_empty, 0)
                rep_empty = json.loads(out_empty.getvalue())
                self.assertEqual(rep_empty["checked_skills"], 0)
                self.assertEqual(rep_empty["updates_available"], 0)
                self.assertTrue(rep_empty["read_only"])

                # 2. branch=None resolves via ls-remote --symref HEAD and uses safe git flags on clone
                repo = base / "symref-repo"
                repo.mkdir()
                subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
                subprocess.run(["git", "-C", str(repo), "config", "user.name", "tester"], check=True)
                subprocess.run(["git", "-C", str(repo), "config", "user.email", "tester@example.com"], check=True)
                write_skill(repo, "root-skill", "Root v1", "# V1\n")
                subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
                subprocess.run(["git", "-C", str(repo), "commit", "-m", "v1"], check=True, capture_output=True)
                sha1 = subprocess.run(
                    ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
                ).stdout.strip()

                write_skill(repo, "root-skill", "Root v2", "# V2\nUpdated\n")
                subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
                subprocess.run(["git", "-C", str(repo), "commit", "-m", "v2"], check=True, capture_output=True)

                lib = base / "SymLib"
                lib.mkdir()
                write_skill(lib / "root-skill", "root-skill", "Root v1", "# V1\n")
                skillctl.sync_metadata_files(
                    lib,
                    overrides={
                        "root-skill": {
                            "source_type": "github",
                            "source": "example/symref-repo",
                            "repo_url": str(repo),
                            "branch": None,
                            "subpath": None,
                            "commit_sha": sha1,
                        }
                    },
                    take_backup=False,
                )

                captured_cmds: list[list[str]] = []
                real_run = subprocess.run

                def _spy_run(cmd, *args, **kwargs):
                    if isinstance(cmd, list) and cmd and cmd[0] == "git":
                        captured_cmds.append(list(cmd))
                    return real_run(cmd, *args, **kwargs)

                out_sym = io.StringIO()
                with (
                    mock.patch.object(skillctl.subprocess, "run", side_effect=_spy_run),
                    redirect_stdout(out_sym),
                ):
                    rc_sym = skillctl.main(["--root", str(lib), "check-updates", "--json"])
                self.assertEqual(rc_sym, 0)
                rep_sym = json.loads(out_sym.getvalue())
                self.assertEqual(rep_sym["updates_available"], 1)
                self.assertEqual(rep_sym["updates"][0]["branch"], "main")

                # Verify every git call enforces core.hooksPath=/dev/null & core.fsmonitor=false
                self.assertGreaterEqual(len(captured_cmds), 2)
                for cmd in captured_cmds:
                    self.assertIn("core.hooksPath=/dev/null", cmd)
                    self.assertIn("core.fsmonitor=false", cmd)
                clone_cmds = [c for c in captured_cmds if "clone" in c]
                self.assertEqual(len(clone_cmds), 1)
                self.assertIn("--no-recurse-submodules", clone_cmds[0])
                self.assertIn("--no-checkout", clone_cmds[0])
                self.assertIn("--", clone_cmds[0])
                ls_cmds = [c for c in captured_cmds if "ls-remote" in c]
                self.assertGreaterEqual(len(ls_cmds), 1)
                for lc in ls_cmds:
                    self.assertIn("--", lc)
            finally:
                if old_state is None:
                    os.environ.pop("SKILLCTL_STATE_DIR", None)
                else:
                    os.environ["SKILLCTL_STATE_DIR"] = old_state
                if old_local_git is None:
                    os.environ.pop("SKILLCTL_ALLOW_LOCAL_GIT_REPOS", None)
                else:
                    os.environ["SKILLCTL_ALLOW_LOCAL_GIT_REPOS"] = old_local_git

    def test_rejects_malicious_repo_url_in_check_updates_and_update(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=(os.name == "nt")) as tmp:
            base = Path(tmp)
            state_dir = base / "state"
            lib = base / "SkillLibrary"
            lib.mkdir()
            write_skill(lib / "target-skill", "target-skill", "Target skill", "# Body\n")

            local_repo = base / "local-repo"
            local_repo.mkdir()
            subprocess.run(["git", "-C", str(local_repo), "init", "-b", "main"], check=True, capture_output=True)

            bad_urls = [
                "ext::sh -c touch /tmp/pwned",
                "--upload-pack=touch /tmp/pwned",
                "--config=core.sshCommand=id",
                "http://github.com/example/repo.git",
                "ssh://git@github.com/example/repo.git",
                "file:///etc/passwd",
                "git::https://github.com/example/repo.git",
                "git@github.com:example/repo.git",
                "https://github.com/example/repo.git extra",
                "https://github.com/example/repo\n.git",
                "https://user:pass@github.com/example/repo.git",
                str(local_repo),  # Local paths must be rejected by default without explicit opt-in
            ]

            with mock.patch.dict(os.environ, {"SKILLCTL_STATE_DIR": str(state_dir)}, clear=False):
                os.environ.pop("SKILLCTL_ALLOW_LOCAL_GIT_REPOS", None)
                # Valid https:// URL passes validation
                ok_url, ok_err = skillctl.validate_git_repo_url("https://github.com/example/repo.git")
                self.assertIsNone(ok_err)
                self.assertEqual(ok_url, "https://github.com/example/repo.git")

                for bad_url in bad_urls:
                    with self.subTest(repo_url=bad_url):
                        v_url, v_err = skillctl.validate_git_repo_url(bad_url)
                        self.assertIsNone(v_url)
                        self.assertIsNotNone(v_err)

                        skillctl.sync_metadata_files(
                            lib,
                            overrides={
                                "target-skill": {
                                    "source_type": "github",
                                    "source": "example/repo",
                                    "repo_url": bad_url,
                                    "branch": "main",
                                    "commit_sha": "a" * 40,
                                }
                            },
                            take_backup=False,
                        )

                        with mock.patch.object(skillctl.subprocess, "run") as spy_run:
                            out_chk = io.StringIO()
                            with redirect_stdout(out_chk):
                                rc_chk = skillctl.main(["--root", str(lib), "check-updates", "--json"])
                            self.assertEqual(rc_chk, 1)
                            rep_chk = json.loads(out_chk.getvalue())
                            self.assertEqual(rep_chk["status"], "error")
                            self.assertEqual(rep_chk["error_count"], 1)
                            self.assertEqual(spy_run.call_count, 0)

                            err_upd = io.StringIO()
                            with redirect_stderr(err_upd):
                                rc_upd = skillctl.main(["--root", str(lib), "update", "target-skill"])
                            self.assertEqual(rc_upd, 1)
                            self.assertIn("unsafe repo_url", err_upd.getvalue())
                            self.assertEqual(spy_run.call_count, 0)

    def test_cmd_remove_refuses_library_root(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            state_dir = base / "state"
            lib = base / "SkillLibrary"
            lib.mkdir()
            # Place SKILL.md directly at library root (rel_dir == ".") plus a sibling skill
            write_skill(lib, "root-skill", "Dangerous root skill", "# Root\n")
            write_skill(lib / "safe-skill", "safe-skill", "Safe skill", "# Safe\n")

            with mock.patch.dict(os.environ, {"SKILLCTL_STATE_DIR": str(state_dir)}, clear=False):
                err_buf = io.StringIO()
                with redirect_stderr(err_buf):
                    rc = skillctl.main(["--root", str(lib), "remove", "root-skill"])
                self.assertEqual(rc, 1)
                self.assertIn("refusing to remove library root", err_buf.getvalue())
                self.assertTrue(lib.is_dir())
                self.assertTrue((lib / "safe-skill" / "SKILL.md").is_file())

                # Even matching by "." directly must be rejected
                err_dot = io.StringIO()
                with redirect_stderr(err_dot):
                    rc_dot = skillctl.main(["--root", str(lib), "remove", "."])
                self.assertEqual(rc_dot, 1)
                self.assertTrue(lib.is_dir())

    def test_backup_snapshot_and_restore_security_and_dry_run(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            state_dir = base / "state"
            lib = base / "SkillLibrary"
            lib.mkdir()
            write_skill(lib / "alpha", "alpha", "Alpha v1", "# Alpha v1\n")

            outside = base / "outside-secret.txt"
            outside.write_text("TOP SECRET", encoding="utf-8")

            with mock.patch.dict(os.environ, {"SKILLCTL_STATE_DIR": str(state_dir)}, clear=False):
                skillctl.sync_metadata_files(lib, take_backup=False)

                # 1. create_backup_snapshot rejects traversal, '.', absolute paths, and escaping symlinks
                for bad_rel in ["../outside-secret.txt", "alpha/../../outside-secret.txt", ".", "/etc/passwd", "a\\b"]:
                    with self.assertRaises(ValueError):
                        skillctl.create_backup_snapshot(lib, "bad", rel_paths=[bad_rel])

                # Escaping symlink inside skill directory must be rejected
                bad_skill = lib / "sym-escape"
                write_skill(bad_skill, "sym-escape", "Escape", "# Escape\n")
                os.symlink(outside, bad_skill / "leak.txt")
                with self.assertRaises(ValueError):
                    skillctl.create_backup_snapshot(lib, "bad-sym", rel_paths=["sym-escape"])
                shutil.rmtree(bad_skill)

                # 2. Valid snapshot -> mutate skill -> backups restore --dry-run (no mutation, no new backup)
                snap = skillctl.create_backup_snapshot(lib, "before-edit", rel_paths=["alpha"])
                broot = skillctl.state_backup_root(lib)
                snaps_before_dry = sorted(p.name for p in broot.iterdir() if p.is_dir())

                write_skill(lib / "alpha", "alpha", "Alpha v2", "# Alpha v2 MODIFIED\n")

                out_dry = io.StringIO()
                with redirect_stdout(out_dry):
                    rc_dry = skillctl.main(["--root", str(lib), "backups", "restore", snap.name, "--dry-run"])
                self.assertEqual(rc_dry, 0)
                self.assertIn("[dry-run] would restore snapshot:", out_dry.getvalue())
                self.assertIn("[dry-run] would restore dir: alpha", out_dry.getvalue())
                self.assertIn("Alpha v2 MODIFIED", (lib / "alpha" / "SKILL.md").read_text(encoding="utf-8"))
                snaps_after_dry = sorted(p.name for p in broot.iterdir() if p.is_dir())
                self.assertEqual(snaps_before_dry, snaps_after_dry)

                # 3. backups restore rejects malicious snapshot names with '..' or path separators
                for bad_snap in ["../escape", "sub/snap", "..", ".hidden"]:
                    err_s = io.StringIO()
                    with redirect_stderr(err_s):
                        rc_bad_snap = skillctl.main(["--root", str(lib), "backups", "restore", bad_snap])
                    self.assertEqual(rc_bad_snap, 1)

                # 4. backups restore rejects manifest with '../' or '.' item paths (fail closed)
                for bad_item_path in ["../outside-secret.txt", "."]:
                    evil_snap = broot / f"20260101T000000Z-evil-{abs(hash(bad_item_path)) % 10000}"
                    (evil_snap / "files").mkdir(parents=True, exist_ok=True)
                    (evil_snap / "manifest.json").write_text(
                        json.dumps(
                            {
                                "snapshot_id": evil_snap.name,
                                "operation": "evil",
                                "library_root": str(lib),
                                "created_at": "2026-01-01T00:00:00Z",
                                "items": [{"path": bad_item_path, "kind": "file"}],
                            }
                        ),
                        encoding="utf-8",
                    )
                    err_m = io.StringIO()
                    with redirect_stderr(err_m):
                        rc_bad_m = skillctl.main(["--root", str(lib), "backups", "restore", evil_snap.name])
                    self.assertEqual(rc_bad_m, 1)
                    self.assertIn("refusing restore", err_m.getvalue())
                    self.assertEqual(outside.read_text(encoding="utf-8"), "TOP SECRET")
                    shutil.rmtree(evil_snap)

                # 5. Actual restore takes a pre-restore backup first and restores Alpha v1
                out_res = io.StringIO()
                with redirect_stdout(out_res):
                    rc_res = skillctl.main(["--root", str(lib), "backups", "restore", snap.name])
                self.assertEqual(rc_res, 0)
                self.assertIn("pre-restore backup:", out_res.getvalue())
                self.assertIn("# Alpha v1", (lib / "alpha" / "SKILL.md").read_text(encoding="utf-8"))
                snaps_after_res = sorted(p.name for p in broot.iterdir() if p.is_dir())
                self.assertTrue(any("pre-restore" in name for name in snaps_after_res))

    def test_parse_github_source_blob_urls_and_security(self) -> None:
        valid_cases = [
            (
                "https://github.com/example-org/agent-skills/blob/main/skills/my-skill/SKILL.md",
                ("https://github.com/example-org/agent-skills.git", "main", "skills/my-skill", None),
            ),
            (
                "https://github.com/example-org/agent-skills/blob/main/skills/my-skill/skill.md",
                ("https://github.com/example-org/agent-skills.git", "main", "skills/my-skill", None),
            ),
            (
                "https://github.com/example-org/agent-skills/blob/main/skills/my-skill",
                ("https://github.com/example-org/agent-skills.git", "main", "skills/my-skill", None),
            ),
            (
                "https://github.com/example-org/agent-skills/blob/main/SKILL.md",
                ("https://github.com/example-org/agent-skills.git", "main", None, None),
            ),
            (
                "https://github.com/example-org/agent-skills/blob/release-1.0",
                ("https://github.com/example-org/agent-skills.git", "release-1.0", None, None),
            ),
            (
                "https://github.com/example-org/agent-skills/tree/main/skills/my-skill",
                ("https://github.com/example-org/agent-skills.git", "main", "skills/my-skill", None),
            ),
            (
                "example-org/agent-skills@my-skill",
                ("https://github.com/example-org/agent-skills.git", None, None, "my-skill"),
            ),
        ]
        for raw, expected in valid_cases:
            self.assertEqual(skillctl.parse_github_source(raw), expected, msg=raw)

        invalid_cases = [
            "https://github.com/org/repo/blob/main/skills/../secret/SKILL.md",
            "https://github.com/org/repo/blob/main/%2e%2e/secret/SKILL.md",
            "https://github.com/org/repo/tree/main/../../etc",
            "http://github.com/org/repo/blob/main/skills/my-skill/SKILL.md",
            "https://evil.example/org/repo/blob/main/skills/my-skill/SKILL.md",
            "file:///tmp/repo",
            "ssh://git@github.com/org/repo.git",
            "git@github.com:org/repo.git",
            "ext::sh -c id",
            "--upload-pack=evil",
            "org/repo/../escape",
        ]
        for bad in invalid_cases:
            with self.assertRaises(ValueError, msg=bad):
                skillctl.parse_github_source(bad)

    def test_migrate_preserves_github_git_provenance(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            state_dir = base / "state"
            lib = base / "SkillLibrary"
            src_root = base / "home" / ".claude" / "skills"
            src_root.mkdir(parents=True)

            # 1. Legitimate .git repo pointing to https://github.com/example-org/gh-skill.git
            gh_skill_dir = src_root / "gh-skill"
            write_skill(gh_skill_dir, "gh-skill", "GitHub cloned skill", "# GH Skill\n")
            subprocess.run(["git", "-C", str(gh_skill_dir), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(gh_skill_dir), "config", "user.name", "tester"], check=True)
            subprocess.run(["git", "-C", str(gh_skill_dir), "config", "user.email", "tester@example.com"], check=True)
            subprocess.run(
                ["git", "-C", str(gh_skill_dir), "remote", "add", "origin", "https://github.com/example-org/gh-skill"],
                check=True,
            )
            subprocess.run(["git", "-C", str(gh_skill_dir), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(gh_skill_dir), "commit", "-m", "initial"], check=True, capture_output=True)
            gh_sha = subprocess.run(
                ["git", "-C", str(gh_skill_dir), "rev-parse", "HEAD"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()

            # 2. .git repo with non-https / non-github origin MUST fall back safely to source_type='migrated'
            bad_origin_dir = src_root / "http-origin-skill"
            write_skill(bad_origin_dir, "http-origin-skill", "Insecure origin", "# Bad Origin\n")
            subprocess.run(["git", "-C", str(bad_origin_dir), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(bad_origin_dir), "config", "user.name", "tester"], check=True)
            subprocess.run(["git", "-C", str(bad_origin_dir), "config", "user.email", "tester@example.com"], check=True)
            subprocess.run(
                ["git", "-C", str(bad_origin_dir), "remote", "add", "origin", "http://github.com/example-org/insecure.git"],
                check=True,
            )
            subprocess.run(["git", "-C", str(bad_origin_dir), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(bad_origin_dir), "commit", "-m", "initial"], check=True, capture_output=True)

            with mock.patch.dict(os.environ, {"SKILLCTL_STATE_DIR": str(state_dir)}, clear=False):
                self.assertEqual(skillctl.main(["init", "--library", str(lib)]), 0)
                out_buf = io.StringIO()
                with redirect_stdout(out_buf):
                    rc = skillctl.main(
                        [
                            "--root",
                            str(lib),
                            "migrate",
                            "--apply",
                            "--source",
                            str(src_root),
                            "--json",
                        ]
                    )
                self.assertEqual(rc, 0, msg=out_buf.getvalue())
                lock = json.loads((lib / "skills.lock.json").read_text(encoding="utf-8"))

                gh_meta = lock["skills"]["gh-skill"]
                self.assertEqual(gh_meta["source_type"], "github")
                self.assertEqual(gh_meta["repo_url"], "https://github.com/example-org/gh-skill.git")
                self.assertEqual(gh_meta["branch"], "main")
                self.assertEqual(gh_meta["commit_sha"], gh_sha)
                self.assertFalse((lib / "gh-skill" / ".git").exists())

                bad_meta = lock["skills"]["http-origin-skill"]
                self.assertEqual(bad_meta["source_type"], "migrated")
                self.assertIsNone(bad_meta["repo_url"])
                self.assertIsNone(bad_meta["commit_sha"])
                self.assertEqual(skillctl.main(["--root", str(lib), "doctor", "--strict"]), 0)

    def test_update_check_state_and_schedule_updates_macos_and_linux(self) -> None:
        import datetime as dt
        import plistlib
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            state_dir = base / "state"
            lib = base / "SkillLibrary"
            fake_launch_agents = base / "LaunchAgents"
            lib.mkdir()
            write_skill(lib / "local-only", "local-only", "Local skill", "# Local\n")

            with mock.patch.dict(os.environ, {"SKILLCTL_STATE_DIR": str(state_dir)}, clear=False):
                skillctl.sync_metadata_files(lib, take_backup=False)

                # Before check-updates, library is due for update check.
                last_before, due_before = skillctl.get_library_update_check_status(lib)
                self.assertIsNone(last_before)
                self.assertTrue(due_before)

                # Run check-updates --json --output <report> -> records state & writes report atomically.
                report_out = state_dir / "weekly-updates-report.json"
                chk_buf = io.StringIO()
                with redirect_stdout(chk_buf):
                    rc_chk = skillctl.main(
                        ["--root", str(lib), "check-updates", "--json", "--output", str(report_out)]
                    )
                self.assertEqual(rc_chk, 0)
                self.assertTrue((state_dir / "update_check_state.json").is_file())
                self.assertTrue(report_out.is_file())
                report_saved = json.loads(report_out.read_text(encoding="utf-8"))
                self.assertTrue(report_saved["read_only"])

                last_after, due_after = skillctl.get_library_update_check_status(lib)
                self.assertIsNotNone(last_after)
                self.assertFalse(due_after)

                future_now = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=8)
                _, due_future = skillctl.get_library_update_check_status(lib, now=future_now)
                self.assertTrue(due_future)

                # macOS LaunchAgent lifecycle (--status -> --enable -> --status -> --disable)
                launchctl_calls: list[list[str]] = []

                def _fake_launchctl(cmd, *args, **kwargs):
                    launchctl_calls.append(list(cmd))
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

                with (
                    mock.patch.object(skillctl.sys, "platform", "darwin"),
                    mock.patch.object(skillctl, "_launch_agents_dir", return_value=fake_launch_agents),
                    mock.patch.object(skillctl.subprocess, "run", side_effect=_fake_launchctl),
                ):
                    st1_buf = io.StringIO()
                    with redirect_stdout(st1_buf):
                        self.assertEqual(
                            skillctl.main(["--root", str(lib), "schedule-updates", "--status", "--json"]),
                            0,
                        )
                    st1 = json.loads(st1_buf.getvalue())
                    self.assertEqual(st1["platform"], "darwin")
                    self.assertFalse(st1["enabled"])
                    self.assertTrue(st1["read_only"])
                    self.assertFalse(st1["auto_update"])
                    self.assertEqual(st1["last_update_check_at"], last_after)
                    self.assertFalse(st1["updates_check_due"])

                    en_buf = io.StringIO()
                    with redirect_stdout(en_buf):
                        self.assertEqual(
                            skillctl.main(
                                ["--root", str(lib), "schedule-updates", "--enable", "--weekday", "1", "--hour", "10", "--json"]
                            ),
                            0,
                        )
                    en = json.loads(en_buf.getvalue())
                    self.assertTrue(en["enabled"])
                    self.assertTrue(en["launchctl_loaded"])
                    plist_path = Path(en["plist_path"])
                    self.assertTrue(plist_path.is_file())
                    plist_obj = plistlib.loads(plist_path.read_bytes())
                    self.assertEqual(plist_obj["Label"], skillctl.LAUNCHD_UPDATES_LABEL)
                    self.assertFalse(plist_obj["RunAtLoad"])
                    self.assertIn("check-updates", plist_obj["ProgramArguments"])
                    self.assertIn("--json", plist_obj["ProgramArguments"])
                    self.assertIn(str(report_out), plist_obj["ProgramArguments"])
                    self.assertNotIn("update", plist_obj["ProgramArguments"])

                    dis_buf = io.StringIO()
                    with redirect_stdout(dis_buf):
                        self.assertEqual(
                            skillctl.main(["--root", str(lib), "schedule-updates", "--disable", "--json"]),
                            0,
                        )
                    dis = json.loads(dis_buf.getvalue())
                    self.assertFalse(dis["enabled"])
                    self.assertTrue(dis["removed"])
                    self.assertFalse(plist_path.exists())
                    self.assertTrue(any("bootstrap" in c for c in launchctl_calls))
                    self.assertTrue(any("bootout" in c for c in launchctl_calls))

                # Linux prints ready-to-use crontab line (read-only check-updates only)
                with mock.patch.object(skillctl.sys, "platform", "linux"):
                    lin_buf = io.StringIO()
                    with redirect_stdout(lin_buf):
                        self.assertEqual(
                            skillctl.main(["--root", str(lib), "schedule-updates", "--status", "--json"]),
                            0,
                        )
                    lin = json.loads(lin_buf.getvalue())
                    self.assertEqual(lin["platform"], "linux")
                    self.assertTrue(lin["read_only"])
                    self.assertFalse(lin["auto_update"])
                    self.assertIn("check-updates", lin["crontab_line"])
                    self.assertIn("weekly-updates-report.json", lin["crontab_line"])
                    self.assertNotIn(" update ", lin["crontab_line"])

    def test_repo_skill_layout_frontmatter_and_release_packaging(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        # Root SKILL.md removed; install skill lives under skills/install-skillrouter/
        self.assertFalse((repo_root / "SKILL.md").exists())

        install_skill_dir = repo_root / "skills" / "install-skillrouter"
        install_skill_md = install_skill_dir / "SKILL.md"
        rollback_ref = install_skill_dir / "references" / "rollback-and-recovery.md"
        weekly_ref = install_skill_dir / "references" / "weekly-maintenance.md"
        find_skill_dir = repo_root / "skills" / "find-skills"
        find_skill_md = find_skill_dir / "SKILL.md"

        self.assertTrue(install_skill_md.is_file())
        self.assertTrue(rollback_ref.is_file())
        self.assertTrue(weekly_ref.is_file())
        self.assertTrue(find_skill_md.is_file())

        # Example fixtures renamed to SKILL.md.example
        self.assertEqual(list((repo_root / "examples").rglob("SKILL.md")), [])
        self.assertTrue((repo_root / "examples" / "api-design" / "SKILL.md.example").is_file())
        self.assertTrue((repo_root / "examples" / "code-review" / "SKILL.md.example").is_file())

        # Frontmatter validation and folder-name match for both published skills
        install_text = install_skill_md.read_text(encoding="utf-8")
        ok_inst, fm_inst = skillctl.parse_frontmatter(install_text)
        self.assertTrue(ok_inst, msg=str(fm_inst))
        self.assertEqual(fm_inst.get("name"), install_skill_dir.name)
        self.assertEqual(fm_inst.get("license"), "MIT")
        self.assertIn("Python 3.10+", fm_inst.get("compatibility", ""))
        self.assertIn("macOS", fm_inst.get("compatibility", ""))
        self.assertIn("Linux", fm_inst.get("compatibility", ""))
        desc_lower = fm_inst.get("description", "").lower()
        for kw in ("too many skills", "skill library", "token overhead"):
            self.assertIn(kw, desc_lower)
        self.assertIn("author: tqagxtqagx-sys", install_text)
        self.assertIn('version: "0.7.2"', install_text)
        # Safe pinned release flow, 5 concise stages, calm wording (zero scanner false-alarm patterns)
        self.assertIn("releases/download/${RELEASE_TAG}", install_text)
        self.assertIn('RELEASE_TAG="v0.7.2"', install_text)
        self.assertIn("checksums.txt", install_text)
        self.assertIn("doctor --strict", install_text)
        self.assertIn("## Failure & Rollback", install_text)
        self.assertIn("references/rollback-and-recovery.md", install_text)
        self.assertIn("references/weekly-maintenance.md", install_text)
        for stage in ("## Stage 1:", "## Stage 2:", "## Stage 3:", "## Stage 4:", "## Stage 5:"):
            self.assertIn(stage, install_text)
        for forbidden in (
            "chmod +x",
            "rm -rf",
            "STOP",
            "Non-Negotiable",
            "~/.local",
            "~/.claude",
            "~/.codex",
            "benchmarks/run_eval",
            "from run_eval import",
            "## Stage 6:",
            "## Step 6:",
        ):
            self.assertNotIn(forbidden, install_text)
        # Ensure no single line combines download/fetch + run wording (avoids scanner false positives)
        for line in install_text.splitlines():
            low = line.lower()
            self.assertFalse(
                ("download" in low and "run" in low),
                msg=f"avoid combining download+run on one line: {line!r}",
            )
        self.assertIn("sha256sum -c", install_text)
        self.assertIn("shasum -a 256 -c", install_text)
        rollback_text = rollback_ref.read_text(encoding="utf-8")
        self.assertNotIn("chmod +x", rollback_text)
        self.assertNotIn("rm -rf", rollback_text)

        find_text = find_skill_md.read_text(encoding="utf-8")
        ok_find, fm_find = skillctl.parse_frontmatter(find_text)
        self.assertTrue(ok_find, msg=str(fm_find))
        self.assertEqual(fm_find.get("name"), find_skill_dir.name)
        self.assertEqual(fm_find.get("license"), "MIT")
        self.assertIn("SkillRouter MCP server", fm_find.get("compatibility", ""))
        self.assertIn('version: "0.7.2"', find_text)
        self.assertIn("Skip simple tasks first", find_text)
        self.assertIn("requires a configured **SkillRouter MCP server**", find_text)
        self.assertIn("install_skill", find_text)
        self.assertLessEqual(len(find_text.splitlines()), 40)

        # Installing both repo skills into a fresh library must pass strict doctor (checks frontmatter + links)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            state_dir = base / "state"
            old_state = os.environ.get("SKILLCTL_STATE_DIR")
            os.environ["SKILLCTL_STATE_DIR"] = str(state_dir)
            try:
                lib = base / "SkillLib"
                self.assertEqual(skillctl.main(["init", "--library", str(lib)]), 0)
                self.assertEqual(
                    skillctl.main(["--root", str(lib), "add", str(repo_root / "skills"), "--all"]),
                    0,
                )
                self.assertEqual(skillctl.main(["--root", str(lib), "doctor", "--strict"]), 0)
            finally:
                if old_state is None:
                    os.environ.pop("SKILLCTL_STATE_DIR", None)
                else:
                    os.environ["SKILLCTL_STATE_DIR"] = old_state

        # README, release workflow, and Dockerfile alignment
        readme_text = (repo_root / "README.md").read_text(encoding="utf-8")
        self.assertIn("skills/install-skillrouter", readme_text)
        self.assertIn("npx skills add tqagxtqagx-sys/skillrouter --skill install-skillrouter", readme_text)
        self.assertIn("mhingston/skillrouter", readme_text)

        release_text = (repo_root / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
        self.assertIn("cp install.sh dist/install.sh", release_text)
        self.assertIn("sha256sum install.sh skillrouter_* > checksums.txt", release_text)

        dockerfile_text = (repo_root / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("SKILL.md.example", dockerfile_text)

    def test_unified_pull_agents_local_script_warnings_and_keep_originals(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            state_dir = base / "state"
            lib = base / "MyCustomLibrary"
            agent_a = base / "agent-a"
            agent_b = base / "agent-b"
            local_src = base / "incoming" / "local-tool"

            # Skill with executable script (extension + shebang + chmod)
            write_skill(agent_a / "scripted-a", "scripted-a", "Agent A skill with scripts", "# Alpha")
            (agent_a / "scripted-a" / "scripts").mkdir()
            sh_path = agent_a / "scripted-a" / "scripts" / "setup.sh"
            sh_path.write_text("#!/usr/bin/env sh\necho hi\n", encoding="utf-8")
            sh_path.chmod(0o755)
            shebang_only = agent_a / "scripted-a" / "scripts" / "runner"
            shebang_only.write_text("#!/usr/bin/env python3\nprint('ok')\n", encoding="utf-8")

            # Identical skill in agent_b and conflict skill
            write_skill(agent_b / "clean-b", "clean-b", "Clean skill without scripts", "# Beta")
            write_skill(agent_a / "shared-conflict", "shared-conflict", "Conflict v1", "# Conflict v1")
            write_skill(agent_b / "shared-conflict", "shared-conflict", "Conflict v2", "# Conflict v2")

            # Protected .system skill
            write_skill(agent_a / ".system" / "builtin-sys", "builtin-sys", "System", "# Sys")

            # Local candidate skill with Python script
            write_skill(local_src, "local-tool", "Local skill", "# Local Body")
            (local_src / "references").mkdir()
            (local_src / "references" / "notes.md").write_text("notes\n", encoding="utf-8")
            (local_src / "helper.py").write_text("print('helper')\n", encoding="utf-8")
            orig_local_sha = skillctl.compute_dir_sha256(local_src)

            old_state = os.environ.get("SKILLCTL_STATE_DIR")
            os.environ["SKILLCTL_STATE_DIR"] = str(state_dir)
            try:
                # 1. Dry-run pull from agents into a brand-new custom folder (does not exist yet)
                dry_buf = io.StringIO()
                with redirect_stdout(dry_buf):
                    rc = skillctl.main(
                        [
                            "pull",
                            "agents",
                            "--library",
                            str(lib),
                            "--source",
                            str(agent_a),
                            "--source",
                            str(agent_b),
                            "--json",
                        ]
                    )
                self.assertEqual(rc, 0)
                dry_rep = json.loads(dry_buf.getvalue())
                self.assertTrue(dry_rep["dry_run"])
                self.assertFalse(dry_rep["originals_modified"])
                self.assertEqual(dry_rep["source_kind"], "agents")
                self.assertFalse(lib.exists())
                by_name = {x["name"]: x for x in dry_rep["installed"]}
                self.assertEqual(sorted(by_name.keys()), ["clean-b", "scripted-a"])
                self.assertIn("scripts/setup.sh", by_name["scripted-a"]["executable_scripts"])
                self.assertIn("scripts/runner", by_name["scripted-a"]["executable_scripts"])
                self.assertIn("executable script", by_name["scripted-a"]["warning"])
                self.assertNotIn("warning", by_name["clean-b"])
                self.assertEqual([s["name"] for s in dry_rep["skipped"]], ["shared-conflict"])

                # 2. Apply pull from agents with --on-conflict rename -> copies unique + renamed conflict, keeps ALL originals
                app_buf = io.StringIO()
                with redirect_stdout(app_buf):
                    rc = skillctl.main(
                        [
                            "pull",
                            "agents",
                            "--library",
                            str(lib),
                            "--source",
                            str(agent_a),
                            "--source",
                            str(agent_b),
                            "--on-conflict",
                            "rename",
                            "--apply",
                            "--json",
                        ]
                    )
                self.assertEqual(rc, 0)
                app_rep = json.loads(app_buf.getvalue())
                self.assertEqual(app_rep["status"], "ok")
                self.assertFalse(app_rep["dry_run"])
                self.assertTrue((lib / "scripted-a" / "SKILL.md").is_file())
                self.assertTrue((lib / "clean-b" / "SKILL.md").is_file())
                # All originals remain completely intact
                self.assertTrue((agent_a / "scripted-a" / "SKILL.md").is_file())
                self.assertTrue((agent_b / "clean-b" / "SKILL.md").is_file())
                self.assertTrue((agent_a / "shared-conflict" / "SKILL.md").is_file())
                self.assertTrue((agent_b / "shared-conflict" / "SKILL.md").is_file())
                self.assertFalse((lib / "builtin-sys").exists())

                # 3. Re-running migrate --apply --keep-originals keeps identical duplicates in agent folders untouched
                mig_buf = io.StringIO()
                with redirect_stdout(mig_buf):
                    rc = skillctl.main(
                        [
                            "migrate",
                            "--library",
                            str(lib),
                            "--source",
                            str(agent_a),
                            "--source",
                            str(agent_b),
                            "--keep-originals",
                            "--apply",
                            "--json",
                        ]
                    )
                self.assertEqual(rc, 0)
                mig_rep = json.loads(mig_buf.getvalue())
                self.assertTrue(mig_rep["keep_originals"])
                self.assertEqual(mig_rep["actions_taken"]["archived_and_removed"], [])
                self.assertTrue((agent_a / "scripted-a" / "SKILL.md").is_file())
                self.assertTrue((agent_b / "clean-b" / "SKILL.md").is_file())

                # 4. Pull local SKILL.md with custom --name (dry-run then apply) -> original unchanged
                loc_dry = io.StringIO()
                with redirect_stdout(loc_dry):
                    rc = skillctl.main(
                        [
                            "pull",
                            str(local_src / "SKILL.md"),
                            "--library",
                            str(lib),
                            "--name",
                            "my-local-tool",
                            "--json",
                        ]
                    )
                self.assertEqual(rc, 0)
                ld = json.loads(loc_dry.getvalue())
                self.assertTrue(ld["dry_run"])
                self.assertEqual(ld["installed"][0]["name"], "my-local-tool")
                self.assertIn("helper.py", ld["installed"][0]["executable_scripts"])
                self.assertIn("references/notes.md", ld["installed"][0]["files"])

                loc_app = io.StringIO()
                with redirect_stdout(loc_app):
                    rc = skillctl.main(
                        [
                            "pull",
                            str(local_src / "SKILL.md"),
                            "--library",
                            str(lib),
                            "--name",
                            "my-local-tool",
                            "--apply",
                            "--json",
                        ]
                    )
                self.assertEqual(rc, 0)
                self.assertTrue((lib / "my-local-tool" / "SKILL.md").is_file())
                self.assertEqual(skillctl.compute_dir_sha256(local_src), orig_local_sha)

                # 5. Library initialized solely via pull passes strict doctor
                self.assertEqual(skillctl.main(["--root", str(lib), "doctor", "--strict"]), 0)
            finally:
                if old_state is None:
                    os.environ.pop("SKILLCTL_STATE_DIR", None)
                else:
                    os.environ["SKILLCTL_STATE_DIR"] = old_state

    def test_empty_folder_install_and_setup_without_repo_or_go(self) -> None:
        """End-to-end test running verified install.sh + skillctl pull + doctor --strict from an empty cwd."""
        if os.name == "nt":
            self.skipTest("install.sh tests run on POSIX; Windows uses install.ps1")
        import hashlib
        import http.server
        import socketserver
        import threading

        repo_root = Path(__file__).resolve().parents[2]
        sys_uname = os.uname().sysname if hasattr(os, "uname") else "Linux"
        os_name = "darwin" if sys_uname == "Darwin" else "linux"
        raw_arch = os.uname().machine if hasattr(os, "uname") else "x86_64"
        arch_name = "arm64" if raw_arch in ("arm64", "aarch64") else "amd64"
        asset_name = f"skillrouter_{os_name}_{arch_name}.tar.gz"
        release_tag = "v0.7.2"

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            empty_cwd = base / "empty-workdir"
            empty_cwd.mkdir()
            empty_lib = base / "EmptyLibrary"
            empty_lib.mkdir()
            bin_dir = base / "bin"
            state_dir = base / "state"
            serve_root = base / "server"
            rel_dir = serve_root / "releases" / "download" / release_tag
            rel_dir.mkdir(parents=True)

            # Package a release archive with a stub skillrouter binary + built skillctl.pyz zipapp
            stage = base / "stage"
            stage.mkdir()
            stub_bin = stage / "skillrouter"
            stub_bin.write_text("#!/usr/bin/env sh\nif [ \"$1\" = \"--version\" ]; then echo 0.7.2; fi\n", encoding="utf-8")
            stub_bin.chmod(0o755)
            subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(repo_root / "tools" / "build_skillctl_zipapp.py"),
                    "--pkg-dir",
                    str(repo_root / "tools" / "skillctl_pkg"),
                    "--output",
                    str(stage / "skillctl.pyz"),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            shutil.copy2(repo_root / "LICENSE", stage / "LICENSE")
            shutil.copy2(repo_root / "README.md", stage / "README.md")

            archive_path = rel_dir / asset_name
            with tarfile.open(archive_path, "w:gz") as tf:
                for fname in ("skillrouter", "skillctl.pyz", "LICENSE", "README.md"):
                    tf.add(stage / fname, arcname=fname)

            shutil.copy2(repo_root / "install.sh", rel_dir / "install.sh")
            install_sha = hashlib.sha256((rel_dir / "install.sh").read_bytes()).hexdigest()
            archive_sha = hashlib.sha256(archive_path.read_bytes()).hexdigest()
            (rel_dir / "checksums.txt").write_text(
                f"{install_sha}  install.sh\n{archive_sha}  {asset_name}\n",
                encoding="utf-8",
            )

            # Prepare one incoming local skill with a script to pull into empty_lib
            cand_skill = base / "sample-skill"
            write_skill(cand_skill, "sample-skill", "Empty folder install test skill", "# Sample")
            (cand_skill / "run.sh").write_text("#!/usr/bin/env sh\necho ok\n", encoding="utf-8")

            # Serve release assets over loopback HTTP
            class QuietHandler(http.server.SimpleHTTPRequestHandler):
                def __init__(self, *a: Any, **kw: Any) -> None:
                    super().__init__(*a, directory=str(serve_root), **kw)

                def log_message(self, fmt: str, *args: Any) -> None:
                    pass

            httpd = socketserver.TCPServer(("127.0.0.1", 0), QuietHandler)
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                base_url = f"http://127.0.0.1:{port}/releases"
                dl_tmp = base / "dl-tmp"
                dl_tmp.mkdir()
                # Download & verify install.sh from pinned release exactly as Stage 2 documents (from empty_cwd)
                verify_cmd = (
                    f'curl -fsSL -o "{dl_tmp}/install.sh" "{base_url}/download/{release_tag}/install.sh" '
                    f'&& curl -fsSL -o "{dl_tmp}/checksums.txt" "{base_url}/download/{release_tag}/checksums.txt"'
                )
                subprocess.run(["sh", "-c", verify_cmd], cwd=str(empty_cwd), check=True)
                actual_sha = hashlib.sha256((dl_tmp / "install.sh").read_bytes()).hexdigest()
                self.assertEqual(actual_sha, install_sha)

                # Run verified install.sh from empty_cwd with Go intentionally unavailable in env
                env = os.environ.copy()
                env["SKILLROUTER_RELEASE_BASE_URL"] = base_url
                env["SKILLROUTER_OS"] = os_name
                env["SKILLROUTER_ARCH"] = arch_name
                env["SKILLCTL_STATE_DIR"] = str(state_dir)
                res = subprocess.run(
                    ["sh", str(dl_tmp / "install.sh"), "--version", release_tag, "--bin-dir", str(bin_dir)],
                    cwd=str(empty_cwd),
                    env=env,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(res.returncode, 0, msg=f"stdout={res.stdout}\nstderr={res.stderr}")
                self.assertIn("version 0.7.2", res.stdout)

                # Clean up downloaded installer temp dir using rm -f + rmdir (no rm -rf)
                (dl_tmp / "install.sh").unlink()
                (dl_tmp / "checksums.txt").unlink()
                dl_tmp.rmdir()
                self.assertFalse(dl_tmp.exists())

                installed_skillctl = bin_dir / "skillctl"
                self.assertTrue(installed_skillctl.is_file())

                # Pull skill into empty_lib (dry-run preview then apply) and run doctor --strict from empty_cwd
                dry = subprocess.run(
                    [sys.executable, "-B", str(installed_skillctl), "pull", str(cand_skill), "--library", str(empty_lib), "--json"],
                    cwd=str(empty_cwd),
                    env=env,
                    capture_output=True,
                    text=True,
                    check=True,
                )
                dry_data = json.loads(dry.stdout)
                self.assertTrue(dry_data["dry_run"])
                self.assertEqual(list(empty_lib.iterdir()), [])
                self.assertIn("run.sh", dry_data["installed"][0]["executable_scripts"])

                app = subprocess.run(
                    [sys.executable, "-B", str(installed_skillctl), "pull", str(cand_skill), "--library", str(empty_lib), "--apply", "--json"],
                    cwd=str(empty_cwd),
                    env=env,
                    capture_output=True,
                    text=True,
                    check=True,
                )
                app_data = json.loads(app.stdout)
                self.assertEqual(app_data["status"], "ok")

                doc = subprocess.run(
                    [sys.executable, "-B", str(installed_skillctl), "--root", str(empty_lib), "doctor", "--strict"],
                    cwd=str(empty_cwd),
                    env=env,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(doc.returncode, 0, msg=f"stdout={doc.stdout}\nstderr={doc.stderr}")
                self.assertIn("SkillLibrary Doctor [OK]", doc.stdout)
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_remove_json_dry_run_backup_and_system_symlink_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            state_dir = base / "state"
            lib = base / "Lib"
            old_state = os.environ.get("SKILLCTL_STATE_DIR")
            os.environ["SKILLCTL_STATE_DIR"] = str(state_dir)
            try:
                self.assertEqual(skillctl.main(["init", "--library", str(lib)]), 0)
                write_skill(lib / "demo-rm", "demo-rm", "Removable skill", "# Demo")
                (lib / "demo-rm" / "extra.md").write_text("extra\n", encoding="utf-8")
                self.assertEqual(skillctl.main(["--root", str(lib), "sync-all"]), 0)

                # Dry-run JSON returns preview files and removes nothing
                dry_buf = io.StringIO()
                with redirect_stdout(dry_buf):
                    rc = skillctl.main(["--root", str(lib), "remove", "demo-rm", "--dry-run", "--json"])
                self.assertEqual(rc, 0)
                dry_rep = json.loads(dry_buf.getvalue())
                self.assertEqual(dry_rep["status"], "dry-run")
                self.assertTrue(dry_rep["dry_run"])
                self.assertEqual(dry_rep["file_count"], 2)
                self.assertIn("SKILL.md", dry_rep["files"])
                self.assertTrue((lib / "demo-rm" / "SKILL.md").is_file())

                # Apply JSON creates backup, deletes skill, syncs metadata, passes doctor --strict
                app_buf = io.StringIO()
                with redirect_stdout(app_buf):
                    rc = skillctl.main(["--root", str(lib), "remove", "demo-rm", "--json"])
                self.assertEqual(rc, 0)
                app_rep = json.loads(app_buf.getvalue())
                self.assertEqual(app_rep["status"], "ok")
                self.assertFalse(app_rep["dry_run"])
                backup_dir = Path(app_rep["backup_path"])
                self.assertTrue((backup_dir / "files" / "demo-rm" / "SKILL.md").is_file())
                self.assertFalse((lib / "demo-rm").exists())
                self.assertEqual(skillctl.main(["--root", str(lib), "doctor", "--strict"]), 0)

                # Protected .system path helper blocks system and traversal segments
                self.assertTrue(skillctl._has_protected_rel_segment(".system/core"))
                self.assertTrue(skillctl._has_protected_rel_segment("_system/core"))
                self.assertTrue(skillctl._has_protected_rel_segment("../escape"))
                self.assertFalse(skillctl._has_protected_rel_segment("normal-skill"))
                self.assertFalse(skillctl._has_protected_rel_segment("_plugins/acme/tool"))
            finally:
                if old_state is None:
                    os.environ.pop("SKILLCTL_STATE_DIR", None)
                else:
                    os.environ["SKILLCTL_STATE_DIR"] = old_state


if __name__ == "__main__":
    unittest.main()
