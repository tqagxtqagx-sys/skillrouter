---
name: install-skillrouter
description: Install and configure SkillRouter MCP server and a centralized skill library when you have too many skills causing prompt token overhead, without requiring Go. Use when asked to set up SkillRouter, manage a large skill library, cut token overhead, install the prebuilt binary and skillctl, migrate scattered native agent skills, auto-connect agent MCP configs with automatic backups, and verify health with skillctl doctor --strict.
license: MIT
compatibility: Requires Python 3.10+ and curl/tar on macOS or Linux (Go is not required).
metadata:
  author: tqagxtqagx-sys
  version: "0.7.1"
---

# SkillRouter Automated Setup & Safe Migration

Follow this exact sequence whenever a user asks you to install and configure SkillRouter—whether running inside a local checkout or from any other working directory.

## Safety Rules (Non-Negotiable)

1. **Ask/check for an existing central skill library first.** Before creating `~/SkillLibrary`, always ask the user (and check `$SKILL_LIBRARY_ROOT`) whether they already maintain a centralized skills library elsewhere.
2. **Download only from pinned `v0.7.1` Release assets, verify SHA-256, and get explicit consent before running `install.sh`.** When not inside a local `skillrouter` repository checkout, fetch `install.sh` and `checksums.txt` ONLY from the `v0.7.1` GitHub Release assets (NEVER from `main` or `raw.githubusercontent.com`), verify `install.sh`'s SHA-256 digest before execution, stop immediately on any download failure or checksum mismatch, wait for explicit user consent before executing, and delete the temporary directory afterward. Do NOT ask the user to install Go.
3. **Never delete files blindly.** Always run `migrate --dry-run` first and present the full report to the user before running `--apply`.
4. **Never touch `.system` or built-in harness directories.** `skillctl migrate` excludes `.system`, `_system`, `builtin`, `builtins`, and dot-directories automatically; never bypass this.
5. **Never auto-resolve conflicts silently.** If two skills share the same name with different content, display them clearly and ask the user whether to skip (`--on-conflict skip`) or preserve both as disambiguated copies (`--on-conflict keep-both`).
6. **Preview and back up external agent configs before editing.** Run `skillctl connect --client auto --dry-run` first, wait for user approval, and then run `--apply` (which automatically calls `backup-config` before modifying any existing file). For any manual edit, run `skillctl backup-config <path>` first.
7. **Use real expanded paths only.** Never leave placeholder strings like `/ABSOLUTE/PATH/TO/...` in any config file.
8. **Review updates before applying.** Never auto-update third-party skills silently; use the read-only weekly update workflow in [references/weekly-maintenance.md](references/weekly-maintenance.md).

---

## Step 0: Acquire & Verify `install.sh` (Safe Pinned Release Flow)

First check whether the current working directory is already a local `skillrouter` repository checkout (`[ -f ./install.sh ] && [ -f ./cmd/skillrouter/main.go ]`):

- **If inside a local `skillrouter` checkout:** Use `./install.sh --version v0.7.1` after confirming explicit user consent in Step 2.
- **If NOT inside a `skillrouter` checkout (e.g., installed via `npx skills add` or running from any folder):**
  1. Download `install.sh` and `checksums.txt` **ONLY from the pinned `v0.7.1` GitHub Release assets** (never from `main` or any branch URL) into a fresh temporary directory, and verify `install.sh`'s SHA-256 checksum against `checksums.txt`:

```bash
RELEASE_TAG="v0.7.1"
RELEASE_BASE="https://github.com/tqagxtqagx-sys/skillrouter/releases/download/${RELEASE_TAG}"
TMP_DIR="$(mktemp -d)"

# Download ONLY from pinned v0.7.1 Release assets (never main)
if ! curl -fsSL -o "${TMP_DIR}/install.sh" "${RELEASE_BASE}/install.sh" \
   || ! curl -fsSL -o "${TMP_DIR}/checksums.txt" "${RELEASE_BASE}/checksums.txt"; then
  echo "ERROR: Failed to download v0.7.1 release assets. Stopping; never running unverified scripts." >&2
  rm -rf "${TMP_DIR}"
  exit 1
fi

# Verify SHA-256 of install.sh against checksums.txt (macOS shasum or Linux sha256sum)
EXPECTED_SHA="$(awk '$2 == "install.sh" || $2 == "*install.sh" { print tolower($1); exit }' "${TMP_DIR}/checksums.txt")"
if [ -z "${EXPECTED_SHA}" ]; then
  echo "ERROR: install.sh entry missing from checksums.txt. Stopping; refusing to run." >&2
  rm -rf "${TMP_DIR}"
  exit 1
fi
if command -v sha256sum >/dev/null 2>&1; then
  ACTUAL_SHA="$(sha256sum "${TMP_DIR}/install.sh" | awk '{print tolower($1)}')"
else
  ACTUAL_SHA="$(shasum -a 256 "${TMP_DIR}/install.sh" | awk '{print tolower($1)}')"
fi
if [ "${ACTUAL_SHA}" != "${EXPECTED_SHA}" ]; then
  echo "ERROR: SHA-256 mismatch for install.sh (expected=${EXPECTED_SHA}, actual=${ACTUAL_SHA}). Stopping; refusing to run." >&2
  rm -rf "${TMP_DIR}"
  exit 1
fi

echo "Verified install.sh (sha256=${ACTUAL_SHA}) from release ${RELEASE_TAG} at ${TMP_DIR}/install.sh"
```

  2. **Failure branches (fail closed):**
     - **Download failure:** STOP immediately, clean up `${TMP_DIR}`, report the exact error, and **never** run a partial file or fall back to `main`.
     - **Checksum mismatch or missing entry:** STOP immediately, delete `${TMP_DIR}`, **never** execute `install.sh`, and warn the user about corruption or tampering.
  3. **Explicit user consent (mandatory):** Before executing `install.sh`, show the user:
     - Release tag: `v0.7.1` (`https://github.com/tqagxtqagx-sys/skillrouter/releases/tag/v0.7.1`)
     - Verified SHA-256 digest of `install.sh`
     - Exact command to run: `sh "${TMP_DIR}/install.sh" --version v0.7.1` (which installs `~/.local/bin/skillrouter` and `~/.local/bin/skillctl` after verifying the platform archive SHA-256 against `v0.7.1` `checksums.txt`)
     - Wait for explicit user approval. If the user declines, delete `${TMP_DIR}` (`rm -rf "${TMP_DIR}"`) and stop cleanly.

