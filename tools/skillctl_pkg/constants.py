"""Shared constants, defaults, and core data models for skillctl."""

from __future__ import annotations

import datetime as dt
import os
from dataclasses import dataclass
from pathlib import Path

def get_default_library_root() -> Path:
    return Path(
        os.environ.get("SKILL_LIBRARY_ROOT", str(Path.home() / "SkillLibrary"))
    ).expanduser()


DEFAULT_LIBRARY_ROOT = get_default_library_root()

IGNORE_DIRS = {
    ".git", "__pycache__", "node_modules", ".venv", "venv",
    ".pytest_cache", ".mypy_cache", ".ruff_cache",
}

IGNORE_FILES = {".DS_Store", "Thumbs.db"}

MAX_SINGLE_FILE_BYTES = 25 * 1024 * 1024  # 25 MB

LARGE_SKILL_MD_CHARS = 40_000  # ~10k tokens warning threshold

MAX_BACKUPS_RETAINED = 20

CHECK_UPDATES_MAX_COMMITS = 20

CHECK_UPDATES_MAX_FILES = 50

CHECK_UPDATES_MAX_DIFF_LINES = 40

CHECK_UPDATES_MAX_DIFF_CHARS = 2500

CHECK_UPDATES_RECENT_COMMITS_FALLBACK = 5

UPDATE_CHECK_DUE_DAYS = 7

UPDATE_CHECK_STATE_FILENAME = "update_check_state.json"

WEEKLY_UPDATES_REPORT_FILENAME = "weekly-updates-report.json"

LAUNCHD_UPDATES_LABEL = "com.skillrouter.skillctl.weekly-updates"

ROUTING_FENCE_BEGIN = "<!-- BEGIN AUTO-SYNCED:SKILLCTL-ROUTING -->"

ROUTING_FENCE_END = "<!-- END AUTO-SYNCED:SKILLCTL-ROUTING -->"

LIBRARY_GITIGNORE_TEMPLATE = """__pycache__/
*.egg-info/
*.py[cod]
*$py.class
.DS_Store
Thumbs.db
.venv/
venv/
node_modules/
.pytest_cache/
.mypy_cache/
.ruff_cache/
*.tmp
*.bak
"""

DEFAULT_MIGRATE_RELATIVE_SOURCES: tuple[str, ...] = (
    ".agents/skills",
    ".codex/skills",
    ".claude/skills",
    ".gemini/skills",
    ".gemini/antigravity/skills",
    ".gemini/config/skills",
    ".cursor/skills",
    ".config/opencode/skills",
    ".copilot/skills",
    ".pi/agent/skills",
    ".windsurf/skills",
)

MIGRATE_SYSTEM_DIR_NAMES: frozenset[str] = frozenset({
    ".system",
    "_system",
    "__system__",
    "builtin",
    "builtins",
    "system-skills",
})

PROTECTED_BOOTSTRAP_SKILLS: frozenset[str] = frozenset({
    "find-skills",
})


@dataclass(frozen=True)
class SkillRecord:
    name: str
    description: str
    skill_md: Path
    skill_dir: Path
    rel_dir: str
    rel_skill_md: str
    scope: str  # "personal" | "plugin"
    plugin_group: str | None
    char_count: int
    line_count: int
    keywords: tuple[str, ...] = ()
    explicit_domain: str | None = None
    valid: bool = True
    error: str | None = None


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def utc_timestamp_compact() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def ignore_junk(_dir: str, names: list[str]) -> list[str]:
    return [
        n
        for n in names
        if n in IGNORE_DIRS
        or n in IGNORE_FILES
        or n.endswith(".egg-info")
        or n.endswith((".pyc", ".pyo"))
    ]


EXECUTABLE_SCRIPT_EXTENSIONS = frozenset(
    {
        ".sh",
        ".bash",
        ".zsh",
        ".ksh",
        ".csh",
        ".fish",
        ".py",
        ".rb",
        ".pl",
        ".js",
        ".mjs",
        ".cjs",
        ".ts",
        ".ps1",
        ".bat",
        ".cmd",
        ".command",
    }
)

PREVIEW_MAX_FILES = 50

ALLOW_LOCAL_GIT_REPOS_ENV = "SKILLCTL_ALLOW_LOCAL_GIT_REPOS"
