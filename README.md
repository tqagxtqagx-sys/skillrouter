# SkillRouter

[![CI](https://github.com/tqagxtqagx-sys/skillrouter/actions/workflows/ci.yml/badge.svg)](https://github.com/tqagxtqagx-sys/skillrouter/actions/workflows/ci.yml)
[![Release: v0.8.0](https://img.shields.io/badge/Release-v0.8.0-2ea44f.svg)](https://github.com/tqagxtqagx-sys/skillrouter/releases/tag/v0.8.0)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Platforms](https://img.shields.io/badge/Platforms-macOS%20%C2%B7%20Linux%20%C2%B7%20Windows%20CI-informational.svg)](docs/GUIDE.md#platform-support)

**Your agent has hundreds of skills. It only needs one at a time.**

SkillRouter keeps your whole skill library in one folder on your machine and hands your coding agent just the skill your task needs — nothing else. In a measured, reproducible benchmark, that cut token use by **about 50%** (5,221 → 2,597 tokens), without ever summarizing or compressing a skill.

Works with **Claude Code, Codex, Cursor, Gemini CLI, Antigravity, OpenCode, Copilot, and Pi** on macOS, Linux, and Windows.

## Install in about a minute

Give your agent the setup skill, then ask it to set up SkillRouter:

```bash
npx skills add tqagxtqagx-sys/skillrouter --skill install-skillrouter
```

That's it. Your agent downloads the pinned `v0.8.0` release, verifies its SHA-256 checksum, asks your consent before running anything, previews pulling your existing skills into one library folder, connects your agents, and verifies everything with a strict health check. No Go compiler needed — just Python 3.10+.

Prefer the terminal yourself?

```bash
git clone https://github.com/tqagxtqagx-sys/skillrouter.git && cd skillrouter
./install.sh                                   # verified binary + skillctl into ~/.local/bin
skillctl init --library "$HOME/SkillLibrary"
skillctl pull --dry-run                        # preview gathering your skills, then re-run with --apply
skillctl connect --client auto --dry-run       # preview detected agents, then re-run with --apply
skillctl doctor --strict                       # verify everything is healthy
```

On Windows, use the pinned PowerShell installer instead (it prints PATH instructions and only modifies PATH if you pass `-AddToPath`):

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -Version v0.8.0
& "$env:LOCALAPPDATA\skillrouter\bin\skillctl.cmd" init --library "$HOME\SkillLibrary"
& "$env:LOCALAPPDATA\skillrouter\bin\skillctl.cmd" doctor --strict
```

Windows is verified in clean `windows-latest` CI, which does not replace real-machine testing — real-world Windows feedback is welcome.

## How it works

Normally, every skill you install is advertised to your agent on every turn, so the prompt grows with your library. SkillRouter flips that:

```text
~/SkillLibrary/            ← all your skills, in one folder, outside native discovery
        │
        ▼
1. search_skills(query)    → 3 compact one-line summaries (or 0 if nothing fits)
2. read_skill(name)        → the exact, full SKILL.md — repeat reads are skipped
3. read_resource(...)      → only the lines of a reference file the task needs
```

Your agent talks to SkillRouter over MCP: a small local server (`skillrouter`, a prebuilt Go binary) that your agent starts automatically once connected. Search is local and in-memory (BM25F with Arabic/Unicode support), so it answers in under a millisecond with no external API calls. A companion CLI (`skillctl`, zero-dependency Python) handles setup, pulling skills into the library, update checks, and health audits — always preview-first, with backups before anything changes.

## Connect your agents

The setup skill above does this for you. Manually, one command auto-detects your installed agents, backs up their configs, and connects them:

```bash
skillctl connect --client auto --dry-run   # preview: 0 files modified
skillctl connect --client auto --apply     # back up configs and connect
```

Then restart your agent — SkillRouter's 9 tools (search, read, list, install, remove, update checks, health) appear automatically. One-line and manual config options for each client are in the [complete guide](docs/GUIDE.md#setup--connection-commands).

## What you get

- **Real token savings, measured:** ~50% across a default workflow, 89.7% on repeat skill reads, 83.5% on update checks. Reproduce it: `python3 benchmarks/token_bench.py --compare benchmarks/token_baseline_v071.json`
- **Safe by default:** dry-run previews, explicit consent, checksum-verified installs, backups before deletes, and `remove_skill` requires a confirm token.
- **One library, every agent:** pull skills from native agent folders, GitHub URLs, or local folders into a single `~/SkillLibrary` — originals are never touched.
- **Fast and local:** sub-millisecond search, optional semantic search with an incremental cache (unchanged skills cost 0 API calls), live reload when you edit a skill.
- **Kept up to date:** read-only weekly update checks with diffs and conflict detection; updates apply only with your approval.

## Documentation

- **[Complete guide](docs/GUIDE.md)** — every MCP tool, every `skillctl` command, security model, platform support, benchmarks, troubleshooting.
- **[AI setup skill](skills/install-skillrouter/SKILL.md)** — the step-by-step protocol your agent follows to install SkillRouter.
- **[find-skills](skills/find-skills/SKILL.md)** — a tiny bootstrap skill that teaches your agent when to search the library.
- Also listed on [Glama](https://glama.ai/mcp/servers/tqagxtqagx-sys/skillrouter) and [TensorBlock](https://www.tensorblock.co/mcp/servers/github-tqagxtqagx-sys-skillrouter-bc52c479), where you can inspect the tools before installing.

## License & acknowledgements

Released under the [MIT License](LICENSE). Built on top of the MIT-licensed [`mhingston/skillrouter`](https://github.com/mhingston/skillrouter) runtime retrieval engine, extended with Unicode/Arabic retrieval, calibrated abstention, progressive-disclosure paging, live auto-reload, direct MCP installation, opt-in auto-ingest, and the `skillctl` lifecycle & safe migration suite.
