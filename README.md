# SkillRouter

[![CI](https://github.com/tqagxtqagx-sys/skillrouter/actions/workflows/ci.yml/badge.svg)](https://github.com/tqagxtqagx-sys/skillrouter/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

**Keep large Agent Skill libraries out of recurring prompt context. Retrieve only the skill and lines a task actually needs.**

SkillRouter pairs two lightweight components:
1. **`skillrouter` (Go stdio MCP server):** Local, sub-millisecond Progressive Disclosure retrieval (`search_skills` → `read_skill` → bounded `read_resource`) with Unicode/Arabic support, calibrated abstention, and live auto-reload.
2. **`skillctl` (Python stdlib CLI):** Zero-dependency library lifecycle manager with `init`, safe `migrate` (`.tar.gz` archiving, conflict protection, `.system` exclusion), `add`, `update`, `remove`, off-tree snapshots, and `doctor --strict`.

Works with **Claude Code, Codex, Cursor, Gemini CLI, Antigravity, OpenCode, Copilot, Pi**, and any MCP-capable agent harness.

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

- **Zero-API local search by default:** BM25F scoring with Unicode & Arabic normalization/phrase mapping, calibrated confidence, abstention gate on vague/off-topic queries, and multi-skill diversity reranking.
- **Optional hybrid semantic retrieval:** Plug in any OpenAI-compatible embeddings endpoint (`Ollama`, `vLLM`, hosted APIs) via environment variables—no provider SDK lock-in and automatic lexical fallback.
- **Safe smart migration (`skillctl migrate`):**
  - Always excludes `.system`, `_system`, `builtin`, `builtins`, and dot-directories.
  - **Unique skills:** Copies cleanly to your central library and updates metadata.
  - **Identical duplicates** (same name & SHA-256): Packs into a verified `.tar.gz` archive **first**, then removes legacy duplicates (no blind deletion).
  - **Conflicts** (same name, different content): Never auto-deleted—reports clearly and supports `--on-conflict skip`, `--on-conflict keep-both`, or interactive `--on-conflict ask`.
- **Integrity & strict health checks (`skillctl doctor --strict`):** Validates YAML frontmatter, shadowed names, broken relative links, dangling symlinks, clutter (`__pycache__`, `.DS_Store`), >25 MB asset pins, and lockfile/inventory/routing sync.

---

## Installation

### Option A: Let Your AI Agent Install It Automatically (Recommended)

This repository includes a root [`SKILL.md`](SKILL.md) installer guide. Give your AI coding agent (Claude Code, Codex, Cursor, Gemini, Antigravity, etc.) the cloned repository and tell it:

> Read `SKILL.md` in this repository and follow every step to install SkillRouter, preview `migrate --dry-run` before applying, build the binary, back up and wire my MCP config, and verify with `skillctl doctor --strict`.

The agent will initialize `~/SkillLibrary`, show you the read-only migration report first, wait for your confirmation, build `skillrouter`, back up your MCP config before editing, and verify everything strictly.

### Option B: Manual Installation

Requires **Go 1.25+** and **Python 3.10+** (stdlib only, no `pip install`).

```bash
# 1. Clone and build the MCP server
git clone https://github.com/tqagxtqagx-sys/skillrouter.git
cd skillrouter
mkdir -p "$HOME/.local/bin"
go build -o "$HOME/.local/bin/skillrouter" ./cmd/skillrouter

# 2. Initialize a clean centralized SkillLibrary (defaults to ~/SkillLibrary)
python3 tools/skillctl.py init --library "$HOME/SkillLibrary"

# 3. Preview migration from existing native folders (~/.claude/skills, ~/.codex/skills, etc.)
python3 tools/skillctl.py --root "$HOME/SkillLibrary" migrate --dry-run

# 4. Apply migration safely (add --prune-migrated to also archive & clean legacy copies of unique skills)
python3 tools/skillctl.py --root "$HOME/SkillLibrary" migrate --apply --on-conflict skip

# 5. Verify library health strictly
python3 tools/skillctl.py --root "$HOME/SkillLibrary" doctor --strict
```

#### Wire into your MCP client

Back up your existing agent config first:

```bash
python3 tools/skillctl.py backup-config /path/to/your-mcp-config.json
```

Then add `skillrouter` as a stdio MCP server:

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

Or for TOML clients such as Codex (`~/.codex/config.toml`):

```toml
[mcp_servers.skillrouter]
command = "/ABSOLUTE/PATH/TO/.local/bin/skillrouter"
args = ["--skills-dir", "/ABSOLUTE/PATH/TO/SkillLibrary"]
```

You can also pass multiple roots (`--skills-dir ~/skills/team --skills-dir ~/SkillLibrary`) or set `SKILLROUTER_SKILLS_DIRS` using your OS path separator (`:` on macOS/Linux, `;` on Windows).

---

## Try It Right Away with `examples/`

The repository includes two lightweight sample skills in [`examples/`](examples/) (`api-design` and `code-review`):

```bash
go build -o /tmp/skillrouter ./cmd/skillrouter
/tmp/skillrouter --skills-dir ./examples
```

Or install them into a test library:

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
| `health()` | Report skill count, search mode, shadowed collisions, invalid skills, and disk drift status. |
| `reindex()` | Force a rescan and rebuild of the in-memory index. |

### `skillctl` Commands

| Command | Purpose |
| --- | --- |
| `skillctl init --library <path>` | Create clean `INVENTORY.md`, `ROUTING.md`, `skills.lock.json`, and `.gitignore`. |
| `skillctl migrate --dry-run` | Preview native folder migration (unique, identical duplicates, conflicts, `.system` skipped). |
| `skillctl migrate --apply` | Copy unique skills, archive (`.tar.gz`) & remove identical duplicates, protect conflicts (`--on-conflict skip\|keep-both\|ask`). |
| `skillctl add <source>` | Install validated skill(s) from a local folder or GitHub repository (`owner/repo`, `owner/repo@skill`, URL). |
| `skillctl update --all \| <name>` | Update GitHub-tracked skills recorded in `skills.lock.json` via atomic stage-and-swap. |
| `skillctl remove <name>` | Remove a skill after taking an automatic off-tree backup snapshot. |
| `skillctl doctor --strict` | Audit frontmatter, duplicates, relative links, symlinks, clutter, and metadata sync. |
| `skillctl sync-all [--check]` | Atomically synchronize `skills.lock.json`, `INVENTORY.md`, and fenced `ROUTING.md`. |
| `skillctl backups list \| restore` | List or restore pre-mutation snapshots stored in `$SKILLCTL_STATE_DIR/backups/`. |
| `skillctl backup-config <path>` | Save a timestamped backup of an external MCP configuration file. |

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

- **Read-only runtime:** `skillrouter` treats skills as data, never executes scripts, ignores symlinked skill/resource files, re-verifies path containment on every read, and enforces file/response size caps.
- **No blind deletion:** `skillctl` takes off-tree backup snapshots before mutations and writes verified `.tar.gz` archives before removing identical duplicates.

Run the full test suite:

```bash
go test -race ./...
go vet ./...
python3 -B -m unittest discover -s tools/tests -v
```

Run the retrieval evaluation benchmarks (`eval/` and `benchmarks/`):

```bash
go run ./cmd/skillrouter-eval --skills-dir /path/to/skills --corpus eval/corpus.jsonl
python3 benchmarks/run_eval.py --binary /path/to/skillrouter --skills-dir /path/to/skills --suite benchmarks/dev_24.jsonl
```

---

## License & Acknowledgements

Released under the [MIT License](LICENSE). Built on top of the MIT-licensed [`mhingston/skillrouter`](https://github.com/mhingston/skillrouter) runtime retrieval engine, extended with Unicode/Arabic retrieval, calibrated abstention, progressive-disclosure paging, live auto-reload, and the `skillctl` lifecycle & safe migration suite.
