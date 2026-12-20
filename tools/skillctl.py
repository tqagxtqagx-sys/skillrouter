#!/usr/bin/env -S python3 -B
"""Unified CLI manager, lockfile tracker, inventory/routing auto-sync, backup engine, and health doctor for SkillLibrary."""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import difflib
import hashlib
import io
import json
import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import unquote, urlparse

try:
    import tomllib
except ImportError:  # Python 3.10 fallback
    tomllib = None  # type: ignore[assignment]

sys.dont_write_bytecode = True


def get_default_library_root() -> Path:
    return Path(
        os.environ.get("SKILL_LIBRARY_ROOT", str(Path.home() / "SkillLibrary"))
    ).expanduser()


DEFAULT_LIBRARY_ROOT = get_default_library_root()
IGNORE_DIRS = {
    ".git", "__pycache__", "node_modules", ".venv", "venv",
    ".pytest_cache", ".mypy_cache", ".ruff_cache",
}
IGNORE_FILES = {".DS_Store", "Thumbs.db"}
MAX_SINGLE_FILE_BYTES = 25 * 1024 * 1024  # 25 MB
LARGE_SKILL_MD_CHARS = 40_000  # ~10k tokens warning threshold
MAX_BACKUPS_RETAINED = 20

CHECK_UPDATES_MAX_COMMITS = 20
CHECK_UPDATES_MAX_FILES = 50
CHECK_UPDATES_MAX_DIFF_LINES = 40
CHECK_UPDATES_MAX_DIFF_CHARS = 2500
CHECK_UPDATES_RECENT_COMMITS_FALLBACK = 5
UPDATE_CHECK_DUE_DAYS = 7
UPDATE_CHECK_STATE_FILENAME = "update_check_state.json"
WEEKLY_UPDATES_REPORT_FILENAME = "weekly-updates-report.json"
LAUNCHD_UPDATES_LABEL = "com.skillrouter.skillctl.weekly-updates"

ROUTING_FENCE_BEGIN = "<!-- BEGIN AUTO-SYNCED:SKILLCTL-ROUTING -->"
ROUTING_FENCE_END = "<!-- END AUTO-SYNCED:SKILLCTL-ROUTING -->"

LIBRARY_GITIGNORE_TEMPLATE = """__pycache__/
*.egg-info/
*.py[cod]
*$py.class
.DS_Store
Thumbs.db
.venv/
venv/
node_modules/
.pytest_cache/
.mypy_cache/
.ruff_cache/
*.tmp
*.bak
"""

DEFAULT_MIGRATE_RELATIVE_SOURCES: tuple[str, ...] = (
    ".agents/skills",
    ".codex/skills",
    ".claude/skills",
    ".gemini/skills",
    ".gemini/antigravity/skills",
    ".gemini/config/skills",
    ".cursor/skills",
    ".config/opencode/skills",
    ".copilot/skills",
    ".pi/agent/skills",
    ".windsurf/skills",
)

MIGRATE_SYSTEM_DIR_NAMES: frozenset[str] = frozenset({
    ".system",
    "_system",
    "__system__",
    "builtin",
    "builtins",
    "system-skills",
})

PROTECTED_BOOTSTRAP_SKILLS: frozenset[str] = frozenset({
    "find-skills",
})


@dataclass(frozen=True)
class SkillRecord:
    name: str
    description: str
    skill_md: Path
    skill_dir: Path
    rel_dir: str
    rel_skill_md: str
    scope: str  # "personal" | "plugin"
    plugin_group: str | None
    char_count: int
    line_count: int
    keywords: tuple[str, ...] = ()
    explicit_domain: str | None = None
    valid: bool = True
    error: str | None = None


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def utc_timestamp_compact() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


# ---------------------------------------------------------------------------
# Atomic File I/O & Automatic Off-Tree Backups
# ---------------------------------------------------------------------------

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


# ---------------------------------------------------------------------------
# YAML Frontmatter Parser (yaml.v3-aligned stdlib subset)
# ---------------------------------------------------------------------------

def _strip_inline_yaml_comment(raw: str) -> str:
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(raw):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or raw[idx - 1].isspace():
                return raw[:idx].rstrip()
    return raw.strip()


def _unquote_yaml_scalar(val: str) -> str:
    val = val.strip()
    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
        inner = val[1:-1]
        return (
            inner.replace('\\"', '"')
            .replace("\\n", "\n")
            .replace("\\t", "\t")
            .replace("\\\\", "\\")
        )
    if len(val) >= 2 and val[0] == "'" and val[-1] == "'":
        return val[1:-1].replace("''", "'")
    return val


def _has_unquoted_colon_mapping(val: str) -> bool:
    """Detect unquoted `foo: bar` flow mapping errors that Go yaml.v3 rejects."""
    s = val.strip()
    if not s or s[0] in {'"', "'", "[", "{"}:
        return False
    return ": " in s or s.endswith(":")


def parse_frontmatter(text: str) -> tuple[bool, dict[str, str]]:
    """Parse YAML frontmatter matching Go yaml.v3 rules (single-line, plain multi-line, | / > blocks, nested metadata)."""
    clean = text.lstrip("\ufeff").replace("\r\n", "\n")
    m = re.match(r"^---[ \t]*\n(.*?)\n---[ \t]*(?:\n|$)", clean, re.S)
    if not m:
        return False, {}

    lines = m.group(1).splitlines()
    data: dict[str, str] = {}
    keywords: list[str] = []
    explicit_domain = ""
    i = 0

    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        if line.startswith((" ", "\t")):
            i += 1
            continue
        km = re.match(r"^([A-Za-z0-9_-]+):(?:[ \t]*(.*))?$", line)
        if not km:
            return False, {"_parse_error": f"invalid YAML line: {line[:60]}"}
        key = km.group(1)
        raw_val = (km.group(2) or "").strip()

        # Block scalars: >, >-, >+, |, |-, |+
        if raw_val in {">", ">-", "|", "|-", ">+", "|+"}:
            is_literal = raw_val.startswith("|")
            block_lines: list[str] = []
            base_indent: int | None = None
            i += 1
            while i < len(lines):
                nxt = lines[i]
                if not nxt.strip():
                    block_lines.append("")
                    i += 1
                    continue
                indent = len(nxt) - len(nxt.lstrip(" \t"))
                if indent == 0:
                    break
                if base_indent is None:
                    base_indent = indent
                content_part = nxt[min(indent, base_indent):] if is_literal else nxt.strip()
                block_lines.append(content_part)
                i += 1
            while block_lines and block_lines[0] == "":
                block_lines.pop(0)
            while block_lines and block_lines[-1] == "":
                block_lines.pop()
            if is_literal:
                val = "\n".join(block_lines)
            else:
                paragraphs: list[str] = []
                cur: list[str] = []
                for part in block_lines:
                    if part == "":
                        if cur:
                            paragraphs.append(" ".join(cur))
                            cur = []
                    else:
                        cur.append(part)
                if cur:
                    paragraphs.append(" ".join(cur))
                val = "\n".join(paragraphs)
            data[key] = val.strip()
            continue

        # Empty value -> nested mapping (e.g. metadata:), sequence (tags:\n- a), or indented scalar
        if raw_val == "":
            i += 1
            seq_items: list[str] = []
            sub_lines: list[str] = []
            cur_subkey: str | None = None
            while i < len(lines):
                nxt = lines[i]
                nstrip = nxt.strip()
                if not nstrip or nstrip.startswith("#"):
                    i += 1
                    continue
                indent = len(nxt) - len(nxt.lstrip(" \t"))
                if indent == 0 and not nstrip.startswith("- "):
                    break
                if key == "metadata":
                    sub_km = re.match(r"^[ \t]+([A-Za-z0-9_-]+):[ \t]*(.*)$", nxt)
                    if sub_km:
                        cur_subkey = sub_km.group(1)
                        sval = _unquote_yaml_scalar(_strip_inline_yaml_comment(sub_km.group(2)))
                        if sval.startswith("[") and sval.endswith("]"):
                            items = [_unquote_yaml_scalar(x) for x in sval[1:-1].split(",") if x.strip()]
                            if cur_subkey in {"keywords", "tags"}:
                                keywords.extend(items)
                        elif sval:
                            if cur_subkey in {"category", "domain"}:
                                keywords.append(sval)
                                if cur_subkey == "domain":
                                    explicit_domain = sval
                            elif cur_subkey in {"keywords", "tags"}:
                                keywords.append(sval)
                    elif nstrip.startswith("- ") and cur_subkey in {"keywords", "tags"}:
                        keywords.append(_unquote_yaml_scalar(_strip_inline_yaml_comment(nstrip[2:])))
                elif nstrip.startswith("- "):
                    item_val = _unquote_yaml_scalar(_strip_inline_yaml_comment(nstrip[2:]))
                    if item_val:
                        seq_items.append(item_val)
                        if key in {"tags", "keywords"}:
                            keywords.append(item_val)
                else:
                    sub_lines.append(nstrip)
                i += 1
            if seq_items:
                data[key] = ", ".join(seq_items)
            elif sub_lines:
                data[key] = " ".join(sub_lines).strip()
            else:
                data.setdefault(key, "")
            continue

        # Single-line scalar (with optional indented plain-scalar continuation lines)
        val_clean = _strip_inline_yaml_comment(raw_val)
        if key in {"name", "description", "when_to_use"} and _has_unquoted_colon_mapping(val_clean):
            return False, {"_parse_error": f"unquoted colon in '{key}' breaks YAML parser (wrap value in quotes)"}
        if val_clean.startswith("[") and val_clean.endswith("]"):
            if key in {"name", "description"}:
                return False, {"_parse_error": f"'{key}' must be a YAML string, not a list"}
            items = [_unquote_yaml_scalar(x) for x in val_clean[1:-1].split(",") if x.strip()]
            if key in {"tags", "keywords"}:
                keywords.extend(items)
            data[key] = ", ".join(items)
            i += 1
            continue

        unq = _unquote_yaml_scalar(val_clean)
        is_quoted = len(val_clean) >= 2 and val_clean[0] in {'"', "'"} and val_clean[-1] == val_clean[0]
        i += 1
        if not is_quoted:
            cont: list[str] = [unq]
            while i < len(lines):
                nxt = lines[i]
                if not nxt.strip():
                    i += 1
                    continue
                if nxt.startswith((" ", "\t")) and not nxt.lstrip().startswith("- "):
                    cont.append(_strip_inline_yaml_comment(nxt.strip()))
                    i += 1
                else:
                    break
            unq = " ".join(part for part in cont if part)
        data[key] = unq
        if key == "domain" and unq:
            explicit_domain = unq

    if data.get("when_to_use"):
        base_desc = data.get("description", "").strip()
        wtu = data["when_to_use"].strip()
        data["description"] = f"{base_desc} {wtu}".strip() if base_desc else wtu
    if keywords:
        data["_keywords"] = "|".join(dict.fromkeys(k.strip() for k in keywords if k.strip()))
    if explicit_domain:
        data["_domain"] = explicit_domain.strip()
    return True, data


def parse_skill_name(skill_dir: Path) -> str:
    skill_md = skill_dir / "SKILL.md"
    if skill_md.is_file() and not skill_md.is_symlink():
        ok, fm = parse_frontmatter(skill_md.read_text(encoding="utf-8", errors="replace"))
        if ok and fm.get("name"):
            return fm["name"].strip()
    return skill_dir.name


def is_ignored_directory(name: str) -> bool:
    return name in IGNORE_DIRS or name.endswith(".egg-info")


def compute_file_sha256(fpath: Path) -> str:
    h = hashlib.sha256()
    with fpath.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def compute_dir_sha256(directory: Path) -> str:
    """Compute a deterministic chunked SHA-256 digest across all regular non-ignored files in directory."""
    h = hashlib.sha256()
    files: list[tuple[str, Path]] = []
    for dirpath, dirnames, filenames in os.walk(directory):
        dirnames[:] = sorted(
            d for d in dirnames if not is_ignored_directory(d) and not (Path(dirpath) / d).is_symlink()
        )
        dpath = Path(dirpath)
        for fn in sorted(filenames):
            if fn in IGNORE_FILES or fn.endswith((".pyc", ".pyo")):
                continue
            fpath = dpath / fn
            if fpath.is_symlink():
                continue
            if fpath.is_file():
                rel = fpath.relative_to(directory).as_posix()
                files.append((rel, fpath))
    files.sort(key=lambda item: item[0])
    for rel, fpath in files:
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        with fpath.open("rb") as fh:
            while True:
                chunk = fh.read(256 * 1024)
                if not chunk:
                    break
                h.update(chunk)
        h.update(b"\0")
    return h.hexdigest()


def compact_summary(desc: str, max_chars: int = 140) -> str:
    s = " ".join(desc.split())
    if not s:
        return ""
    s = re.sub(
        r"(?i)^(?:this skill should be used when(?:ever)?(?:\s+the user asks(?:\s+for help with|\s+anything about|\s+to)?)?\s*|use this skill (?:every time|whenever|when|for|to)\s*(?:the user (?:wants to|asks (?:for help with|to))?\s*)?|use when(?:ever)?\s*)",
        "",
        s,
    ).lstrip(":,-— ")
    if s:
        s = s[0].upper() + s[1:]
    if len(s) <= max_chars:
        return s
    cut = s[: max_chars - 1]
    sp = cut.rfind(" ")
    if sp >= 50:
        cut = cut[:sp]
    return cut.rstrip(" ,;:-") + "…"


# ---------------------------------------------------------------------------
# Library Scanner & Link Validator
# ---------------------------------------------------------------------------

