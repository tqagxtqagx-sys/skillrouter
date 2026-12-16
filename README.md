# SkillRouter

[![CI](https://github.com/tqagxtqagx-sys/skillrouter/actions/workflows/ci.yml/badge.svg)](https://github.com/tqagxtqagx-sys/skillrouter/actions/workflows/ci.yml)
[![Release](https://github.com/tqagxtqagx-sys/skillrouter/actions/workflows/release.yml/badge.svg)](https://github.com/tqagxtqagx-sys/skillrouter/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

**Keep large Agent Skill libraries out of recurring prompt context. Retrieve only the skill and lines a task actually needs.**

SkillRouter pairs a **prebuilt sub-millisecond Go MCP server (`skillrouter`)** with a **zero-dependency Python stdlib CLI (`skillctl`)** for safe migration, lockfile tracking, and strict health checks across **Claude Code, Codex, Cursor, Gemini CLI, Antigravity, OpenCode, Copilot, and Pi**.

---

## Quick Start: Let Your AI Install It (30 Seconds)

**No Go compiler required.** Copy and paste this single prompt into **Claude Code, Codex, Cursor, Gemini CLI, Antigravity**, or any coding agent:

```text
Clone https://github.com/tqagxtqagx-sys/skillrouter.git, read SKILL.md in its root, and set up SkillRouter for me: first check if I already have a central skill library before creating ~/SkillLibrary, install the prebuilt SHA-256-verified binary and skillctl via ./install.sh (no Go required), preview `skillctl migrate --dry-run` before `--apply`, preview `skillctl connect --client auto --dry-run` before `--apply`, and verify with `skillctl doctor --strict`.
```

Prefer terminal commands? Run it yourself (requires only **Python 3.10+** for `skillctl`):

```bash
git clone https://github.com/tqagxtqagx-sys/skillrouter.git && cd skillrouter
./install.sh                                      # Installs verified skillrouter + skillctl into ~/.local/bin
skillctl init --library "$HOME/SkillLibrary"
skillctl migrate --dry-run                        # Preview safe migration, then re-run with --apply
skillctl connect --client auto --dry-run          # Preview detected agents, then re-run with --apply
```

---

## Quick Overview: The Token Problem

Native harness skill directories advertise every installed skill's metadata on every turn, and naive skill loaders often dump full descriptions, directory listings, and entire reference files into context. As a library grows to hundreds of skills, discovery and resource reads consume large amounts of prompt budget before real work begins.

```text
Without SkillRouter (Native Discovery)        With SkillRouter (Progressive Disclosure)

~/.claude/skills, ~/.codex/skills, ...        ~/SkillLibrary/ (outside native discovery)
┌────────────────────────────────────┐        ┌────────────────────────────────────────┐
│ All installed skills advertised on │        │ 330+ skills indexed locally in memory  │
│ every turn + verbose skill dumps   │        └───────────────────┬────────────────────┘
└─────────────────┬──────────────────┘                            │
                  ▼                                    1. search_skills(query)
        Growing prompt overhead                        → 3–5 compact 1-line summaries (≤160 chars)
                                                       → 0 results on off-topic/vague queries
                                                                  │
                                                       2. read_skill(name)
                                                       → selected SKILL.md + compact dir counts
                                                                  │
                                                       3. read_resource(name, path, lines)
                                                       → bounded slices (default 200, cap 400 lines)
```

### Scoped Performance & Token Savings

Each figure below is scoped to its specific operation rather than a blanket claim:

| Operation / Metric | Scope & Mechanism | Measured Result |
| --- | --- | --- |
| **`search_skills` payload** | Compact 1-line summaries (≤160 chars, top 5) vs verbose multi-paragraph skill descriptions | **65–80% fewer tokens** per search response |
| **`read_skill` payload** | Returns `SKILL.md` body + compact `resource_count`/`resource_dirs` (omits full subfile & `assets/` lists by default) | **58–75% fewer tokens** on resource-heavy skills |
| **`read_resource` payload** | Bounded line-range reads (default 200 lines, hard cap 400 lines / 32 KiB) vs dumping full large reference files | **Up to 95.9% fewer tokens** on large files |
| **Lexical search latency** | Local in-memory BM25F + Unicode/Arabic retrieval, zero external API calls | **< 1 ms** across **330+ skills** |
| **Native discovery footprint** | Skills kept in `~/SkillLibrary` outside native harness folders | **Constant footprint** (0 native skills via MCP, or 1 small `find-skills` bootstrap skill) |
| **Catalogue drift detection** | Automatic stat-signature check with 2s TTL + singleflight reload | **Automatic** (no MCP restart needed after edits) |

---

## Key Features

- **Prebuilt static binaries (`CGO_ENABLED=0`):** Ready-to-run releases for macOS (`arm64`, `amd64`), Linux (`amd64`, `arm64`), and Windows (`amd64`) with SHA-256 checksum verification via [`install.sh`](install.sh).
- **Zero-API local search by default:** BM25F scoring with Unicode & Arabic normalization/phrase mapping, calibrated confidence, abstention gate on vague/off-topic queries, and multi-skill diversity reranking.
- **Optional hybrid semantic retrieval:** Plug in any OpenAI-compatible embeddings endpoint (`Ollama`, `vLLM`, hosted APIs) via environment variables—no provider SDK lock-in and automatic lexical fallback.
- **Safe smart migration (`skillctl migrate`):**
  - Always excludes `.system`, `_system`, `builtin`, `builtins`, and dot-directories.
  - **Unique skills:** Copies cleanly to your central library and updates metadata.
  - **Identical duplicates** (same name & SHA-256): Packs into a verified `.tar.gz` archive **first**, then removes legacy duplicates (no blind deletion).
  - **Conflicts** (same name, different content): Never auto-deleted—reports clearly and supports `--on-conflict skip`, `--on-conflict keep-both`, or interactive `--on-conflict ask`.
- **Direct MCP skill installation (`install_skill`):** Install validated skills straight from GitHub (`https://github.com/owner/repo` or `/tree/...`) or local folders into your primary central library via MCP, with `dry_run`, conflict safety (`skip` or `rename`), automatic metadata sync, and instant index reload—never executing scripts inside skills.
- **Optional background auto-ingest (`--auto-ingest`):** Opt-in polling watcher (default `false`, `--auto-ingest-interval 30s`, pure Go stdlib with `CGO_ENABLED=0`) that safely migrates newly installed skills from native agent folders (`~/.agents/skills`, `~/.claude/skills`, `~/.codex/skills`, `~/.cursor/skills`, `~/.gemini/skills`, `~/.gemini/antigravity/skills`) into your central library with verified `.tar.gz` backups while strictly protecting `.system`, `find-skills`, symlinks, and conflicts.
- **Read-only update inspection (`skillctl check-updates`):** Quickly checks GitHub-tracked skills in `skills.lock.json` via `git ls-remote`, skips unchanged repositories, safely fetches commit history (`--no-checkout`, `--no-recurse-submodules`, `core.hooksPath=/dev/null`, `core.fsmonitor=false`) only for changed repos, filters strictly by each skill's `subpath` to avoid monorepo false positives, and reports commit summaries, changed files, bounded `SKILL.md` diffs, missing history commits, and local conflicts without modifying any file.
- **Integrity & strict health checks (`skillctl doctor --strict`):** Validates YAML frontmatter, shadowed names, broken relative links, dangling symlinks, clutter (`__pycache__`, `.DS_Store`), >25 MB asset pins, and lockfile/inventory/routing sync.

---

## Setup & Connect Your AI Agents

Install `skillrouter` + `skillctl`, initialize your library, and migrate scattered native skills safely:

```bash
./install.sh                                                 # Installs ~/.local/bin/skillrouter (SHA-256 verified) + ~/.local/bin/skillctl
skillctl init --library "$HOME/SkillLibrary"
skillctl --root "$HOME/SkillLibrary" migrate --dry-run
skillctl --root "$HOME/SkillLibrary" migrate --apply --on-conflict skip
skillctl --root "$HOME/SkillLibrary" doctor --strict
```

*(Need to build from source instead? Pass `./install.sh --from-source` or run `CGO_ENABLED=0 go build -o "$HOME/.local/bin/skillrouter" ./cmd/skillrouter` with Go 1.25+.)*

### Connect to MCP Clients (3 Easy Options)

#### 1. Automatic Connect (Recommended)

Detect only the AI agents actually installed on your machine (**Claude Code, Codex, Cursor, Gemini CLI, and Antigravity**), take automatic timestamped backups via `backup-config`, and write real expanded paths without disturbing existing settings:

```bash
skillctl connect --client auto --dry-run   # Preview detected clients (0 files modified)
skillctl connect --client auto --apply     # Back up configs and connect detected agents
# Optional: pass --auto-ingest to enable background auto-ingest from native agent skill dirs
skillctl connect --client auto --auto-ingest --dry-run
```

*(You can also target one client with `--client claude|codex|cursor|gemini|antigravity`, pass custom `--root` / `--binary` paths, or re-run without `--auto-ingest` to turn it back off.)*

#### 2. One-Line CLI Commands (Claude Code & Codex)

```bash
# Claude Code
claude mcp add --scope user skillrouter -- "$HOME/.local/bin/skillrouter" --skills-dir "$HOME/SkillLibrary"

# Codex
codex mcp add skillrouter -- "$HOME/.local/bin/skillrouter" --skills-dir "$HOME/SkillLibrary"
```

#### 3. Manual Configuration (JSON / TOML)

<details>
<summary>Show manual JSON &amp; TOML config snippets (Claude Code, Cursor, Gemini CLI, Antigravity, Codex)</summary>

Back up your existing config first with `skillctl backup-config <path>`, and replace paths with your real expanded `$HOME` paths:

- **Claude Code:** `~/.claude.json`
- **Cursor:** `~/.cursor/mcp.json`
- **Gemini CLI:** `~/.gemini/settings.json`
- **Antigravity:** `~/.gemini/antigravity/mcp_config.json`
- **Codex:** `~/.codex/config.toml`

**JSON MCP config (Claude Code, Cursor, Gemini CLI, Antigravity):**

```json
{
  "mcpServers": {
    "skillrouter": {
      "command": "/path/to/home/.local/bin/skillrouter",
      "args": [
        "--skills-dir",
        "/path/to/home/SkillLibrary"
      ]
    }
  }
}
```

**TOML MCP config (Codex `~/.codex/config.toml`):**

```toml
[mcp_servers.skillrouter]
command = "/path/to/home/.local/bin/skillrouter"
args = ["--skills-dir", "/path/to/home/SkillLibrary"]
```

You can also pass multiple roots (`--skills-dir ~/skills/team --skills-dir ~/SkillLibrary`) or set `SKILLROUTER_SKILLS_DIRS` using your OS path separator (`:` on macOS/Linux, `;` on Windows).

</details>

---

## Try It Right Away with `examples/`

The repository includes two lightweight sample skills in [`examples/`](examples/) (`api-design` and `code-review`):

```bash
./install.sh
"$HOME/.local/bin/skillrouter" --skills-dir ./examples
```

Or install them into a demo library:

```bash
python3 tools/skillctl.py init --library /tmp/demo-skills
python3 tools/skillctl.py --root /tmp/demo-skills add ./examples --all
python3 tools/skillctl.py --root /tmp/demo-skills doctor --strict
```

---

## Reference

### MCP Tools

| Tool | Purpose |
| --- | --- |
| `search_skills(query, limit?)` | Search the catalogue and return up to 5–10 compact 1-line candidates (abstains on off-topic/vague queries). |
| `read_skill(name, include_resources?, resource_prefix?, resource_limit?)` | Load one selected `SKILL.md` body plus compact `resource_count` and `resource_dirs`. |
| `read_resource(name, path, start_line?, end_line?, max_lines?, limit?, offset?)` | Read a bounded line slice (default 200 lines, cap 400 / 32 KiB) or paginate a resource directory (`path="."` or `"references/"`). |
| `install_skill(source, name?, dry_run?, on_conflict?)` | Install a validated skill from GitHub or a local folder into the primary central SkillLibrary (`on_conflict`: `skip` default or `rename`), sync metadata, and reload immediately. |
| `health()` | Report skill count, search mode, shadowed collisions, invalid skills, and disk drift status. |
| `reindex()` | Force a rescan and rebuild of the in-memory index. |

### `skillctl` Commands

| Command | Purpose |
| --- | --- |
| `skillctl init --library <path>` | Create clean `INVENTORY.md`, `ROUTING.md`, `skills.lock.json`, and `.gitignore`. |
| `skillctl migrate --dry-run` | Preview native folder migration (unique, identical duplicates, conflicts, `.system` skipped). |
| `skillctl migrate --apply` | Copy unique skills, archive (`.tar.gz`) & remove identical duplicates, protect conflicts (`--on-conflict skip\|keep-both\|ask`). |
| `skillctl connect --client auto [--auto-ingest] --dry-run \| --apply` | Auto-detect installed agents (Claude Code, Codex, Cursor, Gemini CLI, Antigravity), back up configs, and wire `skillrouter` safely (optionally enabling `--auto-ingest`). |
| `skillctl add <source>` | Install validated skill(s) from a local folder or GitHub repository (`owner/repo`, `owner/repo@skill`, URL). |
| `skillctl check-updates [--json] [skills...]` | Read-only check for upstream updates to GitHub-tracked skills in `skills.lock.json` (fast `ls-remote` pre-check, subpath-scoped commits/files/bounded `SKILL.md` diff, local conflict detection). |
| `skillctl update --all \| <name>` | Update GitHub-tracked skills recorded in `skills.lock.json` via atomic stage-and-swap. |
| `skillctl remove <name>` | Remove a skill after taking an automatic off-tree backup snapshot. |
| `skillctl doctor --strict` | Audit frontmatter, duplicates, relative links, symlinks, clutter, and metadata sync. |
| `skillctl sync-all [--check]` | Atomically synchronize `skills.lock.json`, `INVENTORY.md`, and fenced `ROUTING.md`. |
| `skillctl backups list \| restore` | List or restore pre-mutation snapshots stored in `$SKILLCTL_STATE_DIR/backups/`. |
| `skillctl backup-config <path>` | Save a timestamped backup of an external MCP configuration file. |

### Recommended Weekly Skill Update Workflow

Keep GitHub-installed skills fresh safely without blind auto-updates:

1. **Weekly read-only check:** Run `skillctl check-updates` (or `skillctl check-updates --json` for agents/scripts; pass specific skill names to narrow the check). This never edits any file in your library or executes scripts inside skills.
2. **Review the change summary:** Inspect each updated skill's commit messages, changed files within its `subpath`, bounded `SKILL.md` diff snippet, and any warnings (such as missing pinned commit history after a force-push or local modifications/conflicts).
3. **Approve before updating:** Ask the user which skills they want to upgrade, then apply only those chosen skills:

```bash
skillctl --root "$HOME/SkillLibrary" check-updates
# After reviewing the summary and confirming with the user:
skillctl --root "$HOME/SkillLibrary" update <chosen-skills>
```

---

## Optional Hybrid Semantic Retrieval

Point SkillRouter at any OpenAI-compatible embeddings endpoint:

```bash
export SKILLROUTER_EMBEDDING_URL=http://localhost:11434/v1/embeddings
export SKILLROUTER_EMBEDDING_MODEL=nomic-embed-text
# Optional:
export SKILLROUTER_EMBEDDING_API_KEY=...

skillrouter --skills-dir "$HOME/SkillLibrary"
```

If the endpoint becomes unavailable, SkillRouter degrades gracefully to local lexical retrieval and reports `degraded_reason` via `health()`.

---

## Security Model & Testing

- **Safe runtime & guarded installation:** `skillrouter` treats skills as data, never executes scripts inside skills, rejects path traversal and escaping symlinks during `install_skill` and `--auto-ingest`, re-verifies path containment on every read, and enforces file/response size caps.
- **Opt-in auto-ingest:** `--auto-ingest` is disabled by default (`--auto-ingest=false`); when explicitly enabled (`--auto-ingest-interval`, default `30s`), it monitors `~/.agents/skills`, `~/.claude/skills`, `~/.codex/skills`, `~/.cursor/skills`, `~/.gemini/skills`, and `~/.gemini/antigravity/skills`, protecting `.system`, `find-skills`, symlinks, and conflicts while archiving migrated copies before pruning.
- **Verified prebuilt releases & no blind deletion:** `install.sh` enforces SHA-256 verification against `checksums.txt` before installing; `skillctl` takes off-tree snapshots before mutations and writes verified `.tar.gz` archives before removing identical duplicates.

Run the test suite (Go 1.25+ for engine development tests; Python 3.10+ for CLI tests):

```bash
go test -race ./...
go vet ./...
python3 -B -m unittest discover -s tools/tests -v
```

Run the retrieval evaluation benchmarks (`eval/` and `benchmarks/`):

```bash
go run ./cmd/skillrouter-eval --skills-dir /path/to/skills --corpus eval/corpus.jsonl
python3 benchmarks/run_eval.py --binary "$HOME/.local/bin/skillrouter" --skills-dir /path/to/skills --suite benchmarks/dev_24.jsonl
```

---

## License & Acknowledgements

Released under the [MIT License](LICENSE). Built on top of the MIT-licensed [`mhingston/skillrouter`](https://github.com/mhingston/skillrouter) runtime retrieval engine, extended with Unicode/Arabic retrieval, calibrated abstention, progressive-disclosure paging, live auto-reload, and the `skillctl` lifecycle & safe migration suite.
