"""Command-line argument parser and top-level CLI entrypoint for skillctl."""

from __future__ import annotations

import argparse
import sys

from .constants import get_default_library_root
from .connect import cmd_connect
from .installer import (
    cmd_add,
    cmd_remove,
    cmd_update,
)
from .updates import (
    cmd_check_updates,
    cmd_schedule_updates,
)
from .maintenance import (
    cmd_approve_file,
    cmd_backup_config,
    cmd_backups,
    cmd_clean,
    cmd_doctor,
    cmd_init,
    cmd_list,
    cmd_sync_all,
    cmd_sync_inventory,
    cmd_sync_lock,
    cmd_sync_routing,
)
from .migrate import (
    cmd_migrate,
    cmd_pull,
)

def build_parser() -> argparse.ArgumentParser:
    default_root = str(get_default_library_root())
    parser = argparse.ArgumentParser(
        prog="skillctl",
        description="Unified SkillLibrary lifecycle, migration, lockfile, inventory, routing, backup, and health CLI.",
    )
    parser.add_argument(
        "--root",
        default=default_root,
        help="SkillLibrary root path (default: $SKILL_LIBRARY_ROOT or ~/SkillLibrary)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # init
    p_init = sub.add_parser("init", help="Initialize a clean SkillLibrary structure (INVENTORY.md, ROUTING.md, skills.lock.json, .gitignore)")
    p_init.add_argument("--library", help="Target SkillLibrary directory path (overrides --root)")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing .gitignore with default template")
    p_init.add_argument("--json", action="store_true", help="Output JSON summary")
    p_init.set_defaults(func=cmd_init)

    # migrate
    p_mig = sub.add_parser(
        "migrate",
        help="Safely migrate skills from native harness directories into SkillLibrary (always skips .system)",
    )
    p_mig.add_argument("--library", help="Target SkillLibrary directory path (overrides --root)")
    mig_mode = p_mig.add_mutually_exclusive_group()
    mig_mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview migration plan without modifying any files (default when neither flag is passed)",
    )
    mig_mode.add_argument(
        "--apply",
        action="store_true",
        help="Execute migration: copy unique skills, archive & remove identical duplicates, protect conflicts",
    )
    p_mig.add_argument(
        "--source",
        action="append",
        default=[],
        help="Custom legacy skills directory to scan (repeatable; defaults to common native harness dirs)",
    )
    p_mig.add_argument(
        "--on-conflict",
        choices=["skip", "keep-both", "ask"],
        default="skip",
        help="How to handle same-name skills with different content (default: skip; never auto-deletes)",
    )
    mig_orig = p_mig.add_mutually_exclusive_group()
    mig_orig.add_argument(
        "--prune-migrated",
        action="store_true",
        help="Also archive (.tar.gz) and remove legacy source copies of newly migrated unique skills after SHA-256 verification",
    )
    mig_orig.add_argument(
        "--keep-originals",
        action="store_true",
        help="Copy-only mode: keep all original files in native agent folders untouched (including identical duplicates)",
    )
    p_mig.add_argument(
        "--archive-dir",
        help="Directory for compressed .tar.gz safety archives (default: $SKILLCTL_STATE_DIR/archives)",
    )
    p_mig.add_argument(
        "--include-bootstrap",
        action="store_true",
        help="Include 'find-skills' bootstrap skill in migration scan",
    )
    p_mig.add_argument(
        "--allow-large-files",
        action="store_true",
        help="Allow migrating skills containing files larger than 25 MB",
    )
    p_mig.add_argument("--json", action="store_true", help="Output JSON report")
    p_mig.set_defaults(func=cmd_migrate)

    # pull (unified copy-only flow across agent folders, GitHub URLs, and local folders)
    p_pull = sub.add_parser(
        "pull",
        help="Unified non-destructive skill pull from agent folders, GitHub repo/tree/blob URLs, or local folders (dry-run by default)",
    )
    p_pull.add_argument(
        "target",
        nargs="?",
        default=None,
        help="Source to pull from: 'agents' (or omit) for native agent folders, GitHub URL/shorthand, or local skill directory/SKILL.md",
    )
    p_pull.add_argument("--library", help="Target SkillLibrary directory path (smart default: $SKILL_LIBRARY_ROOT or ~/SkillLibrary)")
    p_pull.add_argument("--root", dest="pull_root", default=None, help="Alias for --library")
    pull_mode = p_pull.add_mutually_exclusive_group()
    pull_mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview skill names, files, and executable script warnings without modifying any files (default)",
    )
    pull_mode.add_argument(
        "--apply",
        action="store_true",
        help="Copy validated skills into the library and sync metadata (never modifies or deletes originals)",
    )
    p_pull.add_argument("--name", help="Optional custom skill name when pulling a single GitHub/local skill")
    p_pull.add_argument("--skill", action="append", default=[], help="Specific skill name(s) to pull from a multi-skill source")
    p_pull.add_argument("--all", action="store_true", help="Pull all skills found in a multi-skill GitHub/local source")
    p_pull.add_argument(
        "--source",
        action="append",
        default=[],
        help="Custom native agent directory to scan when pulling from agents (repeatable)",
    )
    p_pull.add_argument(
        "--on-conflict",
        choices=["skip", "rename"],
        default="skip",
        help="Conflict policy when a skill already exists: skip (default) or rename (disambiguated copy)",
    )
    p_pull.add_argument("--include-bootstrap", action="store_true", help="Include 'find-skills' bootstrap skill when pulling from agents")
    p_pull.add_argument("--allow-large-files", action="store_true", help="Allow pulling files larger than 25 MB")
    p_pull.add_argument("--json", action="store_true", help="Output JSON report")
    p_pull.set_defaults(func=cmd_pull)

    # backup-config
    p_bcfg = sub.add_parser("backup-config", help="Save a timestamped backup of an agent MCP configuration file")
    p_bcfg.add_argument("config_path", help="Path to the external agent MCP configuration file")
    p_bcfg.add_argument("--json", action="store_true", help="Output JSON")
    p_bcfg.set_defaults(func=cmd_backup_config)

    # connect
    p_conn = sub.add_parser(
        "connect",
        help="Automatically configure installed AI agent MCP clients with automatic timestamped backups",
    )
    p_conn.add_argument(
        "--client",
        choices=["auto", "claude", "codex", "cursor", "gemini", "antigravity"],
        default="auto",
        help="Target agent client (default: auto — detects only installed clients)",
    )
    conn_mode = p_conn.add_mutually_exclusive_group()
    conn_mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview MCP configuration changes without modifying any files (default)",
    )
    conn_mode.add_argument(
        "--apply",
        action="store_true",
        help="Back up existing configs via backup-config and write skillrouter MCP entries safely",
    )
    p_conn.add_argument(
        "--binary",
        help="Path to the skillrouter binary (default: ~/.local/bin/skillrouter or PATH)",
    )
    p_conn.add_argument(
        "--root",
        dest="connect_root",
        default=None,
        help="SkillLibrary root path (overrides top-level --root)",
    )
    p_conn.add_argument(
        "--library",
        default=None,
        help="Alias for --root (SkillLibrary directory path)",
    )
    p_conn.add_argument(
        "--server-name",
        default="skillrouter",
        help="MCP server key name (default: skillrouter)",
    )
    p_conn.add_argument(
        "--auto-ingest",
        action="store_true",
        default=False,
        help="Enable optional --auto-ingest flag in MCP server args (default: false; omitting removes it on update)",
    )
    p_conn.add_argument("--json", action="store_true", help="Output JSON report")
    p_conn.set_defaults(func=cmd_connect)

    # add
    p_add = sub.add_parser("add", help="Install skills from GitHub or local folders into SkillLibrary")
    p_add.add_argument("source", help="Local directory path or GitHub repo (owner/repo, owner/repo@skill, or URL)")
    p_add.add_argument("--skill", action="append", default=[], help="Specific skill name(s) to install")
    p_add.add_argument("--all", action="store_true", help="Install all skills found in a multi-skill source")
    p_add.add_argument("--name", help="Override destination folder name (single skill only)")
    p_add.add_argument("--rewrite-name", action="store_true", help="Rewrite SKILL.md frontmatter name to match --name")
    p_add.add_argument(
        "--on-conflict",
        choices=["fail", "skip", "rename"],
        default="fail",
        help="Conflict policy when target skill already exists (default: fail)",
    )
    p_add.add_argument("--force", action="store_true", help="Overwrite if destination folder already exists")
    p_add.add_argument("--allow-collision", action="store_true", help="Allow duplicate frontmatter name")
    p_add.add_argument("--allow-large-files", action="store_true", help="Allow installing files larger than 25 MB")
    p_add.add_argument("--list", action="store_true", help="List available skills in source without installing")
    p_add.add_argument("--dry-run", action="store_true", help="Validate without writing files")
    p_add.add_argument("--json", action="store_true", help="Output JSON summary")
    p_add.set_defaults(func=cmd_add)

    # check-updates
    p_chk = sub.add_parser(
        "check-updates",
        help="Read-only check for upstream updates to GitHub-tracked skills in skills.lock.json",
    )
    p_chk.add_argument(
        "names",
        nargs="*",
        help="Optional skill name(s) to check (default: all GitHub-tracked skills)",
    )
    p_chk.add_argument(
        "--root",
        dest="check_root",
        default=None,
        help="SkillLibrary root path (overrides top-level --root)",
    )
    p_chk.add_argument(
        "--output",
        default=None,
        help="Optional file path to write the JSON report atomically (read-only check)",
    )
    p_chk.add_argument("--json", action="store_true", help="Output JSON report")
    p_chk.set_defaults(func=cmd_check_updates)

    # schedule-updates
    p_sched = sub.add_parser(
        "schedule-updates",
        help="Optional read-only weekly check-updates scheduler (macOS LaunchAgent or Linux crontab snippet; never runs update)",
    )
    sched_mode = p_sched.add_mutually_exclusive_group()
    sched_mode.add_argument(
        "--status",
        action="store_true",
        help="Show weekly update check schedule status (default)",
    )
    sched_mode.add_argument(
        "--enable",
        action="store_true",
        help="Enable weekly read-only check-updates schedule (macOS LaunchAgent; prints crontab on Linux)",
    )
    sched_mode.add_argument(
        "--disable",
        action="store_true",
        help="Disable weekly read-only check-updates schedule",
    )
    p_sched.add_argument(
        "--root",
        dest="schedule_root",
        default=None,
        help="SkillLibrary root path (overrides top-level --root)",
    )
    p_sched.add_argument(
        "--weekday",
        type=int,
        choices=range(0, 7),
        default=1,
        help="Day of week 0=Sun..6=Sat (default: 1 = Monday)",
    )
    p_sched.add_argument(
        "--hour",
        type=int,
        choices=range(0, 24),
        default=9,
        help="Hour of day 0-23 (default: 9)",
    )
    p_sched.add_argument(
        "--minute",
        type=int,
        choices=range(0, 60),
        default=0,
        help="Minute of hour 0-59 (default: 0)",
    )
    p_sched.add_argument("--json", action="store_true", help="Output JSON report")
    p_sched.set_defaults(func=cmd_schedule_updates)

    # update
    p_upd = sub.add_parser("update", help="Update GitHub-installed skills recorded in skills.lock.json")
    p_upd.add_argument("names", nargs="*", help="Skill name(s) to update")
    p_upd.add_argument("--all", action="store_true", help="Update all GitHub-tracked skills")
    p_upd.add_argument("--force", action="store_true", help="Reinstall even if commit SHA matches")
    p_upd.add_argument("--allow-large-files", action="store_true", help="Allow upstream files larger than 25 MB")
    p_upd.add_argument("--dry-run", action="store_true", help="Check for updates without modifying files")
    p_upd.set_defaults(func=cmd_update)

    # remove
    p_rm = sub.add_parser("remove", help="Remove an installed skill and sync metadata")
    p_rm.add_argument("name", help="Skill name or folder path")
    p_rm.add_argument("--allow-plugin", action="store_true", help="Allow removing a skill under _plugins/")
    p_rm.add_argument("--dry-run", action="store_true", help="Preview removal without deleting files")
    p_rm.add_argument("--json", action="store_true", help="Output JSON summary")
    p_rm.set_defaults(func=cmd_remove)

    # list
    p_ls = sub.add_parser("list", help="List indexed skills in SkillLibrary")
    p_ls.add_argument("--scope", choices=["all", "personal", "plugin"], default="all")
    p_ls.add_argument("--json", action="store_true", help="Output JSON")
    p_ls.set_defaults(func=cmd_list)

    # clean
    p_cln = sub.add_parser("clean", help="Remove __pycache__, *.pyc, and .DS_Store clutter")
    p_cln.add_argument("--dry-run", action="store_true", help="Preview files/dirs to clean")
    p_cln.set_defaults(func=cmd_clean)

    # doctor
    p_doc = sub.add_parser("doctor", help="Audit frontmatter, collisions, links, clutter, and metadata sync")
    p_doc.add_argument("--strict", action="store_true", help="Fail on clutter, unapproved >25MB files, or metadata drift")
    p_doc.add_argument("--json", action="store_true", help="Output JSON report")
    p_doc.set_defaults(func=cmd_doctor)

    # sync-lock
    p_lock = sub.add_parser("sync-lock", help="Synchronize skills.lock.json with disk state")
    p_lock.add_argument("--check", action="store_true", help="Exit 1 if skills.lock.json is out of sync")
    p_lock.set_defaults(func=cmd_sync_lock)

    # sync-inventory
    p_inv = sub.add_parser("sync-inventory", help="Regenerate INVENTORY.md from disk state")
    p_inv.add_argument("--check", action="store_true", help="Exit 1 if INVENTORY.md is out of sync")
    p_inv.set_defaults(func=cmd_sync_inventory)

    # sync-routing
    p_rout = sub.add_parser("sync-routing", help="Sync auto-indexed block in ROUTING.md while preserving curated tables")
    p_rout.add_argument("--check", action="store_true", help="Exit 1 if ROUTING.md is out of sync")
    p_rout.set_defaults(func=cmd_sync_routing)

    # sync-all
    p_all = sub.add_parser("sync-all", help="Synchronize skills.lock.json, INVENTORY.md, and ROUTING.md atomically")
    p_all.add_argument("--check", action="store_true", help="Exit 1 if any metadata file is out of sync")
    p_all.set_defaults(func=cmd_sync_all)

    # approve-file
    p_app = sub.add_parser("approve-file", help="Pin an approved >25MB file by size and SHA-256 in skills.lock.json")
    p_app.add_argument("rel_path", help="Relative path inside SkillLibrary")
    p_app.add_argument("--reason", default="User-approved baseline asset", help="Approval reason")
    p_app.set_defaults(func=cmd_approve_file)

    # backups
    p_bak = sub.add_parser("backups", help="List or restore automatic pre-mutation backup snapshots")
    bsub = p_bak.add_subparsers(dest="backups_action", required=True)
    bsub.add_parser("list", help="List recent snapshots")
    p_res = bsub.add_parser("restore", help="Restore a snapshot (default: latest)")
    p_res.add_argument("snapshot", nargs="?", default="latest", help="Snapshot ID or 'latest'")
    p_res.add_argument("--dry-run", action="store_true", help="Preview restore without modifying files")
    p_bak.set_defaults(func=cmd_backups)

    return parser


def _configure_console_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except Exception:
                pass


def main(argv: list[str] | None = None) -> int:
    _configure_console_utf8()
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)