def scan_library(root: Path) -> tuple[list[SkillRecord], list[tuple[str, str]]]:
    """Scan SkillLibrary root and return (records, frontmatter_errors)."""
    records: list[SkillRecord] = []
    fm_errors: list[tuple[str, str]] = []
    if not root.exists():
        return records, fm_errors

    for dirpath, dirnames, filenames in os.walk(root):
        rel_parts = Path(dirpath).relative_to(root).parts
        if not rel_parts:
            dirnames[:] = sorted(
                d for d in dirnames if not is_ignored_directory(d) and d != "_tools"
            )
        else:
            dirnames[:] = sorted(d for d in dirnames if not is_ignored_directory(d))

        smd_candidates = [fn for fn in filenames if fn.lower() == "skill.md"]
        if not smd_candidates:
            continue
        smd_name = "SKILL.md" if "SKILL.md" in smd_candidates else smd_candidates[0]

        sdir = Path(dirpath)
        smd = sdir / smd_name
        rel_dir = sdir.relative_to(root).as_posix()
        rel_smd = smd.relative_to(root).as_posix()
        parts = sdir.relative_to(root).parts
        if parts and parts[0] == "_plugins":
            scope = "plugin"
            plugin_group = parts[1] if len(parts) > 1 else "_plugins"
        else:
            scope = "personal"
            plugin_group = None

        if smd.is_symlink():
            err_msg = "broken symlink" if not smd.exists() else "symlink SKILL.md is not allowed"
            fm_errors.append((rel_smd, err_msg))
            records.append(
                SkillRecord(
                    name=sdir.name,
                    description="",
                    skill_md=smd,
                    skill_dir=sdir,
                    rel_dir=rel_dir,
                    rel_skill_md=rel_smd,
                    scope=scope,
                    plugin_group=plugin_group,
                    char_count=0,
                    line_count=0,
                    valid=False,
                    error=err_msg,
                )
            )
            continue

        try:
            txt = smd.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            err_msg = "SKILL.md is not valid UTF-8"
            fm_errors.append((rel_smd, err_msg))
            records.append(
                SkillRecord(
                    name=sdir.name,
                    description="",
                    skill_md=smd,
                    skill_dir=sdir,
                    rel_dir=rel_dir,
                    rel_skill_md=rel_smd,
                    scope=scope,
                    plugin_group=plugin_group,
                    char_count=0,
                    line_count=0,
                    valid=False,
                    error=err_msg,
                )
            )
            continue
        except OSError as exc:
            err_msg = f"unreadable file ({exc.strerror or exc})"
            fm_errors.append((rel_smd, err_msg))
            records.append(
                SkillRecord(
                    name=sdir.name,
                    description="",
                    skill_md=smd,
                    skill_dir=sdir,
                    rel_dir=rel_dir,
                    rel_skill_md=rel_smd,
                    scope=scope,
                    plugin_group=plugin_group,
                    char_count=0,
                    line_count=0,
                    valid=False,
                    error=err_msg,
                )
            )
            continue

        ok, fm = parse_frontmatter(txt)
        rec_errors: list[str] = []
        kw_tuple: tuple[str, ...] = ()
        exp_dom: str | None = None
        if not ok:
            parse_err = fm.get("_parse_error", "missing YAML frontmatter")
            rec_errors.append(parse_err)
            fm_errors.append((rel_smd, parse_err))
            name = sdir.name
            desc = ""
        else:
            name = fm.get("name", "").strip()
            desc = fm.get("description", "").strip()
            if fm.get("_keywords"):
                kw_tuple = tuple(k for k in fm["_keywords"].split("|") if k)
            exp_dom = fm.get("_domain") or None
            if not name:
                rec_errors.append("missing 'name' in frontmatter")
                fm_errors.append((rel_smd, "missing 'name' in frontmatter"))
                name = sdir.name
            if not desc:
                rec_errors.append("missing 'description' in frontmatter")
                fm_errors.append((rel_smd, "missing 'description' in frontmatter"))

        records.append(
            SkillRecord(
                name=name,
                description=desc,
                skill_md=smd,
                skill_dir=sdir,
                rel_dir=rel_dir,
                rel_skill_md=rel_smd,
                scope=scope,
                plugin_group=plugin_group,
                char_count=len(txt),
                line_count=len(txt.splitlines()),
                keywords=kw_tuple,
                explicit_domain=exp_dom,
                valid=not rec_errors,
                error="; ".join(rec_errors) if rec_errors else None,
            )
        )

    records.sort(key=lambda r: r.rel_skill_md)
    return records, fm_errors


def strip_markdown_code(text: str) -> str:
    """Remove fenced code blocks and inline code spans before link extraction."""
    no_fenced = re.sub(r"(?ms)^[ \t]*(?:```|~~~).*?^[ \t]*(?:```|~~~)[^\n]*", "", text)
    no_inline = re.sub(r"`[^`\n]+`", "", no_fenced)
    return no_inline


def find_broken_relative_links(records: list[SkillRecord], root: Path | None = None) -> list[tuple[str, str]]:
    """Find genuinely broken relative file links (or links escaping library root) across all SKILL.md files."""
    link_re = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
    broken: list[tuple[str, str]] = []
    placeholder_targets = {"url", "URL", "link", "path", "file"}
    lib_root_res = root.resolve() if root is not None else None

    for rec in records:
        if not rec.valid or rec.skill_md.is_symlink():
            continue
        try:
            txt = rec.skill_md.read_text(encoding="utf-8", errors="replace")
        except OSError:
            broken.append((rec.rel_skill_md, "<unreadable SKILL.md>"))
            continue
        cleaned = strip_markdown_code(txt)
        bound_res = lib_root_res or rec.skill_dir.resolve()
        for raw_target in link_re.findall(cleaned):
            target = raw_target.strip()
            if not target or "\n" in target:
                continue
            if " " in target and (target.endswith('"') or target.endswith("'")):
                target = target.split(" ", 1)[0].strip()
            target_path = target.split("#", 1)[0].split("?", 1)[0].strip()
            if not target_path:
                continue
            if target_path.startswith(
                ("http://", "https://", "mailto:", "file://", "sidecar://", "tel:", "#")
            ):
                continue
            if target_path.startswith(("/", "=", "<")):
                continue
            if target_path in placeholder_targets or target_path.startswith("path/to/"):
                continue
            resolved = (rec.skill_dir / target_path).resolve()
            if not resolved.exists() or not resolved.is_relative_to(bound_res):
                broken.append((rec.rel_skill_md, raw_target))
    return broken


# ---------------------------------------------------------------------------
# 4-Tier Deterministic Skill Domain Classifier
# ---------------------------------------------------------------------------

CANONICAL_DOMAINS: tuple[str, ...] = (
    "Caveman & Context Engineering",
    "Remotion Video Suite",
    "Three.js & WebGL 3D",
    "Blender & 3D Production",
    "Short-Form, Character & Code-Driven Video",
    "NLE & Post-Production Tools",
    "FFmpeg, Video & VFX Pipelines",
    "Generative Media & Cinema Direction",
    "Audio, Voice, Music & DAW Production",
    "Android, Kotlin & Jetpack Compose",
    "Software Engineering, Architecture & Security",
    "General & Agent Utilities",
)

PREFIX_DOMAIN_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "Caveman & Context Engineering",
        (
            "cavecrew", "caveman", "caveman-", "megacave", "ultracave",
            "context-engineering", "strategic-compact", "handoff",
            "principle-guard-the-context-window", "investigate-first", "verify-and-stop",
        ),
    ),
    ("Remotion Video Suite", ("remotion-",)),
    ("Three.js & WebGL 3D", ("threejs-",)),
    ("Blender & 3D Production", ("blender-", "text-to-blender", "animation-quality-gate")),
    (
        "Short-Form, Character & Code-Driven Video",
        (
            "cartoon-3d-short", "directing-stickman-videos", "stick-figure",
            "zach-d-films", "zach-3d-films", "shorts", "hyperframes", "hyperframes-",
            "manim-", "manimce-", "svg-character-animation",
        ),
    ),
    (
        "NLE & Post-Production Tools",
        (
            "davinci-resolve-", "capcut-", "after-effects", "premiere-pro-",
            "nle-bridge-skill", "auto-editor", "auto-editor-",
        ),
    ),
    (
        "FFmpeg, Video & VFX Pipelines",
        (
            "ffmpeg", "ffmpeg-", "video-director", "video-editing-skill", "video-shotcraft",
            "vfx-compositing", "media-analysis", "media-use", "qc-skill",
            "audio-reactive-video-composition", "gsap-", "moviepy", "color-grading",
            "color-motion",
        ),
    ),
    (
        "Generative Media & Cinema Direction",
        (
            "cinematic-", "comfyui-", "editing-montage", "generated-media-qa",
            "lighting-direction", "motion-design", "motion-graphics-direction",
            "performance-direction", "storyboard-previsualization",
            "title-kinetic-typography", "virtual-production-icvfx",
            "asset-continuity-management", "beat-sync-editing", "codex-imagegen",
        ),
    ),
    (
        "Audio, Voice, Music & DAW Production",
        (
            "audio-", "sound-", "dialogue-editing-adr", "music", "music-",
            "speech-", "text-to-speech", "transcription-skill", "subtitle-skill",
            "voice-", "dubbing", "earshot", "real-sound", "openverse-sfx",
            "strudel", "vocal-chain", "ui-sound-design", "podcast-production",
            "librosa-audio", "arrangement-coach", "mastering-prep", "mixer-doctor",
            "producer-mode",
        ),
    ),
    (
        "Android, Kotlin & Jetpack Compose",
        (
            "android-", "kotlin-", "compose-", "anr-audit-and-fix",
            "edge-to-edge", "jetpack-compose-performance", "navigation-3", "r8-analyzer",
        ),
    ),
    (
        "Software Engineering, Architecture & Security",
        (
            "api-", "archify", "backend-patterns", "change-impact", "coding-standards",
            "design-md", "e2e-testing", "find-security-vulnerabilities-in-code",
            "frontend-patterns", "graphify", "lean-build", "migration",
            "owasp-top-10-testing", "reverse-engineer-anything", "safe-refactor",
            "security-review", "surgical-patch", "tdd-workflow",
            "vercel-react-best-practices", "verification-loop",
        ),
    ),
)

REPO_DOMAIN_HINTS: tuple[tuple[str, str], ...] = (
    ("elevenlabs", "Audio, Voice, Music & DAW Production"),
    ("ableton", "Audio, Voice, Music & DAW Production"),
    ("davinci-resolve", "NLE & Post-Production Tools"),
    ("generative-media", "Generative Media & Cinema Direction"),
    ("hyperframes", "Short-Form, Character & Code-Driven Video"),
    ("manim", "Short-Form, Character & Code-Driven Video"),
    ("animation-skills", "Short-Form, Character & Code-Driven Video"),
    ("stickman", "Short-Form, Character & Code-Driven Video"),
    ("gsap", "FFmpeg, Video & VFX Pipelines"),
    ("remotion", "Remotion Video Suite"),
    ("threejs", "Three.js & WebGL 3D"),
    ("blender", "Blender & 3D Production"),
    ("android", "Android, Kotlin & Jetpack Compose"),
    ("caveman", "Caveman & Context Engineering"),
)

DOMAIN_KEYWORD_LEXICON: tuple[tuple[str, tuple[tuple[str, int], ...]], ...] = (
    (
        "Android, Kotlin & Jetpack Compose",
        (
            ("jetpack compose", 6), ("android", 5), ("kotlin", 5), ("gradle", 4),
            ("adb", 4), ("avd", 4), ("anr", 5), ("coroutines", 4), ("apk", 3),
        ),
    ),
    (
        "Blender & 3D Production",
        (("blender", 6), ("bpy", 5), ("eevee", 5), ("cycles", 4), ("fbx", 3), ("armature", 4)),
    ),
    (
        "Three.js & WebGL 3D",
        (("three.js", 6), ("threejs", 6), ("react three fiber", 6), ("webgl", 5), ("glsl", 4)),
    ),
    (
        "Remotion Video Suite",
        (("remotion", 7), ("@remotion", 7)),
    ),
    (
        "NLE & Post-Production Tools",
        (
            ("davinci resolve", 7), ("after effects", 7), ("premiere pro", 7),
            ("capcut", 7), ("fcpxml", 6), ("opentimelineio", 6), ("auto-editor", 6),
        ),
    ),
    (
        "Short-Form, Character & Code-Driven Video",
        (
            ("stickman", 6), ("stick-figure", 6), ("stick figure", 6), ("manim", 7),
            ("hyperframes", 7), ("youtube shorts", 5), ("tiktok", 4), ("cartoon", 4),
        ),
    ),
    (
        "Audio, Voice, Music & DAW Production",
        (
            ("elevenlabs", 7), ("ableton", 7), ("earshot", 7), ("strudel", 7),
            ("foley", 6), ("loudness", 5), ("lufs", 5), ("voiceover", 5),
            ("text-to-speech", 6), ("speech-to-text", 6), ("transcription", 5),
            ("subtitle", 5), ("sfx", 5), ("audio", 4), ("podcast", 5), ("vocal", 5),
        ),
    ),
    (
        "Generative Media & Cinema Direction",
        (
            ("comfyui", 7), ("storyboard", 5), ("cinematic", 5), ("cinematography", 5),
            ("color grading", 5), ("kinetic typography", 6), ("icvfx", 6), ("imagegen", 5),
        ),
    ),
    (
        "FFmpeg, Video & VFX Pipelines",
        (("ffmpeg", 6), ("ffprobe", 6), ("gsap", 6), ("moviepy", 6), ("vfx", 5), ("video", 3)),
    ),
    (
        "Caveman & Context Engineering",
        (("caveman", 7), ("context window", 5), ("token efficiency", 5), ("handoff", 5)),
    ),
    (
        "Software Engineering, Architecture & Security",
        (
            ("owasp", 6), ("vulnerability", 5), ("security", 4), ("refactor", 5),
            ("reverse engineer", 6), ("architecture", 4), ("api", 3), ("tdd", 5),
            ("e2e", 4), ("react", 3), ("typescript", 3),
        ),
    ),
)


