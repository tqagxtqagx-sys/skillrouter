---
name: install-skillrouter
description: Install and configure SkillRouter MCP server and a centralized SkillLibrary safely. Use when asked to set up SkillRouter, migrate scattered native agent skills into one central library, reduce skill prompt token overhead, build the skillrouter binary, wire agent MCP configs with backup, and verify health with skillctl doctor --strict.
---

# SkillRouter Automated Setup & Safe Migration

Follow this exact sequence whenever a user asks you to install SkillRouter from this repository.

## Safety Rules (Non-Negotiable)

1. **Never delete files blindly.** Always run `migrate --dry-run` first and present the full report to the user before running `--apply`.
2. **Never touch `.system` or built-in harness directories.** `skillctl migrate` excludes `.system`, `_system`, `builtin`, `builtins`, and dot-directories automatically; never bypass this.
3. **Never auto-resolve conflicts silently.** If two skills share the same name with different content, display them clearly and ask the user whether to skip (`--on-conflict skip`) or preserve both as disambiguated copies (`--on-conflict keep-both`).
4. **Always back up external agent config files before editing.** Use `skillctl backup-config <path>` before changing any MCP JSON/TOML configuration.
5. **Use dynamic paths only.** Default to `${SKILL_LIBRARY_ROOT:-$HOME/SkillLibrary}` unless the user specifies a custom path.

---

## Step 1: Check Prerequisites & Target Path

Verify Go (1.25+) and Python (3.10+) are installed, and confirm the target library path (default: `~/SkillLibrary`):

```bash
go version
python3 --version
export SKILL_LIBRARY_ROOT="${SKILL_LIBRARY_ROOT:-$HOME/SkillLibrary}"
```

If Go is missing, stop and ask the user to install Go 1.25+ before continuing.

---

## Step 2: Initialize the Centralized SkillLibrary

Create the clean library structure (`INVENTORY.md`, `ROUTING.md`, `skills.lock.json`, `.gitignore`) without overwriting existing skills or curated routing rules:

```bash
python3 tools/skillctl.py init --library "$SKILL_LIBRARY_ROOT"
```

---

## Step 3: Preview Native Skills Migration (`--dry-run`)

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

**Wait for explicit user confirmation before executing Step 4.**

---

## Step 4: Apply Migration (`--apply`)

Run the approved migration command:

```bash
# Safe default: copies unique skills, archives (.tar.gz) & removes identical duplicates, skips conflicts
python3 tools/skillctl.py --root "$SKILL_LIBRARY_ROOT" migrate --apply --on-conflict skip

# Optional: add --on-conflict keep-both to preserve conflicting variants as extra copies
# Optional: add --prune-migrated to also archive (.tar.gz) & remove legacy copies of newly copied unique skills
```

Record and report the exact `.tar.gz` safety archive path printed by `skillctl` (stored under `~/.local/state/skillctl/archives/`).

---

## Step 5: Build the `skillrouter` Binary & Install `skillctl`

Build the Go MCP server binary into `~/.local/bin/skillrouter` (and optionally link `skillctl`):

```bash
mkdir -p "$HOME/.local/bin"
go build -o "$HOME/.local/bin/skillrouter" ./cmd/skillrouter
"$HOME/.local/bin/skillrouter" --version
```

Optional convenience install for `skillctl`:

```bash
cp tools/skillctl.py "$HOME/.local/bin/skillctl"
chmod +x "$HOME/.local/bin/skillctl"
```

Ensure `$HOME/.local/bin` is on the user's `PATH`, or reference the absolute path `$HOME/.local/bin/skillrouter` in the MCP configuration.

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

## Step 7: Strict Verification (`skillctl doctor --strict` + Smoke Check)

Run strict health verification on the central library:

```bash
python3 tools/skillctl.py --root "$SKILL_LIBRARY_ROOT" doctor --strict
```

Also verify the compiled binary loads the library cleanly (using `benchmarks/run_eval.py` or a quick MCP `health` handshake, or verifying against `./examples`):

```bash
go test -race ./...
python3 -B -m unittest discover -s tools/tests -v
```

---

## Step 8: Final Report to the User

Report concisely:
- Centralized library path (`$SKILL_LIBRARY_ROOT`) and total indexed skills
- Compiled binary path (`~/.local/bin/skillrouter`) and version
- Migration summary (copied unique, archived+removed identical duplicates, conflicts skipped/saved, `.system` dirs untouched)
- Exact `.tar.gz` archive path and external MCP config backup path
- `skillctl doctor --strict` result (`OK`)
