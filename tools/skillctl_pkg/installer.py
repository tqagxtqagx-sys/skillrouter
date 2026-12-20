"""Skill discovery, validation, stage-then-swap installation, and add/remove/update commands."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import defaultdict
from pathlib import Path
from typing import Any

from .constants import (
    EXECUTABLE_SCRIPT_EXTENSIONS,
    IGNORE_FILES,
    LIBRARY_GITIGNORE_TEMPLATE,
    MAX_SINGLE_FILE_BYTES,
    MIGRATE_SYSTEM_DIR_NAMES,
    PREVIEW_MAX_FILES,
    SkillRecord,
    ignore_junk,
    utc_now_iso,
)
from .state import (
    atomic_write_text,
    create_backup_snapshot,
    safe_rmtree,
)
from .scanner import (
    _rewrite_frontmatter_name,
    compute_dir_sha256,
    is_ignored_directory,
    parse_frontmatter,
    parse_skill_name,
    scan_library,
)
from .metadata import (
    find_stale_routing_references,
    load_lockfile,
    sync_metadata_files,
)
from .git_ops import (
    _git_safe_env,
    _safe_git_cmd,
    git_head_info,
    parse_github_source,
    validate_git_branch,
    validate_git_repo_url,
)

def discover_skills(search_root: Path) -> list[tuple[str, Path]]:
    """Find skill directories under search_root, skipping ignored directories."""
    if is_ignored_directory(search_root.name):
        return []
    if (search_root / "SKILL.md").is_file() and not (search_root / "SKILL.md").is_symlink():
        return [(parse_skill_name(search_root), search_root)]

    found: dict[str, Path] = {}
    for dirpath, dirnames, filenames in os.walk(search_root):
        dirnames[:] = sorted(d for d in dirnames if not is_ignored_directory(d) and d != "_tools")
        if "SKILL.md" in filenames:
            sdir = Path(dirpath)
            if (sdir / "SKILL.md").is_symlink():
                continue
            name = parse_skill_name(sdir)
            if name in found and found[name] != sdir:
                print(
                    f"warning: duplicate skill name '{name}' in source ({sdir} vs {found[name]}); keeping first",
                    file=sys.stderr,
                )
            else:
                found[name] = sdir
            dirnames[:] = [d for d in dirnames if d == "skills"]
    return sorted(found.items(), key=lambda item: item[0])


def safe_target_name(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-")
    if not cleaned or cleaned in {".", ".."} or cleaned.startswith("_"):
        raise ValueError(f"Invalid target skill name: {name!r}")
    return cleaned


def _file_has_shebang(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            return fh.read(2) == b"#!"
    except OSError:
        return False


def inspect_skill_dir(src_dir: Path, max_files: int = PREVIEW_MAX_FILES) -> dict[str, Any]:
    """List files inside a validated skill directory and detect any executable scripts."""
    files_all: list[str] = []
    exec_scripts: list[str] = []

    for dirpath, dirnames, filenames in os.walk(src_dir):
        dirnames[:] = sorted(d for d in dirnames if not is_ignored_directory(d))
        dpath = Path(dirpath)
        for fn in sorted(filenames):
            if fn in IGNORE_FILES or fn.endswith((".pyc", ".pyo")):
                continue
            fpath = dpath / fn
            rel = fpath.relative_to(src_dir).as_posix()
            files_all.append(rel)
            if fpath.is_symlink() or not fpath.is_file():
                continue
            is_script = fpath.suffix.lower() in EXECUTABLE_SCRIPT_EXTENSIONS
            if not is_script:
                try:
                    st = fpath.stat()
                    if (st.st_mode & 0o111) != 0:
                        is_script = True
                except OSError:
                    pass
            if not is_script and _file_has_shebang(fpath):
                is_script = True
            if is_script:
                exec_scripts.append(rel)

    files_all.sort()
    exec_scripts.sort()

    warning: str | None = None
    if exec_scripts:
        shown = ", ".join(exec_scripts[:10])
        if len(exec_scripts) > 10:
            shown += f" (+{len(exec_scripts) - 10} more)"
        warning = (
            f"contains {len(exec_scripts)} executable script(s): {shown} "
            "(stored as data; never auto-executed; review before running)"
        )

    return {
        "files": files_all[:max_files],
        "file_count": len(files_all),
        "files_truncated": len(files_all) > max_files,
        "executable_scripts": exec_scripts,
        "warning": warning,
    }


def validate_candidate_skill_dir(src_dir: Path, allow_large_files: bool = False) -> tuple[str, str]:
    smd = src_dir / "SKILL.md"
    if smd.is_symlink():
        raise ValueError(f"Symlinked SKILL.md is not allowed in {src_dir}")
    if not smd.is_file():
        raise ValueError(f"Missing SKILL.md in {src_dir}")
    try:
        raw_txt = smd.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"SKILL.md is not valid UTF-8 in {src_dir}") from exc

    ok, fm = parse_frontmatter(raw_txt)
    if not ok:
        raise ValueError(f"{fm.get('_parse_error', 'Missing YAML frontmatter')} in {smd}")
    name = fm.get("name", "").strip()
    desc = fm.get("description", "").strip()
    if not name:
        raise ValueError(f"Missing 'name' in frontmatter of {smd}")
    if not desc:
        raise ValueError(f"Missing 'description' in frontmatter of {smd}")

    # Security & bloat check across candidate tree before mutating library
    resolved_src = src_dir.resolve()
    for dirpath, dirnames, filenames in os.walk(src_dir):
        dirnames[:] = [d for d in dirnames if not is_ignored_directory(d)]
        dpath = Path(dirpath)
        for entry_name in list(dirnames) + filenames:
            ep = dpath / entry_name
            if ep.is_symlink():
                if not ep.exists():
                    raise ValueError(f"Broken symlink inside candidate skill: {ep.relative_to(src_dir)}")
                if not ep.resolve().is_relative_to(resolved_src):
                    raise ValueError(
                        f"External symlink escaping skill directory is prohibited: {ep.relative_to(src_dir)}"
                    )
        for fn in filenames:
            if fn in IGNORE_FILES or fn.endswith((".pyc", ".pyo")):
                continue
            fpath = dpath / fn
            if not fpath.is_symlink() and fpath.is_file() and not allow_large_files:
                sz = fpath.stat().st_size
                if sz > MAX_SINGLE_FILE_BYTES:
                    raise ValueError(
                        f"File '{fpath.relative_to(src_dir)}' ({sz / 1024 / 1024:.2f} MB) exceeds 25 MB limit "
                        "(pass --allow-large-files to override)"
                    )
    return name, desc


def stage_and_swap_skill_dir(src_dir: Path, dest: Path) -> None:
    """Copy candidate into sibling temp dir (preserving intra-skill symlinks safely), then swap atomically."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    stage_parent = Path(tempfile.mkdtemp(prefix=f".stage-{dest.name}-", dir=str(dest.parent)))
    staged = stage_parent / dest.name
    old_backup: Path | None = None
    try:
        shutil.copytree(src_dir, staged, ignore=ignore_junk, symlinks=True)
        if dest.exists():
            old_backup = stage_parent / f"{dest.name}.old"
            os.replace(dest, old_backup)
        os.replace(staged, dest)
    except Exception:
        if old_backup is not None and old_backup.exists() and not dest.exists():
            os.replace(old_backup, dest)
        raise
    finally:
        shutil.rmtree(stage_parent, ignore_errors=True)