def classify_skill_record(
    rec: SkillRecord,
    lock_meta: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Deterministically classify a skill into (domain_label, source_tier)."""
    if rec.scope == "plugin":
        return f"plugin:{rec.plugin_group or '_plugins'}", "plugin"

    # Tier 0: Explicit frontmatter override
    if rec.explicit_domain and rec.explicit_domain in CANONICAL_DOMAINS:
        return rec.explicit_domain, "override"

    top_folder = rec.rel_dir.split("/", 1)[0]
    candidates_names = (rec.name.lower(), top_folder.lower())

    # Tier 1: High-precision prefix / exact suite rules
    for domain, prefixes in PREFIX_DOMAIN_RULES:
        for pref in prefixes:
            for cname in candidates_names:
                if pref.endswith("-"):
                    if cname.startswith(pref) or cname == pref[:-1]:
                        return domain, "prefix"
                elif cname == pref:
                    return domain, "prefix"

    # Tier 2: Provenance repository URL / source hints
    if lock_meta:
        prov = f"{lock_meta.get('source') or ''} {lock_meta.get('repo_url') or ''}".lower()
        for needle, domain in REPO_DOMAIN_HINTS:
            if needle in prov:
                return domain, "repo"

    # Tier 3: Weighted keyword scorer across name + description + metadata keywords
    hay = f"{rec.name} {rec.description} {' '.join(rec.keywords)}".lower()
    best_domain = "General & Agent Utilities"
    best_score = 0
    for domain, terms in DOMAIN_KEYWORD_LEXICON:
        score = 0
        for phrase, weight in terms:
            if re.search(r"(?<![a-z0-9])" + re.escape(phrase) + r"(?![a-z0-9])", hay):
                score += weight
        if score > best_score:
            best_score = score
            best_domain = domain
    if best_score >= 4:
        return best_domain, "keywords"

    # Tier 4: General fallback
    return "General & Agent Utilities", "fallback"


# ---------------------------------------------------------------------------
# Lockfile Management (with Integrity-Pinned Acknowledged Large Files)
# ---------------------------------------------------------------------------

def lockfile_path(root: Path) -> Path:
    return root / "skills.lock.json"


def load_lockfile(root: Path) -> dict[str, Any]:
    lpath = lockfile_path(root)
    if lpath.is_file():
        try:
            parsed = json.loads(lpath.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                return parsed
        except (json.JSONDecodeError, OSError) as exc:
            print(f"warning: corrupt lockfile at {lpath} ({exc}); rebuilding from disk", file=sys.stderr)
    return {
        "schema_version": 1,
        "library_root": str(root),
        "generated_at": utc_now_iso(),
        "skills": {},
    }


def build_synced_lockfile(
    root: Path,
    existing: dict[str, Any] | None = None,
    overrides: dict[str, dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Build synchronized lockfile dict and return (new_lock, changed)."""
    root = root.expanduser().resolve()
    prev = existing if existing is not None else load_lockfile(root)
    prev_skills: dict[str, Any] = prev.get("skills", {}) if isinstance(prev.get("skills"), dict) else {}
    ack_large: dict[str, Any] = (
        dict(prev["acknowledged_large_files"])
        if isinstance(prev.get("acknowledged_large_files"), dict)
        else {}
    )
    overrides = overrides or {}
    now = utc_now_iso()

    records, _ = scan_library(root)
    prev_by_path = {
        v.get("path"): v for v in prev_skills.values() if isinstance(v, dict) and v.get("path")
    }

    new_skills: dict[str, Any] = {}
    for rec in sorted(records, key=lambda r: (r.name, r.rel_dir)):
        if not rec.valid:
            continue
        if rec.name in new_skills:
            # Deterministic first-path retention; doctor flags duplicate_name explicitly
            continue
        digest = compute_dir_sha256(rec.skill_dir)
        old = overrides.get(rec.name) or prev_skills.get(rec.name) or prev_by_path.get(rec.rel_dir) or {}
        default_source_type = "plugin-sync" if rec.scope == "plugin" else "legacy-local"
        old_digest = old.get("content_sha256")
        updated_at = old.get("updated_at") if (old_digest == digest and old.get("updated_at")) else now
        domain_label, class_src = classify_skill_record(rec, old)

        new_skills[rec.name] = {
            "path": rec.rel_dir,
            "scope": rec.scope,
            "domain": domain_label,
            "classification_source": class_src,
            "source_type": old.get("source_type", default_source_type),
            "source": old.get("source"),
            "repo_url": old.get("repo_url"),
            "branch": old.get("branch"),
            "subpath": old.get("subpath"),
            "commit_sha": old.get("commit_sha"),
            "content_sha256": digest,
            "updated_at": updated_at,
        }

    prev_ack = prev.get("acknowledged_large_files")
    changed = (
        new_skills != prev_skills
        or prev.get("library_root") != str(root)
        or (bool(ack_large) and prev_ack != ack_large)
    )
    generated_at = now if (changed or not prev.get("generated_at")) else prev["generated_at"]
    doc: dict[str, Any] = {
        "schema_version": 1,
        "library_root": str(root),
        "generated_at": generated_at,
        "skills": new_skills,
    }
    if ack_large:
        doc["acknowledged_large_files"] = dict(sorted(ack_large.items()))
    return doc, changed


def write_lockfile(root: Path, overrides: dict[str, dict[str, Any]] | None = None) -> bool:
    existing = load_lockfile(root)
    existed_on_disk = lockfile_path(root).is_file()
    doc, changed = build_synced_lockfile(root, existing=existing, overrides=overrides)
    if changed or not existed_on_disk:
        atomic_write_text(
            lockfile_path(root),
            json.dumps(doc, indent=2, ensure_ascii=False, sort_keys=False) + "\n",
        )
        return True
    return False


# ---------------------------------------------------------------------------
# Inventory & Fence-Protected Routing Auto-Generation
# ---------------------------------------------------------------------------

def detect_multi_plugin_variants(records: list[SkillRecord]) -> list[tuple[SkillRecord, SkillRecord]]:
    """Dynamically detect disambiguated multi-plugin / personal+plugin variant pairs."""
    valid = [r for r in records if r.valid]
    by_folder_base: dict[str, list[SkillRecord]] = defaultdict(list)
    for r in valid:
        folder_base = Path(r.rel_dir).name.lower().replace("_", "-")
        by_folder_base[folder_base].append(r)

    pairs: list[tuple[SkillRecord, SkillRecord]] = []
    seen_pairs: set[tuple[str, str]] = set()

    for _, group in sorted(by_folder_base.items()):
        if len(group) == 2 and group[0].name != group[1].name:
            a, b = sorted(group, key=lambda x: x.name)
            key = (a.name, b.name)
            if key not in seen_pairs:
                seen_pairs.add(key)
                pairs.append((a, b))

    # Also catch stem-suffixed plugin variants (e.g. foo vs foo-plugin / foo-gcp / foo-chemistry)
    by_name = {r.name: r for r in valid}
    suffixes = ("-plugin", "-gcp", "-chemistry", "-literature", "-scientific-literature")
    for r in sorted(valid, key=lambda x: x.name):
        for suf in suffixes:
            if r.name.endswith(suf):
                stem = r.name[: -len(suf)]
                if stem in by_name and by_name[stem].name != r.name:
                    a, b = sorted((by_name[stem], r), key=lambda x: x.name)
                    key = (a.name, b.name)
                    if key not in seen_pairs:
                        seen_pairs.add(key)
                        pairs.append((a, b))
    pairs.sort(key=lambda ab: (ab[0].name, ab[1].name))
    return pairs


def generate_inventory_markdown(root: Path) -> str:
    root = root.expanduser().resolve()
    records, _ = scan_library(root)
    valid_records = [r for r in records if r.valid]
    lock_skills = load_lockfile(root).get("skills", {})

    personal = [r for r in valid_records if r.scope == "personal"]
    plugins = [r for r in valid_records if r.scope == "plugin"]

    name_counts: dict[str, int] = defaultdict(int)
    for r in valid_records:
        name_counts[r.name] += 1
    collision_count = sum(1 for c in name_counts.values() if c > 1)

    # Group top-level personal skills by their actual classified SkillRecord
    top_level_by_folder: dict[str, SkillRecord] = {}
    for rec in personal:
        top = rec.rel_dir.split("/", 1)[0]
        if "/" not in rec.rel_dir or top not in top_level_by_folder:
            top_level_by_folder[top] = rec

    nested_personal = [r for r in personal if "/" in r.rel_dir]

    by_domain: dict[str, list[str]] = defaultdict(list)
    for folder, rec in sorted(top_level_by_folder.items()):
        dom, _ = classify_skill_record(rec, lock_skills.get(rec.name))
        by_domain[dom].append(folder)

    by_plugin: dict[str, list[SkillRecord]] = defaultdict(list)
    for rec in plugins:
        by_plugin[rec.plugin_group or "_plugins"].append(rec)

    lines: list[str] = [
        "# SkillLibrary Inventory",
        "",
        f"Centralized skill directory: `{root}/`",
        "",
        "## Summary",
        f"- **Total indexed skills (`SKILL.md`):** `{len(valid_records)}` (`{collision_count}` shadowed collisions)",
        f"- **Personal skills:** `{len(personal)}` skills across `{len(top_level_by_folder)}` top-level folders"
        + (f" (including `{len(nested_personal)}` nested skills)" if nested_personal else ""),
        f"- **Plugin skills (`_plugins/`):** `{len(plugins)}` skills across `{len(by_plugin)}` plugin groups",
        "- **Routing guide:** See `ROUTING.md` for disambiguation rules across overlapping domains.",
        "- **Provenance lockfile:** Tracked in `skills.lock.json`.",
        "",
        "## Personal Skills by Domain",
    ]

    for label in CANONICAL_DOMAINS:
        folders = sorted(by_domain.get(label, []))
        if not folders:
            continue
        sample = ", ".join(f"`{name}`" for name in folders)
        lines.append(f"- **{label} (`{len(folders)}`):** {sample}")

    if nested_personal:
        lines.extend(["", "### Nested Personal Skills"])
        for rec in nested_personal:
            lines.append(f"- `{rec.name}` (`{rec.rel_skill_md}`)")

    lines.extend(["", "## Plugin Skills (`_plugins/`)"])
    for pgroup in sorted(by_plugin):
        recs = sorted(by_plugin[pgroup], key=lambda r: r.name)
        names = ", ".join(f"`{r.name}`" for r in recs)
        lines.append(f"- **`{pgroup}` (`{len(recs)}`):** {names}")

    variants = detect_multi_plugin_variants(valid_records)
    if variants:
        lines.extend(["", "## Disambiguated Multi-Plugin Variants"])
        for a, b in variants:
            lines.append(f"- `{a.name}` (`{a.rel_dir}/`) vs `{b.name}` (`{b.rel_dir}/`)")

    lines.extend(
        [
            "",
            "## Management (`skillctl`)",
            "- Initialize a library: `skillctl init --library ~/SkillLibrary`",
            "- Migrate native harness skills safely: `skillctl migrate --dry-run` then `skillctl migrate --apply`",
            "- Install skills (GitHub or local): `skillctl add <source>`",
            "- Update GitHub-tracked skills: `skillctl update --all` or `skillctl update <name>`",
            "- Remove a personal skill: `skillctl remove <name>`",
            "- Audit catalogue health: `skillctl doctor --strict`",
            "- Sync all metadata (`skills.lock.json`, `INVENTORY.md`, `ROUTING.md`): `skillctl sync-all`",
            "",
        ]
    )
    return "\n".join(lines)


def _extract_curated_routing_body(existing_text: str | None) -> str:
    if not existing_text:
        return (
            "# SkillLibrary Domain Routing Guide\n\n"
            "Canonical disambiguation rules when `skillrouter.search_skills` returns overlapping skills.\n"
        )
    if ROUTING_FENCE_BEGIN in existing_text and ROUTING_FENCE_END in existing_text:
        before = existing_text.split(ROUTING_FENCE_BEGIN, 1)[0]
        return before.rstrip() + "\n"
    return existing_text.rstrip() + "\n"


def _curated_referenced_tokens(curated_text: str) -> set[str]:
    return set(re.findall(r"`([a-z0-9][a-z0-9_-]*)`", curated_text))


def find_stale_routing_references(root: Path) -> list[str]:
    """Detect skill-like backticked names in curated ROUTING.md that do not match any skill or prefix."""
    rpath = root / "ROUTING.md"
    if not rpath.is_file():
        return []
    curated = _extract_curated_routing_body(rpath.read_text(encoding="utf-8", errors="replace"))
    records, _ = scan_library(root)
    valid_names = {r.name for r in records if r.valid}
    plugin_groups = {r.plugin_group for r in records if r.valid and r.plugin_group}

    # Extract backticked tokens specifically inside Markdown table cells (exclude tool/CLI prose tokens)
    non_skill_literals = {
        "ffprobe", "ffmpeg", "glb", "fbx", "usd", "chemistry", "scientific-literature",
        "google-developer-knowledge", "google-cloud-developer", "make.sh",
    }
    stale: list[str] = []
    for line in curated.splitlines():
        if not line.lstrip().startswith("|"):
            continue
        for tok in re.findall(r"`([a-z0-9][a-z0-9_*-]*)`", line):
            if tok in non_skill_literals or tok in valid_names or tok in plugin_groups:
                continue
            if tok.endswith("-*"):
                pref = tok[:-1]
                if any(n.startswith(pref) for n in valid_names):
                    continue
            if any(n.startswith(tok + "-") for n in valid_names):
                continue
            if tok.startswith("-"):
                continue
            # Flag hyphenated skill-shaped identifiers missing from disk
            if "-" in tok:
                stale.append(tok)
    return sorted(set(stale))


def generate_routing_markdown(root: Path) -> str:
    """Preserve curated ROUTING.md rules outside fence while auto-syncing the managed Domain & Delta Index."""
    root = root.expanduser().resolve()
    rpath = root / "ROUTING.md"
    existing = rpath.read_text(encoding="utf-8") if rpath.is_file() else None
    curated = _extract_curated_routing_body(existing)

    records, _ = scan_library(root)
    valid = [r for r in records if r.valid]
    lock_skills = load_lockfile(root).get("skills", {})

    # Check which personal skills are already covered in curated tables (exact name or prefix wildcard `foo-*`)
    curated_exact = _curated_referenced_tokens(curated)
    curated_wildcards = tuple(
        m[:-1] for m in re.findall(r"`([a-z0-9][a-z0-9_-]*-\*)`", curated)
    )

    def is_curated(skill_name: str) -> bool:
        if skill_name in curated_exact:
            return True
        return any(skill_name.startswith(pref) for pref in curated_wildcards)

    personal = [r for r in valid if r.scope == "personal"]
    by_domain: dict[str, list[SkillRecord]] = defaultdict(list)
    for rec in personal:
        dom, _ = classify_skill_record(rec, lock_skills.get(rec.name))
        by_domain[dom].append(rec)

    managed: list[str] = [
        ROUTING_FENCE_BEGIN,
        "",
        "---",
        "",
        "## Auto-Synced Domain & Skill Index (`skillctl`)",
        "",
        "> Automatically maintained by `skillctl` on `add` / `update` / `remove` / `sync-all`. Edit sections above this block for custom disambiguation rules.",
        "",
        "| Domain | Indexed | Additional Auto-Indexed Skills (Not Listed Above) |",
        "|---|---:|---|",
    ]

    for dom in CANONICAL_DOMAINS:
        recs = sorted(by_domain.get(dom, []), key=lambda r: r.name)
        if not recs:
            continue
        uncurated = [r.name for r in recs if not is_curated(r.name)]
        if not uncurated:
            delta_cell = "_All skills covered in curated tables_"
        else:
            shown = ", ".join(f"`{n}`" for n in uncurated)
            delta_cell = shown
        managed.append(f"| **{dom}** | `{len(recs)}` | {delta_cell} |")

    variants = detect_multi_plugin_variants(valid)
    if variants:
        managed.extend(
            [
                "",
                "### Auto-Detected Multi-Plugin & Scope Variants",
                "",
            ]
        )
        for a, b in variants:
            managed.append(f"- `{a.name}` (`{a.rel_dir}/`) ↔ `{b.name}` (`{b.rel_dir}/`)")

    managed.append("")
    managed.append(ROUTING_FENCE_END)
    return curated.rstrip() + "\n\n" + "\n".join(managed) + "\n"


def write_inventory(root: Path) -> bool:
    inv_path = root / "INVENTORY.md"
    expected = generate_inventory_markdown(root)
    current = inv_path.read_text(encoding="utf-8") if inv_path.is_file() else None
    if current != expected:
        atomic_write_text(inv_path, expected)
        return True
    return False


def write_routing(root: Path) -> bool:
    rpath = root / "ROUTING.md"
    expected = generate_routing_markdown(root)
    current = rpath.read_text(encoding="utf-8") if rpath.is_file() else None
    if current != expected:
        atomic_write_text(rpath, expected)
        return True
    return False


def sync_metadata_files(
    root: Path,
    overrides: dict[str, dict[str, Any]] | None = None,
    take_backup: bool = True,
) -> dict[str, bool]:
    root = root.expanduser().resolve()
    if take_backup and root.exists():
        create_backup_snapshot(root, "sync-metadata")
    lock_updated = write_lockfile(root, overrides=overrides)
    inv_updated = write_inventory(root)
    rout_updated = write_routing(root)
    return {"lockfile": lock_updated, "inventory": inv_updated, "routing": rout_updated}


# ---------------------------------------------------------------------------
# GitHub / Source Discovery & Safe Stage-Then-Swap Installer
# ---------------------------------------------------------------------------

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


_GITHUB_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_GIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{40,64}$")


def _is_safe_github_segment(segment: str) -> bool:
    return bool(
        segment
        and segment not in {".", ".."}
        and not segment.startswith("-")
        and _GITHUB_SEGMENT_RE.fullmatch(segment)
    )


def _has_traversal_or_backslash(raw_path: str) -> bool:
    if "\\" in raw_path:
        return True
    for seg in raw_path.split("/"):
        if seg == "..":
            return True
    return False


def parse_github_source(source: str) -> tuple[str, str | None, str | None, str | None]:
    """Return (clone_url, branch, subpath, skill_hint) or raise ValueError.

    Accepts only https://github.com URLs (repo root, /tree/<branch>[/<subpath>],
    or /blob/<branch>[/<subpath>[/SKILL.md]]) and owner/repo[@skill] / owner/repo/subpath
    shorthands. Rejects path traversal ('..') and non-https://github.com schemes.
    """
    skill_hint = None
    src = source.strip()
    if not src:
        raise ValueError("Source must not be empty")
    if src.startswith("-"):
        raise ValueError(f"Unsupported source starting with '-': {source}")
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in src):
        raise ValueError(f"Source contains invalid whitespace or control characters: {source!r}")

    lower = src.lower()
    if "::" in lower or lower.startswith(("ext:", "ssh://", "http://", "file://", "git://", "ftp://", "ftps://", "git@")):
        raise ValueError(f"Unsupported source scheme (only https://github.com URLs are allowed): {source}")

    if "://" in src:
        parsed = urlparse(src)
        if parsed.scheme.lower() != "https":
            raise ValueError(f"Unsupported URL scheme {parsed.scheme!r}: only https://github.com URLs are allowed")
        if (parsed.hostname or "").lower() != "github.com" or parsed.port is not None:
            raise ValueError(f"Unsupported host {parsed.netloc!r}: only https://github.com URLs are allowed")
        if parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment:
            raise ValueError("GitHub URL must not contain credentials, query parameters, or fragments")

        raw_path = parsed.path
        decoded_path = unquote(raw_path)
        if _has_traversal_or_backslash(raw_path) or _has_traversal_or_backslash(decoded_path):
            raise ValueError(f"Path traversal is not allowed in GitHub URL: {source}")

        trimmed_path = decoded_path.strip("/")
        parts = trimmed_path.split("/") if trimmed_path else []
        if len(parts) < 2:
            raise ValueError(f"GitHub URL must include owner and repository: {source}")
        owner = parts[0]
        repo = parts[1][:-4] if parts[1].endswith(".git") else parts[1]
        if not _is_safe_github_segment(owner) or not _is_safe_github_segment(repo):
            raise ValueError(f"Invalid GitHub owner or repository name in source: {source}")

        branch: str | None = None
        subpath: str | None = None
        if len(parts) > 2:
            kind = parts[2]
            if kind not in {"tree", "blob"} or len(parts) < 4:
                raise ValueError(
                    "GitHub URL path must be a repository root, /tree/<branch>[/<subpath>], or /blob/<branch>[/<subpath>]"
                )
            branch, br_err = validate_git_branch(parts[3])
            if br_err or not branch or branch in {".", ".."}:
                raise ValueError(f"Invalid branch name in GitHub URL: {parts[3]!r}")
            sub_parts = parts[4:]
            for seg in sub_parts:
                if not seg or seg in {".", ".."} or "\\" in seg:
                    raise ValueError(f"Invalid subpath segment in GitHub URL: {source}")
            if kind == "blob" and sub_parts and sub_parts[-1].lower() == "skill.md":
                sub_parts = sub_parts[:-1]
            subpath = "/".join(sub_parts) if sub_parts else None
        return f"https://github.com/{owner}/{repo}.git", branch, subpath, skill_hint

    if "@" in src:
        repo_part, skill_hint = src.split("@", 1)
        if (
            not skill_hint
            or "/" in skill_hint
            or "\\" in skill_hint
            or skill_hint in {".", ".."}
            or skill_hint.startswith("-")
        ):
            raise ValueError(f"Invalid skill selector in source: {source}")
        src = repo_part

    if _has_traversal_or_backslash(src) or ":" in src:
        raise ValueError(f"Unsupported source format: {source}")

    segs = src.strip("/").split("/") if src.strip("/") else []
    if len(segs) < 2:
        raise ValueError(f"Unsupported source format: {source}")
    owner = segs[0]
    repo = segs[1][:-4] if segs[1].endswith(".git") else segs[1]
    if not _is_safe_github_segment(owner) or not _is_safe_github_segment(repo):
        raise ValueError(f"Unsupported source format: {source}")
    sub_segs = segs[2:]
    for seg in sub_segs:
        if not seg or seg in {".", ".."} or seg.startswith("-"):
            raise ValueError(f"Invalid subpath segment in source: {source}")
    subpath = "/".join(sub_segs) if sub_segs else None
    return f"https://github.com/{owner}/{repo}.git", None, subpath, skill_hint


