# Weekly Skill Update Check (Read-Only)

Use this recommended weekly workflow to track upstream updates for GitHub-installed skills recorded in `skills.lock.json` (including skills migrated with a legitimate `https://github.com/...` `.git` repository).

## 1. Check Due Status & Run the Read-Only Update Check

`health()` reports `last_update_check_at` and `updates_check_due: true` once 7 days have passed or before the first check. Invoke the read-only `check_updates` MCP tool directly or run the CLI (modifies 0 library files and executes no scripts inside skills):

```bash
"$HOME/.local/bin/skillctl" --root "$SKILL_LIBRARY_ROOT" check-updates [--json] [skills...]

# Optional: inspect or configure a read-only weekly report schedule (macOS LaunchAgent / Linux crontab; never runs update)
"$HOME/.local/bin/skillctl" --root "$SKILL_LIBRARY_ROOT" schedule-updates --status
```

## 2. Present the Summary to the User

For every skill with changes inside its own `subpath`, summarize:
- Skill name, `old_sha` -> `latest_sha`, commit count, and commit message subjects
- Changed files inside the skill's `subpath`
- Bounded `SKILL.md` diff snippet (and highlight any missing pinned commit in history or local conflict warnings)

## 3. Wait for Explicit User Approval Before Updating

Never auto-update third-party skills silently. Wait for the user to choose which skills to upgrade, then run:

```bash
"$HOME/.local/bin/skillctl" --root "$SKILL_LIBRARY_ROOT" update <chosen-skills>
"$HOME/.local/bin/skillctl" --root "$SKILL_LIBRARY_ROOT" doctor --strict
```

If an update introduces an unintended change, roll back with `"$HOME/.local/bin/skillctl" --root "$SKILL_LIBRARY_ROOT" backups restore latest`.
