"""Automatic MCP client detection and JSON/TOML configuration updates."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    import tomllib
except ImportError:  # Python 3.10 fallback
    tomllib = None  # type: ignore[assignment]

from .state import (
    atomic_write_text,
    backup_external_config,
)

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
    win_local: Path | None = None
    if os.name == "nt" and home is None:
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app_data:
            win_local = Path(local_app_data) / "skillrouter" / "bin" / bin_name
            if win_local.is_file():
                return win_local.resolve()
    which_found = shutil.which("skillrouter")
    if which_found:
        return Path(which_found).expanduser().resolve()
    if win_local is not None:
        return win_local.resolve()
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