def safe_target_name(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-")
    if not cleaned or cleaned in {".", ".."} or cleaned.startswith("_"):
        raise ValueError(f"Invalid target skill name: {name!r}")
    return cleaned


def ignore_junk(_dir: str, names: list[str]) -> list[str]:
    return [
        n
        for n in names
        if n in IGNORE_DIRS
        or n in IGNORE_FILES
        or n.endswith(".egg-info")
        or n.endswith((".pyc", ".pyo"))
    ]


EXECUTABLE_SCRIPT_EXTENSIONS = frozenset(
    {
        ".sh",
        ".bash",
        ".zsh",
        ".ksh",
        ".csh",
        ".fish",
        ".py",
        ".rb",
        ".pl",
        ".js",
        ".mjs",
        ".cjs",
        ".ts",
        ".ps1",
        ".bat",
        ".cmd",
        ".command",
    }
)
PREVIEW_MAX_FILES = 50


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


def git_head_info(repo_dir: Path) -> tuple[str | None, str | None]:
    env = _git_safe_env()
    sha_res = subprocess.run(
        _safe_git_cmd("rev-parse", "HEAD", repo_dir=repo_dir),
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    sha = sha_res.stdout.strip() if sha_res.returncode == 0 else None
    br_res = subprocess.run(
        _safe_git_cmd("symbolic-ref", "--short", "HEAD", repo_dir=repo_dir),
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    br = br_res.stdout.strip() if br_res.returncode == 0 else None
    return sha, br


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


# ---------------------------------------------------------------------------
# Subcommand Handlers
# ---------------------------------------------------------------------------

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
    shutil.rmtree(target.skill_dir)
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
            with tempfile.TemporaryDirectory(prefix="skillctl-upd-") as tmp:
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


ALLOW_LOCAL_GIT_REPOS_ENV = "SKILLCTL_ALLOW_LOCAL_GIT_REPOS"


def _allow_local_git_repos_from_env() -> bool:
    return os.environ.get(ALLOW_LOCAL_GIT_REPOS_ENV, "").strip().lower() in {"1", "true", "yes"}


def validate_git_repo_url(
    repo_url: str,
    *,
    allow_local_repo: bool | None = None,
) -> tuple[str | None, str | None]:
    """Validate a repo_url read from skills.lock.json.

    Allows only https:// remote repositories by default. Local temporary git
    directories are accepted only when explicitly opted in via
    allow_local_repo=True or SKILLCTL_ALLOW_LOCAL_GIT_REPOS=1 (for tests),
    while preserving strict validation against option/scheme injection.
    """
    if not isinstance(repo_url, str) or not repo_url:
        return None, "unsafe repo_url in lockfile: empty value"
    if repo_url.startswith("-"):
        return None, f"unsafe repo_url in lockfile (leading '-'): {repo_url}"
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7f for ch in repo_url):
        return None, f"unsafe repo_url in lockfile (whitespace or control characters): {repo_url!r}"

    lower = repo_url.lower()
    if "::" in lower:
        return None, f"unsafe repo_url in lockfile (disallowed git remote helper scheme): {repo_url}"
    if lower.startswith(("ext:", "ssh://", "http://", "file://", "git://", "ftp://", "ftps://", "git@")):
        return None, f"unsafe repo_url in lockfile (only https:// remote URLs are allowed): {repo_url}"

    if "://" in repo_url:
        parsed = urlparse(repo_url)
        if parsed.scheme.lower() != "https":
            return None, f"unsafe repo_url in lockfile (only https:// remote URLs are allowed): {repo_url}"
        if not parsed.hostname:
            return None, f"unsafe repo_url in lockfile (missing hostname): {repo_url}"
        if parsed.username is not None or parsed.password is not None:
            return None, f"unsafe repo_url in lockfile (embedded credentials are not allowed): {repo_url}"
        if parsed.query or parsed.fragment:
            return None, f"unsafe repo_url in lockfile (query/fragment not allowed): {repo_url}"
        path_parts = [p for p in parsed.path.split("/") if p]
        if not path_parts or any(p in {".", ".."} for p in path_parts):
            return None, f"unsafe repo_url in lockfile (invalid repository path): {repo_url}"
        return repo_url, None

    if re.match(r"^[^/\\]+@[^/\\]+:", repo_url):
        return None, f"unsafe repo_url in lockfile (SSH remote URLs are not allowed): {repo_url}"

    allow_local = _allow_local_git_repos_from_env() if allow_local_repo is None else allow_local_repo
    if allow_local:
        if ":" in repo_url and not re.match(r"^[A-Za-z]:[\\/]", repo_url):
            return None, f"unsafe repo_url in lockfile (disallowed scheme): {repo_url}"
        local_path = Path(repo_url)
        if not local_path.is_absolute():
            return None, f"unsafe repo_url in lockfile (local repo must be an absolute path): {repo_url}"
        if local_path.is_symlink() or not local_path.is_dir():
            return None, f"unsafe repo_url in lockfile (local repo directory not found): {repo_url}"
        is_git_repo = (local_path / ".git").exists() or (
            (local_path / "HEAD").is_file() and (local_path / "objects").is_dir()
        )
        if not is_git_repo:
            return None, f"unsafe repo_url in lockfile (local path is not a git repository): {repo_url}"
        return str(local_path.resolve()), None

    return None, f"unsafe repo_url in lockfile (only https:// remote URLs are allowed): {repo_url}"


def validate_git_branch(branch: str | None) -> tuple[str | None, str | None]:
    if branch is None:
        return None, None
    if not isinstance(branch, str) or not branch:
        return None, "unsafe branch in lockfile: empty value"
    if branch.startswith("-") or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7f for ch in branch):
        return None, f"unsafe branch in lockfile: {branch!r}"
    if ".." in branch or "\\" in branch or branch.startswith("/") or branch.endswith("/"):
        return None, f"unsafe branch in lockfile: {branch!r}"
    return branch, None


def _git_safe_env() -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_LFS_SKIP_SMUDGE"] = "1"
    return env


def _safe_git_cmd(*git_args: str, repo_dir: Path | None = None) -> list[str]:
    cmd = [
        "git",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "submodule.recurse=false",
        "-c",
        "core.quotePath=false",
    ]
    if repo_dir is not None:
        cmd += ["-C", str(repo_dir)]
    cmd.extend(git_args)
    return cmd


def _normalize_repo_subpath(subpath: str | None) -> tuple[str | None, str | None]:
    if subpath is None:
        return None, None
    raw = str(subpath).strip()
    if not raw or raw == ".":
        return None, None
    if "\x00" in raw or "\\" in raw or raw.startswith("/"):
        return None, f"unsafe subpath in lockfile: {subpath}"
    cleaned = raw.strip("/")
    if not cleaned or cleaned == ".":
        return None, None
    parts = PurePosixPath(cleaned).parts
    if any(p in {"..", ""} for p in parts):
        return None, f"unsafe subpath in lockfile: {subpath}"
    return "/".join(parts), None


def _rel_to_subpath(repo_rel_path: str, subpath: str | None) -> str:
    if subpath and repo_rel_path.startswith(subpath + "/"):
        return repo_rel_path[len(subpath) + 1 :]
    return repo_rel_path


def _git_ls_remote_head(
    repo_url: str,
    branch: str | None,
    *,
    timeout: int = 30,
) -> tuple[str | None, str | None, str | None]:
    """Return (latest_sha, resolved_branch, error) using safe read-only git ls-remote."""
    valid_url, url_err = validate_git_repo_url(repo_url)
    if url_err or not valid_url:
        return None, branch, url_err or f"invalid repo_url: {repo_url}"
    valid_branch, br_err = validate_git_branch(branch)
    if br_err:
        return None, branch, br_err

    env = _git_safe_env()
    if valid_branch:
        ref = f"refs/heads/{valid_branch}"
        cmd = _safe_git_cmd("ls-remote", "--", valid_url, ref)
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=timeout)
        except subprocess.TimeoutExpired:
            return None, valid_branch, f"git ls-remote timed out after {timeout}s"
        except OSError as exc:
            return None, valid_branch, f"git ls-remote failed: {exc}"
        if res.returncode != 0:
            err = res.stderr.strip() or res.stdout.strip() or f"exit code {res.returncode}"
            return None, valid_branch, f"git ls-remote failed: {err}"
        for line in res.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) == 2 and parts[1].strip() == ref:
                return parts[0].strip(), valid_branch, None
        return None, valid_branch, f"branch '{valid_branch}' not found in remote"

    cmd = _safe_git_cmd("ls-remote", "--symref", "--", valid_url, "HEAD")
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, None, f"git ls-remote timed out after {timeout}s"
    except OSError as exc:
        return None, None, f"git ls-remote failed: {exc}"
    if res.returncode != 0:
        err = res.stderr.strip() or res.stdout.strip() or f"exit code {res.returncode}"
        return None, None, f"git ls-remote failed: {err}"
    resolved_branch: str | None = None
    head_sha: str | None = None
    for line in res.stdout.splitlines():
        if line.startswith("ref: "):
            m = re.match(r"^ref:\s+refs/heads/([^\t\s]+)\s+HEAD$", line.strip())
            if m:
                resolved_branch = m.group(1)
        else:
            parts = line.split("\t")
            if len(parts) == 2 and parts[1].strip() == "HEAD":
                head_sha = parts[0].strip()
    if not head_sha:
        return None, resolved_branch, "HEAD ref not found in remote"
    return head_sha, resolved_branch, None


def _clone_history_safely(
    repo_url: str,
    branch: str | None,
    repo_dir: Path,
    *,
    timeout: int = 120,
) -> tuple[bool, str | None]:
    """Fetch commit history safely without checking out working tree, running hooks, or recursing submodules."""
    valid_url, url_err = validate_git_repo_url(repo_url)
    if url_err or not valid_url:
        return False, url_err or f"invalid repo_url: {repo_url}"
    valid_branch, br_err = validate_git_branch(branch)
    if br_err:
        return False, br_err

    env = _git_safe_env()
    is_remote = valid_url.lower().startswith("https://")
    attempts: list[list[str]] = []

    def _make_clone_args(use_blobless: bool) -> list[str]:
        args = ["clone", "--no-checkout", "--single-branch", "--no-recurse-submodules"]
        if use_blobless:
            args.append("--filter=blob:none")
        if valid_branch:
            args += ["--branch", valid_branch]
        args += ["--", valid_url, str(repo_dir)]
        return args

    if is_remote:
        attempts.append(_make_clone_args(True))
    attempts.append(_make_clone_args(False))

    last_err = "git clone failed"
    for idx, clone_args in enumerate(attempts):
        if repo_dir.exists():
            shutil.rmtree(repo_dir, ignore_errors=True)
        cmd = _safe_git_cmd(*clone_args)
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=timeout)
        except subprocess.TimeoutExpired:
            last_err = f"git clone timed out after {timeout}s"
            continue
        except OSError as exc:
            last_err = f"git clone failed: {exc}"
            continue
        if res.returncode == 0:
            return True, None
        last_err = res.stderr.strip() or res.stdout.strip() or f"exit code {res.returncode}"
        if idx == len(attempts) - 1:
            break
    return False, f"git clone failed: {last_err}"


def _git_commit_exists(repo_dir: Path, sha: str) -> bool:
    if not sha or not re.fullmatch(r"[0-9a-fA-F]{4,64}", sha):
        return False
    res = subprocess.run(
        _safe_git_cmd("cat-file", "-e", f"{sha}^{{commit}}", repo_dir=repo_dir),
        capture_output=True,
        text=True,
        env=_git_safe_env(),
    )
    return res.returncode == 0


def _git_is_ancestor(repo_dir: Path, old_sha: str, new_sha: str) -> bool:
    res = subprocess.run(
        _safe_git_cmd("merge-base", "--is-ancestor", old_sha, new_sha, repo_dir=repo_dir),
        capture_output=True,
        text=True,
        env=_git_safe_env(),
    )
    return res.returncode == 0


def _git_find_skill_md_path(repo_dir: Path, commit_ref: str, subpath: str | None) -> str | None:
    tree_ref = f"{commit_ref}:{subpath}" if subpath else commit_ref
    res = subprocess.run(
        _safe_git_cmd("ls-tree", "--name-only", tree_ref, repo_dir=repo_dir),
        capture_output=True,
        text=True,
        env=_git_safe_env(),
    )
    if res.returncode != 0:
        return None
    entries = [line.strip() for line in res.stdout.splitlines() if line.strip()]
    match: str | None = None
    for entry in entries:
        if entry == "SKILL.md":
            match = entry
            break
        if entry.lower() == "skill.md" and match is None:
            match = entry
    if match is None:
        return None
    return f"{subpath}/{match}" if subpath else match