---

## Step 1: Check for an Existing Central Skill Library & Python Prerequisite

1. **Before creating `~/SkillLibrary`**, check whether `$SKILL_LIBRARY_ROOT` is already set and ask the user if they already maintain a centralized skill library they want to reuse (for example, `~/SkillLibrary`, `~/skills`, or another custom path).
   - If the user already has a central library, set `SKILL_LIBRARY_ROOT` to that existing path.
   - Only create `$HOME/SkillLibrary` after confirming the user does not already have a central library (or prefers the default path).
2. Verify Python 3.10+ (`curl` and `tar` are standard on macOS/Linux; **do not ask the user to install Go**):

```bash
python3 --version
export SKILL_LIBRARY_ROOT="${SKILL_LIBRARY_ROOT:-$HOME/SkillLibrary}"
```

---

## Step 2: Run Verified `install.sh` & Clean Up Temp Directory

Only **after** Step 0 SHA-256 verification succeeded AND the user gave explicit consent, run the installer and remove `${TMP_DIR}` immediately afterward (whether it succeeds or fails):

```bash
# Outside a local repo checkout (using the Step 0 verified temp copy):
sh "${TMP_DIR}/install.sh" --version v0.7.1
INSTALL_RC=$?
rm -rf "${TMP_DIR}"
if [ "${INSTALL_RC}" -ne 0 ]; then
  echo "ERROR: install.sh exited with code ${INSTALL_RC}. See Failure & Rollback." >&2
  exit "${INSTALL_RC}"
fi

# (Or if running inside a local skillrouter repo checkout after user consent:)
# chmod +x ./install.sh && ./install.sh --version v0.7.1

"$HOME/.local/bin/skillrouter" --version
"$HOME/.local/bin/skillctl" --help
```