def _allocate_numbered_skill_name(
    base_name: str,
    lib_root: Path,
    reserved_names: set[str],
    reserved_folders: set[str],
) -> str:
    base = safe_target_name(base_name)
    counter = 2
    while True:
        cand = safe_target_name(f"{base}-{counter}")
        if cand not in reserved_names and cand not in reserved_folders and not (lib_root / cand).exists():
            return cand
        counter += 1


def install_skill_dir(
    src_dir: Path,
    root: Path,
    target_folder: str,
    force: bool,
    dry_run: bool,
    *,
    rewrite_frontmatter_name: str | None = None,
) -> Path:
    dest = root / safe_target_name(target_folder)
    if dest.exists() and not force:
        raise FileExistsError(f"Skill already exists at {dest} (re-run with --force to replace)")
    if not dry_run:
        root.mkdir(parents=True, exist_ok=True)
        stage_and_swap_skill_dir(src_dir, dest)
        if rewrite_frontmatter_name:
            smd = dest / "SKILL.md"
            if not smd.is_file():
                for entry in dest.iterdir():
                    if entry.is_file() and entry.name.lower() == "skill.md":
                        smd = entry
                        break
            updated_txt = _rewrite_frontmatter_name(smd.read_text(encoding="utf-8"), rewrite_frontmatter_name)
            atomic_write_text(smd, updated_txt)
    return dest


