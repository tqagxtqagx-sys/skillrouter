---
name: install-skillrouter
description: Install and configure SkillRouter MCP server and a centralized SkillLibrary safely without requiring Go. Use when asked to set up SkillRouter, install the prebuilt binary via install.sh, migrate scattered native agent skills into one central library, back up and wire agent MCP configs, and verify health with skillctl doctor --strict.
---

# SkillRouter Automated Setup & Safe Migration

Follow this exact sequence whenever a user asks you to install SkillRouter from this repository.

## Safety Rules (Non-Negotiable)

1. **Prefer prebuilt releases — do NOT require Go.** Always run `./install.sh` first so the user gets the prebuilt, SHA-256-verified static binary from GitHub Releases (`go build` is used automatically by `./install.sh` only as a fallback when no prebuilt release exists for the user's OS/arch).
2. **Never delete files blindly.** Always run `migrate --dry-run` first and present the full report to the user before running `--apply`.
3. **Never touch `.system` or built-in harness directories.** `skillctl migrate` excludes `.system`, `_system`, `builtin`, `builtins`, and dot-directories automatically; never bypass this.
4. **Never auto-resolve conflicts silently.** If two skills share the same name with different content, display them clearly and ask the user whether to skip (`--on-conflict skip`) or preserve both as disambiguated copies (`--on-conflict keep-both`).
5. **Always back up external agent config files before editing.** Run `skillctl backup-config <path>` before changing any MCP JSON/TOML configuration.
6. **Use dynamic paths only.** Default to `${SKILL_LIBRARY_ROOT:-$HOME/SkillLibrary}` unless the user specifies a custom path.

---

## Step 1: Check Python Prerequisite & Target Path

Only **Python 3.10+** (standard library only, no `pip install`) and `curl`/`tar` are required. **Do not ask the user to install Go.**

```bash
python3 --version
export SKILL_LIBRARY_ROOT="${SKILL_LIBRARY_ROOT:-$HOME/SkillLibrary}"
```

---

## Step 2: Install `skillrouter` Binary (Prebuilt GitHub Release + SHA-256 Check)

Run `./install.sh` to auto-detect OS/architecture, download the latest prebuilt binary from `tqagxtqagx-sys/skillrouter` GitHub Releases, verify its SHA-256 checksum against `checksums.txt`, and install it to `~/.local/bin/skillrouter` (falling back to local `go build` only if a prebuilt asset is unavailable):

```bash
chmod +x ./install.sh
./install.sh
"$HOME/.local/bin/skillrouter" --version
```

Optional convenience copy for `skillctl`:

```bash
mkdir -p "$HOME/.local/bin"
cp tools/skillctl.py "$HOME/.local/bin/skillctl"
chmod +x "$HOME/.local/bin/skillctl"
```

*(Windows PowerShell users without POSIX `sh` can download `skillrouter_windows_amd64.zip` and `checksums.txt` directly from `https://github.com/tqagxtqagx-sys/skillrouter/releases/latest`, verify with `Get-FileHash -Algorithm SHA256`, and extract `skillrouter.exe`.)*

---

## Step 3: Initialize the Centralized SkillLibrary

Create the clean library structure (`INVENTORY.md`, `ROUTING.md`, `skills.lock.json`, `.gitignore`) without overwriting existing skills or curated routing rules:

```bash
python3 tools/skillctl.py init --library "$SKILL_LIBRARY_ROOT"
```

---

## Step 4: Preview Native Skills Migration (`--dry-run`)

Scan common native agent skill folders (`~/.agents/skills`, `~/.codex/skills`, `~/.claude/skills`, `~/.gemini/skills`, `~/.cursor/skills`, `~/.config/opencode/skills`, `~/.copilot/skills`, `~/.pi/agent/skills`, `~/.windsurf/skills`) without modifying any file:

```bash
python3 tools/skillctl.py --root "$SKILL_LIBRARY_ROOT" migrate --dry-run
```

Show the user a concise summary of the dry-run output:
- **Unique skills** to copy into `$SKILL_LIBRARY_ROOT`
- **Identical duplicates** (same name & same SHA-256) to archive into a verified `.tar.gz` before removing from legacy folders
- **Conflicts** (same name, different content) that will **not** be deleted automatically
- **Protected `.system` directories** confirmed skipped

Ask the user to confirm:
1. Proceed with `migrate --apply`?
2. If conflicts exist: prefer `--on-conflict skip` (leave untouched) or `--on-conflict keep-both` (save extra disambiguated copy in library)?
3. Optionally pass `--prune-migrated` so originals of newly copied unique skills are also safely archived (`.tar.gz`) and removed from native folders to immediately eliminate recurring prompt context overhead?

**Wait for explicit user confirmation before executing Step 5.**

---

## Step 5: Apply Migration (`--apply`)

Run the user-approved migration command:

```bash
# Safe default: copies unique skills, archives (.tar.gz) & removes identical duplicates, skips conflicts
python3 tools/skillctl.py --root "$SKILL_LIBRARY_ROOT" migrate --apply --on-conflict skip

# Optional: add --on-conflict keep-both to preserve conflicting variants as extra copies
# Optional: add --prune-migrated to also archive (.tar.gz) & remove legacy copies of newly copied unique skills
```

Record and report the exact `.tar.gz` safety archive path printed by `skillctl` (stored under `~/.local/state/skillctl/archives/`).

---

## Step 6: Wire `skillrouter` into the Agent MCP Configuration (With Mandatory Backup)

1. Identify the user's active agent harness MCP configuration file (for example: Claude Code `~/.claude.json` or `.mcp.json`, Codex `~/.codex/config.toml`, Cursor `~/.cursor/mcp.json`, Gemini/Antigravity `~/.gemini/settings.json`, or T3 Code via its MCP server tool).
2. **Take a timestamped backup first** before making any edit:

```bash
python3 tools/skillctl.py backup-config /path/to/agent-mcp-config
```

3. Register `skillrouter` as a stdio MCP server pointing at `$SKILL_LIBRARY_ROOT`:

**JSON MCP config (Claude Code / Cursor / Gemini / generic MCP clients):**

```json
{
  "mcpServers": {
    "skillrouter": {
      "command": "/ABSOLUTE/PATH/TO/.local/bin/skillrouter",
      "args": [
        "--skills-dir",
        "/ABSOLUTE/PATH/TO/SkillLibrary"
      ]
    }
  }
}
```

**TOML MCP config (Codex `~/.codex/config.toml`):**

```toml
[mcp_servers.skillrouter]
command = "/ABSOLUTE/PATH/TO/.local/bin/skillrouter"
args = ["--skills-dir", "/ABSOLUTE/PATH/TO/SkillLibrary"]
```

*(Replace `/ABSOLUTE/PATH/TO/...` with the expanded `$HOME` paths on the user's machine.)*

4. **(Optional bootstrap):** If the agent harness does not automatically surface MCP server instructions, install only the single tiny bootstrap skill `skills/find-skills` into the harness's native skills directory, or add this short routing rule to the user's global agent instructions (`AGENTS.md` / `CLAUDE.md` / `GEMINI.md`):

> Skip skill lookup for direct questions and simple tasks. When a specialized workflow is needed, call `skillrouter.search_skills` once with concise intent keywords, load at most one clearly matching skill via `read_skill`, and call `read_resource` only for exact referenced files.

---

## Step 7: Strict Verification (`skillctl doctor --strict` + MCP Smoke Check)

Verify the central library passes strict health checks and the installed `skillrouter` binary responds cleanly over MCP stdio (no Go installation required):

```bash
python3 tools/skillctl.py --root "$SKILL_LIBRARY_ROOT" doctor --strict
python3 tools/skillctl.py --root "$SKILL_LIBRARY_ROOT" sync-all --check

python3 -B - "$HOME/.local/bin/skillrouter" "$SKILL_LIBRARY_ROOT" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, str(Path("benchmarks").resolve()))
from run_eval import MCPStdioClient

client = MCPStdioClient([sys.argv[1], "--skills-dir", sys.argv[2]])
try:
    health, ms = client.call_tool("health", {})
    assert health.get("status") in {"ok", "degraded"}, health
    print(f"MCP health={health['status']} indexed_skills={health['skills']} ({ms:.2f}ms)")
finally:
    client.close()
PY
```

---

## Step 8: Final Report to the User

Report concisely:
- Installed `skillrouter` binary path (`~/.local/bin/skillrouter`), version, and SHA-256 verification status
- Centralized library path (`$SKILL_LIBRARY_ROOT`) and total indexed skills
- Migration summary (copied unique, archived+removed identical duplicates, conflicts skipped/saved, `.system` dirs untouched)
- Exact `.tar.gz` archive path and external MCP config backup path
- `skillctl doctor --strict` and live MCP `health()` status (`OK`)
