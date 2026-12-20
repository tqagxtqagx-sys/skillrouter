# SkillRouter

[![Indexed on TensorBlock MCP Index](https://mcp-index.tensorblock.co/v1/servers/github-tqagxtqagx-sys-skillrouter-bc52c479/badge.svg)](https://www.tensorblock.co/mcp/servers/github-tqagxtqagx-sys-skillrouter-bc52c479)

[![CI](https://github.com/tqagxtqagx-sys/skillrouter/actions/workflows/ci.yml/badge.svg)](https://github.com/tqagxtqagx-sys/skillrouter/actions/workflows/ci.yml)
[![Release: v0.8.0](https://img.shields.io/badge/Release-v0.8.0-2ea44f.svg)](https://github.com/tqagxtqagx-sys/skillrouter/releases/tag/v0.8.0)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Platforms](https://img.shields.io/badge/Platforms-macOS%20%26%20Linux%20CI%20%C2%B7%20Windows%20prebuilt-informational.svg)](docs/GUIDE.md#platform-support)
[![SkillRouter MCP server – quality and maintenance score on Glama](https://glama.ai/mcp/servers/tqagxtqagx-sys/skillrouter/badges/score.svg)](https://glama.ai/mcp/servers/tqagxtqagx-sys/skillrouter)

**Keep large Agent Skill libraries out of recurring prompt context. Retrieve only the skill and lines a task actually needs.**

SkillRouter pairs a **prebuilt sub-millisecond Go MCP server (`skillrouter`)** with a **zero-dependency Python 3.10+ stdlib CLI (`skillctl`)** for safe migration, update inspection, lockfile tracking, and strict health checks across standalone coding agents: **Claude Code, Codex, Cursor, Gemini CLI, Antigravity, OpenCode, Copilot, and Pi**.

> **Platform status (transparent):** Tested end-to-end on **macOS** (`arm64`, `amd64`) and verified continuously on both **`macos-latest` and `ubuntu-latest` in GitHub Actions CI**. Prebuilt static binaries are published for **macOS**, **Linux** (`amd64`, `arm64`), and **Windows** (`amd64`, cross-compiled in CI). Feedback and real-world reports from Linux and Windows users are very welcome — see [Platform Support](docs/GUIDE.md#platform-support).

> **Looking for the full manual?** Read the **[Complete SkillRouter & `skillctl` Guide (`docs/GUIDE.md`)](docs/GUIDE.md)** for every MCP tool, every CLI command, weekly update workflows, `--auto-ingest` safety rules, hybrid semantic search, benchmarks, and troubleshooting.

---

## Quick Start (30 Seconds)

### Option A — Let Your AI Set It Up

**No Go compiler required.** Install the [`skills/install-skillrouter`](skills/install-skillrouter/SKILL.md) setup skill directly into your coding agent (**Claude Code, Codex, Cursor, Gemini CLI, Antigravity**, etc.):

```bash
npx skills add tqagxtqagx-sys/skillrouter --skill install-skillrouter
```

Then ask your agent to set up SkillRouter (it works from any directory without cloning this repository—downloading `install.sh` and `checksums.txt` from the pinned `v0.8.0` GitHub Release assets, verifying SHA-256, asking for explicit consent before running, previewing `pull` and `connect` with `--dry-run`, and verifying with `skillctl doctor --strict`).

Or paste this prompt directly (follows [`skills/install-skillrouter/SKILL.md`](skills/install-skillrouter/SKILL.md)):

```text
Follow skills/install-skillrouter/SKILL.md from https://github.com/tqagxtqagx-sys/skillrouter to set up SkillRouter for me: first check if I already have a central skill library before creating ~/SkillLibrary, verify install.sh against v0.8.0 Release checksums.txt and ask my consent before running it (no Go required), preview `skillctl pull --dry-run` before `--apply`, preview `skillctl connect --client auto --dry-run` before `--apply`, and verify with `skillctl doctor --strict`.
```

### Option B — Terminal Commands

Requires only **Python 3.10+** for `skillctl` (static Go binary downloaded & SHA-256 verified automatically):

```bash
git clone https://github.com/tqagxtqagx-sys/skillrouter.git && cd skillrouter
./install.sh                                      # Installs verified skillrouter + skillctl into ~/.local/bin
skillctl init --library "$HOME/SkillLibrary"
skillctl pull --dry-run                           # Preview non-destructive skill pull, then re-run with --apply
skillctl connect --client auto --dry-run          # Preview detected agents, then re-run with --apply
skillctl doctor --strict                          # Verify library integrity & metadata sync
```

*(Prefer building from source with Go 1.25+? Run `./install.sh --from-source`.)*

### Option C — Windows PowerShell (`install.ps1`)

Requires only **Python 3.10+** for `skillctl` (`install.ps1` downloads a pinned release tag, verifies SHA-256 against `checksums.txt`, extracts `skillrouter.exe` + `skillctl.pyz` + `skillctl.cmd` into `%LOCALAPPDATA%\skillrouter\bin`, and prints PATH instructions without modifying PATH unless `-AddToPath` is passed explicitly):

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -Version v0.8.0
# Optional: pass -AddToPath to append %LOCALAPPDATA%\skillrouter\bin to your User PATH only
& "$env:LOCALAPPDATA\skillrouter\bin\skillctl.cmd" init --library "$HOME\SkillLibrary"
& "$env:LOCALAPPDATA\skillrouter\bin\skillctl.cmd" doctor --strict
```

> **Windows testing note:** Windows builds, `install.ps1`, `skillctl.pyz`/`skillctl.cmd`, and `skillctl doctor --strict` are verified in clean `windows-latest` GitHub Actions CI, which does not replace real-machine testing across diverse Windows environments and MCP clients. Real-world Windows feedback is welcome.

---

## How Progressive Disclosure Saves Tokens

Native agent skill directories advertise every installed skill on every turn and often load entire descriptions or reference files upfront. SkillRouter keeps your library outside native discovery and loads only what the current task requires in three bounded steps:

```text
Without SkillRouter (Native Discovery)        With SkillRouter (Progressive Disclosure)

~/.claude/skills, ~/.codex/skills, ...        ~/SkillLibrary/ (outside native discovery)
┌────────────────────────────────────┐        ┌────────────────────────────────────────┐
│ All installed skills advertised on │        │ 330+ skills indexed locally in memory  │
│ every turn + verbose skill dumps   │        └───────────────────┬────────────────────┘
└─────────────────┬──────────────────┘                            │
                  ▼                                    1. search_skills(query)
        Growing prompt overhead                        → default 3 compact 1-line summaries (≤160 chars, max 10)
                                                       → 0 results on vague/off-topic queries
                                                                  │
                                                       2. read_skill(name)
                                                       → lossless SKILL.md + content_hash (if_none_match skips repeats)
                                                       → optional toc_only / section for huge skills
                                                                  │
                                                       3. read_resource(name, path, lines)
                                                       → bounded slices (default 200, cap 400 lines)
```

### Measured Token Savings (Lossless, Reproducible Benchmark)

SkillRouter **never summarizes or lossily compresses `SKILL.md` instructions**. Token savings come purely from protocol hygiene and progressive disclosure: smaller default search fan-out (`5 → 3`, max stays `10`), conditional caching on `read_skill` (`content_hash` + `if_none_match`), hiding `up_to_date` entries by default in `check_updates` (`include_up_to_date` opt-in while preserving `up_to_date_count` and surfacing any local conflicts), shorter MCP instructions/tool schemas, and omitting zero-value or duplicated response fields.

Reproducible offline benchmark via [`benchmarks/token_bench.py`](benchmarks/token_bench.py) (20-skill self-contained fixture with local Git repos, real stdio MCP JSON-RPC, deterministic `ceil(chars / 4)` token estimate; raw JSON saved in [`benchmarks/token_baseline_v071.json`](benchmarks/token_baseline_v071.json) and [`benchmarks/token_after_v080.json`](benchmarks/token_after_v080.json)):

| Scenario | Before (`v0.7.1`) | After (`v0.8.0`) | Delta | Savings |
| --- | ---: | ---: | ---: | ---: |
| MCP bootstrap (`instructions` + 9 tool schemas) | 1,308 tok | 1,241 tok | -67 tok | **5.1%** |
| `search_skills` (3 multi-match queries, default limit `5 → 3`) | 688 tok | 419 tok | -269 tok | **39.1%** |
| `read_skill` first load (2 skills, lossless full body) | 390 tok | 401 tok | +11 tok | -2.8%* |
| `read_skill` repeat load (2 unchanged skills, `if_none_match`) | 390 tok | 40 tok | -350 tok | **89.7%** |
| `check_updates` (20 tracked: 1 update, 19 up-to-date hidden) | 2,165 tok | 358 tok | -1,807 tok | **83.5%** |
| `install_skill` flow (preview w/ files + apply, deduplicated) | 280 tok | 138 tok | -142 tok | **50.7%** |
| **Total default workflow** | **5,221 tok** | **2,597 tok** | **-2,624 tok** | **50.3%** |
| *Optional huge skill (`toc_only` + `section`, opt-in only)* | *3,482 tok* | *843 tok* | *-2,639 tok* | ***75.8%*** |
| *`list_skills` (new: 20-skill page `46.6` tok/skill; `prefix=api-` 5-item page `241` tok)* | *N/A* | *933 tok* | *—* | *—* |

*\*First `read_skill` load returns the exact byte-for-byte `SKILL.md` body plus a 16-char `content_hash` (+11 tok across 2 skills), unlocking 89.7% savings on repeat reads (combined first + repeat: 780 → 441 tok, **43.5% savings**). Reproduce locally:*

```bash
python3 benchmarks/token_bench.py --compare benchmarks/token_baseline_v071.json
```

*(Note: `check_updates` and `install_skill` responses include temporary fixture root paths, so absolute byte counts vary slightly with OS temp-directory path length; `mcp_bootstrap`, `search_skills`, and `read_skill` are OS-independent.)*

### Runtime Characteristics

| Operation / Metric | Scope & Mechanism | Behavior |
| --- | --- | --- |
| **`search_skills` payload** | Compact 1-line summaries (≤160 chars, default 3, max 10) | Abstains (`[]`) on vague/off-topic queries |
| **`read_skill` payload** | Lossless `SKILL.md` body + `content_hash` + compact `resource_dirs` | `if_none_match` returns `not_modified: true` without resending body; optional `toc_only`/`section` for huge skills |
| **`read_resource` payload** | Bounded line-range reads (default 200 lines, cap 400 lines / 32 KiB) | Streams text slices without dumping full files |
| **Lexical search latency** | Local in-memory BM25F + Unicode/Arabic retrieval, zero external API calls | **< 1 ms** in-process |
| **Native discovery footprint** | Skills stored in `~/SkillLibrary` outside native agent directories | **Constant footprint** (0 native skills via MCP, or 1 tiny `find-skills` bootstrap skill) |
| **Live catalogue reload** | Automatic stat-signature check (2s TTL + singleflight reload) | **Automatic** (no MCP restart needed after skill edits) |

---

## Key Features

- **Zero-Go verified install (macOS, Linux, Windows):** Static `CGO_ENABLED=0` binaries with mandatory SHA-256 verification via [`install.sh`](install.sh) and pinned [`install.ps1`](install.ps1) (print-only PATH by default; explicit `-AddToPath`), pairing each release binary with the standalone `skillctl.pyz` zipapp (plus `skillctl.cmd` on Windows, zero pip/venv).
- **Sub-millisecond local retrieval & incremental embeddings cache:** BM25F scoring with Unicode/Arabic normalization, calibrated abstention, multi-skill diversity reranking, and optional OpenAI-compatible [hybrid semantic search](docs/GUIDE.md#hybrid-semantic-search) backed by an atomic cross-platform disk cache (`os.UserCacheDir`, user-only permissions: `0600` POSIX / current-user DACL Windows) keyed by `(embedding_id, content_sha256)` so unchanged skills require 0 API calls (`cache_hits`/`cache_misses` in `health`/`reindex`).
- **Full MCP lifecycle (`list_skills`, `install_skill`, `remove_skill`):** Paginated `list_skills` (default 30 / max 100, `prefix`/`source` filters, 160-char description cap), unified non-destructive `install_skill` / `skillctl pull` (native agent folders, GitHub repo/tree/blob URLs, local folders; dry-run preview with script warnings), and safe `remove_skill` (`dry_run: true` preview + confirm token + automatic pre-delete backup; protects library root and `.system`).
- **Safe smart migration (`skillctl migrate`):** Always protects `.system` / built-in dirs, preserves legitimate `https://github.com/...` `.git` provenance in `skills.lock.json`, supports `--keep-originals` copy-only mode or verified `.tar.gz` archival before pruning duplicates, and never auto-deletes conflicts (`skip`, `keep-both`, or `ask`).
- **Direct MCP installs & opt-in auto-ingest:** Install or pull validated skills from GitHub, local folders, or `"agents"` via `install_skill` (`dry_run` defaults to `true` for safe preview with files & executable-script warnings; pass `dry_run: false` after explicit user confirmation) with instant reload, or enable the opt-in [`--auto-ingest` watcher](docs/GUIDE.md#optional-auto-ingest-watcher) across all 10 standard native agent folders with `.tar.gz` backups and strict symlink/bootstrap protection.
- **Real weekly read-only update checks (`check_updates` MCP tool + `skillctl check-updates` + `schedule-updates`):** Fast `git ls-remote` pre-check, subpath-scoped commit/file/`SKILL.md` diffs, local conflict detection, automatic 7-day due tracking in `health()` (`last_update_check_at` / `updates_check_due`), optional read-only weekly scheduling (`skillctl schedule-updates`), and human-approved atomic updates via `skillctl update`.
- **Strict auditing & off-tree backups:** `skillctl doctor --strict` catches frontmatter errors, shadowed names, broken relative links, dangling symlinks, clutter, >25 MB assets, and metadata drift; pre-mutation snapshots are saved automatically under `~/.local/state/skillctl/`.

---

## Connect Your Agents (3 Ways)

### 1. Automatic Connect (Recommended)

Auto-detects installed clients among **Claude Code, Codex, Cursor, Gemini CLI, and Antigravity**, backs up existing configs automatically, and writes real expanded paths:

```bash
skillctl connect --client auto --dry-run   # Preview detected agents (0 files modified)
skillctl connect --client auto --apply     # Back up configs and connect detected agents

# Optional: add --auto-ingest to sweep newly installed native skills safely into ~/SkillLibrary
skillctl connect --client auto --auto-ingest --dry-run
```

*(Target a single client with `--client claude|codex|cursor|gemini|antigravity`, or see [docs/GUIDE.md](docs/GUIDE.md#skillctl-cli-reference) for OpenCode, Copilot, and Pi.)*

### 2. One-Line CLI Commands (Claude Code & Codex)

```bash
# Claude Code
claude mcp add --scope user skillrouter -- "$HOME/.local/bin/skillrouter" --skills-dir "$HOME/SkillLibrary"

# Codex
codex mcp add skillrouter -- "$HOME/.local/bin/skillrouter" --skills-dir "$HOME/SkillLibrary"
```

### 3. Manual Configuration (JSON / TOML)

<details>
<summary>Show JSON &amp; TOML config snippets (Claude Code, Cursor, Gemini CLI, Antigravity, Codex)</summary>

Back up your config first with `skillctl backup-config <path>`, and replace `/path/to/home` with your real expanded `$HOME` path:

- **Claude Code:** `~/.claude.json`
- **Cursor:** `~/.cursor/mcp.json`
- **Gemini CLI:** `~/.gemini/settings.json`
- **Antigravity:** `~/.gemini/antigravity/mcp_config.json`
- **Codex:** `~/.codex/config.toml`

**JSON (`mcpServers`):**

```json
{
  "mcpServers": {
    "skillrouter": {
      "command": "/path/to/home/.local/bin/skillrouter",
      "args": ["--skills-dir", "/path/to/home/SkillLibrary"]
    }
  }
}
```

**TOML (Codex `~/.codex/config.toml`):**

```toml
[mcp_servers.skillrouter]
command = "/path/to/home/.local/bin/skillrouter"
args = ["--skills-dir", "/path/to/home/SkillLibrary"]
```

Multiple skill roots are supported via repeated `--skills-dir` flags or `SKILLROUTER_SKILLS_DIRS`.

</details>

---

## Example Terminal Output

### Previewing Auto-Connect (`skillctl connect --client auto --dry-run`)

```text
$ skillctl connect --client auto --dry-run
SkillRouter Connect [DRY-RUN]
  Client selector:   auto
  Server name:       skillrouter
  Auto-ingest:       disabled (default)
  SkillRouter bin:   /home/user/.local/bin/skillrouter
  SkillLibrary root: /home/user/SkillLibrary
  Target clients (3):
    - Claude Code (claude): would add -> /home/user/.claude.json
    - Codex (codex): would add -> /home/user/.codex/config.toml
    - Cursor (cursor): would add -> /home/user/.cursor/mcp.json
  Not detected (skipped): gemini, antigravity
  Dry-run complete: 0 files modified. Re-run with --apply to execute.
```

### Read-Only Update Inspection (`skillctl check-updates`)

Using sample skills from [`examples/`](examples/) (`api-design` and `code-review`):

```text
$ skillctl check-updates
SkillLibrary Update Check (read-only)
  Root:            /home/user/SkillLibrary
  Checked:         2 GitHub skill(s) across 1 repo(s) (0 unchanged via ls-remote, 1 inspected)
  Updates found:   1
  Up-to-date:      1 (1 unchanged in subpath despite repo commits)
  Local conflicts: 0
  Errors:          0

Updates Available (1):
  - api-design (a1b2c3d4 -> e5f60718) [example-org/agent-skills @ main, subpath: examples/api-design]
    Commits (1):
      - e5f60718 (2026-04-10): docs(api-design): add rate-limit Retry-After guidance
    Changed files (2):
      - M SKILL.md
      - M references/checklist.md
    SKILL.md diff (+1 / -0):
      @@ -20,3 +20,4 @@
       3. **Idempotent writes:** Require `Idempotency-Key` headers on non-idempotent `POST` endpoints that mutate state or trigger billing.
       4. **Consistent error envelopes:** Return machine-readable error codes (`code`, `message`, `details`, `request_id`) with accurate `4xx`/`5xx` status codes.
       5. **Backward-compatible evolution:** Prefer additive fields; version breaking contract changes explicitly.
      +6. **Explicit rate limits:** Return `429` with standard `Retry-After` headers on throttled endpoints.

  Next step (read-only check; 0 files modified — review above before updating):
    skillctl update api-design
```

---

## Try It Locally with `examples/`

The two bundled sample fixtures ([`examples/api-design`](examples/api-design/SKILL.md.example) and [`examples/code-review`](examples/code-review/SKILL.md.example)) use the `.example` suffix so skill installers like `npx skills add` discover only the real skills under `skills/`. Copy them into a temporary folder with `SKILL.md` to test locally:

```bash
./install.sh
DEMO_DIR="$(mktemp -d)"
cp -R ./examples/* "$DEMO_DIR/"
for f in "$DEMO_DIR"/*/SKILL.md.example; do mv "$f" "${f%.example}"; done
"$HOME/.local/bin/skillrouter" --skills-dir "$DEMO_DIR"
```

### Glama MCP Directory

SkillRouter is listed on the [Glama MCP Server Directory](https://glama.ai/mcp/servers/tqagxtqagx-sys/skillrouter), where you can browse its 9 MCP tools, inspect its quality and maintenance score, or test the server online with [MCP Inspector](https://glama.ai/mcp/inspector) before installing:

[![SkillRouter MCP server – quality and maintenance score on Glama](https://glama.ai/mcp/servers/tqagxtqagx-sys/skillrouter/badges/card.svg)](https://glama.ai/mcp/servers/tqagxtqagx-sys/skillrouter)

---

## Documentation

| Guide | What's Inside |
| --- | --- |
| **[Complete Guide (`docs/GUIDE.md`)](docs/GUIDE.md)** | Full architecture, all 9 [MCP tools](docs/GUIDE.md#mcp-tools-reference), all [`skillctl` commands](docs/GUIDE.md#skillctl-cli-reference), [weekly update workflow](docs/GUIDE.md#safe-weekly-update-workflow), [`--auto-ingest` rules](docs/GUIDE.md#optional-auto-ingest-watcher), [hybrid semantic search](docs/GUIDE.md#hybrid-semantic-search), [platform support](docs/GUIDE.md#platform-support), [security model](docs/GUIDE.md#security-model), [benchmarks & tests](docs/GUIDE.md#benchmarks-and-testing), and [troubleshooting](docs/GUIDE.md#troubleshooting). |
| **[AI Setup Skill (`skills/install-skillrouter`)](skills/install-skillrouter/SKILL.md)** | Step-by-step automated installation, migration, and verification protocol for coding agents. |
| **[Retrieval Eval (`eval/README.md`)](eval/README.md)** | Harness-agnostic evaluation corpus, protected holdout design, and lexical baseline metrics. |

---

## License & Acknowledgements

Released under the [MIT License](LICENSE). Built on top of the MIT-licensed [`mhingston/skillrouter`](https://github.com/mhingston/skillrouter) runtime retrieval engine, extended with Unicode/Arabic retrieval, calibrated abstention, progressive-disclosure paging, live auto-reload, direct MCP installation, opt-in auto-ingest, and the `skillctl` lifecycle & safe migration suite.
