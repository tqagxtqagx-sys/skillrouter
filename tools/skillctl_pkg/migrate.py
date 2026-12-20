"""Safe native-agent skill migration and unified non-destructive skill pulling."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .constants import (
    DEFAULT_MIGRATE_RELATIVE_SOURCES,
    LIBRARY_GITIGNORE_TEMPLATE,
    MIGRATE_SYSTEM_DIR_NAMES,
    PROTECTED_BOOTSTRAP_SKILLS,
    SkillRecord,
    utc_now_iso,
    utc_timestamp_compact,
)
from .state import (
    atomic_write_text,
    create_backup_snapshot,
)
from .scanner import (
    _rewrite_frontmatter_name,
    compute_dir_sha256,
    is_ignored_directory,
    scan_library,
)
from .metadata import sync_metadata_files
from .git_ops import (
    _GIT_SHA_RE,
    _git_safe_env,
    _is_safe_github_segment,
    _safe_git_cmd,
    git_head_info,
    validate_git_branch,
    validate_git_repo_url,
)
from .installer import (
    cmd_add,
    inspect_skill_dir,
    safe_target_name,
    stage_and_swap_skill_dir,
    validate_candidate_skill_dir,
)

@dataclass(frozen=True)
class MigrateSourceItem:
    name: str
    description: str
    path: Path
    source_root: Path
    sha256: str


def default_migrate_sources() -> list[Path]:
    """Return standard native harness skill directories for the current user."""
    home = Path.home()
    return [home / rel for rel in DEFAULT_MIGRATE_RELATIVE_SOURCES]


def state_archive_root(custom_dir: str | None = None) -> Path:
    if custom_dir:
        ad = Path(custom_dir).expanduser().resolve()
        ad.mkdir(parents=True, exist_ok=True)
        return ad
    base = Path(
        os.environ.get("SKILLCTL_STATE_DIR", str(Path.home() / ".local" / "state" / "skillctl"))
    ).expanduser()
    aroot = base / "archives"
    aroot.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(base, 0o700)
    except OSError:
        pass
    return aroot


def _is_system_dir_name(name: str) -> bool:
    return name in MIGRATE_SYSTEM_DIR_NAMES or name == ".system"


def _has_system_path_component(path: Path) -> bool:
    return any(_is_system_dir_name(part) for part in path.parts)


def _source_tag_for_path(source_root: Path) -> str:
    if source_root.name.lower() == "skills" and source_root.parent.name:
        raw = source_root.parent.name.lstrip(".")
    else:
        raw = source_root.name.lstrip(".")
    tag = re.sub(r"[^a-z0-9]+", "-", raw.lower()).strip("-")
    return tag or "variant"


def _allocate_variant_name(
    base_name: str,
    source_root: Path,
    lib_root: Path,
    reserved_names: set[str],
    reserved_folders: set[str],
) -> str:
    tag = _source_tag_for_path(source_root)
    base_safe = safe_target_name(base_name)
    cand = safe_target_name(f"{base_safe}-{tag}")
    if cand not in reserved_names and cand not in reserved_folders and not (lib_root / cand).exists():
        reserved_names.add(cand)
        reserved_folders.add(cand)
        return cand
    idx = 2
    while True:
        cand = safe_target_name(f"{base_safe}-{tag}-{idx}")
        if cand not in reserved_names and cand not in reserved_folders and not (lib_root / cand).exists():
            reserved_names.add(cand)
            reserved_folders.add(cand)
            return cand
        idx += 1


def _install_variant_copy(src_dir: Path, lib_root: Path, variant_name: str) -> Path:
    """Copy a conflicting skill into lib_root under variant_name and update its frontmatter name."""
    dest = lib_root / safe_target_name(variant_name)
    stage_and_swap_skill_dir(src_dir, dest)
    smd = dest / "SKILL.md"
    if not smd.is_file():
        for entry in dest.iterdir():
            if entry.is_file() and entry.name.lower() == "skill.md":
                smd = entry
                break
    updated_txt = _rewrite_frontmatter_name(smd.read_text(encoding="utf-8"), variant_name)
    atomic_write_text(smd, updated_txt)
    return dest


def _discover_migrate_source_root(
    source_root: Path,
    lib_root: Path,
    *,
    allow_large_files: bool = False,
    include_bootstrap: bool = False,
) -> tuple[
    list[MigrateSourceItem],
    list[str],
    list[str],
    list[dict[str, str]],
    list[dict[str, str]],
]:
    """Scan one native skills directory while strictly excluding .system and system dirs."""
    items: list[MigrateSourceItem] = []
    skipped_system: list[str] = []
    skipped_symlinks: list[str] = []
    skipped_bootstrap: list[dict[str, str]] = []
    invalid_sources: list[dict[str, str]] = []

    if not source_root.exists() or not source_root.is_dir():
        return items, skipped_system, skipped_symlinks, skipped_bootstrap, invalid_sources

    if source_root.is_symlink():
        skipped_symlinks.append(str(source_root))
        return items, skipped_system, skipped_symlinks, skipped_bootstrap, invalid_sources

    src_resolved = source_root.resolve()
    if _has_system_path_component(src_resolved):
        skipped_system.append(str(src_resolved))
        return items, skipped_system, skipped_symlinks, skipped_bootstrap, invalid_sources

    if src_resolved == lib_root or src_resolved.is_relative_to(lib_root) or lib_root.is_relative_to(src_resolved):
        return items, skipped_system, skipped_symlinks, skipped_bootstrap, invalid_sources

    for dirpath, dirnames, filenames in os.walk(src_resolved, followlinks=False):
        dpath = Path(dirpath)
        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            child = dpath / d
            if _is_system_dir_name(d):
                skipped_system.append(str(child))
                continue
            if d.startswith(".") or is_ignored_directory(d):
                continue
            if child.is_symlink():
                skipped_symlinks.append(str(child))
                continue
            child_res = child.resolve()
            if child_res == lib_root or child_res.is_relative_to(lib_root) or lib_root.is_relative_to(child_res):
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs

        smd_candidates = [fn for fn in filenames if fn.lower() == "skill.md"]
        if not smd_candidates:
            continue

        smd_name = "SKILL.md" if "SKILL.md" in smd_candidates else smd_candidates[0]
        smd = dpath / smd_name
        # Never descend into subdirectories of a discovered skill
        dirnames[:] = []

        if smd.is_symlink():
            skipped_symlinks.append(str(smd))
            continue

        try:
            fm_name, fm_desc = validate_candidate_skill_dir(dpath, allow_large_files=allow_large_files)
        except ValueError as exc:
            invalid_sources.append(
                {
                    "path": str(dpath),
                    "source_root": str(src_resolved),
                    "error": str(exc),
                }
            )
            continue

        if fm_name in PROTECTED_BOOTSTRAP_SKILLS and not include_bootstrap:
            skipped_bootstrap.append(
                {
                    "name": fm_name,
                    "path": str(dpath),
                    "reason": "protected bootstrap skill",
                }
            )
            continue

        sha = compute_dir_sha256(dpath)
        items.append(
            MigrateSourceItem(
                name=fm_name,
                description=fm_desc,
                path=dpath,
                source_root=src_resolved,
                sha256=sha,
            )
        )

    return items, skipped_system, skipped_symlinks, skipped_bootstrap, invalid_sources


def plan_migration(
    lib_root: Path,
    source_roots: list[Path],
    *,
    allow_large_files: bool = False,
    include_bootstrap: bool = False,
) -> dict[str, Any]:
    """Read-only migration analysis separating unique, identical duplicates, conflicts, and .system exclusions."""
    lib_root = lib_root.expanduser().resolve()

    dest_by_name: dict[str, tuple[SkillRecord, str]] = {}
    if lib_root.exists():
        records, _ = scan_library(lib_root)
        for rec in sorted(records, key=lambda r: (r.name, r.rel_dir)):
            if rec.valid and rec.name not in dest_by_name:
                dest_by_name[rec.name] = (rec, compute_dir_sha256(rec.skill_dir))

    scanned_sources: list[str] = []
    skipped_system: list[str] = []
    skipped_symlinks: list[str] = []
    skipped_bootstrap: list[dict[str, str]] = []
    invalid_sources: list[dict[str, str]] = []
    discovered_items: list[MigrateSourceItem] = []

    seen_roots: set[Path] = set()
    seen_item_paths: set[Path] = set()

    for raw_src in source_roots:
        expanded = raw_src.expanduser()
        if not expanded.exists() or not expanded.is_dir():
            continue
        if expanded.is_symlink():
            skipped_symlinks.append(str(expanded))
            continue
        resolved = expanded.resolve()
        if resolved in seen_roots:
            continue
        seen_roots.add(resolved)
        if _has_system_path_component(resolved):
            skipped_system.append(str(resolved))
            continue
        if resolved == lib_root or resolved.is_relative_to(lib_root) or lib_root.is_relative_to(resolved):
            continue

        scanned_sources.append(str(resolved))
        items, sys_sk, sym_sk, boot_sk, inv_sk = _discover_migrate_source_root(
            resolved,
            lib_root,
            allow_large_files=allow_large_files,
            include_bootstrap=include_bootstrap,
        )
        skipped_system.extend(sys_sk)
        skipped_symlinks.extend(sym_sk)
        skipped_bootstrap.extend(boot_sk)
        invalid_sources.extend(inv_sk)
        for item in items:
            item_res = item.path.resolve()
            if item_res not in seen_item_paths:
                seen_item_paths.add(item_res)
                discovered_items.append(item)

    by_name: dict[str, list[MigrateSourceItem]] = defaultdict(list)
    for item in discovered_items:
        by_name[item.name].append(item)

    unique_list: list[dict[str, Any]] = []
    duplicates_list: list[dict[str, Any]] = []
    conflicts_list: list[dict[str, Any]] = []

    for name in sorted(by_name):
        items = sorted(by_name[name], key=lambda it: str(it.path))
        try:
            target_folder = safe_target_name(name)
        except ValueError as exc:
            for it in items:
                invalid_sources.append(
                    {"path": str(it.path), "source_root": str(it.source_root), "error": str(exc)}
                )
            continue

        if name in dest_by_name:
            dest_rec, dest_sha = dest_by_name[name]
            for it in items:
                if it.sha256 == dest_sha:
                    duplicates_list.append(
                        {
                            "name": name,
                            "source_path": str(it.path),
                            "source_root": str(it.source_root),
                            "library_path": str(dest_rec.skill_dir),
                            "sha256": it.sha256,
                            "reason": "identical_to_library",
                        }
                    )
                else:
                    src_preview = inspect_skill_dir(it.path)
                    conflicts_list.append(
                        {
                            "name": name,
                            "kind": "library_vs_source",
                            "library_path": str(dest_rec.skill_dir),
                            "library_sha256": dest_sha,
                            "sources": [
                                {
                                    "path": str(it.path),
                                    "source_root": str(it.source_root),
                                    "sha256": it.sha256,
                                    "files": src_preview["files"],
                                    "file_count": src_preview["file_count"],
                                    "files_truncated": src_preview["files_truncated"],
                                    "executable_scripts": src_preview["executable_scripts"],
                                    "warning": src_preview["warning"],
                                }
                            ],
                        }
                    )
            continue

        # Skill name not yet in library
        target_path = lib_root / target_folder
        if target_path.exists():
            conflict_sources = []
            for it in items:
                src_preview = inspect_skill_dir(it.path)
                conflict_sources.append(
                    {
                        "path": str(it.path),
                        "source_root": str(it.source_root),
                        "sha256": it.sha256,
                        "files": src_preview["files"],
                        "file_count": src_preview["file_count"],
                        "files_truncated": src_preview["files_truncated"],
                        "executable_scripts": src_preview["executable_scripts"],
                        "warning": src_preview["warning"],
                    }
                )
            conflicts_list.append(
                {
                    "name": name,
                    "kind": "folder_collision",
                    "library_path": str(target_path),
                    "library_sha256": compute_dir_sha256(target_path) if target_path.is_dir() else None,
                    "sources": conflict_sources,
                }
            )
            continue

        distinct_hashes = list(dict.fromkeys(it.sha256 for it in items))
        if len(distinct_hashes) == 1:
            primary = items[0]
            prim_preview = inspect_skill_dir(primary.path)
            unique_list.append(
                {
                    "name": name,
                    "source_path": str(primary.path),
                    "source_root": str(primary.source_root),
                    "target_folder": target_folder,
                    "target_path": str(target_path),
                    "sha256": primary.sha256,
                    "files": prim_preview["files"],
                    "file_count": prim_preview["file_count"],
                    "files_truncated": prim_preview["files_truncated"],
                    "executable_scripts": prim_preview["executable_scripts"],
                    "warning": prim_preview["warning"],
                }
            )
            for dup in items[1:]:
                duplicates_list.append(
                    {
                        "name": name,
                        "source_path": str(dup.path),
                        "source_root": str(dup.source_root),
                        "library_path": str(target_path),
                        "sha256": dup.sha256,
                        "reason": "identical_across_sources",
                    }
                )
        else:
            conflict_sources = []
            for it in items:
                src_preview = inspect_skill_dir(it.path)
                conflict_sources.append(
                    {
                        "path": str(it.path),
                        "source_root": str(it.source_root),
                        "sha256": it.sha256,
                        "files": src_preview["files"],
                        "file_count": src_preview["file_count"],
                        "files_truncated": src_preview["files_truncated"],
                        "executable_scripts": src_preview["executable_scripts"],
                        "warning": src_preview["warning"],
                    }
                )
            conflicts_list.append(
                {
                    "name": name,
                    "kind": "source_vs_source",
                    "library_path": None,
                    "library_sha256": None,
                    "sources": conflict_sources,
                }
            )

    return {
        "library_root": str(lib_root),
        "library_exists": lib_root.exists(),
        "scanned_sources": scanned_sources,
        "skipped_system": sorted(set(skipped_system)),
        "skipped_symlinks": sorted(set(skipped_symlinks)),
        "skipped_bootstrap": skipped_bootstrap,
        "invalid_sources": invalid_sources,
        "unique": unique_list,
        "identical_duplicates": duplicates_list,
        "conflicts": conflicts_list,
    }


def create_verified_migration_archive(
    removals: list[dict[str, Any]],
    archive_dir: Path,
    lib_root: Path,
) -> Path:
    """Pack legacy duplicate directories into a verified .tar.gz archive before any deletion."""
    archive_dir.mkdir(parents=True, exist_ok=True)
    slug_hash = hashlib.sha256(str(lib_root.resolve()).encode("utf-8")).hexdigest()[:8]
    archive_name = f"migrate-{lib_root.name}-{slug_hash}-{utc_timestamp_compact()}-{os.getpid()}.tar.gz"
    final_path = archive_dir / archive_name
    tmp_path = archive_dir / f".{archive_name}.tmp"

    manifest_items: list[dict[str, Any]] = []
    expected_prefixes: list[str] = []

    try:
        with tarfile.open(tmp_path, "w:gz") as tf:
            for idx, entry in enumerate(removals, start=1):
                src_path = Path(entry["source_path"])
                member_root = f"items/{idx:03d}-{safe_target_name(entry['name'])}"
                expected_prefixes.append(member_root)
                tf.add(src_path, arcname=member_root, recursive=True)
                manifest_items.append(
                    {
                        "archive_member": member_root,
                        "name": entry["name"],
                        "original_path": str(src_path),
                        "source_root": entry["source_root"],
                        "library_path": entry["library_path"],
                        "sha256": entry["sha256"],
                        "reason": entry["reason"],
                    }
                )

            manifest = {
                "schema_version": 1,
                "created_at": utc_now_iso(),
                "library_root": str(lib_root),
                "item_count": len(manifest_items),
                "items": manifest_items,
            }
            manifest_bytes = (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
            info = tarfile.TarInfo(name="migrate-archive-manifest.json")
            info.size = len(manifest_bytes)
            tf.addfile(info, io.BytesIO(manifest_bytes))

        # Re-open and verify compressed archive integrity before atomic commit
        with tarfile.open(tmp_path, "r:gz") as check_tf:
            names = set(check_tf.getnames())
            if "migrate-archive-manifest.json" not in names:
                raise RuntimeError("Archive verification failed: missing manifest")
            mf_fh = check_tf.extractfile("migrate-archive-manifest.json")
            if mf_fh is None:
                raise RuntimeError("Archive verification failed: unreadable manifest")
            parsed_mf = json.loads(mf_fh.read().decode("utf-8"))
            if parsed_mf.get("item_count") != len(removals):
                raise RuntimeError("Archive verification failed: item count mismatch")
            for pref in expected_prefixes:
                if pref not in names and not any(n.startswith(pref + "/") for n in names):
                    raise RuntimeError(f"Archive verification failed: missing member '{pref}'")

        os.replace(tmp_path, final_path)
        return final_path
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _print_migration_report(
    report: dict[str, Any],
    *,
    prune_migrated: bool,
    on_conflict: str,
    keep_originals: bool = False,
) -> None:
    mode_label = "DRY-RUN" if report["mode"] == "dry-run" else "APPLIED"
    print(f"SkillRouter Migration [{mode_label}]")
    print(f"  Library root:      {report['library_root']}")
    print(f"  Conflict policy:   {on_conflict}")
    if keep_originals:
        print("  Originals:         kept untouched (copy-only mode)")
    if report["scanned_sources"]:
        print(f"  Scanned sources ({len(report['scanned_sources'])}):")
        for src in report["scanned_sources"]:
            print(f"    - {src}")
    else:
        print("  Scanned sources:   none found")

    if report["skipped_system"]:
        print(f"  Protected system dirs (always skipped, {len(report['skipped_system'])}):")
        for sp in report["skipped_system"]:
            print(f"    - {sp}")

    if report["skipped_bootstrap"]:
        print(f"  Protected bootstrap skills (skipped, {len(report['skipped_bootstrap'])}):")
        for item in report["skipped_bootstrap"]:
            print(f"    - {item['name']} ({item['path']})")

    if report["skipped_symlinks"]:
        print(f"  Symlinks skipped ({len(report['skipped_symlinks'])}):")
        for sp in report["skipped_symlinks"]:
            print(f"    - {sp}")

    unique = report["unique"]
    print(f"  Unique skills ({len(unique)}):")
    if unique:
        verb = "would copy" if report["mode"] == "dry-run" else "copied"
        if prune_migrated and not keep_originals:
            verb += " + archive/remove legacy copy"
        for item in unique:
            print(f"    - {item['name']}: {verb} {item['source_path']} -> {item['target_path']} (sha256={item['sha256'][:12]})")
            files = item.get("files") or []
            if report["mode"] == "dry-run" and files:
                file_count = item.get("file_count", len(files))
                shown_files = ", ".join(files[:10])
                if file_count > 10:
                    shown_files += f" (+{file_count - 10} more)"
                print(f"        files ({file_count}): {shown_files}")
            if item.get("warning"):
                print(f"        warning: {item['warning']}")
    else:
        print("    (none)")

    dups = report["identical_duplicates"]
    print(f"  Identical duplicates ({len(dups)}):")
    if dups:
        if keep_originals:
            verb = "already in library (original kept untouched)"
        else:
            verb = "would archive (.tar.gz) & remove" if report["mode"] == "dry-run" else "archived (.tar.gz) & removed"
        for item in dups:
            print(f"    - {item['name']}: {verb} {item['source_path']} (matches {item['library_path']}, sha256={item['sha256'][:12]})")
    else:
        print("    (none)")

    conflicts = report["conflicts"]
    print(f"  Conflicts — same name, different content ({len(conflicts)}) [NEVER auto-deleted]:")
    if conflicts:
        for item in conflicts:
            print(f"    - {item['name']} [{item['kind']}]:")
            if item.get("library_path"):
                lib_sha = (item.get("library_sha256") or "none")[:12]
                print(f"        library: {item['library_path']} (sha256={lib_sha})")
            for idx, src in enumerate(item["sources"], start=1):
                print(f"        source#{idx}: {src['path']} (sha256={src['sha256'][:12]})")
                if src.get("warning"):
                    print(f"          warning: {src['warning']}")
        if report["mode"] == "dry-run" or on_conflict == "skip":
            print("    Resolution: pass --on-conflict keep-both (save disambiguated copy) or --on-conflict ask (interactive).")
    else:
        print("    (none)")

    if report["invalid_sources"]:
        print(f"  Invalid skills skipped ({len(report['invalid_sources'])}):")
        for inv in report["invalid_sources"]:
            print(f"    - {inv['path']}: {inv['error']}")

    actions = report.get("actions_taken") or {}
    if report["mode"] == "apply":
        if actions.get("conflict_variants_saved"):
            print(f"  Conflict extra copies saved ({len(actions['conflict_variants_saved'])}):")
            for saved in actions["conflict_variants_saved"]:
                print(f"    - {saved['original_name']} -> {saved['saved_as']} ({saved['target_path']})")
        if actions.get("archive_path"):
            print(f"  Safety archive (.tar.gz): {actions['archive_path']}")
    else:
        print("  Dry-run complete: 0 files modified. Re-run with --apply to execute.")


def _extract_migrated_github_provenance(src_dir: Path) -> dict[str, Any] | None:
    """Detect a legitimate .git repository inside a migrated skill pointing to https://github.com/..."""
    git_dir = src_dir / ".git"
    if not git_dir.is_dir() or git_dir.is_symlink():
        return None
    env = _git_safe_env()
    try:
        top_res = subprocess.run(
            _safe_git_cmd("rev-parse", "--show-toplevel", repo_dir=src_dir),
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
        )
        if top_res.returncode != 0 or not top_res.stdout.strip():
            return None
        if Path(top_res.stdout.strip()).resolve() != src_dir.resolve():
            return None

        origin_res = subprocess.run(
            _safe_git_cmd("config", "--local", "--get", "remote.origin.url", repo_dir=src_dir),
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None

    if origin_res.returncode != 0:
        return None
    origin_url = origin_res.stdout.strip()
    if not origin_url:
        return None

    safe_url, url_err = validate_git_repo_url(origin_url, allow_local_repo=False)
    if url_err or not safe_url:
        return None
    parsed = urlparse(safe_url)
    if parsed.scheme.lower() != "https" or (parsed.hostname or "").lower() != "github.com" or parsed.port is not None:
        return None
    parts = [p for p in parsed.path.strip("/").split("/") if p]
    if len(parts) != 2:
        return None
    owner = parts[0]
    repo = parts[1][:-4] if parts[1].endswith(".git") else parts[1]
    if not _is_safe_github_segment(owner) or not _is_safe_github_segment(repo):
        return None

    try:
        commit_sha, raw_branch = git_head_info(src_dir)
    except (subprocess.TimeoutExpired, OSError):
        return None
    if not commit_sha or not _GIT_SHA_RE.fullmatch(commit_sha):
        return None

    valid_branch, br_err = validate_git_branch(raw_branch)
    if br_err:
        valid_branch = None

    return {
        "source_type": "github",
        "source": f"https://github.com/{owner}/{repo}",
        "repo_url": f"https://github.com/{owner}/{repo}.git",
        "branch": valid_branch,
        "subpath": None,
        "commit_sha": commit_sha,
        "updated_at": utc_now_iso(),
    }


def _build_migrated_lock_override(src_dir: Path, *, default_source_type: str = "migrated") -> dict[str, Any]:
    gh_meta = _extract_migrated_github_provenance(src_dir)
    if gh_meta is not None:
        return gh_meta
    return {
        "source_type": default_source_type,
        "source": str(src_dir),
        "repo_url": None,
        "branch": None,
        "subpath": None,
        "commit_sha": None,
        "updated_at": utc_now_iso(),
    }


def cmd_migrate(args: argparse.Namespace) -> int:
    lib_root = Path(args.library or args.root).expanduser().resolve()
    is_apply = bool(args.apply)
    on_conflict = args.on_conflict
    prune_migrated = bool(args.prune_migrated)
    keep_originals = bool(getattr(args, "keep_originals", False))
    if keep_originals:
        prune_migrated = False

    if args.source:
        source_roots = [Path(s).expanduser() for s in args.source]
    else:
        source_roots = default_migrate_sources()

    plan = plan_migration(
        lib_root,
        source_roots,
        allow_large_files=bool(args.allow_large_files),
        include_bootstrap=bool(args.include_bootstrap),
    )

    actions_taken: dict[str, Any] = {
        "copied": [],
        "archived_and_removed": [],
        "conflict_variants_saved": [],
        "conflicts_replaced": [],
        "conflicts_skipped": [],
        "archive_path": None,
    }

    if not is_apply:
        report = {"mode": "dry-run", "keep_originals": keep_originals, **plan, "actions_taken": actions_taken}
        if args.json:
            print(json.dumps(report, indent=2, ensure_ascii=False))
        else:
            _print_migration_report(
                report,
                prune_migrated=prune_migrated,
                on_conflict=on_conflict,
                keep_originals=keep_originals,
            )
        return 0

    # --apply mode
    had_existing_lib = lib_root.exists()
    if not had_existing_lib:
        lib_root.mkdir(parents=True, exist_ok=True)
    gitignore_path = lib_root / ".gitignore"
    if not gitignore_path.is_file():
        atomic_write_text(gitignore_path, LIBRARY_GITIGNORE_TEMPLATE)

    will_mutate_library = bool(plan["unique"]) or (bool(plan["conflicts"]) and on_conflict in {"keep-both", "ask"})
    if had_existing_lib and will_mutate_library:
        create_backup_snapshot(lib_root, "migrate")

    overrides: dict[str, dict[str, Any]] = {}
    existing_records, _ = scan_library(lib_root)
    reserved_names: set[str] = {r.name for r in existing_records if r.valid}
    reserved_folders: set[str] = {p.name for p in lib_root.iterdir()} if lib_root.exists() else set()

    # 1. Copy unique skills into the central library
    verified_unique_for_prune: list[dict[str, Any]] = []
    for item in plan["unique"]:
        src_dir = Path(item["source_path"])
        target_folder = item["target_folder"]
        dest = lib_root / target_folder
        if dest.exists():
            # Defensive guard: never overwrite an unexpectedly appearing folder
            actions_taken["conflicts_skipped"].append(item["name"])
            continue
        stage_and_swap_skill_dir(src_dir, dest)
        copied_sha = compute_dir_sha256(dest)
        if copied_sha != item["sha256"]:
            raise RuntimeError(
                f"Post-copy SHA-256 mismatch for '{item['name']}': expected {item['sha256']}, got {copied_sha}"
            )
        reserved_names.add(item["name"])
        reserved_folders.add(target_folder)
        overrides[item["name"]] = _build_migrated_lock_override(src_dir, default_source_type="migrated")
        actions_taken["copied"].append(
            {
                "name": item["name"],
                "source_path": str(src_dir),
                "target_path": str(dest),
                "sha256": copied_sha,
            }
        )
        if prune_migrated:
            verified_unique_for_prune.append(
                {
                    "name": item["name"],
                    "source_path": str(src_dir),
                    "source_root": item["source_root"],
                    "library_path": str(dest),
                    "sha256": copied_sha,
                    "reason": "migrated_unique_pruned",
                }
            )

    # 2. Handle conflicts safely (NEVER auto-delete legacy conflicting directories)
    for conflict in plan["conflicts"]:
        cname = conflict["name"]
        kind = conflict["kind"]
        sources = conflict["sources"]

        if on_conflict == "skip":
            actions_taken["conflicts_skipped"].append(cname)
            continue

        choice = on_conflict
        chosen_source_idx: int | None = None
        if on_conflict == "ask":
            if not sys.stdin.isatty():
                actions_taken["conflicts_skipped"].append(cname)
                continue
            print(f"\nConflict for '{cname}' [{kind}]:", file=sys.stderr)
            if conflict.get("library_path"):
                print(
                    f"  library: {conflict['library_path']} (sha256={(conflict.get('library_sha256') or '')[:12]})",
                    file=sys.stderr,
                )
            for idx, src in enumerate(sources, start=1):
                print(f"  [{idx}] {src['path']} (sha256={src['sha256'][:12]})", file=sys.stderr)
            if kind == "library_vs_source":
                prompt = "Choose [s]kip / [k]eep-both (save extra copy) / [r]eplace library copy [s]: "
            else:
                prompt = f"Choose [s]kip / [k]eep-both (save extra copies) / [1-{len(sources)}] copy as '{cname}' [s]: "
            try:
                ans = input(prompt).strip().lower()
            except EOFError:
                ans = "s"
            if ans in {"k", "keep-both"}:
                choice = "keep-both"
            elif ans in {"r", "replace"} and kind == "library_vs_source":
                choice = "replace"
            elif ans.isdigit() and kind == "source_vs_source" and 1 <= int(ans) <= len(sources):
                choice = "pick-one"
                chosen_source_idx = int(ans) - 1
            else:
                actions_taken["conflicts_skipped"].append(cname)
                continue

        if choice == "keep-both":
            seen_hashes: set[str] = set()
            for src in sources:
                if src["sha256"] in seen_hashes:
                    continue
                seen_hashes.add(src["sha256"])
                src_dir = Path(src["path"])
                src_root = Path(src["source_root"])
                variant_name = _allocate_variant_name(
                    cname, src_root, lib_root, reserved_names, reserved_folders
                )
                dest = _install_variant_copy(src_dir, lib_root, variant_name)
                overrides[variant_name] = _build_migrated_lock_override(
                    src_dir, default_source_type="migrated-conflict-copy"
                )
                actions_taken["conflict_variants_saved"].append(
                    {
                        "original_name": cname,
                        "saved_as": variant_name,
                        "source_path": str(src_dir),
                        "target_path": str(dest),
                    }
                )
        elif choice == "replace" and kind == "library_vs_source":
            src = sources[0]
            src_dir = Path(src["path"])
            dest = Path(conflict["library_path"])
            create_backup_snapshot(lib_root, f"migrate-replace-{cname}", rel_paths=[dest.relative_to(lib_root).as_posix()])
            stage_and_swap_skill_dir(src_dir, dest)
            overrides[cname] = _build_migrated_lock_override(src_dir, default_source_type="migrated")
            actions_taken["conflicts_replaced"].append(
                {"name": cname, "source_path": str(src_dir), "target_path": str(dest)}
            )
        elif choice == "pick-one" and chosen_source_idx is not None:
            src = sources[chosen_source_idx]
            src_dir = Path(src["path"])
            target_folder = safe_target_name(cname)
            dest = lib_root / target_folder
            stage_and_swap_skill_dir(src_dir, dest)
            reserved_names.add(cname)
            reserved_folders.add(target_folder)
            overrides[cname] = _build_migrated_lock_override(src_dir, default_source_type="migrated")
            actions_taken["copied"].append(
                {"name": cname, "source_path": str(src_dir), "target_path": str(dest), "sha256": src["sha256"]}
            )

    # 3. Verify identical duplicates against library, pack into verified .tar.gz archive, THEN remove legacy copies
    #    (skipped entirely when keep_originals=True so originals are never modified or removed)
    removals_queue: list[dict[str, Any]] = []
    if not keep_originals:
        for dup in list(plan["identical_duplicates"]) + verified_unique_for_prune:
            src_path = Path(dup["source_path"])
            src_root = Path(dup["source_root"])
            lib_path = Path(dup["library_path"])
            if not src_path.is_dir() or src_path.is_symlink():
                continue
            if _has_system_path_component(src_path):
                continue
            if src_path.resolve() == src_root.resolve() or src_path.resolve() == lib_root:
                continue
            if src_path.resolve().is_relative_to(lib_root):
                continue
            if not lib_path.is_dir():
                continue
            if compute_dir_sha256(lib_path) != dup["sha256"]:
                continue
            if compute_dir_sha256(src_path) != dup["sha256"]:
                continue
            removals_queue.append(dup)

    if removals_queue:
        archive_dir = state_archive_root(args.archive_dir)
        archive_path = create_verified_migration_archive(removals_queue, archive_dir, lib_root)
        actions_taken["archive_path"] = str(archive_path)
        for entry in removals_queue:
            src_path = Path(entry["source_path"])
            shutil.rmtree(src_path)
            actions_taken["archived_and_removed"].append(
                {
                    "name": entry["name"],
                    "removed_path": str(src_path),
                    "library_path": entry["library_path"],
                    "sha256": entry["sha256"],
                    "reason": entry["reason"],
                }
            )

    # 4. Sync lockfile, INVENTORY.md, and ROUTING.md atomically
    sync_metadata_files(lib_root, overrides=overrides, take_backup=False)

    report = {"mode": "apply", "keep_originals": keep_originals, **plan, "actions_taken": actions_taken}
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        _print_migration_report(
            report,
            prune_migrated=prune_migrated,
            on_conflict=on_conflict,
            keep_originals=keep_originals,
        )
    return 0


def _print_pull_report(report: dict[str, Any]) -> None:
    mode_label = "DRY-RUN" if report["dry_run"] else "APPLIED"
    print(f"SkillRouter Pull [{mode_label}]")
    print(f"  Source kind:       {report['source_kind']}")
    print(f"  Library root:      {report['library_root']}")
    print(f"  Conflict policy:   {report['on_conflict']}")
    print("  Originals:         never modified or removed")
    installed = report.get("installed") or []
    skipped = report.get("skipped") or []
    verb = "would copy" if report["dry_run"] else "copied"
    print(f"  Skills ({len(installed)} {verb}):")
    if installed:
        for item in installed:
            rename_note = f" (renamed from {item['original_name']})" if item.get("renamed") else ""
            print(f"    - {item['name']}{rename_note} -> {item.get('target_path') or item['name']}")
            files = item.get("files") or []
            if report["dry_run"] and files:
                fc = item.get("file_count", len(files))
                shown = ", ".join(files[:10])
                if fc > 10:
                    shown += f" (+{fc - 10} more)"
                print(f"        files ({fc}): {shown}")
            if item.get("warning"):
                print(f"        warning: {item['warning']}")
    else:
        print("    (none)")
    if skipped:
        print(f"  Skipped ({len(skipped)}):")
        for sk in skipped:
            print(f"    - {sk['name']}: {sk['reason']}")
    if report["dry_run"]:
        print("  Dry-run complete: 0 files modified. Re-run with --apply to copy.")


def cmd_pull(args: argparse.Namespace) -> int:
    """Unified non-destructive skill pulling from agent folders, GitHub URLs, or local folders."""
    lib_root = Path(args.library or args.pull_root or args.root).expanduser().resolve()
    raw_source = (args.target or "").strip()
    is_apply = bool(args.apply)
    on_conflict = args.on_conflict
    json_out = bool(args.json)

    is_agents = (not raw_source) or raw_source.lower() == "agents"
    if not is_agents:
        add_ns = argparse.Namespace(
            root=str(lib_root),
            source=raw_source,
            skill=list(args.skill or []),
            all=bool(args.all),
            name=args.name,
            rewrite_name=bool(args.name),
            on_conflict=on_conflict,
            force=False,
            allow_collision=False,
            allow_large_files=bool(args.allow_large_files),
            list=False,
            dry_run=not is_apply,
            json=json_out,
        )
        return cmd_add(add_ns)

    if args.name:
        print("error: --name cannot be combined with pulling from agent folders", file=sys.stderr)
        return 2

    source_roots = [Path(s).expanduser() for s in args.source] if args.source else default_migrate_sources()
    plan = plan_migration(
        lib_root,
        source_roots,
        allow_large_files=bool(args.allow_large_files),
        include_bootstrap=bool(args.include_bootstrap),
    )

    existing_records, _ = scan_library(lib_root) if lib_root.exists() else ([], [])
    reserved_names: set[str] = {r.name for r in existing_records if r.valid}
    reserved_folders: set[str] = {p.name for p in lib_root.iterdir()} if lib_root.exists() else set()

    # Build unified installed & skipped plan without modifying or deleting any originals
    installed_items: list[dict[str, Any]] = []
    skipped_items: list[dict[str, str]] = []
    copy_ops: list[tuple[str, str, Path, Path, bool]] = []  # (effective_name, orig_name, src_dir, dest, is_variant)

    for item in plan["unique"]:
        src_dir = Path(item["source_path"])
        dest = lib_root / item["target_folder"]
        reserved_names.add(item["name"])
        reserved_folders.add(item["target_folder"])
        copy_ops.append((item["name"], item["name"], src_dir, dest, False))
        entry: dict[str, Any] = {
            "name": item["name"],
            "original_name": item["name"],
            "folder": item["target_folder"],
            "target_path": str(dest),
            "renamed": False,
            "files": item.get("files") or [],
            "file_count": item.get("file_count", 0),
        }
        if item.get("files_truncated"):
            entry["files_truncated"] = True
        if item.get("executable_scripts"):
            entry["executable_scripts"] = item["executable_scripts"]
            entry["warning"] = item.get("warning")
        installed_items.append(entry)

    for dup in plan["identical_duplicates"]:
        if dup.get("reason") == "identical_to_library":
            skipped_items.append(
                {
                    "name": dup["name"],
                    "reason": "already exists with identical content in library (original kept)",
                }
            )

    for conflict in plan["conflicts"]:
        cname = conflict["name"]
        sources = conflict["sources"]
        if on_conflict == "skip":
            skipped_items.append(
                {
                    "name": cname,
                    "reason": f"conflict ({conflict['kind']}): skipped without overwriting",
                }
            )
            continue
        # on_conflict == "rename": preserve each distinct conflicting variant under a disambiguated name
        seen_hashes: set[str] = set()
        for src in sources:
            if src["sha256"] in seen_hashes:
                continue
            seen_hashes.add(src["sha256"])
            src_dir = Path(src["path"])
            src_root = Path(src["source_root"])
            variant_name = _allocate_variant_name(cname, src_root, lib_root, reserved_names, reserved_folders)
            dest = lib_root / safe_target_name(variant_name)
            copy_ops.append((variant_name, cname, src_dir, dest, True))
            entry = {
                "name": variant_name,
                "original_name": cname,
                "folder": dest.name,
                "target_path": str(dest),
                "renamed": True,
                "files": src.get("files") or [],
                "file_count": src.get("file_count", 0),
            }
            if src.get("files_truncated"):
                entry["files_truncated"] = True
            if src.get("executable_scripts"):
                entry["executable_scripts"] = src["executable_scripts"]
                entry["warning"] = src.get("warning")
            installed_items.append(entry)

    if is_apply and copy_ops:
        had_existing_lib = lib_root.exists()
        lib_root.mkdir(parents=True, exist_ok=True)
        gitignore_path = lib_root / ".gitignore"
        if not gitignore_path.is_file():
            atomic_write_text(gitignore_path, LIBRARY_GITIGNORE_TEMPLATE)
        if had_existing_lib:
            create_backup_snapshot(lib_root, "pull")

        overrides: dict[str, dict[str, Any]] = {}
        for eff_name, _orig_name, src_dir, dest, is_variant in copy_ops:
            if is_variant:
                _install_variant_copy(src_dir, lib_root, eff_name)
                overrides[eff_name] = _build_migrated_lock_override(
                    src_dir, default_source_type="migrated-conflict-copy"
                )
            else:
                stage_and_swap_skill_dir(src_dir, dest)
                overrides[eff_name] = _build_migrated_lock_override(src_dir, default_source_type="migrated")
        sync_metadata_files(lib_root, overrides=overrides, take_backup=False)

    if not is_apply:
        status = "dry-run"
    elif installed_items:
        status = "ok"
    elif skipped_items:
        status = "skipped"
    else:
        status = "ok"

    report = {
        "status": status,
        "dry_run": not is_apply,
        "source_kind": "agents",
        "originals_modified": False,
        "on_conflict": on_conflict,
        "library_root": str(lib_root),
        "installed": installed_items,
        "skipped": skipped_items,
    }
    if json_out:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        _print_pull_report(report)
    return 0
