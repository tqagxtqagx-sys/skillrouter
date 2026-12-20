# Rollback, Recovery, and Platform Notes

Reference details for `install-skillrouter` covering failure recovery, Windows manual verification, optional flags, and `doctor --strict` remediation.

## 1. Failure & Rollback Procedures

### Download or SHA-256 Verification Failure

Clean up the temporary directory, report the network status or expected-versus-actual SHA-256 digest to the user, and do not execute the script:

```bash
rm -f "${TMP_DIR}/install.sh" "${TMP_DIR}/checksums.txt" && rmdir "${TMP_DIR}"
```

### Installer Exit Error

Clean up the temporary directory and report stderr and exit code. Before Stage 3–4, neither the skill library nor agent MCP configs have been modified. To remove a partial install from `~/.local/bin`:

```bash
rm -f "$HOME/.local/bin/skillrouter" "$HOME/.local/bin/skillctl"
```

### Library Snapshot Rollback (`pull` / `migrate`)

`skillctl` saves automatic pre-mutation snapshots under `~/.local/state/skillctl/backups/`. Preview and restore with:

```bash
"$HOME/.local/bin/skillctl" --root "$SKILL_LIBRARY_ROOT" backups list
"$HOME/.local/bin/skillctl" --root "$SKILL_LIBRARY_ROOT" backups restore latest --dry-run
"$HOME/.local/bin/skillctl" --root "$SKILL_LIBRARY_ROOT" backups restore latest
```

If `skillctl migrate --apply` archived legacy copies before removal, inspect or restore from the `.tar.gz` archive under `~/.local/state/skillctl/archives/` (`tar -tzf <archive>.tar.gz`).

### Agent MCP Config Rollback (`connect`)

Every modified agent config is backed up under `~/.local/state/skillctl/external-configs/` before editing. Restore by copying the timestamped backup back to the original path:

```bash
cp "$HOME/.local/state/skillctl/external-configs/<backup>.bak" "<original-config-path>"
```

### `doctor --strict` Remediation

- **Metadata drift (`inventory_drift`, `lockfile_drift`, `routing_drift`):** Run `"$HOME/.local/bin/skillctl" --root "$SKILL_LIBRARY_ROOT" sync-all`, then re-run `doctor --strict`.
- **Clutter (`__pycache__`, `.DS_Store`, `*.pyc`):** Run `"$HOME/.local/bin/skillctl" --root "$SKILL_LIBRARY_ROOT" clean`.
- **Unapproved file > 25 MB:** Remove the file or pin it by SHA-256 with `"$HOME/.local/bin/skillctl" --root "$SKILL_LIBRARY_ROOT" approve-file <rel_path> --reason "..."`.
- **Frontmatter or broken relative link:** Fix the reported `SKILL.md` and re-run `doctor --strict`.

---

## 2. Optional Agent Configuration Notes

- **Single client target:** Pass `--client claude|codex|cursor|gemini|antigravity` to `skillctl connect`.
- **Optional `--auto-ingest`:** Ask the user before enabling; pass `--auto-ingest` to `skillctl connect` to watch the 10 standard native agent folders (re-running without `--auto-ingest` disables it cleanly).
- **Custom MCP harnesses:** Take a manual backup first with `skillctl backup-config <config-path>` before editing.
- **Optional `find-skills` bootstrap:** If an agent harness does not surface MCP server instructions automatically, install `skills/find-skills` or add a concise routing note pointing agents to `search_skills`, `read_skill` (reusing `content_hash` via `if_none_match`), `read_resource`, `install_skill` (`dry_run` defaults to `true`), and `check_updates`.

---

## 3. Windows Manual Install (PowerShell)

Windows users without POSIX `sh` can download `skillrouter_windows_amd64.zip` and `checksums.txt` from `https://github.com/tqagxtqagx-sys/skillrouter/releases/tag/v0.7.2`, verify the hash, and extract `skillrouter.exe` and `skillctl.py`:

```powershell
Get-FileHash .\skillrouter_windows_amd64.zip -Algorithm SHA256
# Confirm the hash matches the skillrouter_windows_amd64.zip line in checksums.txt before extracting.
```