If `install.sh` fails, stop and follow [Failure & Rollback](#failure--rollback) below.

*(Windows PowerShell users without POSIX `sh` can download `skillrouter_windows_amd64.zip` and `checksums.txt` directly from `https://github.com/tqagxtqagx-sys/skillrouter/releases/tag/v0.7.1`, verify with `Get-FileHash -Algorithm SHA256`, and extract `skillrouter.exe` and `skillctl.py`.)*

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
3. Optionally pass `--prune-migrated` so originals of newly copied unique skills are also safely archived (`.tar.gz`) and removed from native folders to immediately eliminate recurring prompt token overhead?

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

*(Optional opt-in auto-ingest: ask the user if they want `skillrouter` to periodically sweep newly installed skills from all 10 native agent folders into `$SKILL_LIBRARY_ROOT` with `.tar.gz` backups while protecting `.system`, `find-skills`, symlinks, and conflicts. If they opt in, pass `--auto-ingest` to `skillctl connect`; re-running without `--auto-ingest` disables it cleanly. To target a single client explicitly, pass `--client claude|codex|cursor|gemini|antigravity`. For T3 Code or another custom harness, use its MCP server registration tool or take a backup with `skillctl backup-config <path>` before manual edits.)*

4. **(Ongoing skill installs via MCP):** Once connected, whenever the user asks to install or add a new skill (from GitHub repo, `/tree/...`, or `/blob/.../SKILL.md` URL, or a local folder), call `skillrouter.install_skill` to preview first (`dry_run` defaults to `true`; pass `dry_run: false` only after explicit user confirmation, with `on_conflict: "skip"|"rename"`).
5. **(Optional bootstrap):** If the agent harness does not automatically surface MCP server instructions, install only the single tiny bootstrap skill `skills/find-skills` into the harness's native skills directory, or add this short routing rule to global agent instructions (`AGENTS.md` / `CLAUDE.md` / `GEMINI.md`):

> Skip skill lookup for direct questions and simple tasks. When a specialized workflow is needed, call `skillrouter.search_skills` once with concise intent keywords in the user's language (English, Arabic, or domain terms), load at most one clearly matching skill via `read_skill`, and call `read_resource` only for exact referenced files. When explicitly asked to install a new skill, preview with `skillrouter.install_skill` (`dry_run` defaults to `true`) and pass `dry_run: false` only after user confirmation. When `health()` reports `updates_check_due: true`, notify the user and offer to run read-only `skillrouter.check_updates`.

---

## Step 7: Strict Verification (Works From Any Working Directory)

Verify library integrity, metadata sync, and installed binary version using commands that work from any `cwd` (no repository checkout or Go installation required):

```bash
"$HOME/.local/bin/skillctl" --root "$SKILL_LIBRARY_ROOT" doctor --strict
"$HOME/.local/bin/skillctl" --root "$SKILL_LIBRARY_ROOT" sync-all --check
"$HOME/.local/bin/skillrouter" --version
```

After restarting or reloading connected MCP clients, call the MCP `health` tool (`health()`) inside the agent to confirm `"status": "ok"` and the expected indexed skill count.

---

## Step 8: Final Report to the User

Report concisely:
- Installed binary & CLI paths (`~/.local/bin/skillrouter`, `~/.local/bin/skillctl`), version (`0.7.1`), and SHA-256 verification status
- Centralized library path (`$SKILL_LIBRARY_ROOT`) and total indexed skills
- Migration summary (copied unique, archived+removed identical duplicates, conflicts skipped/saved, `.system` dirs untouched)
- Connected agents, config paths, and automatic timestamped backup paths
- Exact `.tar.gz` archive path (if any duplicates/pruned skills were archived)
- `skillctl doctor --strict` and `sync-all --check` status (plus reminder to reload MCP clients and verify `health()`)

---

## Failure & Rollback

Follow these exact recovery steps if any phase fails:

1. **Step 0 download failure or SHA-256 mismatch:**
   - Stop immediately, remove `${TMP_DIR}` (`rm -rf "${TMP_DIR}"`), and **never** execute `install.sh` or fall back to `main`.
   - Report the exact network/HTTP error or expected-vs-actual SHA-256 mismatch to the user.
2. **Step 2 `install.sh` failure:**
   - Remove `${TMP_DIR}` (`rm -rf "${TMP_DIR}"`) and report exact stderr and exit code.
   - Prior to Steps 5–6, neither the skill library nor agent MCP configs have been modified. To clean up any partial install in `~/.local/bin`, remove only the installed binaries:
     ```bash
     rm -f "$HOME/.local/bin/skillrouter" "$HOME/.local/bin/skillctl"
     ```
3. **Step 5 migration (`skillctl migrate --apply`) failure or unintended change:**
   - `skillctl` saves automatic off-tree snapshots under `~/.local/state/skillctl/backups/`. Preview and roll back with:
     ```bash
     "$HOME/.local/bin/skillctl" --root "$SKILL_LIBRARY_ROOT" backups list
     "$HOME/.local/bin/skillctl" --root "$SKILL_LIBRARY_ROOT" backups restore latest --dry-run
     "$HOME/.local/bin/skillctl" --root "$SKILL_LIBRARY_ROOT" backups restore latest
     ```
   - Any removed duplicate or pruned native skill copies are preserved in verified `.tar.gz` archives under `~/.local/state/skillctl/archives/` (inspect with `tar -tzf <archive>.tar.gz` and extract back if needed).
4. **Step 6 agent config (`skillctl connect --apply`) failure or rollback:**
   - Every modified client config was backed up automatically under `~/.local/state/skillctl/external-configs/` before editing.
   - Restore the recorded backup file directly over the modified config path (for example, `cp "$HOME/.local/state/skillctl/external-configs/<backup>.bak" "<original-config-path>"`).
5. **Step 7 `skillctl doctor --strict` failure:**
   - Metadata drift (`inventory_drift`, `lockfile_drift`, `routing_drift`): run `"$HOME/.local/bin/skillctl" --root "$SKILL_LIBRARY_ROOT" sync-all`, then re-run `doctor --strict`.
   - Clutter (`__pycache__`, `.DS_Store`, `*.pyc`): run `"$HOME/.local/bin/skillctl" --root "$SKILL_LIBRARY_ROOT" clean`.
   - Unapproved file >25 MB: remove the file or pin it via `"$HOME/.local/bin/skillctl" --root "$SKILL_LIBRARY_ROOT" approve-file <rel_path> --reason "..."`.
   - Frontmatter or broken link errors: fix the reported `SKILL.md` file and re-run `doctor --strict`.

---

## Ongoing Maintenance

For the read-only weekly update check (`check_updates` / `skillctl check-updates`), optional read-only `schedule-updates`, diff/conflict review, and human-approved `skillctl update`, see [references/weekly-maintenance.md](references/weekly-maintenance.md).
