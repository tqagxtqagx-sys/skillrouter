"""Atomic file writes, update-check state tracking, and off-tree backup management."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any

from .constants import (
    MAX_BACKUPS_RETAINED,
    UPDATE_CHECK_DUE_DAYS,
    UPDATE_CHECK_STATE_FILENAME,
    WEEKLY_UPDATES_REPORT_FILENAME,
    ignore_junk,
    utc_now_iso,
    utc_timestamp_compact,
)

def _handle_remove_readonly(func: Any, path: str, _exc: Any) -> None:
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except OSError:
        pass


def safe_rmtree(path: Path) -> None:
    """Remove a directory tree safely, clearing read-only attributes (e.g. .git packfiles on Windows)."""
    if not path.exists() and not path.is_symlink():
        return
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_handle_remove_readonly)
    else:
        shutil.rmtree(path, onerror=_handle_remove_readonly)


def atomic_write_text(target: Path, content: str) -> None:
    """Atomically write UTF-8 text via same-directory temp file + fsync + os.replace."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def skillctl_state_dir() -> Path:
    return Path(
        os.environ.get("SKILLCTL_STATE_DIR", str(Path.home() / ".local" / "state" / "skillctl"))
    ).expanduser()


def update_check_state_path() -> Path:
    return skillctl_state_dir() / UPDATE_CHECK_STATE_FILENAME


def weekly_updates_report_path() -> Path:
    return skillctl_state_dir() / WEEKLY_UPDATES_REPORT_FILENAME