def _git_read_file_text(repo_dir: Path, commit_ref: str, repo_rel_path: str) -> str | None:
    res = subprocess.run(
        _safe_git_cmd("show", f"{commit_ref}:{repo_rel_path}", repo_dir=repo_dir),
        capture_output=True,
        env=_git_safe_env(),
    )
    if res.returncode != 0:
        return None
    return res.stdout.decode("utf-8", errors="replace").replace("\r\n", "\n")


def _git_collect_commits(
    repo_dir: Path,
    rev_spec: str,
    subpath: str | None,
    max_commits: int,
) -> tuple[int, list[dict[str, str]], bool]:
    env = _git_safe_env()
    pathspec = ["--", subpath] if subpath else []
    cnt_res = subprocess.run(
        _safe_git_cmd("rev-list", "--count", rev_spec, *pathspec, repo_dir=repo_dir),
        capture_output=True,
        text=True,
        env=env,
    )
    total_count = 0
    if cnt_res.returncode == 0:
        try:
            total_count = int(cnt_res.stdout.strip())
        except ValueError:
            total_count = 0

    log_res = subprocess.run(
        _safe_git_cmd(
            "log",
            "-n",
            str(max_commits),
            "--format=%H%x1f%h%x1f%cs%x1f%s",
            rev_spec,
            *pathspec,
            repo_dir=repo_dir,
        ),
        capture_output=True,
        text=True,
        env=env,
    )
    commits: list[dict[str, str]] = []
    if log_res.returncode == 0:
        for line in log_res.stdout.splitlines():
            if not line.strip():
                continue
            parts = line.split("\x1f", 3)
            if len(parts) == 4:
                commits.append(
                    {
                        "sha": parts[0],
                        "short_sha": parts[1],
                        "date": parts[2],
                        "subject": parts[3],
                    }
                )
    if total_count == 0 and commits:
        total_count = len(commits)
    return total_count, commits, total_count > len(commits)


def _git_collect_changed_files(
    repo_dir: Path,
    old_sha: str,
    latest_sha: str,
    subpath: str | None,
    max_files: int,
) -> tuple[int, list[dict[str, str]], bool]:
    pathspec = ["--", subpath] if subpath else []
    res = subprocess.run(
        _safe_git_cmd("diff", "--name-status", "-z", old_sha, latest_sha, *pathspec, repo_dir=repo_dir),
        capture_output=True,
        text=True,
        env=_git_safe_env(),
    )
    if res.returncode != 0 or not res.stdout:
        return 0, [], False

    tokens = res.stdout.split("\x00")
    if tokens and tokens[-1] == "":
        tokens.pop()
    entries: list[dict[str, str]] = []
    i = 0
    while i < len(tokens):
        status = tokens[i]
        i += 1
        if not status:
            continue
        code = status[:1]
        if code in {"R", "C"} and i + 1 < len(tokens):
            old_p = _rel_to_subpath(tokens[i], subpath)
            new_p = _rel_to_subpath(tokens[i + 1], subpath)
            i += 2
            entries.append({"status": code, "path": new_p, "old_path": old_p})
        elif i < len(tokens):
            p = _rel_to_subpath(tokens[i], subpath)
            i += 1
            entries.append({"status": code, "path": p})
    total = len(entries)
    return total, entries[:max_files], total > max_files


def _git_blob_sha1_of_file(fpath: Path) -> str:
    raw = fpath.read_bytes()
    header = f"blob {len(raw)}\0".encode("ascii")
    return hashlib.sha1(header + raw).hexdigest()


def _compare_local_dir_with_upstream_tree(
    repo_dir: Path,
    latest_sha: str,
    subpath: str | None,
    local_dir: Path | None,
    max_files: int,
) -> tuple[int, list[dict[str, str]], bool]:
    """Compare upstream git tree blob SHA-1s against local files without downloading blobs."""
    tree_ref = f"{latest_sha}:{subpath}" if subpath else latest_sha
    res = subprocess.run(
        _safe_git_cmd("ls-tree", "-r", "-z", tree_ref, repo_dir=repo_dir),
        capture_output=True,
        text=True,
        env=_git_safe_env(),
    )
    upstream_blobs: dict[str, str] = {}
    if res.returncode == 0 and res.stdout:
        for item in res.stdout.split("\x00"):
            if not item or "\t" not in item:
                continue
            meta_part, rel_path = item.split("\t", 1)
            meta_fields = meta_part.split()
            if len(meta_fields) >= 3 and meta_fields[1] == "blob":
                upstream_blobs[rel_path] = meta_fields[2]

    local_blobs: dict[str, str] = {}
    if local_dir is not None and local_dir.is_dir():
        for dirpath, dirnames, filenames in os.walk(local_dir):
            dirnames[:] = sorted(
                d for d in dirnames if not is_ignored_directory(d) and not (Path(dirpath) / d).is_symlink()
            )
            dpath = Path(dirpath)
            for fn in sorted(filenames):
                if fn in IGNORE_FILES or fn.endswith((".pyc", ".pyo")):
                    continue
                fpath = dpath / fn
                if fpath.is_symlink() or not fpath.is_file():
                    continue
                rel = fpath.relative_to(local_dir).as_posix()
                try:
                    local_blobs[rel] = _git_blob_sha1_of_file(fpath)
                except OSError:
                    continue

    entries: list[dict[str, str]] = []
    for rel in sorted(set(upstream_blobs) | set(local_blobs)):
        in_up = rel in upstream_blobs
        in_loc = rel in local_blobs
        if in_up and not in_loc:
            entries.append({"status": "A", "path": rel})
        elif in_loc and not in_up:
            entries.append({"status": "D", "path": rel})
        elif upstream_blobs[rel] != local_blobs[rel]:
            entries.append({"status": "M", "path": rel})
    total = len(entries)
    return total, entries[:max_files], total > max_files


def _format_bounded_diff(
    raw_diff: str,
    *,
    max_lines: int = CHECK_UPDATES_MAX_DIFF_LINES,
    max_chars: int = CHECK_UPDATES_MAX_DIFF_CHARS,
) -> tuple[dict[str, int], str, bool]:
    if not raw_diff.strip():
        return {"added": 0, "removed": 0}, "", False

    lines = raw_diff.splitlines()
    added = 0
    removed = 0
    hunk_start: int | None = None
    for idx, line in enumerate(lines):
        if hunk_start is None and line.startswith("@@ "):
            hunk_start = idx
        if line.startswith("+") and not line.startswith("+++"):
            added += 1
        elif line.startswith("-") and not line.startswith("---"):
            removed += 1

    body = lines[hunk_start:] if hunk_start is not None else [ln for ln in lines if ln.strip()]
    kept: list[str] = []
    char_total = 0
    truncated = False
    for line in body:
        if len(kept) >= max_lines:
            truncated = True
            break
        add_len = len(line) + (1 if kept else 0)
        if char_total + add_len > max_chars:
            if not kept:
                kept.append(line[: max(1, max_chars - 3)] + "...")
            truncated = True
            break
        kept.append(line)
        char_total += add_len

    if truncated:
        kept.append("... (diff truncated)")
    return {"added": added, "removed": removed}, "\n".join(kept), truncated


def _read_local_skill_md(skill_dir: Path | None) -> str | None:
    if skill_dir is None or not skill_dir.is_dir():
        return None
    smd = skill_dir / "SKILL.md"
    if not smd.is_file() or smd.is_symlink():
        smd_alt: Path | None = None
        try:
            for entry in sorted(skill_dir.iterdir(), key=lambda p: p.name):
                if entry.is_file() and not entry.is_symlink() and entry.name.lower() == "skill.md":
                    smd_alt = entry
                    break
        except OSError:
            return None
        if smd_alt is None:
            return None
        smd = smd_alt
    try:
        return smd.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _check_local_skill_state(
    root: Path,
    name: str,
    meta: dict[str, Any],
) -> tuple[Path | None, bool, str | None, str | None]:
    """Read-only check of local skill directory integrity vs skills.lock.json."""
    rel_target = meta.get("path") or name
    dest = (root / rel_target).resolve()
    if not dest.is_relative_to(root) or dest == root:
        return None, False, None, f"unsafe target path in lockfile for '{name}': {rel_target}"
    if not dest.is_dir():
        return dest, True, f"local skill directory '{rel_target}' is missing", None
    expected_sha = meta.get("content_sha256")
    if expected_sha and compute_dir_sha256(dest) != expected_sha:
        return (
            dest,
            True,
            "local files modified since last lockfile sync (content_sha256 differs from skills.lock.json)",
            None,
        )
    return dest, False, None, None


def _print_check_updates_report(report: dict[str, Any]) -> None:
    print("SkillLibrary Update Check (read-only)")
    print(f"  Root:            {report['library_root']}")
    print(
        f"  Checked:         {report['checked_skills']} GitHub skill(s) across {report['checked_repos']} repo(s) "
        f"({report['repos_unchanged']} unchanged via ls-remote, {report['repos_changed']} inspected)"
    )
    print(f"  Updates found:   {report['updates_available']}")
    outside_cnt = sum(1 for item in report["up_to_date"] if item.get("repo_changed_outside_subpath"))
    outside_note = f" ({outside_cnt} unchanged in subpath despite repo commits)" if outside_cnt else ""
    print(f"  Up-to-date:      {report['up_to_date_count']}{outside_note}")
    print(f"  Local conflicts: {report['local_conflicts_count']}")
    print(f"  Errors:          {report['error_count']}")

    updates = report["updates"]
    if updates:
        print(f"\nUpdates Available ({len(updates)}):")
        for item in updates:
            old_short = (item["old_sha"] or "none")[:8]
            new_short = (item["latest_sha"] or "unknown")[:8]
            src_label = item.get("source") or item["repo_url"]
            br_label = item.get("branch") or "HEAD"
            sub_label = f", subpath: {item['subpath']}" if item.get("subpath") else ""
            print(f"  - {item['name']} ({old_short} -> {new_short}) [{src_label} @ {br_label}{sub_label}]")
            if item.get("history_note"):
                print(f"    History note:   {item['history_note']}")
            if item.get("local_conflict"):
                print(f"    Local conflict: {item['local_conflict_reason']}")
            if item.get("upstream_missing"):
                print("    Warning:        SKILL.md not found under subpath at latest upstream commit")

            commits = item.get("commits") or []
            commit_count = item.get("commit_count")
            if commit_count is not None:
                trunc_label = f", showing {len(commits)}" if item.get("commits_truncated") else ""
                print(f"    Commits ({commit_count}{trunc_label}):")
            elif commits:
                print(f"    Recent upstream commits (count since old_sha unknown; showing {len(commits)}):")
            for c in commits:
                print(f"      - {c['short_sha']} ({c['date']}): {c['subject']}")

            files = item.get("changed_files") or []
            files_count = item.get("changed_files_count", len(files))
            if files:
                f_trunc = f", showing {len(files)}" if item.get("changed_files_truncated") else ""
                print(f"    Changed files ({files_count}{f_trunc}):")
                for f in files:
                    if f.get("old_path"):
                        print(f"      - {f['status']} {f['old_path']} -> {f['path']}")
                    else:
                        print(f"      - {f['status']} {f['path']}")

            stats = item.get("skill_md_diff_stats") or {"added": 0, "removed": 0}
            if item.get("skill_md_changed"):
                print(f"    SKILL.md diff (+{stats['added']} / -{stats['removed']}):")
                for diff_line in (item.get("skill_md_diff_snippet") or "").splitlines():
                    print(f"      {diff_line}")
            else:
                print("    SKILL.md:       unchanged")

        chosen = " ".join(item["name"] for item in updates)
        print("\n  Next step (read-only check; 0 files modified — review above before updating):")
        print(f"    skillctl update {chosen}")
    elif not report["errors"]:
        print(f"\nAll {report['checked_skills']} GitHub-tracked skill(s) are up to date. (0 files modified)")

    up_conflicts = [item for item in report["up_to_date"] if item.get("local_conflict")]
    if up_conflicts:
        print(f"\nLocal Conflicts on Up-to-Date Skills ({len(up_conflicts)}):")
        for item in up_conflicts:
            print(f"  - {item['name']}: {item['local_conflict_reason']}")

    if report["errors"]:
        print(f"\nErrors ({len(report['errors'])}):")
        for err in report["errors"]:
            skills_label = ", ".join(err["skills"])
            print(f"  - {err['repo_url']} (skills: {skills_label}): {err['error']}")


def _write_check_updates_output_file(output_path_raw: str | None, report: dict[str, Any]) -> None:
    if not output_path_raw:
        return
    out_path = Path(output_path_raw).expanduser()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(out_path, json.dumps(report, indent=2, ensure_ascii=False) + "\n")


