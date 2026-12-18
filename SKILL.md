---
name: install-skillrouter
description: Install and configure SkillRouter MCP server and a centralized SkillLibrary safely without requiring Go. Use when asked to set up SkillRouter, install the prebuilt binary and skillctl via install.sh, migrate scattered native agent skills into one central library, auto-connect agent MCP configs with automatic backups via skillctl connect, and verify health with skillctl doctor --strict.
---

# SkillRouter Automated Setup & Safe Migration

Follow this exact sequence whenever a user asks you to install SkillRouter from this repository.

## Safety Rules (Non-Negotiable)

1. **Ask/check for an existing central skill library first.** Before creating `~/SkillLibrary`, always ask the user (and check `$SKILL_LIBRARY_ROOT`) whether they already maintain a centralized skills library elsewhere.
2. **Prefer prebuilt releases — do NOT require Go.** Always run `./install.sh` first so the user gets the prebuilt, SHA-256-verified static binary from GitHub Releases along with `~/.local/bin/skillctl` (`go build` is used automatically by `./install.sh` only as a fallback when no prebuilt release exists for the user's OS/arch).
3. **Never delete files blindly.** Always run `migrate --dry-run` first and present the full report to the user before running `--apply`.
4. **Never touch `.system` or built-in harness directories.** `skillctl migrate` excludes `.system`, `_system`, `builtin`, `builtins`, and dot-directories automatically; never bypass this.
5. **Never auto-resolve conflicts silently.** If two skills share the same name with different content, display them clearly and ask the user whether to skip (`--on-conflict skip`) or preserve both as disambiguated copies (`--on-conflict keep-both`).
6. **Preview and back up external agent configs before editing.** Prefer `skillctl connect --client auto --dry-run` first, wait for user approval, and then run `--apply` (which automatically calls `backup-config` before modifying any existing file). For any manual edit, run `skillctl backup-config <path>` first.
7. **Use real expanded paths only.** Never leave placeholder strings like `/ABSOLUTE/PATH/TO/...` in any config file.
8. **Review updates before applying.** When `health()` reports `updates_check_due: true` (or when asked), run the read-only `check_updates` MCP tool or `skillctl check-updates` first, present a concise summary of changes (commits, files, bounded `SKILL.md` diff, local conflicts, or missing history), and wait for the user to choose which skills to update before running `skillctl update <chosen-skills>`.

---

## Step 1: Ask/Check for an Existing Central Skill Library & Python Prerequisite

1. **Before creating `~/SkillLibrary`**, check whether `$SKILL_LIBRARY_ROOT` is already set and ask the user if they already have an existing central skills folder they want to reuse (for example, `~/SkillLibrary`, `~/skills`, or another custom path).
   - If the user already has a central library, set `SKILL_LIBRARY_ROOT` to that existing path.
   - Only create `$HOME/SkillLibrary` after confirming the user does not already have a central library (or prefers the default path).
2. Check Python (only **Python 3.10+** stdlib and `curl`/`tar` are required; **do not ask the user to install Go**):

```bash
python3 --version
export SKILL_LIBRARY_ROOT="${SKILL_LIBRARY_ROOT:-$HOME/SkillLibrary}"
```

---

## Step 2: Install `skillrouter` Binary & `skillctl` CLI (`./install.sh`)

Run `./install.sh` to auto-detect OS/architecture, download the latest prebuilt binary from `tqagxtqagx-sys/skillrouter` GitHub Releases, verify its SHA-256 checksum against `checksums.txt`, install `~/.local/bin/skillrouter` (falling back to local `go build` only when no prebuilt asset exists for `latest`), and install the matching `skillctl.py` bundled inside the same release archive to `~/.local/bin/skillctl` with executable permissions:

```bash
chmod +x ./install.sh
./install.sh
"$HOME/.local/bin/skillrouter" --version
"$HOME/.local/bin/skillctl" --help
```

*(If `$HOME/.local/bin` is not yet in `PATH`, invoke `"$HOME/.local/bin/skillctl"` or `python3 tools/skillctl.py` directly.)*

*(Windows PowerShell users without POSIX `sh` can download `skillrouter_windows_amd64.zip` and `checksums.txt` directly from `https://github.com/tqagxtqagx-sys/skillrouter/releases/latest`, verify with `Get-FileHash -Algorithm SHA256`, and extract `skillrouter.exe`.)*

---

## Step 3: Initialize (or Preserve) the Centralized SkillLibrary

Create any missing library metadata (`INVENTORY.md`, `ROUTING.md`, `skills.lock.json`, `.gitignore`) without overwriting existing skills or curated routing rules:

```bash
"$HOME/.local/bin/skillctl" init --library "$SKILL_LIBRARY_ROOT"
```

---

## Step 4: Preview Native Skills Migration (`--dry-run`)

Scan common native agent skill folders — including `~/.agents/skills`, `~/.codex/skills`, `~/.claude/skills`, `~/.gemini/skills`, `~/.gemini/antigravity/skills`, `~/.cursor/skills`, `~/.config/opencode/skills`, `~/.copilot/skills`, `~/.pi/agent/skills`, and `~/.windsurf/skills` — without modifying any file:

```bash
"$HOME/.local/bin/skillctl" --root "$SKILL_LIBRARY_ROOT" migrate --dry-run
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
"$HOME/.local/bin/skillctl" --root "$SKILL_LIBRARY_ROOT" migrate --apply --on-conflict skip

# Optional: add --on-conflict keep-both to preserve conflicting variants as extra copies
# Optional: add --prune-migrated to also archive (.tar.gz) & remove legacy copies of newly copied unique skills
```

Record and report the exact `.tar.gz` safety archive path printed by `skillctl` (stored under `~/.local/state/skillctl/archives/`).

---

## Step 6: Connect Installed AI Agents (`skillctl connect`)

`skillctl connect --client auto` detects only the agents actually installed on the user's machine across:
- **Claude Code:** `~/.claude.json`
- **Codex:** `~/.codex/config.toml`
- **Cursor:** `~/.cursor/mcp.json`
- **Gemini CLI:** `~/.gemini/settings.json`
- **Antigravity:** `~/.gemini/antigravity/mcp_config.json`

1. **Preview first with `--dry-run`** (modifies 0 files):

```bash
"$HOME/.local/bin/skillctl" connect --client auto --dry-run --root "$SKILL_LIBRARY_ROOT"
```

2. Show the user the exact detected agents and config paths from the dry-run report, and **wait for user approval** before applying.
3. **Apply after user approval** (automatically takes timestamped backups via `backup-config`, writes real expanded paths, and preserves all other settings):

```bash
"$HOME/.local/bin/skillctl" connect --client auto --apply --root "$SKILL_LIBRARY_ROOT"
```

*(Optional opt-in auto-ingest: ask the user if they want `skillrouter` to periodically sweep newly installed skills from all 10 native agent folders (`~/.agents/skills`, `~/.claude/skills`, `~/.codex/skills`, `~/.cursor/skills`, `~/.gemini/skills`, `~/.gemini/antigravity/skills`, `~/.config/opencode/skills`, `~/.copilot/skills`, `~/.pi/agent/skills`, `~/.windsurf/skills`) into `$SKILL_LIBRARY_ROOT` with `.tar.gz` backups while protecting `.system`, `find-skills`, symlinks, and conflicts. If they opt in, pass `--auto-ingest` to `skillctl connect`; re-running without `--auto-ingest` disables it cleanly. To target a single client explicitly, pass `--client claude|codex|cursor|gemini|antigravity`. For T3 Code or another custom harness, use its MCP server registration tool or take a backup with `skillctl backup-config <path>` before manual edits.)*

4. **(Ongoing skill installs via MCP):** Once connected, whenever the user asks to install or add a new skill (from GitHub repo, `/tree/...`, or `/blob/.../SKILL.md` URL, or a local folder), call the `skillrouter.install_skill` MCP tool directly to preview first (`dry_run` defaults to `true` to guard against prompt injection; pass `dry_run: false` only after explicit user confirmation, with `on_conflict: "skip"|"rename"`) so the skill is validated, stored in `$SKILL_LIBRARY_ROOT`, synced into metadata, and indexed immediately instead of being placed into native agent directories.

5. **(Optional bootstrap):** If the agent harness does not automatically surface MCP server instructions, install only the single tiny bootstrap skill `skills/find-skills` into the harness's native skills directory (for example `~/.gemini/antigravity/skills/find-skills` for Antigravity), or add this short routing rule to the user's global agent instructions (`AGENTS.md` / `CLAUDE.md` / `GEMINI.md`):

> Skip skill lookup for direct questions and simple tasks. When a specialized workflow is needed, call `skillrouter.search_skills` once with concise intent keywords in the user's language (English, Arabic, or domain terms), load at most one clearly matching skill via `read_skill`, and call `read_resource` only for exact referenced files. When explicitly asked to install a new skill, preview with `skillrouter.install_skill` (`dry_run` defaults to `true`) and pass `dry_run: false` only after user confirmation. When `health()` reports `updates_check_due: true`, notify the user and offer to run read-only `skillrouter.check_updates`.

---

## Step 7: Strict Verification (`skillctl doctor --strict` + MCP Smoke Check)

Verify the central library passes strict health checks and the installed `skillrouter` binary responds cleanly over MCP stdio (no Go installation required):

```bash
"$HOME/.local/bin/skillctl" --root "$SKILL_LIBRARY_ROOT" doctor --strict
"$HOME/.local/bin/skillctl" --root "$SKILL_LIBRARY_ROOT" sync-all --check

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
- Installed binary & CLI paths (`~/.local/bin/skillrouter`, `~/.local/bin/skillctl`), version, and SHA-256 verification status
- Centralized library path (`$SKILL_LIBRARY_ROOT`) and total indexed skills
- Migration summary (copied unique, archived+removed identical duplicates, conflicts skipped/saved, `.system` dirs untouched)
- Connected agents, config paths, and automatic timestamped backup paths
- Exact `.tar.gz` archive path (if any duplicates/pruned skills were archived)
- `skillctl doctor --strict` and live MCP `health()` status (`OK`)

---

## Ongoing Maintenance: Weekly Skill Update Check (Read-Only)

Use this recommended weekly workflow to track upstream updates for GitHub-installed skills recorded in `skills.lock.json` (including skills migrated with a legitimate `https://github.com/...` `.git` repository):

1. **Check due status & run the read-only update check** (`health()` reports `last_update_check_at` and `updates_check_due: true` once 7 days have passed or before the first check; call MCP `check_updates` directly or run the CLI — modifies 0 library files and executes no scripts inside skills):

```bash
"$HOME/.local/bin/skillctl" --root "$SKILL_LIBRARY_ROOT" check-updates [--json] [skills...]

# Optional: inspect or configure a read-only weekly report schedule (macOS LaunchAgent / Linux crontab; never runs update)
"$HOME/.local/bin/skillctl" --root "$SKILL_LIBRARY_ROOT" schedule-updates --status
```

2. **Present the summary to the user:** For every skill with changes inside its own `subpath`, summarize:
   - Skill name, `old_sha` -> `latest_sha`, commit count and commit message subjects
   - Changed files inside the skill's `subpath`
   - Bounded `SKILL.md` diff snippet (and highlight any missing pinned commit in history or local conflict warnings)
3. **Ask the user before updating:** Wait for the user to choose which skills to upgrade, then run:

```bash
"$HOME/.local/bin/skillctl" --root "$SKILL_LIBRARY_ROOT" update <chosen-skills>
```
