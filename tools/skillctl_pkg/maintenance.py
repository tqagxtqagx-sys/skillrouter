"""Library inspection, sync, approval, cleanup, backup, init, and strict doctor commands."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

from .constants import (
    IGNORE_FILES,
    LARGE_SKILL_MD_CHARS,
    LIBRARY_GITIGNORE_TEMPLATE,
    MAX_SINGLE_FILE_BYTES,
    utc_now_iso,
)
from .state import (
    _ensure_no_escaping_symlinks,
    atomic_write_text,
    backup_external_config,
    create_backup_snapshot,
    state_backup_root,
    validate_backup_rel_path,
    validate_snapshot_name,
)
from .scanner import (
    compute_file_sha256,
    find_broken_relative_links,
    scan_library,
)
from .metadata import (
    build_synced_lockfile,
    classify_skill_record,
    find_stale_routing_references,
    generate_inventory_markdown,
    generate_routing_markdown,
    load_lockfile,
    lockfile_path,
    sync_metadata_files,
    write_lockfile,
)
from .installer import stage_and_swap_skill_dir

def cmd_list(args: argparse.Namespace) -> int:
    root = Path(args.root).expanduser().resolve()
    records, _ = scan_library(root)
    lock_skills = load_lockfile(root).get("skills", {})
    if args.scope != "all":
        records = [r for r in records if r.scope == args.scope]

    invalid_records = [r for r in records if not r.valid]
    if args.json:
        payload = []
        for r in records:
            dom, _ = classify_skill_record(r, lock_skills.get(r.name))
            payload.append(
                {
                    "name": r.name,
                    "scope": r.scope,
                    "domain": dom,
                    "plugin_group": r.plugin_group,
                    "path": r.rel_dir,
                    "lines": r.line_count,
                    "chars": r.char_count,
                    "valid": r.valid,
                    "error": r.error,
                }
            )
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        for r in records:
            if r.valid:
                print(f"{r.name}\t{r.scope}\t{r.rel_dir}")
            else:
                print(f"{r.name}\tINVALID\t{r.rel_dir}\t{r.error}")
        if invalid_records:
            print(
                f"warning: {len(invalid_records)} invalid skill(s) detected; run 'skillctl doctor' for details",
                file=sys.stderr,
            )
    return 0


def cmd_sync_lock(args: argparse.Namespace) -> int:
    root = Path(args.root).expanduser().resolve()
    lpath = lockfile_path(root)
    existing = load_lockfile(root)
    _, changed = build_synced_lockfile(root, existing=existing)
    if args.check:
        if not lpath.is_file() or changed:
            print("skills.lock.json is out of sync with disk.", file=sys.stderr)
            return 1
        print("skills.lock.json is in sync.")
        return 0

    if changed or not lpath.is_file():
        create_backup_snapshot(root, "sync-lock")
    wrote = write_lockfile(root)
    print("updated skills.lock.json" if wrote else "skills.lock.json already up to date")
    return 0


def cmd_sync_inventory(args: argparse.Namespace) -> int:
    root = Path(args.root).expanduser().resolve()
    inv_path = root / "INVENTORY.md"
    expected = generate_inventory_markdown(root)
    current = inv_path.read_text(encoding="utf-8") if inv_path.is_file() else None

    if args.check:
        if current != expected:
            print("INVENTORY.md is out of sync with disk.", file=sys.stderr)
            return 1
        print("INVENTORY.md is in sync.")
        return 0

    if current != expected:
        create_backup_snapshot(root, "sync-inventory")
        atomic_write_text(inv_path, expected)
        print("updated INVENTORY.md")
    else:
        print("INVENTORY.md already up to date")
    return 0


def cmd_sync_routing(args: argparse.Namespace) -> int:
    root = Path(args.root).expanduser().resolve()
    rpath = root / "ROUTING.md"
    expected = generate_routing_markdown(root)
    current = rpath.read_text(encoding="utf-8") if rpath.is_file() else None

    if args.check:
        if current != expected:
            print("ROUTING.md is out of sync with disk.", file=sys.stderr)
            return 1
        print("ROUTING.md is in sync.")
        return 0

    if current != expected:
        create_backup_snapshot(root, "sync-routing")
        atomic_write_text(rpath, expected)
        print("updated ROUTING.md")
    else:
        print("ROUTING.md already up to date")
    return 0


def cmd_sync_all(args: argparse.Namespace) -> int:
    root = Path(args.root).expanduser().resolve()
    if args.check:
        rc = 0
        for sub_fn in (cmd_sync_lock, cmd_sync_inventory, cmd_sync_routing):
            if sub_fn(args) != 0:
                rc = 1
        return rc
    res = sync_metadata_files(root, take_backup=True)
    changed = [k for k, v in res.items() if v]
    print(f"synced metadata ({', '.join(changed) if changed else 'already up to date'})")
    return 0


def cmd_approve_file(args: argparse.Namespace) -> int:
    """Pin an approved >25MB media/baseline file by exact byte size + SHA-256 in skills.lock.json."""
    root = Path(args.root).expanduser().resolve()
    fpath = (root / args.rel_path).resolve()
    if not fpath.is_relative_to(root) or not fpath.is_file() or fpath.is_symlink():
        print(f"error: '{args.rel_path}' must be an existing regular file inside {root}", file=sys.stderr)
        return 1
    rel_norm = fpath.relative_to(root).as_posix()
    sz = fpath.stat().st_size
    digest = compute_file_sha256(fpath)

    create_backup_snapshot(root, "approve-file")
    lock = load_lockfile(root)
    ack = dict(lock.get("acknowledged_large_files") or {})
    ack[rel_norm] = {
        "size_bytes": sz,
        "sha256": digest,
        "reason": args.reason.strip() or "User-approved large asset",
        "approved_at": utc_now_iso(),
    }
    lock["acknowledged_large_files"] = dict(sorted(ack.items()))
    doc, _ = build_synced_lockfile(root, existing=lock)
    atomic_write_text(lockfile_path(root), json.dumps(doc, indent=2, ensure_ascii=False) + "\n")
    print(f"approved large file: {rel_norm} ({sz} bytes, sha256={digest[:12]}…)")
    return 0


def cmd_backups(args: argparse.Namespace) -> int:
    root = Path(args.root).expanduser().resolve()
    broot = state_backup_root(root)
    snaps = sorted(
        (d for d in broot.iterdir() if d.is_dir() and (d / "manifest.json").is_file()),
        key=lambda p: ((p / "manifest.json").stat().st_mtime_ns, p.name),
        reverse=True,
    )
    if args.backups_action == "list":
        if not snaps:
            print("No backups recorded yet.")
            return 0
        for s in snaps:
            mf = json.loads((s / "manifest.json").read_text(encoding="utf-8"))
            print(f"{mf['snapshot_id']}\t{mf['operation']}\titems={len(mf.get('items', []))}")
        return 0

    if args.backups_action == "restore":
        if not snaps:
            print("error: no backup snapshots available to restore", file=sys.stderr)
            return 1
        try:
            snap_name = snaps[0].name if args.snapshot == "latest" else args.snapshot
            target_snap = validate_snapshot_name(snap_name, broot)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        if not (target_snap / "manifest.json").is_file():
            print(f"error: backup snapshot '{args.snapshot}' not found in {broot}", file=sys.stderr)
            return 1
        try:
            mf = json.loads((target_snap / "manifest.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"error: unreadable snapshot manifest '{target_snap.name}': {exc}", file=sys.stderr)
            return 1
        raw_items = mf.get("items", [])
        if not isinstance(raw_items, list):
            print(f"error: invalid items list in snapshot manifest '{target_snap.name}'", file=sys.stderr)
            return 1

        files_dir = (target_snap / "files").resolve()
        if not files_dir.is_dir() or not files_dir.is_relative_to(target_snap):
            print(f"error: invalid snapshot files directory in '{target_snap.name}'", file=sys.stderr)
            return 1

        validated_items: list[tuple[str, str, Path, Path]] = []
        for item in raw_items:
            if not isinstance(item, dict):
                print("error: malformed item entry in snapshot manifest", file=sys.stderr)
                return 1
            rel = item.get("path")
            kind = item.get("kind")
            if kind not in {"file", "dir"}:
                print(f"error: unsupported item kind in snapshot manifest: {kind!r}", file=sys.stderr)
                return 1
            try:
                clean_rel, dst = validate_backup_rel_path(str(rel or ""), root)
                _, src = validate_backup_rel_path(str(rel or ""), files_dir)
                if kind == "dir" and src.is_dir():
                    _ensure_no_escaping_symlinks(src, src.resolve())
            except ValueError as exc:
                print(f"error: refusing restore due to unsafe path in snapshot: {exc}", file=sys.stderr)
                return 1
            validated_items.append((clean_rel, kind, src, dst))

        if getattr(args, "dry_run", False):
            print(f"[dry-run] would restore snapshot: {mf.get('snapshot_id', target_snap.name)}")
            for clean_rel, kind, src, _ in validated_items:
                if (kind == "file" and src.is_file()) or (kind == "dir" and src.is_dir()):
                    print(f"[dry-run] would restore {kind}: {clean_rel}")
            return 0

        pre_snap = create_backup_snapshot(
            root,
            "pre-restore",
            rel_paths=[clean_rel for clean_rel, _, _, _ in validated_items],
            protect_snapshot=target_snap,
        )
        for clean_rel, kind, src, dst in validated_items:
            if kind == "file" and src.is_file():
                dst.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_text(dst, src.read_text(encoding="utf-8"))
            elif kind == "dir" and src.is_dir():
                stage_and_swap_skill_dir(src, dst)
        print(f"pre-restore backup: {pre_snap.name}")
        print(f"restored snapshot: {mf.get('snapshot_id', target_snap.name)}")
        return 0
    return 1


def cmd_clean(args: argparse.Namespace) -> int:
    root = Path(args.root).expanduser().resolve()
    removed_dirs = 0
    removed_files = 0
    failures = 0
    for dirpath, dirnames, filenames in os.walk(root, topdown=False):
        if ".git" in Path(dirpath).parts:
            continue
        dpath = Path(dirpath)
        for fn in filenames:
            if fn in IGNORE_FILES or fn.endswith((".pyc", ".pyo")):
                fpath = dpath / fn
                if args.dry_run:
                    print(f"[dry-run] would remove file: {fpath.relative_to(root)}")
                    removed_files += 1
                else:
                    try:
                        fpath.unlink(missing_ok=True)
                        removed_files += 1
                    except OSError as exc:
                        print(f"error: failed removing {fpath}: {exc}", file=sys.stderr)
                        failures += 1
        if dpath.name == "__pycache__":
            if args.dry_run:
                print(f"[dry-run] would remove dir: {dpath.relative_to(root)}")
                removed_dirs += 1
            else:
                try:
                    shutil.rmtree(dpath)
                    removed_dirs += 1
                except OSError as exc:
                    print(f"error: failed removing {dpath}: {exc}", file=sys.stderr)
                    failures += 1
    print(f"cleaned: {removed_dirs} __pycache__ dirs, {removed_files} clutter files")
    return 1 if failures else 0


def cmd_doctor(args: argparse.Namespace) -> int:
    root = Path(args.root).expanduser().resolve()
    records, fm_errors = scan_library(root)
    lock_data = load_lockfile(root)
    ack_large: dict[str, Any] = (
        lock_data.get("acknowledged_large_files")
        if isinstance(lock_data.get("acknowledged_large_files"), dict)
        else {}
    )

    errors: list[str] = []
    warnings: list[str] = []
    approved_large_ok: list[str] = []

    # 1. Frontmatter errors
    for rel_smd, msg in fm_errors:
        errors.append(f"frontmatter: {rel_smd}: {msg}")

    # 2. Duplicate / shadowed names
    by_name: dict[str, list[str]] = defaultdict(list)
    for rec in records:
        if rec.valid:
            by_name[rec.name].append(rec.rel_skill_md)
    duplicates = {k: v for k, v in sorted(by_name.items()) if len(v) > 1}
    for name, paths in duplicates.items():
        errors.append(f"duplicate_name: '{name}' in {paths}")

    # 3. Broken relative links
    broken_links = find_broken_relative_links(records, root=root)
    for rel_smd, target in broken_links:
        errors.append(f"broken_link: {rel_smd} -> {target}")

    # 4. Clutter, broken symlinks & >25MB single-file checks (with SHA-256 pinned approvals)
    pycache_dirs: list[str] = []
    clutter_files: list[str] = []
    oversized_files: list[str] = []
    broken_symlinks: list[str] = []
    clutter_dirs_found: list[str] = []

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d != ".git" and not d.endswith(".egg-info")]
        dpath = Path(dirpath)
        if dpath.name == "__pycache__":
            pycache_dirs.append(dpath.relative_to(root).as_posix())
        elif dpath != root and dpath.name in {"node_modules", ".venv", "venv", ".pytest_cache", ".mypy_cache", ".ruff_cache"}:
            clutter_dirs_found.append(dpath.relative_to(root).as_posix())
            dirnames[:] = []
            continue

        for dname in list(dirnames):
            sub_dir = dpath / dname
            if sub_dir.is_symlink() and not sub_dir.exists():
                broken_symlinks.append(sub_dir.relative_to(root).as_posix())
                dirnames.remove(dname)
        for fn in filenames:
            fpath = dpath / fn
            rel = fpath.relative_to(root).as_posix()
            if fpath.is_symlink():
                if not fpath.exists():
                    broken_symlinks.append(rel)
                continue
            if fn in IGNORE_FILES or fn.endswith((".pyc", ".pyo")):
                clutter_files.append(rel)
            if fpath.is_file():
                try:
                    sz = fpath.stat().st_size
                except OSError as exc:
                    errors.append(f"stat_error: {rel} ({exc.strerror or exc})")
                    continue
                if sz > MAX_SINGLE_FILE_BYTES:
                    pin = ack_large.get(rel)
                    if isinstance(pin, dict):
                        expected_sz = pin.get("size_bytes")
                        expected_sha = pin.get("sha256")
                        actual_sha = compute_file_sha256(fpath)
                        if expected_sz == sz and expected_sha == actual_sha:
                            approved_large_ok.append(f"{rel} ({sz / 1024 / 1024:.2f} MB, sha256 verified)")
                            continue
                        errors.append(
                            f"approved_large_file_drift: {rel} changed (expected size={expected_sz} sha256={str(expected_sha)[:12]}…, "
                            f"got size={sz} sha256={actual_sha[:12]}…)"
                        )
                    else:
                        oversized_files.append(f"{rel} ({sz / 1024 / 1024:.2f} MB)")

    for pinned_rel in sorted(ack_large):
        if not (root / pinned_rel).is_file():
            warnings.append(f"stale_large_file_approval: {pinned_rel} no longer exists on disk")

    for rel in sorted(set(broken_symlinks)):
        errors.append(f"broken_symlink: {rel}")
    for rel in pycache_dirs:
        msg = f"clutter: __pycache__ directory present at {rel}"
        (errors if args.strict else warnings).append(msg)
    for rel in clutter_dirs_found:
        msg = f"clutter: dev/cache directory present at {rel}"
        (errors if args.strict else warnings).append(msg)
    for rel in clutter_files:
        msg = f"clutter: file present at {rel}"
        (errors if args.strict else warnings).append(msg)
    for item in oversized_files:
        msg = f"large_file (>25MB): {item}"
        (errors if args.strict else warnings).append(msg)

    # 5. Token budget warnings for extra-large SKILL.md files (informational warning, non-fatal)
    for rec in records:
        if rec.char_count > LARGE_SKILL_MD_CHARS:
            approx_tok = rec.char_count // 4
            warnings.append(f"large_skill_md: {rec.rel_skill_md} (~{approx_tok} tokens)")

    # 6. INVENTORY.md, skills.lock.json & ROUTING.md sync + stale reference checks
    inv_path = root / "INVENTORY.md"
    expected_inv = generate_inventory_markdown(root)
    inv_in_sync = inv_path.is_file() and inv_path.read_text(encoding="utf-8") == expected_inv
    if not inv_in_sync:
        msg = "inventory_drift: INVENTORY.md is missing or out of sync (run 'skillctl sync-all')"
        (errors if args.strict else warnings).append(msg)

    lpath = lockfile_path(root)
    lock_in_sync = False
    if lpath.is_file():
        _, lock_changed = build_synced_lockfile(root, existing=lock_data)
        lock_in_sync = not lock_changed
    if not lock_in_sync:
        msg = "lockfile_drift: skills.lock.json is missing or out of sync (run 'skillctl sync-all')"
        (errors if args.strict else warnings).append(msg)

    rpath = root / "ROUTING.md"
    expected_rout = generate_routing_markdown(root)
    rout_in_sync = rpath.is_file() and rpath.read_text(encoding="utf-8") == expected_rout
    if not rout_in_sync:
        msg = "routing_drift: ROUTING.md is missing or out of sync (run 'skillctl sync-all')"
        (errors if args.strict else warnings).append(msg)

    stale_routing = find_stale_routing_references(root)
    for sref in stale_routing:
        msg = f"routing_stale_ref: curated ROUTING.md references missing skill '{sref}'"
        (errors if args.strict else warnings).append(msg)

    personal_count = sum(1 for r in records if r.scope == "personal")
    plugin_count = sum(1 for r in records if r.scope == "plugin")
    status = "ok" if not errors else "error"
    plat = sys.platform
    schedule_updates_supported = plat == "darwin" or plat.startswith("linux")

    report = {
        "status": status,
        "platform": plat,
        "schedule_updates_supported": schedule_updates_supported,
        "root": str(root),
        "total_skills": len(records),
        "personal_skills": personal_count,
        "plugin_skills": plugin_count,
        "duplicates": len(duplicates),
        "broken_links": len(broken_links),
        "broken_symlinks": len(set(broken_symlinks)),
        "inventory_in_sync": inv_in_sync,
        "lockfile_in_sync": lock_in_sync,
        "routing_in_sync": rout_in_sync,
        "approved_large_files": approved_large_ok,
        "errors": errors,
        "warnings": warnings,
    }

    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(f"SkillLibrary Doctor [{status.upper()}]")
        print(f"  Root:            {root}")
        print(f"  Total skills:    {len(records)} (personal: {personal_count}, plugins: {plugin_count})")
        print(f"  Duplicates:      {len(duplicates)}")
        print(f"  Broken links:    {len(broken_links)}")
        print(f"  Broken symlinks: {len(set(broken_symlinks))}")
        print(f"  INVENTORY sync:  {'yes' if inv_in_sync else 'NO'}")
        print(f"  Lockfile sync:   {'yes' if lock_in_sync else 'NO'}")
        print(f"  ROUTING sync:    {'yes' if rout_in_sync else 'NO'}")
        if not schedule_updates_supported:
            print(f"  Platform note:   {plat} (automated schedule-updates not applicable; run 'skillctl check-updates' manually)")
        if approved_large_ok:
            print(f"  Pinned >25MB OK: {len(approved_large_ok)}")
        if warnings:
            print(f"  Warnings ({len(warnings)}):")
            for w in warnings:
                print(f"    - {w}")
        if errors:
            print(f"  Errors ({len(errors)}):")
            for e in errors:
                print(f"    - {e}")

    return 0 if not errors else 1


def _init_library_structure(lib_root: Path, *, force_gitignore: bool = False) -> dict[str, Any]:
    """Create or refresh clean library metadata files without clobbering existing skills or curated rules."""
    lib_root = lib_root.expanduser().resolve()
    existed = lib_root.exists()
    lib_root.mkdir(parents=True, exist_ok=True)

    gitignore_path = lib_root / ".gitignore"
    gitignore_created = False
    if force_gitignore or not gitignore_path.is_file():
        atomic_write_text(gitignore_path, LIBRARY_GITIGNORE_TEMPLATE)
        gitignore_created = True

    had_metadata = any(
        (lib_root / fn).is_file() for fn in ("skills.lock.json", "INVENTORY.md", "ROUTING.md")
    )
    synced = sync_metadata_files(lib_root, take_backup=had_metadata)

    return {
        "library_root": str(lib_root),
        "created_directory": not existed,
        "gitignore": "written" if gitignore_created else "preserved",
        "files": {
            "skills.lock.json": "written" if synced["lockfile"] else "up-to-date",
            "INVENTORY.md": "written" if synced["inventory"] else "up-to-date",
            "ROUTING.md": "written" if synced["routing"] else "up-to-date",
            ".gitignore": "written" if gitignore_created else "preserved",
        },
    }


def cmd_init(args: argparse.Namespace) -> int:
    target = Path(args.library or args.root).expanduser().resolve()
    res = _init_library_structure(target, force_gitignore=bool(args.force))
    if args.json:
        print(json.dumps(res, indent=2, ensure_ascii=False))
    else:
        print(f"Initialized SkillLibrary at: {res['library_root']}")
        for fname, state in res["files"].items():
            print(f"  - {fname}: {state}")
        print(f"Next step: skillctl --root {res['library_root']} migrate --dry-run")
    return 0


def cmd_backup_config(args: argparse.Namespace) -> int:
    cfg = Path(args.config_path).expanduser().resolve()
    if not cfg.is_file():
        print(f"error: config file not found: {cfg}", file=sys.stderr)
        return 1
    bak = backup_external_config(cfg)
    if bak is None:
        print(f"error: failed backing up {cfg}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps({"source": str(cfg), "backup": str(bak)}, indent=2, ensure_ascii=False))
    else:
        print(f"backed up: {cfg} -> {bak}")
    return 0