def load_update_check_state() -> dict[str, Any]:
    path = update_check_state_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def record_update_check_state(library_root: Path, report: dict[str, Any]) -> None:
    """Persist the last check-updates timestamp off-tree in $SKILLCTL_STATE_DIR/update_check_state.json."""
    base = skillctl_state_dir()
    state_path = base / UPDATE_CHECK_STATE_FILENAME
    lib_key = str(library_root.expanduser().resolve())
    checked_at = str(report.get("checked_at") or utc_now_iso())

    existing = load_update_check_state()
    raw_by_lib = existing.get("by_library")
    by_library: dict[str, Any] = dict(raw_by_lib) if isinstance(raw_by_lib, dict) else {}
    entry = {
        "last_update_check_at": checked_at,
        "status": str(report.get("status", "ok")),
        "checked_skills": int(report.get("checked_skills", 0)),
        "updates_available": int(report.get("updates_available", 0)),
        "local_conflicts_count": int(report.get("local_conflicts_count", 0)),
        "error_count": int(report.get("error_count", 0)),
    }
    by_library[lib_key] = entry
    payload = {
        "schema_version": 1,
        "last_update_check_at": checked_at,
        "library_root": lib_key,
        "status": entry["status"],
        "checked_skills": entry["checked_skills"],
        "updates_available": entry["updates_available"],
        "local_conflicts_count": entry["local_conflicts_count"],
        "error_count": entry["error_count"],
        "by_library": by_library,
    }
    try:
        base.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(base, 0o700)
        except OSError:
            pass
        atomic_write_text(state_path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    except OSError:
        # Read-only or restricted state directory must never fail a read-only update check.
        pass


def get_library_update_check_status(
    library_root: Path,
    *,
    now: dt.datetime | None = None,
) -> tuple[str | None, bool]:
    """Return (last_update_check_at, updates_check_due) for library_root."""
    state = load_update_check_state()
    if not state:
        return None, True

    resolved_root = str(library_root.expanduser().resolve())
    last_at: str | None = None
    by_lib = state.get("by_library")
    if isinstance(by_lib, dict) and by_lib:
        entry = by_lib.get(resolved_root)
        if not isinstance(entry, dict):
            for k, v in by_lib.items():
                if not isinstance(v, dict):
                    continue
                try:
                    if str(Path(k).expanduser().resolve()) == resolved_root:
                        entry = v
                        break
                except OSError:
                    continue
        if isinstance(entry, dict) and isinstance(entry.get("last_update_check_at"), str):
            last_at = entry["last_update_check_at"].strip() or None
    else:
        top_root = state.get("library_root")
        root_matches = True
        if isinstance(top_root, str) and top_root.strip():
            try:
                root_matches = str(Path(top_root).expanduser().resolve()) == resolved_root
            except OSError:
                root_matches = top_root.strip() == resolved_root
        if root_matches and isinstance(state.get("last_update_check_at"), str):
            last_at = state["last_update_check_at"].strip() or None

    if not last_at:
        return None, True

    try:
        parsed = dt.datetime.fromisoformat(last_at.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None, True

    ref_now = now if now is not None else dt.datetime.now(dt.timezone.utc)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=dt.timezone.utc)
    due = (ref_now - parsed) >= dt.timedelta(days=UPDATE_CHECK_DUE_DAYS)
    return last_at, due


def state_backup_root(library_root: Path) -> Path:
    base = skillctl_state_dir()
    slug_hash = hashlib.sha256(str(library_root.resolve()).encode("utf-8")).hexdigest()[:8]
    slug = f"{library_root.name}-{slug_hash}"
    broot = base / "backups" / slug
    broot.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(base, 0o700)
    except OSError:
        pass
    return broot


def prune_backups(
    broot: Path,
    keep: int = MAX_BACKUPS_RETAINED,
    *,
    protect: Path | None = None,
) -> None:
    if not broot.is_dir():
        return
    protected_resolved = protect.resolve() if protect is not None else None
    snaps = sorted(
        (d for d in broot.iterdir() if d.is_dir() and (d / "manifest.json").is_file()),
        key=lambda p: p.name,
    )
    if len(snaps) <= keep:
        return
    for old in snaps[: len(snaps) - keep]:
        if protected_resolved is not None and old.resolve() == protected_resolved:
            continue
        shutil.rmtree(old, ignore_errors=True)


def _sanitize_snapshot_operation(operation: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", str(operation)).strip(".-")
    return cleaned or "op"


def _ensure_no_escaping_symlinks(target_dir: Path, boundary_root: Path) -> None:
    """Ensure every symlink inside target_dir resolves strictly within boundary_root."""
    bound = boundary_root.resolve()
    for dirpath, dirnames, filenames in os.walk(target_dir, followlinks=False):
        cur = Path(dirpath)
        for entry_name in list(dirnames) + list(filenames):
            full = cur / entry_name
            if not full.is_symlink():
                continue
            try:
                resolved = full.resolve(strict=True)
            except OSError as exc:
                raise ValueError(f"broken or unreadable symlink inside backup path: {full}") from exc
            if not resolved.is_relative_to(bound):
                raise ValueError(f"escaping symlink is not allowed in backup path: {entry_name}")


def validate_snapshot_name(snapshot: str, broot: Path) -> Path:
    """Validate snapshot identifier and ensure it resolves strictly inside broot."""
    if not isinstance(snapshot, str) or not snapshot:
        raise ValueError("invalid backup snapshot name: empty value")
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7f for ch in snapshot):
        raise ValueError(f"invalid backup snapshot name: {snapshot!r}")
    if "/" in snapshot or "\\" in snapshot or ".." in snapshot or snapshot in {".", ".."} or snapshot.startswith("."):
        raise ValueError(f"unsafe backup snapshot name: {snapshot!r}")
    broot_resolved = broot.resolve()
    cand = broot / snapshot
    if cand.is_symlink():
        raise ValueError(f"symlink backup snapshot is not allowed: {snapshot!r}")
    cand_resolved = cand.resolve()
    if (
        cand_resolved == broot_resolved
        or not cand_resolved.is_relative_to(broot_resolved)
        or cand_resolved.parent != broot_resolved
    ):
        raise ValueError(f"backup snapshot path escapes backups directory: {snapshot!r}")
    return cand_resolved


def validate_backup_rel_path(rel_path: str, base_root: Path) -> tuple[str, Path]:
    """Validate a relative path for backup/restore: reject '..', '.', root, escapes, and symlinks."""
    if not isinstance(rel_path, str) or not rel_path:
        raise ValueError("unsafe backup path: empty value")
    if "\x00" in rel_path or any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in rel_path):
        raise ValueError(f"unsafe backup path (control characters): {rel_path!r}")
    if "\\" in rel_path or rel_path.startswith("/") or Path(rel_path).is_absolute():
        raise ValueError(f"unsafe backup path (absolute or backslash path): {rel_path!r}")

    parts = PurePosixPath(rel_path).parts
    if not parts or any(p in {"", ".", "..", "/"} for p in parts):
        raise ValueError(f"unsafe backup path (traversal or root reference): {rel_path!r}")
    if ":" in parts[0]:
        raise ValueError(f"unsafe backup path (drive/scheme prefix): {rel_path!r}")

    clean_rel = "/".join(parts)
    root_resolved = base_root.resolve()

    cur = root_resolved
    for part in parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"unsafe symlink component in backup path: {rel_path!r}")
        cur_resolved = cur.resolve()
        if cur_resolved == root_resolved or not cur_resolved.is_relative_to(root_resolved):
            raise ValueError(f"unsafe backup path escaping root: {rel_path!r}")

    cand_resolved = cur.resolve()
    if cand_resolved == root_resolved or not cand_resolved.is_relative_to(root_resolved):
        raise ValueError(f"unsafe backup path escaping root: {rel_path!r}")
    if cand_resolved.is_dir():
        _ensure_no_escaping_symlinks(cand_resolved, cand_resolved)
    return clean_rel, cand_resolved


