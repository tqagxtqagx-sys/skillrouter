---
name: install-skillrouter
description: Install and configure SkillRouter MCP server and a centralized skill library when you have too many skills causing prompt token overhead, without requiring Go. Use when asked to set up SkillRouter, manage a large skill library, cut token overhead, install the prebuilt binary and skillctl, collect scattered native agent skills, connect agent MCP configs with automatic backups, and verify health with skillctl doctor --strict.
license: MIT
compatibility: Requires Python 3.10+ and curl/tar on macOS or Linux (Go is not required).
metadata:
  author: tqagxtqagx-sys
  version: "0.8.0"
  homepage: https://github.com/tqagxtqagx-sys/skillrouter
  repository: https://github.com/tqagxtqagx-sys/skillrouter
---

# SkillRouter Guided Setup

Set up SkillRouter and a single centralized skill library from any working directory (including an empty folder), without requiring Go.

## Core Safeguards

- **Check for an existing library first:** Ask whether the user already keeps a central skills folder (or has `$SKILL_LIBRARY_ROOT` set) before creating `~/SkillLibrary`.
- **Verify release checksums and confirm before installing:** Outside a local `skillrouter` checkout, fetch `install.sh` and `checksums.txt` from the pinned `v0.8.0` GitHub Release assets, verify the SHA-256 digest, show the digest and command to the user, and wait for explicit confirmation before running `sh`.
- **Preview before copying or editing configs:** Use `--dry-run` before `--apply` for both skill pulling and MCP config updates.
- **Keep originals and system folders untouched:** `skillctl pull` copies skills without modifying originals, and `.system`, `_system`, `builtin`, `builtins`, dot-directories, and symlinks are skipped automatically.
- **Use expanded paths and backups:** `skillctl connect` backs up existing configs automatically under `$HOME/.local/state/skillctl/external-configs/` and writes real expanded paths.

---

## Stage 1: Confirm Library Folder & Python

Ask whether the user already maintains a centralized skills directory or wants to choose a custom folder name (smart default: `~/SkillLibrary`), then check Python 3.10+:

```bash
python3 --version
export SKILL_LIBRARY_ROOT="${SKILL_LIBRARY_ROOT:-$HOME/SkillLibrary}"
```

---

## Stage 2: Verify & Install `skillrouter` and `skillctl`

Check whether the current directory is already a local `skillrouter` repository (`[ -f ./install.sh ] && [ -f ./cmd/skillrouter/main.go ]`).

- **Inside a local checkout:** Confirm with the user, then run `sh ./install.sh --version v0.8.0`.
- **Outside a checkout (works from any empty folder):** Fetch `install.sh` and `checksums.txt` from the pinned `v0.8.0` release and verify SHA-256 first:

```bash
RELEASE_TAG="v0.8.0"
RELEASE_BASE="https://github.com/tqagxtqagx-sys/skillrouter/releases/download/${RELEASE_TAG}"
TMP_DIR="$(mktemp -d)"

if ! curl -fsSL -o "${TMP_DIR}/install.sh" "${RELEASE_BASE}/install.sh" \
   || ! curl -fsSL -o "${TMP_DIR}/checksums.txt" "${RELEASE_BASE}/checksums.txt"; then
  rm -f "${TMP_DIR}/install.sh" "${TMP_DIR}/checksums.txt" && rmdir "${TMP_DIR}"
  echo "Fetch failed for ${RELEASE_TAG} release assets; exiting." >&2
  exit 1
fi

grep -E '^[0-9a-fA-F]{64}[[:space:]]+\*?install\.sh$' "${TMP_DIR}/checksums.txt" > "${TMP_DIR}/install.sha256" || true
if [ ! -s "${TMP_DIR}/install.sha256" ] \
   || ! (cd "${TMP_DIR}" && if command -v sha256sum >/dev/null 2>&1; then sha256sum -c install.sha256; else shasum -a 256 -c install.sha256; fi); then
  rm -f "${TMP_DIR}/install.sh" "${TMP_DIR}/checksums.txt" "${TMP_DIR}/install.sha256" && rmdir "${TMP_DIR}"
  echo "Checksum verification failed for install.sh; exiting." >&2
  exit 1
fi
cat "${TMP_DIR}/install.sha256"
```

Before executing the installer, present the release tag (`v0.8.0`), verified SHA-256 line from `install.sha256`, and exact command (`sh "${TMP_DIR}/install.sh" --version v0.8.0`) to the user and wait for explicit approval. If the user declines, remove the temporary files and exit cleanly.

