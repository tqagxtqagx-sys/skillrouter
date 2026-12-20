# SkillRouter & `skillctl` Complete Guide

> Back to [README.md](../README.md) · Automated AI setup protocol: [skills/install-skillrouter/SKILL.md](../skills/install-skillrouter/SKILL.md)

This guide covers everything needed to operate, customize, verify, and troubleshoot **SkillRouter** (`skillrouter`, the Go MCP server) and **`skillctl`** (the Python 3.10+ stdlib lifecycle CLI).

## The Essence (TL;DR)

**What it is:** SkillRouter keeps your entire Agent Skill library in one folder (`~/SkillLibrary`) outside your agents' native skill folders, and serves your coding agent only the one skill a task needs, over MCP. A measured benchmark shows **~50% fewer tokens** (5,221 → 2,597) across a default workflow, with skills always delivered byte-for-byte — never summarized or compressed.

**Install (about a minute):** run `npx skills add tqagxtqagx-sys/skillrouter --skill install-skillrouter`, then ask your agent to set up SkillRouter. It downloads the pinned release, verifies SHA-256, asks your consent, previews pulling your existing skills into one library (originals untouched), connects your agents, and verifies with `skillctl doctor --strict`. Manual terminal and Windows (`install.ps1`) paths are in the [README](../README.md#install-in-about-a-minute).

**Daily use:** nothing to run. Your agent searches (`search_skills`), loads the exact skill (`read_skill`), and reads only needed reference lines (`read_resource`). Adding, listing, removing, and update-checking skills happen through the same 9 MCP tools or the `skillctl` CLI — always preview-first (`--dry-run` / `dry_run: true`), with backups before anything is deleted and a confirm token for removal.

**How it connects:** `skillctl connect --client auto` detects Claude Code, Codex, Cursor, Gemini CLI, and Antigravity, backs up their configs, and writes the MCP server entry (the local `skillrouter` binary + your library path). Restart the agent and the tools appear. Search is local, in-memory, sub-millisecond, with Arabic/Unicode support and zero external API calls by default.

**Safety rules that never change:** checksum-verified installs from pinned releases only, explicit consent before running installers, dry-run previews before pulls/connects/installs, off-tree backups before deletes, and your original skill folders are never modified by pulling.

Everything below is the full detail behind this summary.

---

## Contents

1. [The Essence (TL;DR)](#the-essence-tldr)
2. [Architecture and Progressive Disclosure](#architecture-and-progressive-disclosure)
3. [MCP Tools Reference](#mcp-tools-reference)
4. [skillctl CLI Reference](#skillctl-cli-reference)
5. [Safe Weekly Update Workflow](#safe-weekly-update-workflow)
6. [Optional Auto-Ingest Watcher](#optional-auto-ingest-watcher)
7. [Hybrid Semantic Search](#hybrid-semantic-search)
8. [Platform Support](#platform-support)
9. [Security Model](#security-model)
10. [Benchmarks and Testing](#benchmarks-and-testing)
11. [Troubleshooting](#troubleshooting)

---

## Architecture and Progressive Disclosure

### Why SkillRouter Exists

Standalone coding agents (**Claude Code, Codex, Cursor, Gemini CLI, Antigravity, OpenCode, Copilot, and Pi**) discover skills from harness-specific folders (`~/.claude/skills`, `~/.codex/skills`, `~/.cursor/skills`, etc.). When a library grows from a handful of skills to hundreds:

1. **Recurring prompt overhead:** Native skill directories inject every installed skill's metadata on every turn.
2. **Oversized skill dumps:** Loading full `SKILL.md` files alongside full subfile listings (`assets/`, `references/`, `scripts/`) wastes thousands of tokens before the task even starts.
3. **Fragmented copies across tools:** Maintaining separate skill folders per agent leads to drift, duplicates, and accidental overwrites.

### System Components

SkillRouter splits storage, retrieval, and lifecycle management cleanly:

```text
~/SkillLibrary/                   <-- Single central catalogue outside native agent discovery
├── api-design/SKILL.md           <-- Skill folders (personal or grouped under _plugins/)
├── code-review/SKILL.md
├── skills.lock.json              <-- Source provenance, commit SHAs, content SHA-256, >25MB pins
├── INVENTORY.md                  <-- Auto-synced catalogue inventory
├── ROUTING.md                    <-- Curated routing notes + auto-synced fenced block
└── .gitignore

~/.local/bin/skillrouter          <-- Static Go MCP stdio server (CGO_ENABLED=0, sub-ms BM25F)
~/.local/bin/skillctl             <-- Zero-dependency Python 3.10+ stdlib CLI

~/.local/state/skillctl/          <-- Off-tree safety storage (override via SKILLCTL_STATE_DIR)
├── backups/                      <-- Automatic pre-mutation snapshots (retains latest 20)
├── archives/                     <-- Verified .tar.gz archives before pruning legacy copies
├── external-configs/             <-- Timestamped backups of modified MCP client configs
├── update_check_state.json       <-- Timestamp of last read-only check-updates run (feeds health())
└── weekly-updates-report.json    <-- Optional weekly read-only report written by schedule-updates
```

### The Three-Step Progressive Disclosure Contract

SkillRouter exposes a tight retrieval contract so agents pay tokens only for what they actually use:

1. **Discover (`search_skills`):** Returns at most 3 by default (max 10) compact one-line summaries (≤160 Unicode runes each). Vague or off-topic queries trigger the abstention gate and return `[]`.
2. **Load instructions (`read_skill`):** Returns the chosen skill's lossless `SKILL.md` body, a 16-char `content_hash` (reusable via `if_none_match` so repeat reads return `not_modified: true` without resending the body), plus compact `resource_count` and `resource_dirs` when non-zero (e.g., `["references (2)"]`). Subfile paths and `assets/*` are omitted by default; optional `toc_only` and `section` parameters are available for huge multi-section skills (never enabled by default).
3. **Read slices (`read_resource`):** Reads a bounded line window (default 200 lines, hard cap 400 lines / 32 KiB per response) or paginates a resource directory (`path="."` or `"references/"`, default 30, cap 50).

SkillRouter also registers an MCP resource at `skillrouter://find-skills` containing concise discovery guidance. For harnesses that do not automatically surface MCP server instructions, you can optionally place the tiny bootstrap skill [`skills/find-skills/SKILL.md`](../skills/find-skills/SKILL.md) in the harness's native directory.

### Automatic Live Reload & Multi-Root Precedence

- **Zero-restart drift detection:** On every `search_skills`, `read_skill`, and `read_resource` call, `skillrouter` checks a lightweight directory `StatSignature` cached with a **2-second TTL** and deduplicated via `singleflight`. If a skill was added, edited, or removed on disk, the in-memory index reloads automatically without restarting the MCP client.
- **Multiple roots:** Repeat `--skills-dir` or set `SKILLROUTER_SKILLS_DIRS` (colon-separated `:` on macOS/Linux, semicolon-separated `;` on Windows). The **first root** wins on duplicate skill names and acts as the primary target directory for `install_skill` and `--auto-ingest`. Shadowed collisions are surfaced in `health()`.

### `skillrouter` Binary Flags & Environment Variables

| Flag | Environment Variable | Default | Purpose |
| --- | --- | --- | --- |
| `--skills-dir <dir>` (repeatable) | `SKILLROUTER_SKILLS_DIRS` | *(required)* | One or more Agent Skill root directories. |
| `--embedding-url <url>` | `SKILLROUTER_EMBEDDING_URL` | *(unset)* | OpenAI-compatible `/v1/embeddings` endpoint for hybrid mode. |
| `--embedding-model <model>` | `SKILLROUTER_EMBEDDING_MODEL` | *(unset)* | Embedding model name (must be paired with `--embedding-url`). |
| *(env only)* | `SKILLROUTER_EMBEDDING_API_KEY` | *(unset)* | Optional Bearer token sent to the embeddings endpoint (rejected over remote `http://`; `http://` allowed only for `localhost`, `127.0.0.1`, `[::1]`). |
| `--cache-dir <dir>` | `SKILLROUTER_CACHE_DIR` | OS user cache dir (`os.UserCacheDir()/skillrouter`) | Persistent cross-platform incremental embedding cache directory (`0700`/`0600` POSIX; current-user ACL Windows). |
| `--max-file-bytes <bytes>` | — | `1048576` (1 MiB) | Maximum `SKILL.md` size accepted during catalogue load. |
| `--auto-ingest` | — | `false` | Opt-in background watcher for native agent skill folders. |
| `--auto-ingest-interval <dur>` | — | `30s` | Polling interval when `--auto-ingest` is enabled. |
| `--version` | — | — | Print `skillrouter` version and exit. |
| *(env only)* | `SKILLROUTER_SKILLCTL` | *(auto-resolved)* | Explicit path to `skillctl` used by `install_skill` and `--auto-ingest`. |

---

## MCP Tools Reference

SkillRouter exposes **9 MCP tools** over stdio. All examples below use the sample skills bundled in [`examples/`](../examples/) (`api-design` and `code-review`).

### 1. `search_skills`

Search the indexed catalogue by task intent and return compact one-line candidates.

- **Arguments:**
  - `query` (`string`, required): Specific task intent and domain/tool keywords.
  - `limit` (`integer`, optional): Max candidates to return (default `3`, hard cap `10`).
- **Response fields:** `candidates` (`[{ name, description, score }]`), plus optional `stale` and `degraded_reason`.
- **Behavior:** Returns `[]` on vague/stopword-only or low-confidence off-topic queries. Candidate descriptions are compact single-line summaries (≤160 runes), while full descriptions remain indexed for ranking.

```json
// Request
{ "query": "design REST API cursor pagination and idempotency keys", "limit": 3 }

// Response
{
  "candidates": [
    {
      "name": "api-design",
      "description": "Design consistent HTTP REST APIs with resource naming, cursor pagination, idempotency keys, and structured error responses.",
      "score": 0.74
    }
  ]
}
```

### 2. `read_skill`

Load the lossless `SKILL.md` body for a single chosen skill without dumping its entire file tree.

- **Arguments:**
  - `name` (`string`, required): Exact skill name returned by `search_skills`.
  - `if_none_match` (`string`, optional): Prior `content_hash`; when unchanged, returns `not_modified: true` without re-sending `instructions` (or `toc`).
  - `toc_only` (`boolean`, optional, default `false`): Opt-in for huge skills only—returns Markdown heading TOC (`toc`, `total_lines`) instead of `instructions`.
  - `section` (`string`, optional): Opt-in for huge skills only—returns one verbatim Markdown heading section (with `start_line`, `end_line`, `total_lines`). Cannot be combined with `toc_only`.
  - `include_resources` (`boolean`, optional, default `false`): Include a bounded list of resource paths.
  - `resource_prefix` (`string`, optional): Filter listed resources by prefix (e.g., `"references/"` or `"assets/"`; automatically enables listing).
  - `resource_limit` (`integer`, optional): Max resource paths returned (default `30`, hard cap `50`).
- **Response fields:** `name`, `content_hash`, `instructions` (omitted when `not_modified` or `toc_only`), plus optional `not_modified`, `toc`, `section`, `start_line`, `end_line`, `total_lines`, `resource_count` (omitted when `0`), `resource_dirs`, `hidden_assets_count`, `resources`, `resources_truncated`, `stale`, `degraded_reason`.

```json
// Request (first load)
{ "name": "api-design" }

// Response
{
  "name": "api-design",
  "content_hash": "a8db827aff18917e",
  "instructions": "# REST API Design\n...",
  "resource_count": 1,
  "resource_dirs": ["references (1)"]
}

// Request (repeat load when unchanged)
{ "name": "api-design", "if_none_match": "a8db827aff18917e" }

// Response
{
  "name": "api-design",
  "content_hash": "a8db827aff18917e",
  "not_modified": true
}
```

### 3. `read_resource`

Read a bounded slice of a text resource file or paginate a resource directory inside a skill.

- **Arguments:**
  - `name` (`string`, required): Exact skill name.
  - `path` (`string`, required): Relative resource path (e.g., `"references/checklist.md"`), unique filename (e.g., `"checklist.md"`), or directory prefix (`"."`, `"references/"`).
  - `start_line` (`integer`, optional, default `1`): 1-based start line for file reads.
  - `end_line` (`integer`, optional): 1-based inclusive end line.
  - `max_lines` (`integer`, optional, default `200`, hard cap `400`): Max lines per call (also capped at `32 KiB` per MCP response).
  - `limit` (`integer`, optional, default `30`, hard cap `50`): Max directory entries when listing a directory.
  - `offset` (`integer`, optional, default `0`): 0-based pagination offset for directory listings.
- **Response fields (file mode):** `name`, `path`, `content`, `start_line`, `end_line`, `total_lines`, `truncated`, `next_line`.
- **Response fields (directory mode):** `name`, `path`, `entries`, `total_count`, `offset`, `truncated`.

```json
// Request (bounded file slice)
{ "name": "api-design", "path": "references/checklist.md", "start_line": 1, "max_lines": 50 }

// Request (paginated directory listing)
{ "name": "api-design", "path": "references/", "limit": 30, "offset": 0 }
```

### 4. `install_skill`

Pull or install a validated skill from GitHub, a local folder/`SKILL.md`, or native agent folders (`"agents"`) into your primary central SkillLibrary (`roots[0]`), initialize/sync `skills.lock.json` / `INVENTORY.md` / `ROUTING.md` (including on a brand-new empty folder), and reload the in-memory index immediately—without executing any scripts or modifying originals.

- **Arguments:**
  - `source` (`string`, required): Accepted formats:
    - HTTPS GitHub repo, tree, or blob URL: `https://github.com/owner/repo`, `https://github.com/owner/repo/tree/<branch>/<subpath>`, `https://github.com/owner/repo/blob/<branch>/<subpath>/SKILL.md`, or `https://github.com/owner/repo/blob/<branch>/<subpath>` (blob URLs are safely normalized to their skill directory subpath)
    - GitHub shorthand: `owner/repo`, `owner/repo@skill`, or `owner/repo/subpath`
    - Existing non-symlink local skill directory or local `SKILL.md` file path
    - `"agents"`: collect skills non-destructively from standard native agent folders (never modifies or deletes originals; skips `.system`, symlinks, and `find-skills`)
  - `name` (`string`, optional): Custom destination/frontmatter name for a single GitHub/local skill (alphanumeric start; only letters, digits, `.`, `_`, `-`).
  - `dry_run` (`boolean`, optional, default `true`): Preview and validate with 0 files modified, showing skill name(s), file list (`files`), and executable-script warnings (`executable_scripts`, `warning`). Pass `dry_run: false` explicitly only after user confirmation to copy files and reload the index.
  - `on_conflict` (`string`, optional, default `"skip"`): `"skip"` (preserve existing skill without overwriting) or `"rename"` (install alongside under a disambiguated name).
- **Response fields:** `status`, `dry_run`, `on_conflict` (when non-default or conflicts skipped), `library_root`, `installed` (`[{ name, original_name, folder, target_path, renamed, files, file_count, files_truncated, executable_scripts, warning }]`), `skipped`, `reloaded`, `total_skills`, `message`.
- **Limits & safety:** 2-minute execution timeout; `dry_run` defaults to `true` (safe preview first); rejects non-HTTPS URLs, SSH (`git@`), `ext::`, path traversal (`..`), symlinked `SKILL.md`, and symlinks escaping the skill directory.

```json
// Preview first (default: dry_run=true, 0 files modified; returns files & script warnings)
{ "source": "https://github.com/example-org/agent-skills/blob/main/examples/api-design/SKILL.md" }

// Apply after explicit user confirmation with conflict protection
{ "source": "https://github.com/example-org/agent-skills/blob/main/examples/api-design/SKILL.md", "dry_run": false, "on_conflict": "skip" }

// Or collect from native agent folders without modifying originals
{ "source": "agents" }
```

### 5. `check_updates`

Read-only inspection of upstream GitHub updates for skills recorded in `skills.lock.json` (invokes `skillctl --root <primary_root> check-updates --json` without modifying any library files). Also updates `$SKILLCTL_STATE_DIR/update_check_state.json`.

- **Arguments:**
  - `names` (`string[]`, optional): Specific GitHub-tracked skill names to check (omit to check all GitHub-tracked skills).
  - `include_up_to_date` (`boolean`, optional, default `false`): Include the full `up_to_date` skill array (omitted by default to save tokens; `up_to_date_count` is always returned, and any up-to-date skill with `local_conflict: true` is surfaced in `up_to_date_conflicts`).
- **Response fields:** `status`, `read_only`, `library_root`, `checked_at`, `checked_skills`, `checked_repos`, `updates_available`, `up_to_date_count`, plus non-zero/non-empty `repos_unchanged`, `repos_changed`, `local_conflicts_count`, `error_count`, `updates` (with commits, changed files, bounded `SKILL.md` diff snippet, and local conflict flags), `up_to_date` (when `include_up_to_date: true`), `up_to_date_conflicts` (when `include_up_to_date: false` and an up-to-date skill has local edits), and `errors`.
- **Annotations:** `readOnlyHint: true`, `idempotentHint: true`.

```json
// Request (default: hides up_to_date list; pass {"include_up_to_date": true} to include it)
{}
```

### 6. `health`

Inspect server status, indexed skill count, search mode, disk drift, shadowed collisions, invalid skills, and weekly update-check freshness.

- **Arguments:** none (`{}`).
- **Response fields:**
  - `status`: `"ok"` or `"degraded"` (degraded if `drift_error`, `semantic_error`, `invalid_count > 0`, or `shadowed` collisions exist).
  - `skills`, `roots`, `stale`, `search_mode` (`"lexical"` or `"hybrid"`), `embedding_backend`, `cache_hits` / `cache_misses` (when hybrid embeddings are enabled), `semantic_error`, `drift_error`, `shadowed`, `invalid_count`, `invalid_skills`.
  - `last_update_check_at`: ISO-8601 UTC timestamp from `$SKILLCTL_STATE_DIR/update_check_state.json` (omitted if never checked).
  - `updates_check_due`: `true` if 7+ days have elapsed since `last_update_check_at` or no check has been recorded yet.

### 7. `reindex`

Force an immediate full rescan of all configured `--skills-dir` roots and rebuild the in-memory lexical (and semantic, if enabled) index.

- **Arguments:** none (`{}`).
- **Response fields:** `status` (`"ok"`), `skills` (integer count), `mode` (`"lexical"` or `"hybrid"`), plus `cache_hits` and `cache_misses` when hybrid embeddings are enabled (unchanged skills load from disk cache with 0 API calls).

### 8. `list_skills`

Compact paginated listing of indexed skills with optional name-prefix and source filters (each description is hard-capped at `≤160` Unicode characters).

- **Arguments:**
  - `limit` (`integer`, optional): Max skills per page (default `30`, hard cap `100`).
  - `offset` (`integer`, optional, default `0`): 0-based pagination offset.
  - `prefix` (`string`, optional): Case-insensitive skill name prefix filter (e.g., `"api-"`).
  - `source` (`string`, optional): Filter by source type (`"github"`, `"local"`, `"migrated"`, `"plugin"`, `"personal"`) or repo/source substring.
- **Response fields:** `skills` (`[{ name, description, source }]`), `total`, plus optional `offset`, `truncated`, `next_offset`, `stale`, `degraded_reason`.
- **Annotations:** `readOnlyHint: true`, `idempotentHint: true`.

```json
// Request
{ "prefix": "api-", "limit": 30, "offset": 0 }
```

### 9. `remove_skill`

Two-step safe skill removal from the primary central SkillLibrary (`roots[0]`) with mandatory dry-run preview, per-target HMAC `confirm_token`, automatic off-tree backup snapshot before deletion, metadata sync, and instant index reload.

- **Arguments:**
  - `name` (`string`, required): Exact skill name to remove (rejects `.`, `..`, path separators, `.system`/`_system`/`builtin`, and `_plugins` root).
  - `dry_run` (`boolean`, optional, default `true`): Preview files to remove and return `confirm_token` with 0 files modified. Pass `dry_run: false` together with the returned `confirm_token` only after explicit user confirmation.
  - `confirm_token` (`string`, optional): Exact token returned by the `dry_run: true` preview (bound to library root, skill path, content hash, and `allow_plugin`; invalidated automatically if the skill changes on disk).
  - `allow_plugin` (`boolean`, optional, default `false`): Required to remove a skill inside `_plugins/`.
- **Response fields (preview):** `status` (`"dry-run"`), `dry_run`, `name`, `library_root`, `files`, `confirm_token`, `total_skills`, `message`.
- **Response fields (apply):** `status` (`"ok"`), `name`, `library_root`, `backup_path` (restore via `skillctl backups restore latest`), `reloaded`, `total_skills`, `stale_routing_ref`, `message`.
- **Annotations:** `destructiveHint: true`, `idempotentHint: false`.

```json
// Step 1: Preview (default dry_run=true, 0 files modified)
{ "name": "api-design" }

// Step 2: Apply after user confirmation using the returned confirm_token
{ "name": "api-design", "dry_run": false, "confirm_token": "<token-from-preview>" }
```

---

## `skillctl` CLI Reference

`skillctl` is a zero-dependency Python 3.10+ stdlib CLI installed to `~/.local/bin/skillctl` by [`install.sh`](../install.sh) as a standalone `skillctl.pyz` zipapp (plus `skillctl.cmd` on Windows; source package: `tools/skillctl_pkg/`, import-compatible shim: `tools/skillctl.py`).

### Global Options & Environment Variables

| Option / Env Var | Default | Purpose |
| --- | --- | --- |
| `--root <path>` | `$SKILL_LIBRARY_ROOT` or `~/SkillLibrary` | Target SkillLibrary root directory (placed before the subcommand; `init`, `migrate`, `connect`, and `check-updates` also accept subcommand-level `--root`/`--library`). |
| `SKILL_LIBRARY_ROOT` | `~/SkillLibrary` | Default SkillLibrary directory used when `--root` is omitted. |
| `SKILLCTL_STATE_DIR` | `~/.local/state/skillctl` | Off-tree directory for snapshots (`backups/`), duplicate archives (`archives/`), and config backups (`external-configs/`). |

### Setup & Connection Commands

#### `skillctl init`

Initialize a clean SkillLibrary (`skills.lock.json`, `INVENTORY.md`, `ROUTING.md`, `.gitignore`) without overwriting existing skills or curated routing sections.

```bash
skillctl init --library "$HOME/SkillLibrary"
skillctl init --library "$HOME/SkillLibrary" --force --json   # Overwrite .gitignore + JSON output
```

#### `skillctl migrate`

Safely consolidate scattered skills from native agent directories into your central SkillLibrary.

By default, scans up to 11 native folders if present: `~/.agents/skills`, `~/.codex/skills`, `~/.claude/skills`, `~/.gemini/skills`, `~/.gemini/antigravity/skills`, `~/.gemini/config/skills`, `~/.cursor/skills`, `~/.config/opencode/skills`, `~/.copilot/skills`, `~/.pi/agent/skills`, and `~/.windsurf/skills` (override with repeatable `--source <dir>`). If a migrated skill folder contains a legitimate `.git` repository whose `origin` remote matches `https://github.com/<owner>/<repo>`, `migrate` preserves `source_type: "github"`, `repo_url`, `branch`, and `commit_sha` in `skills.lock.json` (while stripping `.git` from the central copy) so `check-updates` continues tracking it automatically.

```bash
# Always preview first (default mode is --dry-run)
skillctl --root "$HOME/SkillLibrary" migrate --dry-run

# Apply safely: copies unique skills, archives (.tar.gz) & removes identical duplicates, skips conflicts
skillctl --root "$HOME/SkillLibrary" migrate --apply --on-conflict skip

# Also archive (.tar.gz) & prune legacy copies of newly migrated unique skills
skillctl --root "$HOME/SkillLibrary" migrate --apply --on-conflict skip --prune-migrated

# Preserve conflicting variants under disambiguated names, or resolve interactively
skillctl --root "$HOME/SkillLibrary" migrate --apply --on-conflict keep-both
skillctl --root "$HOME/SkillLibrary" migrate --apply --on-conflict ask
```

Key flags: `--library`, `--dry-run` / `--apply`, `--source <dir>`, `--on-conflict skip|keep-both|ask`, `--prune-migrated` / `--keep-originals`, `--archive-dir <dir>`, `--include-bootstrap`, `--allow-large-files`, `--json`.

#### `skillctl pull [source]`

Unified copy-only pulling from native agent folders (`agents` or omitted), GitHub repo/`/tree/...`/`/blob/.../SKILL.md` URLs, or local folders/`SKILL.md` into one central library folder (smart default: `$SKILL_LIBRARY_ROOT` or `~/SkillLibrary`; optional `--library` and `--name`). Defaults to `--dry-run` preview showing skill names, file lists, and executable-script warnings; never modifies or deletes originals.

```bash
# Preview pulling from native agent folders (0 files modified; originals untouched)
skillctl pull --library "$HOME/SkillLibrary" --dry-run
skillctl pull --library "$HOME/SkillLibrary" --apply --on-conflict skip

# Pull from a GitHub tree/blob SKILL.md URL or local folder with optional custom name
skillctl pull https://github.com/example-org/agent-skills/blob/main/examples/api-design/SKILL.md --dry-run
skillctl pull ./local-skill --name my-custom-skill --apply
```

Key flags: `--library` / `--root`, `--dry-run` / `--apply`, `--name <custom>`, `--skill <name>`, `--all`, `--source <dir>`, `--on-conflict skip|rename`, `--include-bootstrap`, `--allow-large-files`, `--json`.

#### `skillctl connect`

Auto-detect installed standalone agents, take automatic timestamped config backups via `backup-config`, and write real expanded binary/library paths (never leaving placeholders).

| `--client` ID | Agent | Config File | Format | Auto-Detection Signals |
| --- | --- | --- | --- | --- |
| `claude` | Claude Code | `~/.claude.json` | JSON | `~/.claude/` or `~/.claude.json` |
| `codex` | Codex | `~/.codex/config.toml` | TOML | `~/.codex/` or `~/.codex/config.toml` |
| `cursor` | Cursor | `~/.cursor/mcp.json` | JSON | `~/.cursor/` or `~/.cursor/mcp.json` |
| `gemini` | Gemini CLI | `~/.gemini/settings.json` | JSON | `~/.gemini/settings.json`, `oauth_creds.json`, `google_accounts.json`, or `installation_id` *(ignores `~/.gemini` alone to avoid false positives from Antigravity)* |
| `antigravity` | Antigravity | `~/.gemini/antigravity/mcp_config.json` | JSON | `~/.gemini/antigravity/` or `mcp_config.json` |

```bash
skillctl connect --client auto --dry-run
skillctl connect --client auto --apply --root "$HOME/SkillLibrary"

# Target a single agent or custom binary path
skillctl connect --client codex --binary "$HOME/.local/bin/skillrouter" --apply

# Enable or disable optional --auto-ingest cleanly
skillctl connect --client auto --auto-ingest --apply
skillctl connect --client auto --apply   # Re-running without --auto-ingest removes the flag
```

Key flags: `--client auto|claude|codex|cursor|gemini|antigravity`, `--dry-run` / `--apply`, `--binary <path>`, `--root` / `--library`, `--server-name` (default `skillrouter`), `--auto-ingest`, `--json`.

*Note for **OpenCode, Copilot, and Pi**:* `skillctl migrate` scans their native skill folders automatically; wire `skillrouter` into their MCP configuration using the absolute `~/.local/bin/skillrouter` path and `--skills-dir "$HOME/SkillLibrary"`.

#### `skillctl backup-config <config_path>`

Save a timestamped backup of any external MCP config file under `$SKILLCTL_STATE_DIR/external-configs/` before editing manually:

```bash
skillctl backup-config "$HOME/.claude.json"
```

### Skill Lifecycle Commands

#### `skillctl add <source>`

Install validated skill(s) from a local directory or GitHub repository (`owner/repo`, `owner/repo@skill`, or HTTPS repo/`/tree/...`/`/blob/.../SKILL.md` URL) and atomically sync lockfile, inventory, and routing metadata.

```bash
# Inspect skills inside a multi-skill repository without installing
skillctl add owner/repo --list

# Install one or all skills from a local directory with dry-run or conflict policy
skillctl add ./my-skills --all --dry-run
skillctl add ./my-skills --skill api-design --on-conflict skip
skillctl add owner/repo@api-design --name my-api-design --rewrite-name
```

Key flags: `--skill <name>` (repeatable), `--all`, `--name <name>`, `--rewrite-name`, `--on-conflict fail|skip|rename`, `--force`, `--allow-collision`, `--allow-large-files`, `--list`, `--dry-run`, `--json`.

#### `skillctl list`

List indexed skills in your library (`--scope all|personal|plugin`, `--json`):

```bash
skillctl list
skillctl list --scope personal --json
```

#### `skillctl check-updates [names...]`

Read-only inspection of upstream updates for GitHub-tracked skills in `skills.lock.json` (0 library files modified). Updates `$SKILLCTL_STATE_DIR/update_check_state.json` and supports `--root`, `--json`, `--output <file>`, and optional skill name filters. See [Safe Weekly Update Workflow](#safe-weekly-update-workflow).

```bash
skillctl check-updates
skillctl check-updates api-design code-review --json
```

#### `skillctl schedule-updates --status | --enable | --disable`

Optional read-only weekly update-check scheduler (never runs `skillctl update` automatically):

- On **macOS**, `--enable` creates and loads a lightweight LaunchAgent (`com.skillrouter.skillctl.weekly-updates`) that runs `skillctl check-updates --json --output "$SKILLCTL_STATE_DIR/weekly-updates-report.json"` once per week (`RunAtLoad=false`), and `--disable` unloads and removes it.
- On **Linux**, prints a ready-to-use `crontab` line saving the same read-only report.

```bash
skillctl --root "$HOME/SkillLibrary" schedule-updates --status
skillctl --root "$HOME/SkillLibrary" schedule-updates --enable --weekday 1 --hour 9
skillctl --root "$HOME/SkillLibrary" schedule-updates --disable
```

#### `skillctl update [names...]`

Update GitHub-tracked skills recorded in `skills.lock.json` using an automatic pre-mutation backup snapshot and atomic stage-and-swap.

```bash
skillctl update api-design --dry-run
skillctl update api-design code-review
skillctl update --all                    # Update all GitHub-tracked skills
skillctl update api-design --force       # Reinstall even if commit SHA matches
```

Key flags: `--all`, `--force`, `--allow-large-files`, `--dry-run`.

#### `skillctl remove <name>`

Remove an installed skill after taking an automatic off-tree backup snapshot and syncing metadata (`--dry-run`, `--allow-plugin` for skills under `_plugins/`):

```bash
skillctl remove api-design --dry-run
skillctl remove api-design
```

### Maintenance, Health & Recovery Commands

#### `skillctl doctor [--strict] [--json]`

Audit the entire SkillLibrary for:

- YAML frontmatter syntax errors (aligned with Go `yaml.v3` rules)
- Duplicate / shadowed skill names
- Broken relative links inside `SKILL.md`
- Broken / dangling symlinks
- Clutter (`__pycache__`, `*.pyc`, `.DS_Store`, `node_modules`, `.venv`, cache directories)
- Unapproved files larger than 25 MB (or SHA-256 drift on pinned large files)
- Drift across `skills.lock.json`, `INVENTORY.md`, and fenced `ROUTING.md`

In `--strict` mode, clutter, unapproved >25 MB files, and metadata drift fail with a non-zero exit code.

```bash
skillctl --root "$HOME/SkillLibrary" doctor --strict
skillctl --root "$HOME/SkillLibrary" doctor --strict --json
```

#### `skillctl clean [--dry-run]`

Remove `__pycache__`, `*.pyc`/`*.pyo`, and `.DS_Store` clutter from the library:

```bash
skillctl clean --dry-run
skillctl clean
```

#### `skillctl sync-all [--check]` (and `sync-lock`, `sync-inventory`, `sync-routing`)

Atomically synchronize `skills.lock.json`, `INVENTORY.md`, and the auto-synced fenced block inside `ROUTING.md` (preserving all curated content outside `<!-- BEGIN AUTO-SYNCED:SKILLCTL-ROUTING -->` ... `<!-- END AUTO-SYNCED:SKILLCTL-ROUTING -->`). Pass `--check` in CI or scripts to exit `1` on drift without writing.

```bash
skillctl sync-all --check
skillctl sync-all
```

#### `skillctl approve-file <rel_path> [--reason "..."]`

Pin a legitimate >25 MB asset by size and SHA-256 in `skills.lock.json` so `doctor --strict` verifies its integrity instead of rejecting it:

```bash
skillctl approve-file my-skill/assets/reference-model.bin --reason "Approved offline reference asset"
```

#### `skillctl backups list` / `skillctl backups restore [snapshot|latest] [--dry-run]`

Inspect or roll back automatic off-tree pre-mutation snapshots stored in `$SKILLCTL_STATE_DIR/backups/` (up to 20 snapshots retained per library). Restore validates snapshot names and relative paths strictly, supports `--dry-run` preview, and automatically captures a `pre-restore` snapshot before modifying any files:

```bash
skillctl backups list
skillctl backups restore latest --dry-run
skillctl backups restore latest
skillctl backups restore 20260410T120000Z-update-12345
```

---

## Safe Weekly Update Workflow

SkillRouter intentionally avoids silent auto-updates for third-party skills. Run this weekly human-in-the-loop routine instead:

### Step 1 — Detect Due Checks & Run the Read-Only Check

`health()` tracks `$SKILLCTL_STATE_DIR/update_check_state.json` automatically and returns `updates_check_due: true` when 7+ days have elapsed (or before the first check). You can invoke the read-only `check_updates` MCP tool directly from your agent, run `skillctl check-updates` in your terminal, or enable optional read-only weekly report generation with `skillctl schedule-updates --enable`:

```bash
skillctl --root "$HOME/SkillLibrary" check-updates
# Or machine-readable JSON for agents/scripts:
skillctl --root "$HOME/SkillLibrary" check-updates --json
# Or check specific skills only:
skillctl --root "$HOME/SkillLibrary" check-updates api-design code-review
# Optional read-only weekly report schedule (never auto-updates skills):
skillctl --root "$HOME/SkillLibrary" schedule-updates --status
```

How `check-updates` stays fast and safe:

1. **Phase 1 (`git ls-remote` pre-check):** Queries up to 6 repos concurrently. Repos whose remote HEAD SHA matches every tracked skill's `commit_sha` in `skills.lock.json` are skipped immediately without cloning.
2. **Phase 2 (Hardened history inspection):** Only changed repos are cloned into a temporary directory with `--no-checkout`, `core.hooksPath=/dev/null`, `core.fsmonitor=false`, `submodule.recurse=false`, `GIT_TERMINAL_PROMPT=0`, and `GIT_LFS_SKIP_SMUDGE=1`. No working tree files or scripts are ever checked out or executed.
3. **Subpath-scoped filtering:** In monorepos, commits and changed files are filtered strictly to each skill's recorded `subpath`. Skills untouched by commits elsewhere in the same repository remain `up-to-date` (noted as `unchanged in subpath despite repo commits`).
4. **Bounded review output:** Reports up to **20 commits**, **50 changed files**, and a unified `SKILL.md` diff capped at **40 lines / 2,500 characters** (falling back to the 5 most recent upstream commits with a clear `History note` if an upstream force-push removed the pinned `old_sha`).

### Step 2 — Inspect Local Conflicts Before Updating

`check-updates` compares each local skill folder's live `content_sha256` against `skills.lock.json` and flags `local_conflict: true` whenever local files were edited (or the folder is missing)—even on up-to-date skills.

If a skill shows a `Local conflict`:

1. **Do not blindly overwrite it.** Review your local edits first (for example, compare your local copy against the bounded `SKILL.md` diff in the report).
2. Choose one of three safe options:
   - **Skip updating that skill** and update only clean skills (`skillctl update <other-skills>`).
   - **Preserve your customized copy** by copying it to a new local folder name (or backing it up), then updating the upstream skill and re-applying your tweaks.
   - **Update and rely on rollback protection:** `skillctl update` automatically saves an off-tree snapshot before replacing any skill, so `skillctl backups restore latest` can restore your pre-update local state immediately.

### Step 3 — Apply Only Approved Updates & Verify

```bash
skillctl --root "$HOME/SkillLibrary" update api-design
skillctl --root "$HOME/SkillLibrary" doctor --strict
```

Because `skillrouter` checks its `StatSignature` automatically (2s TTL), connected agents pick up updated skills on the next call with no MCP restart required.

---

## Optional Auto-Ingest Watcher

Some workflows or third-party installers still drop newly downloaded skills into a harness's native directory (e.g., `~/.agents/skills` or `~/.claude/skills`). SkillRouter includes an **opt-in** pure-Go background watcher (`CGO_ENABLED=0`, zero extra dependencies) to sweep those skills safely into your central library.

### Enabling and Disabling

`--auto-ingest` is **disabled by default (`false`)**. Enable or disable it through `skillctl connect`:

```bash
# Preview enabling --auto-ingest across detected agents
skillctl connect --client auto --auto-ingest --dry-run

# Apply
skillctl connect --client auto --auto-ingest --apply

# Disable cleanly later (re-run without --auto-ingest)
skillctl connect --client auto --apply
```

Or pass flags directly when invoking the binary:

```bash
skillrouter --skills-dir "$HOME/SkillLibrary" --auto-ingest --auto-ingest-interval 30s
```

### Watched Directories

When enabled, the watcher polls these 10 directories (aligned with `skillctl migrate`, skipping any directory that does not exist, is a symlink, or overlaps a configured `--skills-dir` root):

- `~/.agents/skills`
- `~/.claude/skills`
- `~/.codex/skills`
- `~/.cursor/skills`
- `~/.gemini/skills`
- `~/.gemini/antigravity/skills`
- `~/.config/opencode/skills`
- `~/.copilot/skills`
- `~/.pi/agent/skills`
- `~/.windsurf/skills`

### Protection & Safety Rules

Every polling cycle uses a non-overlapping lock and hashes candidate directory metadata before invoking `skillctl` (spawning **zero subprocesses** when nothing changed). When a new candidate skill is detected, it executes `skillctl --root <primary-root> migrate --apply --on-conflict skip --prune-migrated --json` with a 90-second timeout under strict guardrails:

| Rule | Guarantee |
| --- | --- |
| **System / built-in dirs** | `.system`, `_system`, `__system__`, `builtin`, `builtins`, `system-skills`, and **all dot-prefixed directories** are unconditionally skipped. |
| **Bootstrap skills** | `find-skills` is strictly protected and never swept out of native harness folders. |
| **Symlinks** | Symlinked watch roots, symlinked skill directories, and symlinked `SKILL.md` files are skipped—never followed or deleted. |
| **Verified `.tar.gz` backups** | Before removing any migrated or duplicate legacy copy, `skillctl` writes and verifies a `.tar.gz` safety archive under `$SKILLCTL_STATE_DIR/archives/` and logs its path to `stderr`. |
| **Conflicts** | If a skill with the same name and different content already exists in the central library, `--on-conflict skip` leaves both copies completely untouched and logs the skip. |
| **Instant reload** | After ingesting one or more skills, `skillrouter` reloads its in-memory index immediately. |

---

## Hybrid Semantic Search

### Default Mode: Local Lexical Retrieval (Zero API Calls)

Out of the box, SkillRouter runs 100% locally in memory with sub-millisecond latency:

- **Weighted BM25F fields:** Skill name (`6.0x`, plus exact hyphenated name & adjacent name-bigram boosts), cleaned description (`2.8x`, after stripping negative exclusion clauses like *"Do NOT use for..."*), frontmatter keywords (`1.8x`), and body (`0.30x`, truncated to 12,000 UTF-8 bytes).
- **Unicode & Arabic normalization:** Handles Arabic orthographic normalization, English/Arabic stopword filtering, protected technical stems (`css`, `tls`, `lufs`, `mcp`, `ssrf`, etc.), and light intent aliases.
- **Calibrated abstention gate:** Rejects weak, body-only, or low-coverage hits so off-topic or vague queries return `[]` rather than noisy false positives.
- **Composite diversity reranking:** Preserves Rank #1 strictly by relevance, then surfaces complementary skills for Ranks 2..N on multi-concept queries (`≥4` concepts) instead of repeating near-duplicates.

### Enabling Optional Hybrid Embeddings

Connect any OpenAI-compatible `/v1/embeddings` endpoint (`Ollama`, `vLLM`, `LM Studio`, or hosted APIs) via environment variables or CLI flags:

```bash
export SKILLROUTER_EMBEDDING_URL="http://localhost:11434/v1/embeddings"
export SKILLROUTER_EMBEDDING_MODEL="nomic-embed-text"
# Optional for hosted endpoints:
export SKILLROUTER_EMBEDDING_API_KEY="sk-..."

skillrouter --skills-dir "$HOME/SkillLibrary"
```

Or pass `--embedding-url` and `--embedding-model` directly in your MCP server `args` (both flags must be provided together).

**How hybrid mode operates:**

- Embeds skills in batches of **32** (60-second HTTP timeout per batch) on index load/reload, backed by a **persistent cross-platform incremental cache** stored under `os.UserCacheDir()/skillrouter` (override via `--cache-dir` or `SKILLROUTER_CACHE_DIR`; `0700`/`0600` on POSIX, protected current-user ACL on Windows). Vectors are keyed by `(embedding_id, content_sha256)` with atomic writes: unchanged skills load locally with **0 HTTP calls**, only new or edited skills are re-embedded, corrupt or incomplete cache files safely rebuild without crashing, and `health()` / `reindex()` report `cache_hits` and `cache_misses`.
- **Credential transport protection:** Refuses to transmit `SKILLROUTER_EMBEDDING_API_KEY` over unencrypted `http://` to non-local hosts (`http://` with an API key is permitted only for `localhost`, `127.0.0.1`, or `[::1]`; use `https://` for remote endpoints).
- Combines calibrated lexical and cosine semantic scores: `final = 0.4 * lexical + 0.6 * semantic`, abstaining when `final <= 0.15`.
- **Automatic lexical fallback:** If the embedding endpoint is unreachable or returns an error at startup or query time, SkillRouter degrades gracefully to lexical search instead of failing tool calls, and surfaces the exact reason in `health()` (`semantic_error`) and search responses (`degraded_reason`).

---

## Platform Support

SkillRouter builds zero-CGO static binaries (`CGO_ENABLED=0`) for macOS, Linux, and Windows. Here is the honest, current verification status for each platform:

| Platform | Architectures | Release Artifact | Current Verification Status | Notes |
| --- | --- | --- | --- | --- |
| **macOS** | `arm64`, `amd64` | `skillrouter_darwin_<arch>.tar.gz` | **Fully Tested + CI Verified** | Tested end-to-end on real macOS environments (`install.sh` including Rosetta 2 Apple Silicon detection, `skillrouter`, `skillctl`, `connect`, `migrate`, `check-updates`, `schedule-updates`, and live MCP clients) and verified continuously on `macos-latest` in GitHub Actions CI. |
| **Linux** | `amd64`, `arm64` | `skillrouter_linux_<arch>.tar.gz` | **CI Verified (Prebuilt)** | Full Go (`go test -race ./...`, `go vet ./...`) and Python 3.12 (`unittest`) suites pass on `ubuntu-latest` in GitHub Actions CI, and the `linux/amd64` binary is smoke-checked during releases. Real-world feedback across Linux distros is welcome. |
| **Windows** | `amd64` | `skillrouter_windows_amd64.zip` + `install.ps1` | **CI Verified (`windows-latest`)** | Verified in clean `windows-latest` GitHub Actions CI (`go test -race ./...`, `unittest`, `install.ps1` SHA-256 install to `%LOCALAPPDATA%\skillrouter\bin`, `skillctl.pyz` + `skillctl.cmd`, and `skillctl doctor --strict` platform-aware without failing on unsupported `schedule-updates`). Clean Windows CI does not replace real-machine testing across all Windows setups and MCP clients—feedback from Windows users is very welcome. |

### Windows Install (`install.ps1` — PowerShell)

`install.ps1` installs a pinned release version (refusing floating `latest`), enforces fail-closed SHA-256 verification against `checksums.txt`, extracts `skillrouter.exe`, `skillctl.pyz`, and `skillctl.cmd` into `%LOCALAPPDATA%\skillrouter\bin`, and leaves `PATH` unchanged by default (printing copy-paste instructions only; pass `-AddToPath` explicitly to modify User `PATH`):

```powershell
# Download install.ps1 and checksums.txt from the pinned release tag, verify install.ps1's SHA-256, then run:
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -Version v0.8.0
# Optional: append %LOCALAPPDATA%\skillrouter\bin to User PATH only with explicit consent:
# powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -Version v0.8.0 -AddToPath

& "$env:LOCALAPPDATA\skillrouter\bin\skillctl.cmd" init --library "$HOME\SkillLibrary"
& "$env:LOCALAPPDATA\skillrouter\bin\skillctl.cmd" doctor --strict
```

### Building from Source (Any Platform with Go 1.25+)

```bash
./install.sh --from-source
# Or manually:
CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o "$HOME/.local/bin/skillrouter" ./cmd/skillrouter
```

---

## Security Model

SkillRouter is designed around **fail-closed defaults** and **zero blind deletion**:

1. **Skills are strictly data:** Neither `skillrouter` nor `skillctl` executes scripts inside skills during indexing, `read_skill`, `read_resource`, `install_skill`, `check-updates`, or `--auto-ingest`.
2. **Path containment & symlink protection:**
   - Every `read_resource` call resolves and verifies canonical containment inside the skill's directory.
   - `SKILL.md` symlinks are rejected during catalogue loading and installation; symlinks escaping a candidate skill directory are blocked during `install_skill`.
   - `SKILL.md` reads are capped at **1 MiB** (`--max-file-bytes`), streamed text resources at **8 MiB**, and MCP resource responses at **400 lines / 32 KiB**.
3. **Hardened Git handling & prompt-injection safeguards:**
   - `install_skill` defaults to `dry_run: true` (requiring explicit `dry_run: false` after user confirmation) and accepts only `https://github.com/...` URLs (no credentials, query strings, fragments, `git@`, `ext::`, or `..`) or validated local directories.
   - `skillctl check-updates` and `skillctl update` validate `repo_url` from `skills.lock.json` strictly (`https://` only for remote URLs; rejects leading `-`, whitespace/control chars, `ext::`, `git::`, `ssh://`, `http://`, `file://`), always pass `--` before the URL, and enforce `--no-recurse-submodules`, `core.hooksPath=/dev/null`, `core.fsmonitor=false`, `submodule.recurse=false`, `GIT_TERMINAL_PROMPT=0`, `GIT_LFS_SKIP_SMUDGE=1`, and execution timeouts (`check-updates` also uses `--no-checkout`).
   - `skillctl remove` refuses to delete the library root (`.` or any path equal to/outside `root.resolve()`), and `create_backup_snapshot` / `skillctl backups restore` reject unsafe snapshot names, path traversal (`..`), root paths (`.`), and escaping symlinks.
4. **Verified downloads (`install.sh`) & credential transport:** Mandatory SHA-256 verification against `checksums.txt` fails closed immediately on mismatch or missing entries (never falls back silently on tampering), prebuilt release installs pair `skillrouter` strictly with the `skillctl.pyz` (or legacy `skillctl.py`) bundled inside the same release archive, and `embed.OpenAICompatible` refuses to send `SKILLROUTER_EMBEDDING_API_KEY` over unencrypted `http://` to non-local hosts.
5. **Atomic mutations & off-tree safety nets:**
   - Metadata and config writes use same-directory `mkstemp` + `fsync` + `os.replace`.
   - Pre-mutation snapshots (`$SKILLCTL_STATE_DIR/backups/`), duplicate `.tar.gz` archives (`$SKILLCTL_STATE_DIR/archives/`), and external MCP config backups (`$SKILLCTL_STATE_DIR/external-configs/`) are stored outside the skill library tree with `0700` permissions on the state directory.
   - Single files over **25 MB** are blocked unless explicitly pinned by size and SHA-256 via `skillctl approve-file`.

---

## Benchmarks and Testing

### Running the Unit & Integration Test Suites

Requires Go 1.25+ for Go engine tests and Python 3.10+ for `skillctl` tests:

```bash
go test -race ./...
go vet ./...
python3 -B -m unittest discover -s tools/tests -v
```

### Retrieval Evaluation (`eval/` and `benchmarks/`)

SkillRouter ships two complementary evaluation suites:

1. **Harness-agnostic Go evaluator (`cmd/skillrouter-eval` + `eval/`):**
   - `eval/corpus.jsonl`: 74 development cases (62 positive + 12 no-match).
   - `eval/holdout.jsonl`: 12 protected aggregate-only holdout cases (8 positive + 4 no-match).
   - Against the pinned `mhingston/agent-skills` baseline documented in [`eval/README.md`](../eval/README.md), the 74-case lexical baseline measures **Recall@1: 0.887**, **Recall@3: 0.919**, **Recall@5: 0.952**, **MRR: 0.916**, with observed GitHub Actions in-process latency of **p50 0.067 ms / p95 0.092 ms** (see [`eval/README.md`](../eval/README.md) for full methodology and caveats).

```bash
# Development corpus (lexical)
go run ./cmd/skillrouter-eval --skills-dir /path/to/skills --corpus eval/corpus.jsonl --json-out eval-results.json

# Development corpus (hybrid semantic)
SKILLROUTER_EMBEDDING_URL=http://localhost:11434/v1/embeddings \
SKILLROUTER_EMBEDDING_MODEL=nomic-embed-text \
go run ./cmd/skillrouter-eval --skills-dir /path/to/skills --corpus eval/corpus.jsonl

# Protected holdout (aggregate-only)
go run ./cmd/skillrouter-eval --skills-dir /path/to/skills --corpus eval/holdout.jsonl --aggregate-only
```

2. **End-to-end MCP JSON-RPC stdio benchmark (`benchmarks/run_eval.py`):**
   - `benchmarks/dev_24.jsonl`: 24 bilingual (Arabic + English) & no-match smoke cases.
   - `benchmarks/holdout_100.jsonl`: 100-case evaluation suite over real stdio JSON-RPC.

```bash
python3 benchmarks/run_eval.py \
  --binary "$HOME/.local/bin/skillrouter" \
  --skills-dir /path/to/skills \
  --suite benchmarks/dev_24.jsonl
```

3. **Reproducible MCP token benchmark (`benchmarks/token_bench.py`):**
   - Spins up a self-contained 20-skill fixture backed by local Git repos (zero network access), exercises `initialize` + `tools/list`, `search_skills`, `read_skill` (first + repeat + optional huge-skill `toc_only`/`section`), `check_updates`, and `install_skill` over real stdio JSON-RPC, and compares against [`benchmarks/token_baseline_v071.json`](../benchmarks/token_baseline_v071.json):

```bash
python3 benchmarks/token_bench.py --compare benchmarks/token_baseline_v071.json
```

   Measured v0.7.1 → v0.8.0 totals: **5,221 → 2,597 tokens (50.3% saved)** across bootstrap, search, first/repeat `read_skill`, `check_updates`, and `install_skill`; repeat reads save 89.7% via `content_hash`/`if_none_match`, and `list_skills` costs ~46.6 tokens per skill on a 20-skill page. Raw data: [`benchmarks/token_after_v080.json`](../benchmarks/token_after_v080.json).

---

## Troubleshooting

### 1. New MCP Tools or Upgraded Version Not Appearing After Upgrade

**Cause:** MCP stdio servers stay alive for the duration of an agent session. Running `./install.sh` replaces `~/.local/bin/skillrouter` on disk, but already-running sessions still communicate with the old process in memory.

**Fix:**
1. Verify the installed binary version:
   ```bash
   "$HOME/.local/bin/skillrouter" --version
   ```
2. **Restart your MCP client** (or open a fresh session/window) so it spawns the updated `skillrouter` process.
3. Call `health()` inside the agent to confirm the server is live and indexing your library.

### 2. Stale `skillrouter` Binary Shadowing `~/.local/bin/skillrouter` in `PATH`

**Cause:** A previous `go install`, Homebrew install, or manual build often leaves an older binary at `~/go/bin/skillrouter` or `/usr/local/bin/skillrouter` that appears earlier in `PATH`—or an older MCP config still points at that path.

**Fix:**
1. Inspect every `skillrouter` executable on your machine and check what your MCP configs point to:
   ```bash
   which -a skillrouter
   "$HOME/.local/bin/skillrouter" --version
   skillctl connect --client auto --dry-run
   ```
2. Remove stale copies (e.g., `rm -f "$HOME/go/bin/skillrouter"`) if unused.
3. Re-pin your agent configs explicitly to `~/.local/bin/skillrouter` and restart the clients:
   ```bash
   skillctl connect --client auto --binary "$HOME/.local/bin/skillrouter" --apply
   ```

### 3. Connecting with Complementary MCP Frontends & Wrapper UIs

**Cause:** `skillctl connect --client auto` configures the 5 standalone agent config files (`~/.claude.json`, `~/.codex/config.toml`, `~/.cursor/mcp.json`, `~/.gemini/settings.json`, `~/.gemini/antigravity/mcp_config.json`). Complementary multi-agent desktop UIs, terminal shells, or IDE MCP aggregators often store their own separate MCP server registry and do not inherit changes from standalone CLI configs.

**Fix:**
1. Register SkillRouter through that frontend's own MCP server settings or registration tool using the **same absolute paths**:
   - **Command:** `/your/home/.local/bin/skillrouter` (expanded `$HOME`, no `~` or placeholders)
   - **Args:** `["--skills-dir", "/your/home/SkillLibrary"]` (optionally add `"--auto-ingest"`)
2. If the frontend uses a config file that you edit manually, always take a timestamped backup first:
   ```bash
   skillctl backup-config /path/to/frontend-mcp-config.json
   ```
3. Restart or reload MCP servers in the frontend and verify with `health()`.

### 4. `command not found: skillctl` or `skillrouter` After `./install.sh`

**Cause:** `~/.local/bin` is not in your shell's `PATH`.

**Fix:** Add it to `~/.zshrc` or `~/.bashrc` and reload your shell:

```bash
export PATH="$HOME/.local/bin:$PATH"
```

Or invoke `"$HOME/.local/bin/skillctl"` and `"$HOME/.local/bin/skillrouter"` by full path.

### 5. `install_skill` or `--auto-ingest` Fails with `skillctl CLI not found`

**Cause:** `skillrouter` resolves `skillctl` in this order: `SKILLROUTER_SKILLCTL` env var → sibling `skillctl` / `skillctl.pyz` / `skillctl.cmd` / `skillctl.py` next to the `skillrouter` binary → `PATH` → `~/.local/bin/skillctl`. If you moved `skillrouter` alone without `skillctl`, lookup fails.

**Fix:** Re-run `./install.sh` so both `~/.local/bin/skillrouter` and `~/.local/bin/skillctl` sit together, or set `SKILLROUTER_SKILLCTL=/path/to/skillctl` in your MCP server environment.

### 6. `health()` Reports `"status": "degraded"`

Inspect the returned JSON fields:

- `invalid_skills`: One or more `SKILL.md` files have malformed YAML frontmatter, are symlinks, or exceed `--max-file-bytes`. Run `skillctl doctor --strict` to pinpoint exact line/syntax errors.
- `shadowed`: Two skills share the same frontmatter `name`. Rename or remove the duplicate, then run `skillctl sync-all`.
- `semantic_error`: Hybrid embedding endpoint is unreachable or misconfigured; SkillRouter has automatically fallen back to lexical mode. Check `SKILLROUTER_EMBEDDING_URL`, model availability, and `SKILLROUTER_EMBEDDING_API_KEY`, then call `reindex()`.
- `drift_error`: A configured `--skills-dir` path is temporarily unreadable or missing. Verify permissions and directory existence.

### 7. `skillctl doctor --strict` Exits Non-Zero

| Reported Issue | Recommended Fix |
| --- | --- |
| `clutter: __pycache__` / `.DS_Store` / `*.pyc` | Run `skillctl clean` |
| Metadata drift (`skills.lock.json`, `INVENTORY.md`, `ROUTING.md`) | Run `skillctl sync-all` |
| Unapproved file > 25 MB | Remove bloat, or pin a legitimate asset via `skillctl approve-file <rel_path> --reason "..."` |
| `broken_link` / `broken_symlink` | Fix or remove the dangling relative link or symlink inside the reported skill |
| `frontmatter` error (e.g., unquoted colon in `description`) | Quote the scalar value in `SKILL.md` YAML frontmatter |

### 8. `skillctl check-updates` Shows Local Conflicts or Missing History

- **`Local conflict: local files modified since last lockfile sync`:** Your local copy differs from the `content_sha256` recorded in `skills.lock.json`. Review your edits before running `skillctl update`, or run `skillctl sync-lock` only if you intentionally modified a locally owned copy and want to update its lockfile hash (note: `skillctl update` will still replace it with upstream if you update that skill later).
- **`History note` (pinned commit missing upstream):** Upstream force-pushed or squashed history. `check-updates` falls back to listing the 5 most recent commits and comparing local files directly against upstream so you can still review changes safely before approving `skillctl update`.

---

*Released under the [MIT License](../LICENSE). See [README.md](../README.md) for the quick-start overview.*
