"""YAML frontmatter parsing, SHA-256 hashing, library scanning, and link validation."""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path

from .constants import (
    IGNORE_DIRS,
    IGNORE_FILES,
    SkillRecord,
)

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