After user approval, execute the verified script and clean up the temporary directory:

```bash
sh "${TMP_DIR}/install.sh" --version v0.8.0
INSTALL_RC=$?
rm -f "${TMP_DIR}/install.sh" "${TMP_DIR}/checksums.txt" "${TMP_DIR}/install.sha256" && rmdir "${TMP_DIR}"
[ "${INSTALL_RC}" -eq 0 ] || exit "${INSTALL_RC}"

"$HOME/.local/bin/skillrouter" --version
"$HOME/.local/bin/skillctl" --help
```

For Windows PowerShell manual verification steps, see [references/rollback-and-recovery.md](references/rollback-and-recovery.md).

---

## Stage 3: Initialize Library & Pull Skills (Preview First)

Initialize metadata in the chosen library folder (preserves any existing skills):

```bash
"$HOME/.local/bin/skillctl" init --library "$SKILL_LIBRARY_ROOT"
```

Use the unified `skillctl pull` preview flow (dry-run by default; originals are kept untouched) to collect skills from native agent folders, a GitHub repo/tree/blob `SKILL.md` URL, or a local folder:

```bash
# Collect from detected native agent skill folders (copy-only; .system and symlinks skipped)
"$HOME/.local/bin/skillctl" pull --library "$SKILL_LIBRARY_ROOT" --dry-run

# Or pull a specific GitHub URL or local skill folder (optional --name for custom name)
# "$HOME/.local/bin/skillctl" pull "<github-url-or-local-dir>" --library "$SKILL_LIBRARY_ROOT" --dry-run
```

Share the preview with the user: skill names, file lists, any executable-script warnings, and any name conflicts (`--on-conflict skip` or `--on-conflict rename`). After confirmation, run the approved command with `--apply`:

```bash
"$HOME/.local/bin/skillctl" pull --library "$SKILL_LIBRARY_ROOT" --apply --on-conflict skip
```

If the user explicitly wants to archive (`.tar.gz`) and prune duplicate copies from legacy agent folders afterward, preview with `skillctl migrate --dry-run` before running `migrate --apply`.

---

## Stage 4: Connect Installed Agents (Preview First)

Preview MCP config changes across installed clients (Claude Code, Codex, Cursor, Gemini CLI, Antigravity) without modifying any files:

```bash
"$HOME/.local/bin/skillctl" connect --client auto --dry-run --root "$SKILL_LIBRARY_ROOT"
```

Show the detected clients and config paths, wait for user approval, then apply (automatically backs up existing configs before writing expanded paths):

```bash
"$HOME/.local/bin/skillctl" connect --client auto --apply --root "$SKILL_LIBRARY_ROOT"
```

Optional details (`--auto-ingest`, single-client targeting, custom harness backups, and optional `find-skills` bootstrap guidance) are documented in [references/rollback-and-recovery.md](references/rollback-and-recovery.md).

---

## Stage 5: Verify & Summarize

Run strict health and sync verification (works from any working directory):

```bash
"$HOME/.local/bin/skillctl" --root "$SKILL_LIBRARY_ROOT" doctor --strict
"$HOME/.local/bin/skillctl" --root "$SKILL_LIBRARY_ROOT" sync-all --check
"$HOME/.local/bin/skillrouter" --version
```

Summarize concisely for the user: installed paths (`$HOME/.local/bin/skillrouter`, `$HOME/.local/bin/skillctl`), version (`0.8.0`), SHA-256 verification status, library path and skill count, pulled skills and any script warnings, connected agents and backup paths, and `doctor --strict` result. Remind the user to reload MCP clients and call `health()`.

---

## Failure & Rollback

- **Fetch or checksum failure:** Remove `${TMP_DIR}/install.sh`, `${TMP_DIR}/checksums.txt`, `${TMP_DIR}/install.sha256`, and `${TMP_DIR}`, report the exact error, and skip installation.
- **Installer error:** Remove the temporary directory and report stderr/exit code; remove `$HOME/.local/bin/skillrouter` and `$HOME/.local/bin/skillctl` if cleaning up a partial binary install.
- **Library or config rollback:** Restore library snapshots with `skillctl backups restore latest` or copy saved client configs back from `$HOME/.local/state/skillctl/external-configs/`.

Detailed recovery steps, Windows PowerShell instructions, and `doctor --strict` fixes live in [references/rollback-and-recovery.md](references/rollback-and-recovery.md). For weekly read-only update checks, see [references/weekly-maintenance.md](references/weekly-maintenance.md).