def cmd_add(args: argparse.Namespace) -> int:
    root = Path(args.root).expanduser().resolve()
    local_path = Path(args.source).expanduser()
    on_conflict = getattr(args, "on_conflict", "fail")
    rewrite_name = bool(getattr(args, "rewrite_name", False))
    json_out = bool(getattr(args, "json", False))
    tmp_ctx: tempfile.TemporaryDirectory[str] | None = None

    source_type = "local"
    clone_url: str | None = None
    branch: str | None = None
    subpath: str | None = None
    commit_sha: str | None = None
    repo_dir: Path | None = None

    try:
        if local_path.exists():
            if local_path.is_symlink():
                print(f"error: symlinked local source path is not allowed: {args.source}", file=sys.stderr)
                return 1
            if local_path.is_file():
                if local_path.name.lower() != "skill.md":
                    print(f"error: local source must be a skill directory or SKILL.md file: {args.source}", file=sys.stderr)
                    return 1
                parent_dir = local_path.parent
                if parent_dir.is_symlink():
                    print(f"error: symlinked local skill directory is not allowed: {parent_dir}", file=sys.stderr)
                    return 1
                search_root = parent_dir.resolve()
            else:
                search_root = local_path.resolve()
            skill_hint = None
        else:
            source_type = "github"
            clone_url, branch, subpath, skill_hint = parse_github_source(args.source)
            valid_branch, br_err = validate_git_branch(branch)
            if br_err:
                print(f"error: {br_err}", file=sys.stderr)
                return 1
            tmp_ctx = tempfile.TemporaryDirectory(prefix="skillctl-add-")
            repo_dir = Path(tmp_ctx.name) / "repo"
            clone_args = ["clone", "--depth", "1", "--no-recurse-submodules"]
            if valid_branch:
                clone_args += ["--branch", valid_branch]
            clone_args += ["--", clone_url, str(repo_dir)]
            cmd = _safe_git_cmd(*clone_args)
            try:
                res = subprocess.run(cmd, capture_output=True, text=True, env=_git_safe_env(), timeout=120)
            except subprocess.TimeoutExpired:
                print(f"error: git clone timed out after 120s for {clone_url}", file=sys.stderr)
                return 1
            except OSError as exc:
                print(f"error: git clone failed: {exc}", file=sys.stderr)
                return 1
            if res.returncode != 0:
                print(f"error: git clone failed:\n{res.stderr.strip()}", file=sys.stderr)
                return 1
            repo_dir = repo_dir.resolve()
            commit_sha, detected_branch = git_head_info(repo_dir)
            if not branch:
                branch = detected_branch
            if subpath:
                cand_raw = repo_dir / subpath
                cand_sub = cand_raw.resolve()
                if not cand_sub.is_relative_to(repo_dir) or not cand_sub.is_dir():
                    print(f"error: invalid or missing subpath in repo: {subpath}", file=sys.stderr)
                    return 1
                search_root = cand_sub
            else:
                search_root = repo_dir

        discovered = discover_skills(search_root)
        if not discovered:
            print(f"error: no SKILL.md found under {args.source}", file=sys.stderr)
            return 1

        if args.list:
            for name, sdir in discovered:
                print(f"{name}\t{sdir}")
            return 0

        wanted: list[str] = []
        for item in args.skill:
            wanted.extend([s.strip() for s in item.split(",") if s.strip()])
        if skill_hint and skill_hint not in wanted:
            wanted.append(skill_hint)

        if wanted:
            by_name = {n: p for n, p in discovered}
            by_dir = {p.name: (n, p) for n, p in discovered}
            selected: list[tuple[str, Path]] = []
            for w in wanted:
                if w in by_name:
                    selected.append((w, by_name[w]))
                elif w in by_dir:
                    selected.append(by_dir[w])
                else:
                    avail = ", ".join(n for n, _ in discovered)
                    print(f"error: skill '{w}' not found. Available: {avail}", file=sys.stderr)
                    return 1
        elif len(discovered) == 1 or args.all:
            selected = discovered
        else:
            print("Multiple skills found. Pass --skill <name> or --all:", file=sys.stderr)
            for name, _ in discovered:
                print(f"  - {name}", file=sys.stderr)
            return 2

        if args.name and len(selected) != 1:
            print("error: --name can only be used when installing a single skill", file=sys.stderr)
            return 2

        existing_records, _ = scan_library(root) if root.exists() else ([], [])
        existing_by_name = {r.name: r for r in existing_records if r.valid}
        reserved_names: set[str] = set(existing_by_name.keys())
        reserved_folders: set[str] = {p.name for p in root.iterdir()} if root.exists() else set()

        # Pass 1: Pre-validate entire batch BEFORE mutating disk
        # Each tuple: (effective_name, original_fm_name, target_folder, sdir, rewrite_fm_to, renamed)
        install_plan: list[tuple[str, str, str, Path, str | None, bool]] = []
        skipped_items: list[dict[str, str]] = []
        batch_names: dict[str, str] = {}
        batch_folders: set[str] = set()
        allow_large = bool(getattr(args, "allow_large_files", False))

        for disc_name, sdir in selected:
            fm_name, _ = validate_candidate_skill_dir(sdir, allow_large_files=allow_large)
            target_folder = safe_target_name(args.name if args.name else disc_name)
            effective_name = target_folder if (args.name and rewrite_name) else fm_name
            rewrite_to: str | None = effective_name if effective_name != fm_name else None
            renamed = False
            dest = root / target_folder

            folder_conflict = (dest.exists() and not args.force) or (target_folder in batch_folders)
            name_conflict = False
            conflict_reason = ""
            if effective_name in batch_names and not args.allow_collision:
                name_conflict = True
                conflict_reason = (
                    f"duplicate skill name '{effective_name}' within install batch "
                    f"('{target_folder}' vs '{batch_names[effective_name]}')"
                )
            elif effective_name in existing_by_name:
                existing_rec = existing_by_name[effective_name]
                if existing_rec.rel_dir != target_folder and not args.allow_collision:
                    name_conflict = True
                    conflict_reason = (
                        f"skill name '{effective_name}' collides with existing skill at "
                        f"'{existing_rec.rel_skill_md}'"
                    )
                elif not args.force:
                    name_conflict = True
                    conflict_reason = f"skill '{effective_name}' already exists at '{existing_rec.rel_skill_md}'"
            elif folder_conflict:
                conflict_reason = f"Skill already exists at {dest}"

            if folder_conflict or name_conflict:
                if on_conflict == "skip":
                    skipped_items.append(
                        {
                            "name": effective_name,
                            "reason": conflict_reason or f"skill '{effective_name}' already exists",
                        }
                    )
                    continue
                if on_conflict == "rename":
                    new_name = _allocate_numbered_skill_name(
                        target_folder,
                        root,
                        reserved_names | set(batch_names.keys()),
                        reserved_folders | batch_folders,
                    )
                    target_folder = new_name
                    effective_name = new_name
                    rewrite_to = new_name
                    renamed = True
                    dest = root / target_folder
                else:
                    if target_folder in batch_folders:
                        print(f"error: duplicate destination folder '{target_folder}' in install batch", file=sys.stderr)
                        return 1
                    if effective_name in batch_names and not args.allow_collision:
                        print(f"error: {conflict_reason}", file=sys.stderr)
                        return 1
                    if effective_name in existing_by_name:
                        existing_rec = existing_by_name[effective_name]
                        if existing_rec.rel_dir != target_folder and not args.allow_collision:
                            print(
                                f"error: skill name '{effective_name}' collides with existing skill at "
                                f"'{existing_rec.rel_skill_md}' (pass --allow-collision to override)",
                                file=sys.stderr,
                            )
                            return 1
                    if dest.exists() and not args.force:
                        raise FileExistsError(f"Skill already exists at {dest} (re-run with --force to replace)")

            batch_names[effective_name] = target_folder
            batch_folders.add(target_folder)
            reserved_names.add(effective_name)
            reserved_folders.add(target_folder)
            install_plan.append((effective_name, fm_name, target_folder, sdir, rewrite_to, renamed))

        # Pass 2: Take backup once and install atomically
        if not args.dry_run and install_plan and root.exists():
            replaced = [tf for _, _, tf, _, _, _ in install_plan if (root / tf).exists()]
            create_backup_snapshot(root, "add", rel_paths=replaced)

        overrides: dict[str, dict[str, Any]] = {}
        installed_items: list[dict[str, Any]] = []
        for effective_name, fm_name, target_folder, sdir, rewrite_to, renamed in install_plan:
            meta_preview = inspect_skill_dir(sdir)
            dest = install_skill_dir(
                sdir,
                root=root,
                target_folder=target_folder,
                force=args.force,
                dry_run=args.dry_run,
                rewrite_frontmatter_name=rewrite_to,
            )
            entry_obj: dict[str, Any] = {
                "name": effective_name,
                "original_name": fm_name,
                "folder": target_folder,
                "target_path": str(dest),
                "renamed": renamed,
                "files": meta_preview["files"],
                "file_count": meta_preview["file_count"],
            }
            if meta_preview["files_truncated"]:
                entry_obj["files_truncated"] = True
            if meta_preview["executable_scripts"]:
                entry_obj["executable_scripts"] = meta_preview["executable_scripts"]
                entry_obj["warning"] = meta_preview["warning"]
            installed_items.append(entry_obj)
            if not json_out:
                prefix = "[dry-run] would install" if args.dry_run else "installed"
                rename_note = f" (renamed from {fm_name})" if renamed else ""
                print(f"{prefix}: {target_folder} -> {dest}{rename_note}")
                if args.dry_run:
                    shown_files = ", ".join(meta_preview["files"][:10])
                    if meta_preview["file_count"] > 10:
                        shown_files += f" (+{meta_preview['file_count'] - 10} more)"
                    print(f"  files ({meta_preview['file_count']}): {shown_files}")
                if meta_preview["warning"]:
                    print(f"  warning: {meta_preview['warning']}")

            rel_subpath = subpath
            if repo_dir is not None:
                rel_in_repo = sdir.resolve().relative_to(repo_dir.resolve()).as_posix()
                rel_subpath = None if rel_in_repo == "." else rel_in_repo

            overrides[effective_name] = {
                "source_type": source_type,
                "source": str(search_root) if source_type == "local" else args.source,
                "repo_url": clone_url,
                "branch": branch,
                "subpath": rel_subpath,
                "commit_sha": commit_sha,
                "updated_at": utc_now_iso(),
            }

        if not args.dry_run and install_plan:
            root.mkdir(parents=True, exist_ok=True)
            gitignore_path = root / ".gitignore"
            if not gitignore_path.is_file():
                atomic_write_text(gitignore_path, LIBRARY_GITIGNORE_TEMPLATE)
            sync_metadata_files(root, overrides=overrides, take_backup=False)

        if not json_out:
            for item in skipped_items:
                print(f"skipped (conflict): {item['name']} ({item['reason']})")
        else:
            if args.dry_run:
                status = "dry-run"
            elif installed_items:
                status = "ok"
            else:
                status = "skipped"
            print(
                json.dumps(
                    {
                        "status": status,
                        "dry_run": bool(args.dry_run),
                        "source_kind": source_type,
                        "originals_modified": False,
                        "on_conflict": on_conflict,
                        "library_root": str(root),
                        "installed": installed_items,
                        "skipped": skipped_items,
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )

        return 0
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        if tmp_ctx is not None:
            if os.name == "nt":
                safe_rmtree(Path(tmp_ctx.name))
            tmp_ctx.cleanup()


def _has_protected_rel_segment(rel_path: str) -> bool:
    for seg in Path(rel_path).parts:
        if seg in {"", "."}:
            continue
        if seg == ".." or seg.startswith(".") or seg.lower() in MIGRATE_SYSTEM_DIR_NAMES:
            return True
    return False


def cmd_remove(args: argparse.Namespace) -> int:
    root = Path(args.root).expanduser().resolve()
    json_out = bool(getattr(args, "json", False))
    records, _ = scan_library(root)
    target: SkillRecord | None = None
    for rec in records:
        if rec.name == args.name or rec.rel_dir == args.name:
            target = rec
            break

    if target is None:
        print(f"error: skill '{args.name}' not found in {root}", file=sys.stderr)
        return 1

    if target.rel_dir == "." or not target.rel_dir.strip():
        print(f"error: refusing to remove library root ({root})", file=sys.stderr)
        return 1
    if target.rel_dir == "_plugins":
        print("error: refusing to remove _plugins root directory", file=sys.stderr)
        return 1
    if _has_protected_rel_segment(target.rel_dir):
        print(
            f"error: refusing to remove protected/system skill path '{target.rel_dir}'",
            file=sys.stderr,
        )
        return 1
    if target.skill_dir.is_symlink():
        print(
            f"error: refusing to remove symlinked skill directory '{target.skill_dir}'",
            file=sys.stderr,
        )
        return 1
    try:
        target_resolved = target.skill_dir.resolve()
    except OSError as exc:
        print(f"error: failed resolving skill path '{target.skill_dir}': {exc}", file=sys.stderr)
        return 1
    if target_resolved == root or not target_resolved.is_relative_to(root):
        print(
            f"error: refusing to remove unsafe skill path '{target.skill_dir}' (must stay strictly inside {root})",
            file=sys.stderr,
        )
        return 1

    if target.scope == "plugin" and not args.allow_plugin:
        print(
            f"error: '{target.name}' is inside _plugins/ ({target.rel_dir}); "
            "pass --allow-plugin to remove it",
            file=sys.stderr,
        )
        return 1

    preview = inspect_skill_dir(target.skill_dir)
    if args.dry_run:
        if json_out:
            rep: dict[str, Any] = {
                "status": "dry-run",
                "dry_run": True,
                "name": target.name,
                "path": target.rel_dir,
                "scope": target.scope,
                "library_root": str(root),
                "files": preview["files"],
                "file_count": preview["file_count"],
            }
            if preview["files_truncated"]:
                rep["files_truncated"] = True
            print(json.dumps(rep, indent=2, ensure_ascii=False))
        else:
            print(f"[dry-run] would remove: {target.name} ({target.skill_dir})")
        return 0

    backup_path = create_backup_snapshot(root, f"remove-{target.name}", rel_paths=[target.rel_dir])
    safe_rmtree(target.skill_dir)
    sync_metadata_files(root, take_backup=False)
    stale_refs = find_stale_routing_references(root)
    stale_ref = target.name in stale_refs
    if json_out:
        print(
            json.dumps(
                {
                    "status": "ok",
                    "dry_run": False,
                    "name": target.name,
                    "path": target.rel_dir,
                    "scope": target.scope,
                    "library_root": str(root),
                    "backup_path": str(backup_path),
                    "stale_routing_ref": stale_ref,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
    else:
        print(f"removed: {target.name} ({target.rel_dir})")
        if stale_ref:
            print(
                f"note: '{target.name}' is still referenced in a curated table of ROUTING.md; update that row when ready.",
                file=sys.stderr,
            )
    return 0


def cmd_update(args: argparse.Namespace) -> int:
    root = Path(args.root).expanduser().resolve()
    lock = load_lockfile(root)
    skills_map: dict[str, Any] = lock.get("skills", {})

    if not args.names and not args.all:
        print("error: specify skill name(s) or --all", file=sys.stderr)
        return 2

    if args.all:
        targets = [
            name
            for name, meta in sorted(skills_map.items())
            if meta.get("source_type") == "github" and meta.get("repo_url")
        ]
        if not targets:
            print("No GitHub-tracked skills in skills.lock.json to update.")
            return 0
    else:
        targets = []
        for n in args.names:
            if n not in skills_map:
                print(f"error: skill '{n}' not found in skills.lock.json", file=sys.stderr)
                return 1
            meta = skills_map[n]
            if meta.get("source_type") != "github" or not meta.get("repo_url"):
                print(
                    f"error: skill '{n}' has source_type='{meta.get('source_type')}' (no GitHub repo_url recorded)",
                    file=sys.stderr,
                )
                return 1
            targets.append(n)

    by_repo: dict[tuple[str, str | None], list[str]] = defaultdict(list)
    for name in targets:
        meta = skills_map[name]
        by_repo[(meta["repo_url"], meta.get("branch"))].append(name)

    existing_records, _ = scan_library(root)
    existing_by_name = {r.name: r for r in existing_records if r.valid}

    overrides: dict[str, dict[str, Any]] = {}
    updated_count = 0
    backed_up = False
    allow_large = bool(getattr(args, "allow_large_files", False))

    try:
        for (repo_url, branch), skill_names in by_repo.items():
            valid_repo_url, url_err = validate_git_repo_url(repo_url)
            if url_err or not valid_repo_url:
                print(f"error: {url_err or f'invalid repo_url: {repo_url}'}", file=sys.stderr)
                return 1
            valid_branch, br_err = validate_git_branch(branch)
            if br_err:
                print(f"error: {br_err}", file=sys.stderr)
                return 1
            with tempfile.TemporaryDirectory(prefix="skillctl-upd-", ignore_cleanup_errors=(os.name == "nt")) as tmp:
                repo_dir = Path(tmp) / "repo"
                clone_args = ["clone", "--depth", "1", "--no-recurse-submodules"]
                if valid_branch:
                    clone_args += ["--branch", valid_branch]
                clone_args += ["--", valid_repo_url, str(repo_dir)]
                cmd = _safe_git_cmd(*clone_args)
                try:
                    res = subprocess.run(cmd, capture_output=True, text=True, env=_git_safe_env(), timeout=120)
                except subprocess.TimeoutExpired:
                    print(f"error: git clone timed out after 120s for {repo_url}", file=sys.stderr)
                    return 1
                except OSError as exc:
                    print(f"error: failed cloning {repo_url}: {exc}", file=sys.stderr)
                    return 1
                if res.returncode != 0:
                    print(f"error: failed cloning {repo_url}:\n{res.stderr.strip()}", file=sys.stderr)
                    return 1
                repo_dir = repo_dir.resolve()
                latest_sha, detected_branch = git_head_info(repo_dir)
                eff_branch = branch or detected_branch

                for name in skill_names:
                    meta = skills_map[name]
                    old_sha = meta.get("commit_sha")
                    subpath = meta.get("subpath")
                    if subpath:
                        src_dir = (repo_dir / subpath).resolve()
                        if not src_dir.is_relative_to(repo_dir):
                            print(f"error: unsafe subpath in lockfile for {name}: {subpath}", file=sys.stderr)
                            return 1
                    else:
                        src_dir = repo_dir

                    if not (src_dir / "SKILL.md").is_file():
                        print(f"error: SKILL.md missing in upstream {repo_url} ({subpath or '.'})", file=sys.stderr)
                        return 1

                    rel_target = meta["path"]
                    dest = (root / rel_target).resolve()
                    if not dest.is_relative_to(root) or dest == root:
                        print(f"error: unsafe target path in lockfile for {name}: {rel_target}", file=sys.stderr)
                        return 1

                    local_drifted = (
                        not dest.is_dir()
                        or (meta.get("content_sha256") and compute_dir_sha256(dest) != meta.get("content_sha256"))
                    )
                    if not getattr(args, "force", False) and not local_drifted and old_sha and latest_sha and old_sha == latest_sha:
                        print(f"up-to-date: {name} ({latest_sha[:8]})")
                        continue

                    if args.dry_run:
                        print(f"[dry-run] would update: {name} ({(old_sha or 'none')[:8]} -> {(latest_sha or 'unknown')[:8]})")
                        continue

                    fm_name, _ = validate_candidate_skill_dir(src_dir, allow_large_files=allow_large)
                    if fm_name != name and fm_name in existing_by_name and existing_by_name[fm_name].rel_dir != rel_target:
                        print(
                            f"error: upstream renamed '{name}' to '{fm_name}', colliding with "
                            f"'{existing_by_name[fm_name].rel_skill_md}'",
                            file=sys.stderr,
                        )
                        return 1

                    if not backed_up:
                        rel_backup_targets = [skills_map[n]["path"] for n in targets if "path" in skills_map[n]]
                        create_backup_snapshot(root, "update", rel_paths=rel_backup_targets)
                        backed_up = True

                    stage_and_swap_skill_dir(src_dir, dest)
                    updated_count += 1
                    overrides[fm_name] = {
                        "source_type": "github",
                        "source": meta.get("source") or repo_url,
                        "repo_url": repo_url,
                        "branch": eff_branch,
                        "subpath": subpath,
                        "commit_sha": latest_sha,
                        "updated_at": utc_now_iso(),
                    }
                    print(f"updated: {name} -> {(latest_sha or 'unknown')[:8]}")
        return 0
    finally:
        if updated_count > 0 and not args.dry_run:
            sync_metadata_files(root, overrides=overrides, take_backup=False)
