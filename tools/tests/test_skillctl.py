import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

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
        with tempfile.TemporaryDirectory() as tmp:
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

            self.assertEqual(skillctl.main(["--root", str(lib), "update", "--all"]), 0)
            installed_txt = (lib / "my-git-skill" / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn("# v2 updated", installed_txt)
            lock = json.loads((lib / "skills.lock.json").read_text(encoding="utf-8"))
            self.assertEqual(lock["skills"]["my-git-skill"]["commit_sha"], sha2)
            self.assertEqual(skillctl.main(["--root", str(lib), "doctor", "--strict"]), 0)

    def test_broken_symlinks_and_corrupt_skill_diagnostics(self) -> None:
        import io
        from contextlib import redirect_stdout, redirect_stderr

        with tempfile.TemporaryDirectory() as tmp:
            lib = Path(tmp) / "SkillLibrary"
            lib.mkdir()

            # 1. Healthy skill + broken resource symlink + broken dir symlink
            write_skill(lib / "good-skill", "good-skill", "Valid skill")
            (lib / "good-skill" / "dangling-ref.md").symlink_to(lib / "does-not-exist.md")
            (lib / "dangling-dir").symlink_to(lib / "missing-folder")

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

                # Bundled examples/ install cleanly and pass strict doctor
                examples_dir = Path(__file__).resolve().parents[2] / "examples"
                if examples_dir.is_dir():
                    self.assertEqual(
                        skillctl.main(["--root", str(lib), "add", str(examples_dir), "--all"]),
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
        repo_root = Path(__file__).resolve().parents[2]
        installer = repo_root / "install.sh"
        if not installer.is_file():
            self.skipTest("install.sh not present")

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            rel_dir = base / "releases" / "latest" / "download"
            rel_dir.mkdir(parents=True)

            # Create a mock prebuilt binary inside skillrouter_linux_amd64.tar.gz
            stage = base / "stage"
            stage.mkdir()
            fake_bin = stage / "skillrouter"
            fake_bin.write_text("#!/usr/bin/env sh\necho 0.3.0\n", encoding="utf-8")
            fake_bin.chmod(0o755)

            asset_name = "skillrouter_linux_amd64.tar.gz"
            asset_path = rel_dir / asset_name
            with tarfile.open(asset_path, "w:gz") as tf:
                tf.add(fake_bin, arcname="skillrouter")

            good_sha = skillctl.compute_file_sha256(asset_path)
            sums_path = rel_dir / "checksums.txt"
            sums_path.write_text(f"{good_sha}  {asset_name}\n", encoding="utf-8")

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
            self.assertIn("Installed prebuilt SkillRouter", res_ok.stdout)
            self.assertIn("version 0.3.0", res_ok.stdout)

            # Tamper with checksums.txt -> installer MUST abort and NOT install binary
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


if __name__ == "__main__":
    unittest.main()