def cmd_check_updates(args: argparse.Namespace) -> int:
    root = Path(getattr(args, "check_root", None) or args.root).expanduser().resolve()
    lock = load_lockfile(root)
    skills_map: dict[str, Any] = lock.get("skills", {}) if isinstance(lock.get("skills"), dict) else {}
    json_out = bool(getattr(args, "json", False))
    output_file = getattr(args, "output", None)

    if args.names:
        targets: list[str] = []
        seen: set[str] = set()
        for n in args.names:
            if n in seen:
                continue
            seen.add(n)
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
    else:
        targets = [
            name
            for name, meta in sorted(skills_map.items())
            if isinstance(meta, dict) and meta.get("source_type") == "github" and meta.get("repo_url")
        ]
        if not targets:
            empty_report = {
                "status": "ok",
                "read_only": True,
                "library_root": str(root),
                "checked_at": utc_now_iso(),
                "checked_skills": 0,
                "checked_repos": 0,
                "repos_unchanged": 0,
                "repos_changed": 0,
                "updates_available": 0,
                "up_to_date_count": 0,
                "local_conflicts_count": 0,
                "error_count": 0,
                "updates": [],
                "up_to_date": [],
                "errors": [],
            }
            record_update_check_state(root, empty_report)
            _write_check_updates_output_file(output_file, empty_report)
            if json_out:
                print(json.dumps(empty_report, indent=2, ensure_ascii=False))
            else:
                print("No GitHub-tracked skills in skills.lock.json to check.")
            return 0

    existing_records, _ = scan_library(root) if root.exists() else ([], [])
    existing_by_name = {r.name: r for r in existing_records if r.valid}

    by_repo: dict[tuple[str, str | None], list[str]] = defaultdict(list)
    for name in targets:
        meta = skills_map[name]
        by_repo[(meta["repo_url"], meta.get("branch"))].append(name)

    repo_keys = sorted(by_repo.keys(), key=lambda k: (k[0], k[1] or ""))

    # Phase 1: Fast read-only pre-check via git ls-remote across all repos
    ls_results: dict[tuple[str, str | None], tuple[str | None, str | None, str | None]] = {}
    if len(repo_keys) <= 1:
        for rk in repo_keys:
            ls_results[rk] = _git_ls_remote_head(rk[0], rk[1])
    else:
        max_workers = min(6, len(repo_keys))
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            fut_map = {pool.submit(_git_ls_remote_head, rk[0], rk[1]): rk for rk in repo_keys}
            for fut in concurrent.futures.as_completed(fut_map):
                rk = fut_map[fut]
                try:
                    ls_results[rk] = fut.result()
                except Exception as exc:  # pragma: no cover - defensive
                    ls_results[rk] = (None, rk[1], str(exc))

    updates: list[dict[str, Any]] = []
    up_to_date: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    repos_unchanged = 0
    repos_changed = 0

    # Phase 2: Skip unchanged repos fast; safely fetch history only for changed repos
    for repo_url, branch in repo_keys:
        skill_names = by_repo[(repo_url, branch)]
        latest_sha, resolved_branch, ls_err = ls_results[(repo_url, branch)]
        eff_branch = branch or resolved_branch
        if ls_err or not latest_sha:
            errors.append(
                {
                    "repo_url": repo_url,
                    "branch": eff_branch,
                    "skills": list(skill_names),
                    "error": ls_err or "unable to resolve remote HEAD",
                }
            )
            continue

        unchanged_names: list[str] = []
        changed_names: list[str] = []
        for name in skill_names:
            old_sha = skills_map[name].get("commit_sha")
            if old_sha and old_sha == latest_sha:
                unchanged_names.append(name)
            else:
                changed_names.append(name)

        # Record already-matching skills without cloning
        for name in unchanged_names:
            meta = skills_map[name]
            subpath, sub_err = _normalize_repo_subpath(meta.get("subpath"))
            if sub_err:
                errors.append({"repo_url": repo_url, "branch": eff_branch, "skills": [name], "error": sub_err})
                continue
            _, local_conflict, local_reason, path_err = _check_local_skill_state(root, name, meta)
            if path_err:
                errors.append({"repo_url": repo_url, "branch": eff_branch, "skills": [name], "error": path_err})
                continue
            up_to_date.append(
                {
                    "name": name,
                    "repo_url": repo_url,
                    "branch": eff_branch,
                    "subpath": subpath,
                    "old_sha": meta.get("commit_sha"),
                    "latest_sha": latest_sha,
                    "repo_changed_outside_subpath": False,
                    "local_conflict": local_conflict,
                    "local_conflict_reason": local_reason,
                }
            )

        if not changed_names:
            repos_unchanged += 1
            continue

        repos_changed += 1
        with tempfile.TemporaryDirectory(prefix="skillctl-chk-") as tmp:
            repo_dir = Path(tmp) / "repo"
            ok_clone, clone_err = _clone_history_safely(repo_url, eff_branch, repo_dir)
            if not ok_clone:
                errors.append(
                    {
                        "repo_url": repo_url,
                        "branch": eff_branch,
                        "skills": list(changed_names),
                        "error": clone_err or "git clone failed",
                    }
                )
                continue

            repo_dir = repo_dir.resolve()
            sha_res = subprocess.run(
                _safe_git_cmd("rev-parse", "HEAD", repo_dir=repo_dir),
                capture_output=True,
                text=True,
                env=_git_safe_env(),
            )
            if sha_res.returncode == 0 and sha_res.stdout.strip():
                latest_sha = sha_res.stdout.strip()
            if not eff_branch:
                br_res = subprocess.run(
                    _safe_git_cmd("symbolic-ref", "--short", "HEAD", repo_dir=repo_dir),
                    capture_output=True,
                    text=True,
                    env=_git_safe_env(),
                )
                if br_res.returncode == 0 and br_res.stdout.strip():
                    eff_branch = br_res.stdout.strip()

            for name in changed_names:
                meta = skills_map[name]
                old_sha = meta.get("commit_sha")
                subpath, sub_err = _normalize_repo_subpath(meta.get("subpath"))
                if sub_err:
                    errors.append({"repo_url": repo_url, "branch": eff_branch, "skills": [name], "error": sub_err})
                    continue

                dest, local_conflict, local_reason, path_err = _check_local_skill_state(root, name, meta)
                if path_err:
                    errors.append({"repo_url": repo_url, "branch": eff_branch, "skills": [name], "error": path_err})
                    continue

                # If commit shifted back to old_sha between ls-remote and clone
                if old_sha and old_sha == latest_sha:
                    up_to_date.append(
                        {
                            "name": name,
                            "repo_url": repo_url,
                            "branch": eff_branch,
                            "subpath": subpath,
                            "old_sha": old_sha,
                            "latest_sha": latest_sha,
                            "repo_changed_outside_subpath": False,
                            "local_conflict": local_conflict,
                            "local_conflict_reason": local_reason,
                        }
                    )
                    continue

                history_status = "ok"
                history_note: str | None = None
                if not old_sha:
                    history_status = "missing_old_sha"
                    history_note = (
                        "No commit_sha recorded in skills.lock.json; showing recent upstream commits "
                        "and comparing local files against upstream HEAD."
                    )
                elif not _git_commit_exists(repo_dir, old_sha):
                    history_status = "old_commit_missing"
                    history_note = (
                        f"Pinned commit {old_sha[:8]} was not found in upstream history "
                        "(possible force-push or history rewrite); showing recent upstream commits "
                        "and comparing local files against upstream HEAD."
                    )
                elif not _git_is_ancestor(repo_dir, old_sha, latest_sha):
                    history_status = "diverged"
                    history_note = (
                        f"Upstream branch history diverged from pinned commit {old_sha[:8]} "
                        "(possible rebase or force-push)."
                    )

                latest_skill_md_path = _git_find_skill_md_path(repo_dir, latest_sha, subpath)
                upstream_missing = latest_skill_md_path is None
                latest_skill_md_text = (
                    _git_read_file_text(repo_dir, latest_sha, latest_skill_md_path)
                    if latest_skill_md_path is not None
                    else None
                )
                local_skill_md_text = _read_local_skill_md(dest)

                if history_status in {"ok", "diverged"}:
                    files_count, changed_files, files_truncated = _git_collect_changed_files(
                        repo_dir, old_sha, latest_sha, subpath, CHECK_UPDATES_MAX_FILES
                    )
                    if files_count == 0:
                        # Repo moved, but zero files changed inside this skill's subpath!
                        up_to_date.append(
                            {
                                "name": name,
                                "repo_url": repo_url,
                                "branch": eff_branch,
                                "subpath": subpath,
                                "old_sha": old_sha,
                                "latest_sha": latest_sha,
                                "repo_changed_outside_subpath": True,
                                "local_conflict": local_conflict,
                                "local_conflict_reason": local_reason,
                            }
                        )
                        continue

                    rev_range = f"{old_sha}..{latest_sha}"
                    commit_count, commits, commits_truncated = _git_collect_commits(
                        repo_dir, rev_range, subpath, CHECK_UPDATES_MAX_COMMITS
                    )

                    old_skill_md_path = _git_find_skill_md_path(repo_dir, old_sha, subpath)
                    diff_targets = list(
                        dict.fromkeys(p for p in (old_skill_md_path, latest_skill_md_path) if p)
                    )
                    raw_diff = ""
                    if diff_targets:
                        diff_res = subprocess.run(
                            _safe_git_cmd(
                                "diff",
                                "--unified=2",
                                "--no-color",
                                old_sha,
                                latest_sha,
                                "--",
                                *diff_targets,
                                repo_dir=repo_dir,
                            ),
                            capture_output=True,
                            text=True,
                            env=_git_safe_env(),
                        )
                        if diff_res.returncode == 0:
                            raw_diff = diff_res.stdout
                    diff_stats, diff_snippet, diff_truncated = _format_bounded_diff(raw_diff)
                    skill_md_changed = bool(raw_diff.strip())

                    # Also detect local SKILL.md edits vs pinned upstream commit (even after sync-lock)
                    if not local_conflict and old_skill_md_path and local_skill_md_text is not None:
                        old_skill_md_text = _git_read_file_text(repo_dir, old_sha, old_skill_md_path)
                        if old_skill_md_text is not None and local_skill_md_text != old_skill_md_text:
                            ok_old_fm, old_fm = parse_frontmatter(old_skill_md_text)
                            expected_renamed = (
                                _rewrite_frontmatter_name(old_skill_md_text, name)
                                if (ok_old_fm and old_fm.get("name") and old_fm["name"].strip() != name)
                                else old_skill_md_text
                            )
                            if local_skill_md_text != expected_renamed:
                                local_conflict = True
                                local_reason = (
                                    "local SKILL.md differs from pinned upstream commit "
                                    "(updating would overwrite local edits)"
                                )
                else:
                    # old_commit_missing or missing_old_sha: compare against local dir & show recent commits
                    _, commits, commits_truncated = _git_collect_commits(
                        repo_dir,
                        latest_sha,
                        subpath,
                        CHECK_UPDATES_RECENT_COMMITS_FALLBACK,
                    )
                    commit_count = None
                    files_count, changed_files, files_truncated = _compare_local_dir_with_upstream_tree(
                        repo_dir, latest_sha, subpath, dest, CHECK_UPDATES_MAX_FILES
                    )
                    raw_diff = ""
                    if local_skill_md_text is not None or latest_skill_md_text is not None:
                        loc_lines = (local_skill_md_text or "").splitlines()
                        up_lines = (latest_skill_md_text or "").splitlines()
                        if loc_lines != up_lines:
                            raw_diff = "\n".join(
                                difflib.unified_diff(
                                    loc_lines,
                                    up_lines,
                                    fromfile="local/SKILL.md",
                                    tofile=f"upstream/{latest_sha[:8]}/SKILL.md",
                                    n=2,
                                    lineterm="",
                                )
                            )
                    diff_stats, diff_snippet, diff_truncated = _format_bounded_diff(raw_diff)
                    skill_md_changed = bool(raw_diff.strip())

                # Detect upstream frontmatter rename collision against another installed skill
                if latest_skill_md_text is not None:
                    ok_new_fm, new_fm = parse_frontmatter(latest_skill_md_text)
                    new_fm_name = new_fm.get("name", "").strip() if ok_new_fm else ""
                    rel_target = meta.get("path") or name
                    if (
                        new_fm_name
                        and new_fm_name != name
                        and new_fm_name in existing_by_name
                        and existing_by_name[new_fm_name].rel_dir != rel_target
                    ):
                        collision_msg = (
                            f"upstream renamed skill to '{new_fm_name}', colliding with existing skill at "
                            f"'{existing_by_name[new_fm_name].rel_skill_md}'"
                        )
                        local_conflict = True
                        local_reason = f"{local_reason}; {collision_msg}" if local_reason else collision_msg

                updates.append(
                    {
                        "name": name,
                        "path": meta.get("path") or name,
                        "source": meta.get("source") or repo_url,
                        "repo_url": repo_url,
                        "branch": eff_branch,
                        "subpath": subpath,
                        "old_sha": old_sha,
                        "latest_sha": latest_sha,
                        "history_status": history_status,
                        "history_note": history_note,
                        "upstream_missing": upstream_missing,
                        "local_conflict": local_conflict,
                        "local_conflict_reason": local_reason,
                        "commit_count": commit_count,
                        "commits_truncated": commits_truncated,
                        "commits": commits,
                        "changed_files_count": files_count,
                        "changed_files_truncated": files_truncated,
                        "changed_files": changed_files,
                        "skill_md_changed": skill_md_changed,
                        "skill_md_diff_stats": diff_stats,
                        "skill_md_diff_truncated": diff_truncated,
                        "skill_md_diff_snippet": diff_snippet,
                    }
                )

    updates.sort(key=lambda item: item["name"])
    up_to_date.sort(key=lambda item: item["name"])
    local_conflicts_count = sum(1 for item in updates if item["local_conflict"]) + sum(
        1 for item in up_to_date if item["local_conflict"]
    )
    report = {
        "status": "ok" if not errors else "error",
        "read_only": True,
        "library_root": str(root),
        "checked_at": utc_now_iso(),
        "checked_skills": len(targets),
        "checked_repos": len(repo_keys),
        "repos_unchanged": repos_unchanged,
        "repos_changed": repos_changed,
        "updates_available": len(updates),
        "up_to_date_count": len(up_to_date),
        "local_conflicts_count": local_conflicts_count,
        "error_count": len(errors),
        "updates": updates,
        "up_to_date": up_to_date,
        "errors": errors,
    }

    if not errors or updates or up_to_date:
        record_update_check_state(root, report)
    _write_check_updates_output_file(output_file, report)

    if json_out:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        _print_check_updates_report(report)

    return 0 if not errors else 1


def _launch_agents_dir() -> Path:
    return Path.home() / "Library" / "LaunchAgents"


def _build_weekly_check_argv(library_root: Path, report_path: Path) -> list[str]:
    return [
        sys.executable,
        "-B",
        str(Path(__file__).resolve()),
        "--root",
        str(library_root),
        "check-updates",
        "--json",
        "--output",
        str(report_path),
    ]


def _format_weekly_crontab_line(
    library_root: Path,
    state_dir: Path,
    report_path: Path,
    *,
    weekday: int,
    hour: int,
    minute: int,
) -> str:
    argv = _build_weekly_check_argv(library_root, report_path)
    cmd = f"SKILLCTL_STATE_DIR={shlex.quote(str(state_dir))} " + " ".join(shlex.quote(a) for a in argv)
    return f"{minute} {hour} * * {weekday} {cmd} >/dev/null 2>&1"