def create_backup_snapshot(
    library_root: Path,
    operation: str,
    rel_paths: list[str] | None = None,
    *,
    protect_snapshot: Path | None = None,
) -> Path:
    """Snapshot metadata files (and optional skill folders) into off-tree ~/.local/state/skillctl/backups/."""
    lib_root = library_root.resolve()
    default_meta = ["skills.lock.json", "INVENTORY.md", "ROUTING.md"]
    targets = list(dict.fromkeys(default_meta + (rel_paths or [])))

    # Validate all relative paths before creating snapshot directories (fail closed).
    validated_targets: list[tuple[str, Path]] = []
    for rel in targets:
        clean_rel, src = validate_backup_rel_path(rel, lib_root)
        validated_targets.append((clean_rel, src))

    broot = state_backup_root(lib_root)
    safe_op = _sanitize_snapshot_operation(operation)
    snap_id = f"{utc_timestamp_compact()}-{safe_op}-{os.getpid()}"
    snap_dir = broot / snap_id
    suffix = 1
    while snap_dir.exists():
        snap_id = f"{utc_timestamp_compact()}-{safe_op}-{os.getpid()}-{suffix}"
        snap_dir = broot / snap_id
        suffix += 1
    files_dir = snap_dir / "files"
    files_dir.mkdir(parents=True, exist_ok=True)

    recorded: list[dict[str, Any]] = []
    try:
        for clean_rel, src in validated_targets:
            if not src.exists() and not src.is_symlink():
                continue
            _, dst = validate_backup_rel_path(clean_rel, files_dir)
            dst.parent.mkdir(parents=True, exist_ok=True)
            if src.is_dir() and not src.is_symlink():
                _ensure_no_escaping_symlinks(src, src.resolve())
                shutil.copytree(src, dst, ignore=ignore_junk, symlinks=True)
                recorded.append({"path": clean_rel, "kind": "dir"})
            elif src.is_file() and not src.is_symlink():
                shutil.copy2(src, dst)
                recorded.append({"path": clean_rel, "kind": "file"})

        manifest = {
            "snapshot_id": snap_id,
            "operation": safe_op,
            "library_root": str(lib_root),
            "created_at": utc_now_iso(),
            "items": recorded,
        }
        atomic_write_text(snap_dir / "manifest.json", json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")
    except Exception:
        shutil.rmtree(snap_dir, ignore_errors=True)
        raise

    prune_backups(broot, protect=protect_snapshot)
    return snap_dir


def backup_external_config(config_path: Path) -> Path | None:
    """Take an automatic timestamped backup before any tool modifies an external config file."""
    cfg = config_path.expanduser().resolve()
    if not cfg.is_file():
        return None
    base = Path(
        os.environ.get("SKILLCTL_STATE_DIR", str(Path.home() / ".local" / "state" / "skillctl"))
    ).expanduser()
    ext_dir = base / "external-configs"
    ext_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(base, 0o700)
    except OSError:
        pass
    ts = utc_timestamp_compact()
    pid = os.getpid()
    dst = ext_dir / f"{cfg.name}.{ts}.{pid}.bak"
    seq = 1
    while dst.exists():
        dst = ext_dir / f"{cfg.name}.{ts}.{pid}.{seq}.bak"
        seq += 1
    shutil.copy2(cfg, dst)
    return dst