def cmd_schedule_updates(args: argparse.Namespace) -> int:
    root = Path(getattr(args, "schedule_root", None) or args.root).expanduser().resolve()
    state_dir = skillctl_state_dir()
    report_path = weekly_updates_report_path()
    state_path = update_check_state_path()
    json_out = bool(getattr(args, "json", False))
    weekday = int(getattr(args, "weekday", 1))
    hour = int(getattr(args, "hour", 9))
    minute = int(getattr(args, "minute", 0))

    if getattr(args, "enable", False):
        action = "enable"
    elif getattr(args, "disable", False):
        action = "disable"
    else:
        action = "status"

    last_at, updates_due = get_library_update_check_status(root)
    plat = sys.platform
    check_argv = _build_weekly_check_argv(root, report_path)
    crontab_line = _format_weekly_crontab_line(
        root,
        state_dir,
        report_path,
        weekday=weekday,
        hour=hour,
        minute=minute,
    )

    if plat == "darwin":
        plist_path = _launch_agents_dir() / f"{LAUNCHD_UPDATES_LABEL}.plist"
        launchctl_loaded: bool | None = None
        launchctl_note: str | None = None

        if action == "enable":
            state_dir.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(state_dir, 0o700)
            except OSError:
                pass
            plist_path.parent.mkdir(parents=True, exist_ok=True)
            plist_payload = {
                "Label": LAUNCHD_UPDATES_LABEL,
                "ProgramArguments": check_argv,
                "EnvironmentVariables": {
                    "SKILLCTL_STATE_DIR": str(state_dir),
                    "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
                },
                "StartCalendarInterval": {
                    "Weekday": weekday,
                    "Hour": hour,
                    "Minute": minute,
                },
                "RunAtLoad": False,
                "StandardOutPath": str(state_dir / "weekly-updates.stdout.log"),
                "StandardErrorPath": str(state_dir / "weekly-updates.stderr.log"),
            }
            plist_xml = plistlib.dumps(plist_payload, fmt=plistlib.FMT_XML).decode("utf-8")
            atomic_write_text(plist_path, plist_xml)

            uid_domain = f"gui/{os.getuid()}"
            try:
                subprocess.run(
                    ["launchctl", "bootout", uid_domain, str(plist_path)],
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                boot_res = subprocess.run(
                    ["launchctl", "bootstrap", uid_domain, str(plist_path)],
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                if boot_res.returncode == 0:
                    launchctl_loaded = True
                else:
                    load_res = subprocess.run(
                        ["launchctl", "load", "-w", str(plist_path)],
                        capture_output=True,
                        text=True,
                        timeout=15,
                    )
                    launchctl_loaded = load_res.returncode == 0
                    if not launchctl_loaded:
                        launchctl_note = (boot_res.stderr or load_res.stderr or "launchctl load failed").strip()
            except (OSError, subprocess.TimeoutExpired) as exc:
                launchctl_loaded = False
                launchctl_note = str(exc)

            payload: dict[str, Any] = {
                "status": "ok",
                "action": "enable",
                "platform": "darwin",
                "read_only": True,
                "auto_update": False,
                "enabled": True,
                "label": LAUNCHD_UPDATES_LABEL,
                "plist_path": str(plist_path),
                "library_root": str(root),
                "report_path": str(report_path),
                "state_path": str(state_path),
                "schedule": {"weekday": weekday, "hour": hour, "minute": minute},
                "launchctl_loaded": launchctl_loaded,
                "launchctl_note": launchctl_note,
                "last_update_check_at": last_at,
                "updates_check_due": updates_due,
            }
        elif action == "disable":
            removed = False
            if plist_path.exists() or plist_path.is_symlink():
                uid_domain = f"gui/{os.getuid()}"
                try:
                    bootout_res = subprocess.run(
                        ["launchctl", "bootout", uid_domain, str(plist_path)],
                        capture_output=True,
                        text=True,
                        timeout=15,
                    )
                    if bootout_res.returncode != 0:
                        subprocess.run(
                            ["launchctl", "unload", "-w", str(plist_path)],
                            capture_output=True,
                            text=True,
                            timeout=15,
                        )
                except (OSError, subprocess.TimeoutExpired):
                    pass
                plist_path.unlink(missing_ok=True)
                removed = True

            payload = {
                "status": "ok",
                "action": "disable",
                "platform": "darwin",
                "read_only": True,
                "auto_update": False,
                "enabled": False,
                "removed": removed,
                "label": LAUNCHD_UPDATES_LABEL,
                "plist_path": str(plist_path),
                "library_root": str(root),
                "report_path": str(report_path),
                "state_path": str(state_path),
                "last_update_check_at": last_at,
                "updates_check_due": updates_due,
            }
        else:
            enabled = plist_path.is_file()
            sched_info: dict[str, Any] | None = None
            configured_root: str | None = None
            if enabled:
                try:
                    parsed_plist = plistlib.loads(plist_path.read_bytes())
                    cal = parsed_plist.get("StartCalendarInterval")
                    if isinstance(cal, dict):
                        sched_info = {
                            "weekday": cal.get("Weekday"),
                            "hour": cal.get("Hour"),
                            "minute": cal.get("Minute"),
                        }
                    pargs = parsed_plist.get("ProgramArguments")
                    if isinstance(pargs, list) and "--root" in pargs:
                        ridx = pargs.index("--root")
                        if ridx + 1 < len(pargs):
                            configured_root = str(pargs[ridx + 1])
                except (OSError, plistlib.InvalidFileException, ValueError):
                    pass

            payload = {
                "status": "ok",
                "action": "status",
                "platform": "darwin",
                "read_only": True,
                "auto_update": False,
                "enabled": enabled,
                "label": LAUNCHD_UPDATES_LABEL,
                "plist_path": str(plist_path),
                "library_root": str(root),
                "configured_root": configured_root,
                "report_path": str(report_path),
                "report_exists": report_path.is_file(),
                "state_path": str(state_path),
                "schedule": sched_info,
                "last_update_check_at": last_at,
                "updates_check_due": updates_due,
            }

        if json_out:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            print(f"Weekly Update Check Schedule (macOS LaunchAgent — read-only, never runs update)")
            print(f"  Action:              {payload['action']}")
            print(f"  Enabled:             {payload['enabled']}")
            print(f"  Label:               {LAUNCHD_UPDATES_LABEL}")
            print(f"  Plist path:          {plist_path}")
            print(f"  Library root:        {root}")
            print(f"  Report output:       {report_path}")
            print(f"  Last check:          {last_at or 'never'}")
            print(f"  Updates check due:   {updates_due}")
            if action == "enable" and launchctl_note:
                print(f"  launchctl note:      {launchctl_note} (plist saved; load manually if needed)")
        return 0

    if plat.startswith("linux"):
        payload = {
            "status": "ok",
            "action": action,
            "platform": "linux",
            "read_only": True,
            "auto_update": False,
            "supported_auto_install": False,
            "library_root": str(root),
            "report_path": str(report_path),
            "report_exists": report_path.is_file(),
            "state_path": str(state_path),
            "schedule": {"weekday": weekday, "hour": hour, "minute": minute},
            "crontab_line": crontab_line,
            "last_update_check_at": last_at,
            "updates_check_due": updates_due,
        }
        if json_out:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            print("Weekly Update Check Schedule (Linux crontab — read-only, never runs update)")
            print(f"  Library root:        {root}")
            print(f"  Report output:       {report_path}")
            print(f"  Last check:          {last_at or 'never'}")
            print(f"  Updates check due:   {updates_due}")
            if action == "disable":
                print("  To disable, run `crontab -e` and remove the skillctl check-updates line.")
            else:
                print("  Add this line with `crontab -e`:")
                print(f"    {crontab_line}")
        return 0

    payload = {
        "status": "ok",
        "action": action,
        "platform": plat,
        "read_only": True,
        "auto_update": False,
        "supported_auto_install": False,
        "library_root": str(root),
        "report_path": str(report_path),
        "report_exists": report_path.is_file(),
        "state_path": str(state_path),
        "command": check_argv,
        "last_update_check_at": last_at,
        "updates_check_due": updates_due,
    }
    if json_out:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(f"Weekly Update Check Schedule ({plat} — read-only, never runs update)")
        print(f"  Library root:        {root}")
        print(f"  Report output:       {report_path}")
        print(f"  Last check:          {last_at or 'never'}")
        print(f"  Updates check due:   {updates_due}")
        print("  Read-only command to schedule:")
        print("    " + " ".join(shlex.quote(a) for a in check_argv))
    return 0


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

    report = {
        "status": status,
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


# ---------------------------------------------------------------------------
# Library Initialization & Safe Native-Directory Migration
# ---------------------------------------------------------------------------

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


def _rewrite_frontmatter_name(skill_md_text: str, new_name: str) -> str:
    """Rewrite only the YAML frontmatter 'name:' field to new_name and validate the result."""
    clean = skill_md_text.lstrip("\ufeff").replace("\r\n", "\n")
    m = re.match(r"^(---[ \t]*\n)(.*?)(\n---[ \t]*(?:\n|$))(.*)$", clean, re.S)
    if not m:
        raise ValueError("Cannot rewrite frontmatter name: missing YAML frontmatter")
    open_delim, fm_body, close_delim, rest = m.groups()
    updated_fm, count = re.subn(
        r"^name:[ \t]*.*$",
        f"name: {new_name}",
        fm_body,
        count=1,
        flags=re.M,
    )
    if count == 0:
        updated_fm = f"name: {new_name}\n{fm_body}"
    updated = f"{open_delim}{updated_fm}{close_delim}{rest}"
    ok, parsed = parse_frontmatter(updated)
    if not ok or parsed.get("name", "").strip() != new_name:
        raise ValueError(f"Failed verifying rewritten frontmatter name '{new_name}'")
    return updated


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


# ---------------------------------------------------------------------------
# Automatic MCP Agent Client Configuration (`skillctl connect`)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class MCPClientSpec:
    client_id: str
    display_name: str
    rel_config_path: str
    fmt: str  # "json" | "toml"
    detect_dirs: tuple[str, ...] = ()
    detect_files: tuple[str, ...] = ()


MCP_CLIENT_SPECS: tuple[MCPClientSpec, ...] = (
    MCPClientSpec(
        client_id="claude",
        display_name="Claude Code",
        rel_config_path=".claude.json",
        fmt="json",
        detect_dirs=(".claude",),
        detect_files=(".claude.json",),
    ),
    MCPClientSpec(
        client_id="codex",
        display_name="Codex",
        rel_config_path=".codex/config.toml",
        fmt="toml",
        detect_dirs=(".codex",),
        detect_files=(".codex/config.toml",),
    ),
    MCPClientSpec(
        client_id="cursor",
        display_name="Cursor",
        rel_config_path=".cursor/mcp.json",
        fmt="json",
        detect_dirs=(".cursor",),
        detect_files=(".cursor/mcp.json",),
    ),
    MCPClientSpec(
        client_id="gemini",
        display_name="Gemini CLI",
        rel_config_path=".gemini/settings.json",
        fmt="json",
        # Do NOT detect solely on ~/.gemini because Antigravity lives under ~/.gemini/antigravity.
        detect_dirs=(),
        detect_files=(
            ".gemini/settings.json",
            ".gemini/oauth_creds.json",
            ".gemini/google_accounts.json",
            ".gemini/installation_id",
        ),
    ),
    MCPClientSpec(
        client_id="antigravity",
        display_name="Antigravity",
        rel_config_path=".gemini/antigravity/mcp_config.json",
        fmt="json",
        detect_dirs=(".gemini/antigravity",),
        detect_files=(".gemini/antigravity/mcp_config.json",),
    ),
)

MCP_CLIENT_BY_ID: dict[str, MCPClientSpec] = {spec.client_id: spec for spec in MCP_CLIENT_SPECS}


def detect_mcp_client_installed(spec: MCPClientSpec, home: Path | None = None) -> bool:
    """Return True if the given MCP client is actually installed for the current user."""
    base = (home or Path.home()).expanduser()
    for rel_file in spec.detect_files:
        if (base / rel_file).is_file():
            return True
    for rel_dir in spec.detect_dirs:
        if (base / rel_dir).is_dir():
            return True
    return False


def resolve_skillrouter_binary(explicit_binary: str | None = None, home: Path | None = None) -> Path:
    """Resolve the absolute path to the skillrouter binary without placeholders."""
    if explicit_binary:
        return Path(explicit_binary).expanduser().resolve()
    base = (home or Path.home()).expanduser()
    bin_name = "skillrouter.exe" if os.name == "nt" else "skillrouter"
    default_local = base / ".local" / "bin" / bin_name
    if default_local.is_file():
        return default_local.resolve()
    which_found = shutil.which("skillrouter")
    if which_found:
        return Path(which_found).expanduser().resolve()
    return default_local.resolve()


def _plan_json_mcp_update(
    raw_text: str | None,
    server_name: str,
    binary_str: str,
    root_str: str,
    *,
    auto_ingest: bool = False,
) -> tuple[str, str]:
    """Safely plan an update to a JSON MCP config file while preserving all existing settings."""
    desired_args = ["--skills-dir", root_str]
    if auto_ingest:
        desired_args.append("--auto-ingest")
    if raw_text is None:
        data: dict[str, Any] = {
            "mcpServers": {
                server_name: {
                    "command": binary_str,
                    "args": desired_args,
                }
            }
        }
        return "create", json.dumps(data, indent=2, ensure_ascii=False) + "\n"

    stripped = raw_text.strip()
    if not stripped:
        data = {}
    else:
        try:
            loaded = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON syntax: {exc}") from exc
        if not isinstance(loaded, dict):
            raise ValueError("Expected top-level JSON object")
        data = loaded

    mcp_servers = data.get("mcpServers")
    if mcp_servers is None:
        mcp_servers = {}
        data["mcpServers"] = mcp_servers
    elif not isinstance(mcp_servers, dict):
        raise ValueError("Expected 'mcpServers' to be a JSON object")

    existing_entry = mcp_servers.get(server_name)
    if isinstance(existing_entry, dict):
        if existing_entry.get("command") == binary_str and existing_entry.get("args") == desired_args:
            return "unchanged", raw_text
        updated_entry = dict(existing_entry)
        updated_entry["command"] = binary_str
        updated_entry["args"] = desired_args
        mcp_servers[server_name] = updated_entry
        action = "update"
    elif existing_entry is not None:
        mcp_servers[server_name] = {
            "command": binary_str,
            "args": desired_args,
        }
        action = "update"
    else:
        mcp_servers[server_name] = {
            "command": binary_str,
            "args": desired_args,
        }
        action = "add"

    return action, json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def _toml_quote_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _toml_format_key(segment: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_-]+", segment):
        return segment
    return _toml_quote_str(segment)


def _toml_format_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, str):
        return _toml_quote_str(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_format_value(item) for item in value) + "]"
    if isinstance(value, dict):
        parts = [f"{_toml_format_key(str(k))} = {_toml_format_value(v)}" for k, v in value.items()]
        return "{ " + ", ".join(parts) + " }"
    return _toml_quote_str(str(value))


def _toml_strip_comment(line: str) -> str:
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_double:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
        elif in_single:
            if ch == "'":
                in_single = False
        else:
            if ch == '"':
                in_double = True
            elif ch == "'":
                in_single = True
            elif ch == "#":
                return line[:idx]
    return line


def _parse_toml_dotted_keys(raw: str) -> list[str] | None:
    s = raw.strip()
    if not s:
        return None
    keys: list[str] = []
    i = 0
    n = len(s)
    while i < n:
        while i < n and s[i] in " \t":
            i += 1
        if i >= n:
            return None
        ch = s[i]
        if ch == '"':
            i += 1
            buf: list[str] = []
            escaped = False
            closed = False
            while i < n:
                c = s[i]
                i += 1
                if escaped:
                    esc_map = {'"': '"', "\\": "\\", "n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f"}
                    buf.append(esc_map.get(c, c))
                    escaped = False
                elif c == "\\":
                    escaped = True
                elif c == '"':
                    closed = True
                    break
                else:
                    buf.append(c)
            if not closed:
                return None
            keys.append("".join(buf))
        elif ch == "'":
            i += 1
            start = i
            while i < n and s[i] != "'":
                i += 1
            if i >= n:
                return None
            keys.append(s[start:i])
            i += 1
        else:
            start = i
            while i < n and re.match(r"[A-Za-z0-9_-]", s[i]):
                i += 1
            if i == start:
                return None
            keys.append(s[start:i])
        while i < n and s[i] in " \t":
            i += 1
        if i < n:
            if s[i] != ".":
                return None
            i += 1
            if i >= n:
                return None
    return keys if keys else None


def _parse_toml_header_line(line: str) -> tuple[str, list[str]] | None:
    stripped = _toml_strip_comment(line).strip()
    if not stripped.startswith("["):
        return None
    if stripped.startswith("[[") and stripped.endswith("]]"):
        keys = _parse_toml_dotted_keys(stripped[2:-2])
        return ("array", keys) if keys else None
    if stripped.endswith("]"):
        keys = _parse_toml_dotted_keys(stripped[1:-1])
        return ("table", keys) if keys else None
    return None


def _scan_toml_multiline_state(line: str, active_delim: str | None) -> str | None:
    i = 0
    n = len(line)
    in_single = False
    in_double = False
    escaped = False
    while i < n:
        if active_delim == '"""':
            ch = line[i]
            if escaped:
                escaped = False
                i += 1
                continue
            if ch == "\\":
                escaped = True
                i += 1
                continue
            if line.startswith('"""', i):
                # Consume up to 5 consecutive quotes (TOML allows 1-2 quotes right before closing """)
                end = i + 3
                while end < n and line[end] == '"' and end - i < 5:
                    end += 1
                active_delim = None
                i = end
                continue
            i += 1
            continue
        if active_delim == "'''":
            if line.startswith("'''", i):
                end = i + 3
                while end < n and line[end] == "'" and end - i < 5:
                    end += 1
                active_delim = None
                i = end
                continue
            i += 1
            continue

        ch = line[i]
        if in_double:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
            i += 1
            continue
        if in_single:
            if ch == "'":
                in_single = False
            i += 1
            continue

        if ch == "#":
            break
        if line.startswith('"""', i):
            active_delim = '"""'
            i += 3
            continue
        if line.startswith("'''", i):
            active_delim = "'''"
            i += 3
            continue
        if ch == '"':
            in_double = True
        elif ch == "'":
            in_single = True
        i += 1
    return active_delim


def _find_toml_equals_pos(line: str) -> int:
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_double:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
        elif in_single:
            if ch == "'":
                in_single = False
        else:
            if ch == '"':
                in_double = True
            elif ch == "'":
                in_single = True
            elif ch == "#":
                return -1
            elif ch == "=":
                return idx
    return -1


def _scan_toml_value_balance(
    text: str,
    bracket_depth: int,
    brace_depth: int,
    ml_delim: str | None,
) -> tuple[int, int, str | None]:
    i = 0
    n = len(text)
    in_single = False
    in_double = False
    escaped = False
    while i < n:
        if ml_delim == '"""':
            ch = text[i]
            if escaped:
                escaped = False
                i += 1
                continue
            if ch == "\\":
                escaped = True
                i += 1
                continue
            if text.startswith('"""', i):
                end = i + 3
                while end < n and text[end] == '"' and end - i < 5:
                    end += 1
                ml_delim = None
                i = end
                continue
            i += 1
            continue
        if ml_delim == "'''":
            if text.startswith("'''", i):
                end = i + 3
                while end < n and text[end] == "'" and end - i < 5:
                    end += 1
                ml_delim = None
                i = end
                continue
            i += 1
            continue

        ch = text[i]
        if in_double:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
            i += 1
            continue
        if in_single:
            if ch == "'":
                in_single = False
            i += 1
            continue

        if ch == "#":
            break
        if text.startswith('"""', i):
            ml_delim = '"""'
            i += 3
            continue
        if text.startswith("'''", i):
            ml_delim = "'''"
            i += 3
            continue
        if ch == '"':
            in_double = True
        elif ch == "'":
            in_single = True
        elif ch == "[":
            bracket_depth += 1
        elif ch == "]":
            bracket_depth = max(0, bracket_depth - 1)
        elif ch == "{":
            brace_depth += 1
        elif ch == "}":
            brace_depth = max(0, brace_depth - 1)
        i += 1
    return bracket_depth, brace_depth, ml_delim


def _parse_toml_section_statements(body_lines: list[str]) -> list[tuple[list[str], int, int]]:
    """Return list of (key_parts, start_idx, end_idx_inclusive) for assignments inside one TOML section."""
    stmts: list[tuple[list[str], int, int]] = []
    i = 0
    n = len(body_lines)
    while i < n:
        line = body_lines[i]
        eq_pos = _find_toml_equals_pos(line)
        if eq_pos < 0:
            i += 1
            continue
        key_parts = _parse_toml_dotted_keys(line[:eq_pos])
        if not key_parts:
            i += 1
            continue
        start_idx = i
        bracket_depth, brace_depth, ml_delim = _scan_toml_value_balance(line[eq_pos + 1 :], 0, 0, None)
        while (bracket_depth > 0 or brace_depth > 0 or ml_delim is not None) and i + 1 < n:
            i += 1
            bracket_depth, brace_depth, ml_delim = _scan_toml_value_balance(
                body_lines[i], bracket_depth, brace_depth, ml_delim
            )
        stmts.append((key_parts, start_idx, i))
        i += 1
    return stmts


def _replace_or_insert_toml_keys(
    body_lines: list[str],
    key_prefix: list[str],
    cmd_line: str,
    args_line: str,
) -> list[str]:
    stmts = _parse_toml_section_statements(body_lines)
    cmd_key = key_prefix + ["command"]
    args_key = key_prefix + ["args"]

    replacements: dict[int, tuple[int, list[str]]] = {}
    found_cmd = False
    found_args = False
    for key_parts, s_idx, e_idx in stmts:
        if key_parts == cmd_key:
            replacements[s_idx] = (e_idx, [] if found_cmd else [cmd_line])
            found_cmd = True
        elif key_parts == args_key:
            replacements[s_idx] = (e_idx, [] if found_args else [args_line])
            found_args = True

    updated: list[str] = []
    i = 0
    while i < len(body_lines):
        if i in replacements:
            e_idx, new_chunk = replacements[i]
            updated.extend(new_chunk)
            i = e_idx + 1
        else:
            updated.append(body_lines[i])
            i += 1

    # Insert any missing command/args before trailing blank lines of the section
    missing: list[str] = []
    if not found_cmd:
        missing.append(cmd_line)
    if not found_args:
        missing.append(args_line)
    if missing:
        insert_at = len(updated)
        while insert_at > 0 and updated[insert_at - 1].strip() == "":
            insert_at -= 1
        updated[insert_at:insert_at] = missing
    return updated


def _plan_toml_mcp_update(
    raw_text: str | None,
    server_name: str,
    binary_str: str,
    root_str: str,
    *,
    auto_ingest: bool = False,
) -> tuple[str, str]:
    """Safely plan an update to Codex's TOML config while preserving comments and other tables."""
    desired_args = ["--skills-dir", root_str]
    if auto_ingest:
        desired_args.append("--auto-ingest")
    key_fmt = _toml_format_key(server_name)
    header_line = f"[mcp_servers.{key_fmt}]"
    cmd_line = f"command = {_toml_quote_str(binary_str)}"
    args_line = f"args = [{', '.join(_toml_quote_str(a) for a in desired_args)}]"

    if raw_text is None:
        return "create", f"{header_line}\n{cmd_line}\n{args_line}\n"
    if not raw_text.strip():
        return "add", f"{header_line}\n{cmd_line}\n{args_line}\n"

    existing_parsed: dict[str, Any] | None = None
    if tomllib is not None:
        try:
            existing_parsed = tomllib.loads(raw_text)
        except Exception as exc:
            raise ValueError(f"Invalid TOML syntax: {exc}") from exc
        existing_mcps = existing_parsed.get("mcp_servers")
        if isinstance(existing_mcps, dict):
            existing_srv = existing_mcps.get(server_name)
            if isinstance(existing_srv, dict):
                if (
                    existing_srv.get("command") == binary_str
                    and existing_srv.get("args") == desired_args
                ):
                    return "unchanged", raw_text

    clean = raw_text.replace("\r\n", "\n")
    lines = clean.split("\n")
    if lines and lines[-1] == "":
        lines.pop()

    # Locate all table sections safely (ignoring bracket lines inside multiline strings)
    headers: list[tuple[int, str, list[str]]] = []
    ml_delim: str | None = None
    for idx, line in enumerate(lines):
        if ml_delim is None:
            parsed_hdr = _parse_toml_header_line(line)
            if parsed_hdr is not None:
                headers.append((idx, parsed_hdr[0], parsed_hdr[1]))
                continue
        ml_delim = _scan_toml_multiline_state(line, ml_delim)

    sections: list[tuple[str, list[str], int, int]] = []
    first_hdr = headers[0][0] if headers else len(lines)
    sections.append(("root", [], -1, first_hdr))
    for h_i, (line_idx, kind, key_path) in enumerate(headers):
        end_idx = headers[h_i + 1][0] if h_i + 1 < len(headers) else len(lines)
        sections.append((kind, key_path, line_idx, end_idx))

    target_section = next(
        (sec for sec in sections if sec[0] == "table" and sec[1] == ["mcp_servers", server_name]),
        None,
    )

    action = "add"
    new_lines: list[str]
    if target_section is not None:
        _kind, _kp, hdr_idx, end_idx = target_section
        body = lines[hdr_idx + 1 : end_idx]
        updated_body = _replace_or_insert_toml_keys(body, [], cmd_line, args_line)
        new_lines = lines[: hdr_idx + 1] + updated_body + lines[end_idx:]
        action = "update"
    else:
        # Check for inline table or dotted keys inside [mcp_servers] or root section
        handled_inline = False
        new_lines = list(lines)
        for sec_kind, sec_path, hdr_idx, end_idx in sections:
            if sec_kind == "table" and sec_path == ["mcp_servers"]:
                prefix = [server_name]
                body_start = hdr_idx + 1
            elif sec_kind == "root":
                prefix = ["mcp_servers", server_name]
                body_start = 0
            else:
                continue

            body = lines[body_start:end_idx]
            stmts = _parse_toml_section_statements(body)
            inline_stmt = next((st for st in stmts if st[0] == prefix), None)
            dotted_stmts = [st for st in stmts if st[0] in (prefix + ["command"], prefix + ["args"])]
            if inline_stmt is not None:
                _, s_idx, e_idx = inline_stmt
                # Replace inline table with canonical [mcp_servers.<name>] table while preserving extra keys
                extra_lines: list[str] = []
                if isinstance(existing_parsed, dict):
                    existing_srv = (existing_parsed.get("mcp_servers") or {}).get(server_name)
                    if isinstance(existing_srv, dict):
                        for k, v in existing_srv.items():
                            if k not in {"command", "args"} and not isinstance(v, dict):
                                extra_lines.append(f"{_toml_format_key(str(k))} = {_toml_format_value(v)}")
                trimmed_body = body[:s_idx] + body[e_idx + 1 :]
                rebuilt = lines[:body_start] + trimmed_body + lines[end_idx:]
                while rebuilt and rebuilt[-1].strip() == "":
                    rebuilt.pop()
                if rebuilt:
                    rebuilt.append("")
                rebuilt.extend([header_line, cmd_line, args_line, *extra_lines])
                new_lines = rebuilt
                action = "update"
                handled_inline = True
                break
            if dotted_stmts:
                dotted_prefix_str = ".".join(_toml_format_key(p) for p in prefix)
                dotted_cmd = f"{dotted_prefix_str}.command = {_toml_quote_str(binary_str)}"
                dotted_args = f"{dotted_prefix_str}.args = [{', '.join(_toml_quote_str(a) for a in desired_args)}]"
                updated_body = _replace_or_insert_toml_keys(body, prefix, dotted_cmd, dotted_args)
                new_lines = lines[:body_start] + updated_body + lines[end_idx:]
                action = "update"
                handled_inline = True
                break

        if not handled_inline:
            rebuilt = list(lines)
            while rebuilt and rebuilt[-1].strip() == "":
                rebuilt.pop()
            if rebuilt:
                rebuilt.append("")
            rebuilt.extend([header_line, cmd_line, args_line])
            new_lines = rebuilt
            action = "add"

    new_text = "\n".join(new_lines).rstrip("\n") + "\n"
    if new_text == clean and raw_text.endswith("\n"):
        return "unchanged", raw_text

    if tomllib is not None:
        try:
            verified = tomllib.loads(new_text)
        except Exception as exc:
            raise ValueError(f"Generated invalid TOML (aborted safely): {exc}") from exc
        srv = (verified.get("mcp_servers") or {}).get(server_name)
        if not isinstance(srv, dict) or srv.get("command") != binary_str or srv.get("args") != desired_args:
            raise ValueError("Post-update TOML verification failed (aborted safely)")

    return action, new_text


def _print_connect_report(report: dict[str, Any]) -> None:
    mode_label = "DRY-RUN" if report["mode"] == "dry-run" else "APPLIED"
    print(f"SkillRouter Connect [{mode_label}]")
    print(f"  Client selector:   {report['client_selector']}")
    print(f"  Server name:       {report['server_name']}")
    auto_ingest_label = "enabled (--auto-ingest)" if report.get("auto_ingest") else "disabled (default)"
    print(f"  Auto-ingest:       {auto_ingest_label}")
    bin_note = "" if report["binary_exists"] else " [warning: binary not found yet]"
    lib_note = "" if report["library_exists"] else " [warning: directory not found yet]"
    print(f"  SkillRouter bin:   {report['binary']}{bin_note}")
    print(f"  SkillLibrary root: {report['library_root']}{lib_note}")

    targets = report["targets"]
    if not targets:
        print("  Detected clients:  none found")
        print("  Hint: pass --client claude|codex|cursor|gemini|antigravity to configure a specific client.")
        return

    print(f"  Target clients ({len(targets)}):")
    for item in targets:
        action = item["action"]
        if report["mode"] == "dry-run":
            verb_map = {
                "create": "would create",
                "add": "would add",
                "update": "would update",
                "unchanged": "already configured",
                "error": "error",
            }
        else:
            verb_map = {
                "create": "created",
                "add": "added",
                "update": "updated",
                "unchanged": "already configured",
                "error": "error",
            }
        verb = verb_map.get(action, action)
        print(f"    - {item['display_name']} ({item['client']}): {verb} -> {item['config_path']}")
        if item.get("backup_path"):
            print(f"        backup: {item['backup_path']}")
        if item.get("error"):
            print(f"        error:  {item['error']}")

    if report["skipped_clients"]:
        print(f"  Not detected (skipped): {', '.join(report['skipped_clients'])}")

    if report["mode"] == "dry-run":
        print("  Dry-run complete: 0 files modified. Re-run with --apply to execute.")


def cmd_connect(args: argparse.Namespace) -> int:
    home = Path.home()
    is_apply = bool(args.apply)
    client_selector = args.client
    server_name = args.server_name
    auto_ingest = bool(getattr(args, "auto_ingest", False))
    library_root = Path(args.connect_root or args.library or args.root).expanduser().resolve()
    binary_path = resolve_skillrouter_binary(args.binary, home=home)

    binary_str = str(binary_path)
    root_str = str(library_root)
    for label, val in (("binary", binary_str), ("root", root_str)):
        if "/ABSOLUTE/PATH/TO/" in val:
            print(f"error: refusing placeholder path for --{label}: {val}", file=sys.stderr)
            return 1

    selected_specs: list[MCPClientSpec] = []
    skipped_clients: list[str] = []
    if client_selector == "auto":
        for spec in MCP_CLIENT_SPECS:
            if detect_mcp_client_installed(spec, home=home):
                selected_specs.append(spec)
            else:
                skipped_clients.append(spec.client_id)
    else:
        selected_specs.append(MCP_CLIENT_BY_ID[client_selector])

    targets_report: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []

    for spec in selected_specs:
        cfg_path = home / spec.rel_config_path
        detected = detect_mcp_client_installed(spec, home=home)
        existed = cfg_path.is_file()
        entry_report: dict[str, Any] = {
            "client": spec.client_id,
            "display_name": spec.display_name,
            "format": spec.fmt,
            "config_path": str(cfg_path),
            "detected": detected,
            "existed": existed,
            "action": "error",
            "backup_path": None,
            "error": None,
        }

        try:
            if cfg_path.is_symlink() and not cfg_path.exists():
                raise ValueError(f"Dangling symlink at {cfg_path}")
            if cfg_path.exists() and not cfg_path.is_file():
                raise ValueError(f"Expected file but found directory/special entry at {cfg_path}")

            raw_text = cfg_path.read_text(encoding="utf-8") if existed else None
            if spec.fmt == "json":
                action, new_text = _plan_json_mcp_update(
                    raw_text, server_name, binary_str, root_str, auto_ingest=auto_ingest
                )
            elif spec.fmt == "toml":
                action, new_text = _plan_toml_mcp_update(
                    raw_text, server_name, binary_str, root_str, auto_ingest=auto_ingest
                )
            else:
                raise ValueError(f"Unsupported config format: {spec.fmt}")

            entry_report["action"] = action

            if is_apply and action in {"create", "add", "update"}:
                write_target = cfg_path.resolve() if cfg_path.is_symlink() else cfg_path
                if existed:
                    bak = backup_external_config(write_target)
                    if bak is None or not bak.is_file():
                        raise RuntimeError(f"Mandatory backup failed before modifying {cfg_path}")
                    entry_report["backup_path"] = str(bak)
                atomic_write_text(write_target, new_text)
        except Exception as exc:
            err_msg = str(exc)
            entry_report["action"] = "error"
            entry_report["error"] = err_msg
            errors.append({"client": spec.client_id, "config_path": str(cfg_path), "error": err_msg})

        targets_report.append(entry_report)

    report = {
        "mode": "apply" if is_apply else "dry-run",
        "client_selector": client_selector,
        "server_name": server_name,
        "auto_ingest": auto_ingest,
        "binary": binary_str,
        "binary_exists": binary_path.is_file(),
        "library_root": root_str,
        "library_exists": library_root.is_dir(),
        "targets": targets_report,
        "skipped_clients": skipped_clients,
        "errors": errors,
    }

    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        _print_connect_report(report)

    return 1 if errors else 0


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


# ---------------------------------------------------------------------------
# Argument Parser
# ---------------------------------------------------------------------------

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


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
