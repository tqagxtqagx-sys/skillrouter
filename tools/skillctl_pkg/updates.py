"""Read-only upstream update inspection and weekly schedule management."""

from __future__ import annotations

import argparse
import concurrent.futures
import difflib
import json
import os
import plistlib
import shlex
import subprocess
import sys
import tempfile
import zipimport
from collections import defaultdict
from pathlib import Path
from typing import Any

from .constants import (
    CHECK_UPDATES_MAX_COMMITS,
    CHECK_UPDATES_MAX_FILES,
    CHECK_UPDATES_RECENT_COMMITS_FALLBACK,
    LAUNCHD_UPDATES_LABEL,
    utc_now_iso,
)
from .state import (
    atomic_write_text,
    get_library_update_check_status,
    record_update_check_state,
    skillctl_state_dir,
    update_check_state_path,
    weekly_updates_report_path,
)
from .scanner import (
    _rewrite_frontmatter_name,
    compute_dir_sha256,
    parse_frontmatter,
    scan_library,
)
from .metadata import load_lockfile
from .git_ops import (
    _clone_history_safely,
    _compare_local_dir_with_upstream_tree,
    _format_bounded_diff,
    _git_collect_changed_files,
    _git_collect_commits,
    _git_commit_exists,
    _git_find_skill_md_path,
    _git_is_ancestor,
    _git_ls_remote_head,
    _git_read_file_text,
    _git_safe_env,
    _normalize_repo_subpath,
    _safe_git_cmd,
)

def _read_local_skill_md(skill_dir: Path | None) -> str | None:
    if skill_dir is None or not skill_dir.is_dir():
        return None
    smd = skill_dir / "SKILL.md"
    if not smd.is_file() or smd.is_symlink():
        smd_alt: Path | None = None
        try:
            for entry in sorted(skill_dir.iterdir(), key=lambda p: p.name):
                if entry.is_file() and not entry.is_symlink() and entry.name.lower() == "skill.md":
                    smd_alt = entry
                    break
        except OSError:
            return None
        if smd_alt is None:
            return None
        smd = smd_alt
    try:
        return smd.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _check_local_skill_state(
    root: Path,
    name: str,
    meta: dict[str, Any],
) -> tuple[Path | None, bool, str | None, str | None]:
    """Read-only check of local skill directory integrity vs skills.lock.json."""
    rel_target = meta.get("path") or name
    dest = (root / rel_target).resolve()
    if not dest.is_relative_to(root) or dest == root:
        return None, False, None, f"unsafe target path in lockfile for '{name}': {rel_target}"
    if not dest.is_dir():
        return dest, True, f"local skill directory '{rel_target}' is missing", None
    expected_sha = meta.get("content_sha256")
    if expected_sha and compute_dir_sha256(dest) != expected_sha:
        return (
            dest,
            True,
            "local files modified since last lockfile sync (content_sha256 differs from skills.lock.json)",
            None,
        )
    return dest, False, None, None


def _print_check_updates_report(report: dict[str, Any]) -> None:
    print("SkillLibrary Update Check (read-only)")
    print(f"  Root:            {report['library_root']}")
    print(
        f"  Checked:         {report['checked_skills']} GitHub skill(s) across {report['checked_repos']} repo(s) "
        f"({report['repos_unchanged']} unchanged via ls-remote, {report['repos_changed']} inspected)"
    )
    print(f"  Updates found:   {report['updates_available']}")
    outside_cnt = sum(1 for item in report["up_to_date"] if item.get("repo_changed_outside_subpath"))
    outside_note = f" ({outside_cnt} unchanged in subpath despite repo commits)" if outside_cnt else ""
    print(f"  Up-to-date:      {report['up_to_date_count']}{outside_note}")
    print(f"  Local conflicts: {report['local_conflicts_count']}")
    print(f"  Errors:          {report['error_count']}")

    updates = report["updates"]
    if updates:
        print(f"\nUpdates Available ({len(updates)}):")
        for item in updates:
            old_short = (item["old_sha"] or "none")[:8]
            new_short = (item["latest_sha"] or "unknown")[:8]
            src_label = item.get("source") or item["repo_url"]
            br_label = item.get("branch") or "HEAD"
            sub_label = f", subpath: {item['subpath']}" if item.get("subpath") else ""
            print(f"  - {item['name']} ({old_short} -> {new_short}) [{src_label} @ {br_label}{sub_label}]")
            if item.get("history_note"):
                print(f"    History note:   {item['history_note']}")
            if item.get("local_conflict"):
                print(f"    Local conflict: {item['local_conflict_reason']}")
            if item.get("upstream_missing"):
                print("    Warning:        SKILL.md not found under subpath at latest upstream commit")

            commits = item.get("commits") or []
            commit_count = item.get("commit_count")
            if commit_count is not None:
                trunc_label = f", showing {len(commits)}" if item.get("commits_truncated") else ""
                print(f"    Commits ({commit_count}{trunc_label}):")
            elif commits:
                print(f"    Recent upstream commits (count since old_sha unknown; showing {len(commits)}):")
            for c in commits:
                print(f"      - {c['short_sha']} ({c['date']}): {c['subject']}")

            files = item.get("changed_files") or []
            files_count = item.get("changed_files_count", len(files))
            if files:
                f_trunc = f", showing {len(files)}" if item.get("changed_files_truncated") else ""
                print(f"    Changed files ({files_count}{f_trunc}):")
                for f in files:
                    if f.get("old_path"):
                        print(f"      - {f['status']} {f['old_path']} -> {f['path']}")
                    else:
                        print(f"      - {f['status']} {f['path']}")

            stats = item.get("skill_md_diff_stats") or {"added": 0, "removed": 0}
            if item.get("skill_md_changed"):
                print(f"    SKILL.md diff (+{stats['added']} / -{stats['removed']}):")
                for diff_line in (item.get("skill_md_diff_snippet") or "").splitlines():
                    print(f"      {diff_line}")
            else:
                print("    SKILL.md:       unchanged")

        chosen = " ".join(item["name"] for item in updates)
        print("\n  Next step (read-only check; 0 files modified — review above before updating):")
        print(f"    skillctl update {chosen}")
    elif not report["errors"]:
        print(f"\nAll {report['checked_skills']} GitHub-tracked skill(s) are up to date. (0 files modified)")

    up_conflicts = [item for item in report["up_to_date"] if item.get("local_conflict")]
    if up_conflicts:
        print(f"\nLocal Conflicts on Up-to-Date Skills ({len(up_conflicts)}):")
        for item in up_conflicts:
            print(f"  - {item['name']}: {item['local_conflict_reason']}")

    if report["errors"]:
        print(f"\nErrors ({len(report['errors'])}):")
        for err in report["errors"]:
            skills_label = ", ".join(err["skills"])
            print(f"  - {err['repo_url']} (skills: {skills_label}): {err['error']}")


def _write_check_updates_output_file(output_path_raw: str | None, report: dict[str, Any]) -> None:
    if not output_path_raw:
        return
    out_path = Path(output_path_raw).expanduser()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(out_path, json.dumps(report, indent=2, ensure_ascii=False) + "\n")


def cmd_check_updates(args: argparse.Namespace) -> int:
    root = Path(getattr(args, "check_root", None) or args.root).expanduser().resolve()
    lock = load_lockfile(root)
    skills_map: dict[str, Any] = lock.get("skills", {}) if isinstance(lock.get("skills"), dict) else {}
    json_out = bool(getattr(args, "json", False))
    output_file = getattr(args, "output", None)

    if args.names:
        targets: list[str] = []
        seen: set[str] = set()
        for n in args.names:
            if n in seen:
                continue
            seen.add(n)
            if n not in skills_map:
                print(f"error: skill '{n}' not found in skills.lock.json", file=sys.stderr)
                return 1
            meta = skills_map[n]
            if meta.get("source_type") != "github" or not meta.get("repo_url"):
                print(
                    f"error: skill '{n}' has source_type='{meta.get('source_type')}' (no GitHub repo_url recorded)",
                    file=sys.stderr,
                )
                return 1
            targets.append(n)
    else:
        targets = [
            name
            for name, meta in sorted(skills_map.items())
            if isinstance(meta, dict) and meta.get("source_type") == "github" and meta.get("repo_url")
        ]
        if not targets:
            empty_report = {
                "status": "ok",
                "read_only": True,
                "library_root": str(root),
                "checked_at": utc_now_iso(),
                "checked_skills": 0,
                "checked_repos": 0,
                "repos_unchanged": 0,
                "repos_changed": 0,
                "updates_available": 0,
                "up_to_date_count": 0,
                "local_conflicts_count": 0,
                "error_count": 0,
                "updates": [],
                "up_to_date": [],
                "errors": [],
            }
            record_update_check_state(root, empty_report)
            _write_check_updates_output_file(output_file, empty_report)
            if json_out:
                print(json.dumps(empty_report, indent=2, ensure_ascii=False))
            else:
                print("No GitHub-tracked skills in skills.lock.json to check.")
            return 0

    existing_records, _ = scan_library(root) if root.exists() else ([], [])
    existing_by_name = {r.name: r for r in existing_records if r.valid}

    by_repo: dict[tuple[str, str | None], list[str]] = defaultdict(list)
    for name in targets:
        meta = skills_map[name]
        by_repo[(meta["repo_url"], meta.get("branch"))].append(name)

    repo_keys = sorted(by_repo.keys(), key=lambda k: (k[0], k[1] or ""))

    # Phase 1: Fast read-only pre-check via git ls-remote across all repos
    ls_results: dict[tuple[str, str | None], tuple[str | None, str | None, str | None]] = {}
    if len(repo_keys) <= 1:
        for rk in repo_keys:
            ls_results[rk] = _git_ls_remote_head(rk[0], rk[1])
    else:
        max_workers = min(6, len(repo_keys))
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            fut_map = {pool.submit(_git_ls_remote_head, rk[0], rk[1]): rk for rk in repo_keys}
            for fut in concurrent.futures.as_completed(fut_map):
                rk = fut_map[fut]
                try:
                    ls_results[rk] = fut.result()
                except Exception as exc:  # pragma: no cover - defensive
                    ls_results[rk] = (None, rk[1], str(exc))

    updates: list[dict[str, Any]] = []
    up_to_date: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    repos_unchanged = 0
    repos_changed = 0

    # Phase 2: Skip unchanged repos fast; safely fetch history only for changed repos
    for repo_url, branch in repo_keys:
        skill_names = by_repo[(repo_url, branch)]
        latest_sha, resolved_branch, ls_err = ls_results[(repo_url, branch)]
        eff_branch = branch or resolved_branch
        if ls_err or not latest_sha:
            errors.append(
                {
                    "repo_url": repo_url,
                    "branch": eff_branch,
                    "skills": list(skill_names),
                    "error": ls_err or "unable to resolve remote HEAD",
                }
            )
            continue

        unchanged_names: list[str] = []
        changed_names: list[str] = []
        for name in skill_names:
            old_sha = skills_map[name].get("commit_sha")
            if old_sha and old_sha == latest_sha:
                unchanged_names.append(name)
            else:
                changed_names.append(name)

        # Record already-matching skills without cloning
        for name in unchanged_names:
            meta = skills_map[name]
            subpath, sub_err = _normalize_repo_subpath(meta.get("subpath"))
            if sub_err:
                errors.append({"repo_url": repo_url, "branch": eff_branch, "skills": [name], "error": sub_err})
                continue
            _, local_conflict, local_reason, path_err = _check_local_skill_state(root, name, meta)
            if path_err:
                errors.append({"repo_url": repo_url, "branch": eff_branch, "skills": [name], "error": path_err})
                continue
            up_to_date.append(
                {
                    "name": name,
                    "repo_url": repo_url,
                    "branch": eff_branch,
                    "subpath": subpath,
                    "old_sha": meta.get("commit_sha"),
                    "latest_sha": latest_sha,
                    "repo_changed_outside_subpath": False,
                    "local_conflict": local_conflict,
                    "local_conflict_reason": local_reason,
                }
            )

        if not changed_names:
            repos_unchanged += 1
            continue

        repos_changed += 1
        with tempfile.TemporaryDirectory(prefix="skillctl-chk-", ignore_cleanup_errors=(os.name == "nt")) as tmp:
            repo_dir = Path(tmp) / "repo"
            ok_clone, clone_err = _clone_history_safely(repo_url, eff_branch, repo_dir)
            if not ok_clone:
                errors.append(
                    {
                        "repo_url": repo_url,
                        "branch": eff_branch,
                        "skills": list(changed_names),
                        "error": clone_err or "git clone failed",
                    }
                )
                continue

            repo_dir = repo_dir.resolve()
            sha_res = subprocess.run(
                _safe_git_cmd("rev-parse", "HEAD", repo_dir=repo_dir),
                capture_output=True,
                text=True,
                env=_git_safe_env(),
            )
            if sha_res.returncode == 0 and sha_res.stdout.strip():
                latest_sha = sha_res.stdout.strip()
            if not eff_branch:
                br_res = subprocess.run(
                    _safe_git_cmd("symbolic-ref", "--short", "HEAD", repo_dir=repo_dir),
                    capture_output=True,
                    text=True,
                    env=_git_safe_env(),
                )
                if br_res.returncode == 0 and br_res.stdout.strip():
                    eff_branch = br_res.stdout.strip()

            for name in changed_names:
                meta = skills_map[name]
                old_sha = meta.get("commit_sha")
                subpath, sub_err = _normalize_repo_subpath(meta.get("subpath"))
                if sub_err:
                    errors.append({"repo_url": repo_url, "branch": eff_branch, "skills": [name], "error": sub_err})
                    continue

                dest, local_conflict, local_reason, path_err = _check_local_skill_state(root, name, meta)
                if path_err:
                    errors.append({"repo_url": repo_url, "branch": eff_branch, "skills": [name], "error": path_err})
                    continue

                # If commit shifted back to old_sha between ls-remote and clone
                if old_sha and old_sha == latest_sha:
                    up_to_date.append(
                        {
                            "name": name,
                            "repo_url": repo_url,
                            "branch": eff_branch,
                            "subpath": subpath,
                            "old_sha": old_sha,
                            "latest_sha": latest_sha,
                            "repo_changed_outside_subpath": False,
                            "local_conflict": local_conflict,
                            "local_conflict_reason": local_reason,
                        }
                    )
                    continue

                history_status = "ok"
                history_note: str | None = None
                if not old_sha:
                    history_status = "missing_old_sha"
                    history_note = (
                        "No commit_sha recorded in skills.lock.json; showing recent upstream commits "
                        "and comparing local files against upstream HEAD."
                    )
                elif not _git_commit_exists(repo_dir, old_sha):
                    history_status = "old_commit_missing"
                    history_note = (
                        f"Pinned commit {old_sha[:8]} was not found in upstream history "
                        "(possible force-push or history rewrite); showing recent upstream commits "
                        "and comparing local files against upstream HEAD."
                    )
                elif not _git_is_ancestor(repo_dir, old_sha, latest_sha):
                    history_status = "diverged"
                    history_note = (
                        f"Upstream branch history diverged from pinned commit {old_sha[:8]} "
                        "(possible rebase or force-push)."
                    )

                latest_skill_md_path = _git_find_skill_md_path(repo_dir, latest_sha, subpath)
                upstream_missing = latest_skill_md_path is None
                latest_skill_md_text = (
                    _git_read_file_text(repo_dir, latest_sha, latest_skill_md_path)
                    if latest_skill_md_path is not None
                    else None
                )
                local_skill_md_text = _read_local_skill_md(dest)

                if history_status in {"ok", "diverged"}:
                    files_count, changed_files, files_truncated = _git_collect_changed_files(
                        repo_dir, old_sha, latest_sha, subpath, CHECK_UPDATES_MAX_FILES
                    )
                    if files_count == 0:
                        # Repo moved, but zero files changed inside this skill's subpath!
                        up_to_date.append(
                            {
                                "name": name,
                                "repo_url": repo_url,
                                "branch": eff_branch,
                                "subpath": subpath,
                                "old_sha": old_sha,
                                "latest_sha": latest_sha,
                                "repo_changed_outside_subpath": True,
                                "local_conflict": local_conflict,
                                "local_conflict_reason": local_reason,
                            }
                        )
                        continue

                    rev_range = f"{old_sha}..{latest_sha}"
                    commit_count, commits, commits_truncated = _git_collect_commits(
                        repo_dir, rev_range, subpath, CHECK_UPDATES_MAX_COMMITS
                    )

                    old_skill_md_path = _git_find_skill_md_path(repo_dir, old_sha, subpath)
                    diff_targets = list(
                        dict.fromkeys(p for p in (old_skill_md_path, latest_skill_md_path) if p)
                    )
                    raw_diff = ""
                    if diff_targets:
                        diff_res = subprocess.run(
                            _safe_git_cmd(
                                "diff",
                                "--unified=2",
                                "--no-color",
                                old_sha,
                                latest_sha,
                                "--",
                                *diff_targets,
                                repo_dir=repo_dir,
                            ),
                            capture_output=True,
                            text=True,
                            env=_git_safe_env(),
                        )
                        if diff_res.returncode == 0:
                            raw_diff = diff_res.stdout
                    diff_stats, diff_snippet, diff_truncated = _format_bounded_diff(raw_diff)
                    skill_md_changed = bool(raw_diff.strip())

                    # Also detect local SKILL.md edits vs pinned upstream commit (even after sync-lock)
                    if not local_conflict and old_skill_md_path and local_skill_md_text is not None:
                        old_skill_md_text = _git_read_file_text(repo_dir, old_sha, old_skill_md_path)
                        if old_skill_md_text is not None and local_skill_md_text != old_skill_md_text:
                            ok_old_fm, old_fm = parse_frontmatter(old_skill_md_text)
                            expected_renamed = (
                                _rewrite_frontmatter_name(old_skill_md_text, name)
                                if (ok_old_fm and old_fm.get("name") and old_fm["name"].strip() != name)
                                else old_skill_md_text
                            )
                            if local_skill_md_text != expected_renamed:
                                local_conflict = True
                                local_reason = (
                                    "local SKILL.md differs from pinned upstream commit "
                                    "(updating would overwrite local edits)"
                                )
                else:
                    # old_commit_missing or missing_old_sha: compare against local dir & show recent commits
                    _, commits, commits_truncated = _git_collect_commits(
                        repo_dir,
                        latest_sha,
                        subpath,
                        CHECK_UPDATES_RECENT_COMMITS_FALLBACK,
                    )
                    commit_count = None
                    files_count, changed_files, files_truncated = _compare_local_dir_with_upstream_tree(
                        repo_dir, latest_sha, subpath, dest, CHECK_UPDATES_MAX_FILES
                    )
                    raw_diff = ""
                    if local_skill_md_text is not None or latest_skill_md_text is not None:
                        loc_lines = (local_skill_md_text or "").splitlines()
                        up_lines = (latest_skill_md_text or "").splitlines()
                        if loc_lines != up_lines:
                            raw_diff = "\n".join(
                                difflib.unified_diff(
                                    loc_lines,
                                    up_lines,
                                    fromfile="local/SKILL.md",
                                    tofile=f"upstream/{latest_sha[:8]}/SKILL.md",
                                    n=2,
                                    lineterm="",
                                )
                            )
                    diff_stats, diff_snippet, diff_truncated = _format_bounded_diff(raw_diff)
                    skill_md_changed = bool(raw_diff.strip())

                # Detect upstream frontmatter rename collision against another installed skill
                if latest_skill_md_text is not None:
                    ok_new_fm, new_fm = parse_frontmatter(latest_skill_md_text)
                    new_fm_name = new_fm.get("name", "").strip() if ok_new_fm else ""
                    rel_target = meta.get("path") or name
                    if (
                        new_fm_name
                        and new_fm_name != name
                        and new_fm_name in existing_by_name
                        and existing_by_name[new_fm_name].rel_dir != rel_target
                    ):
                        collision_msg = (
                            f"upstream renamed skill to '{new_fm_name}', colliding with existing skill at "
                            f"'{existing_by_name[new_fm_name].rel_skill_md}'"
                        )
                        local_conflict = True
                        local_reason = f"{local_reason}; {collision_msg}" if local_reason else collision_msg

                updates.append(
                    {
                        "name": name,
                        "path": meta.get("path") or name,
                        "source": meta.get("source") or repo_url,
                        "repo_url": repo_url,
                        "branch": eff_branch,
                        "subpath": subpath,
                        "old_sha": old_sha,
                        "latest_sha": latest_sha,
                        "history_status": history_status,
                        "history_note": history_note,
                        "upstream_missing": upstream_missing,
                        "local_conflict": local_conflict,
                        "local_conflict_reason": local_reason,
                        "commit_count": commit_count,
                        "commits_truncated": commits_truncated,
                        "commits": commits,
                        "changed_files_count": files_count,
                        "changed_files_truncated": files_truncated,
                        "changed_files": changed_files,
                        "skill_md_changed": skill_md_changed,
                        "skill_md_diff_stats": diff_stats,
                        "skill_md_diff_truncated": diff_truncated,
                        "skill_md_diff_snippet": diff_snippet,
                    }
                )

    updates.sort(key=lambda item: item["name"])
    up_to_date.sort(key=lambda item: item["name"])
    local_conflicts_count = sum(1 for item in updates if item["local_conflict"]) + sum(
        1 for item in up_to_date if item["local_conflict"]
    )
    report = {
        "status": "ok" if not errors else "error",
        "read_only": True,
        "library_root": str(root),
        "checked_at": utc_now_iso(),
        "checked_skills": len(targets),
        "checked_repos": len(repo_keys),
        "repos_unchanged": repos_unchanged,
        "repos_changed": repos_changed,
        "updates_available": len(updates),
        "up_to_date_count": len(up_to_date),
        "local_conflicts_count": local_conflicts_count,
        "error_count": len(errors),
        "updates": updates,
        "up_to_date": up_to_date,
        "errors": errors,
    }

    if not errors or updates or up_to_date:
        record_update_check_state(root, report)
    _write_check_updates_output_file(output_file, report)

    if json_out:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        _print_check_updates_report(report)

    return 0 if not errors else 1


def _launch_agents_dir() -> Path:
    return Path.home() / "Library" / "LaunchAgents"


def _resolve_self_entrypoint() -> Path:
    loader = globals().get("__loader__")
    if isinstance(loader, zipimport.zipimporter) and getattr(loader, "archive", None):
        return Path(loader.archive).resolve()
    shim = Path(__file__).resolve().parent.parent / "skillctl.py"
    if shim.is_file():
        return shim
    if sys.argv and sys.argv[0]:
        argv0 = Path(sys.argv[0])
        if argv0.is_file():
            return argv0.resolve()
    return Path(__file__).resolve()


def _build_weekly_check_argv(library_root: Path, report_path: Path) -> list[str]:
    return [
        sys.executable,
        "-B",
        str(_resolve_self_entrypoint()),
        "--root",
        str(library_root),
        "check-updates",
        "--json",
        "--output",
        str(report_path),
    ]


def _format_weekly_crontab_line(
    library_root: Path,
    state_dir: Path,
    report_path: Path,
    *,
    weekday: int,
    hour: int,
    minute: int,
) -> str:
    argv = _build_weekly_check_argv(library_root, report_path)
    cmd = f"SKILLCTL_STATE_DIR={shlex.quote(str(state_dir))} " + " ".join(shlex.quote(a) for a in argv)
    return f"{minute} {hour} * * {weekday} {cmd} >/dev/null 2>&1"


def cmd_schedule_updates(args: argparse.Namespace) -> int:
    root = Path(getattr(args, "schedule_root", None) or args.root).expanduser().resolve()
    state_dir = skillctl_state_dir()
    report_path = weekly_updates_report_path()
    state_path = update_check_state_path()
    json_out = bool(getattr(args, "json", False))
    weekday = int(getattr(args, "weekday", 1))
    hour = int(getattr(args, "hour", 9))
    minute = int(getattr(args, "minute", 0))

    if getattr(args, "enable", False):
        action = "enable"
    elif getattr(args, "disable", False):
        action = "disable"
    else:
        action = "status"

    last_at, updates_due = get_library_update_check_status(root)
    plat = sys.platform
    check_argv = _build_weekly_check_argv(root, report_path)
    crontab_line = _format_weekly_crontab_line(
        root,
        state_dir,
        report_path,
        weekday=weekday,
        hour=hour,
        minute=minute,
    )

    if plat == "darwin":
        plist_path = _launch_agents_dir() / f"{LAUNCHD_UPDATES_LABEL}.plist"
        launchctl_loaded: bool | None = None
        launchctl_note: str | None = None

        if action == "enable":
            state_dir.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(state_dir, 0o700)
            except OSError:
                pass
            plist_path.parent.mkdir(parents=True, exist_ok=True)
            plist_payload = {
                "Label": LAUNCHD_UPDATES_LABEL,
                "ProgramArguments": check_argv,
                "EnvironmentVariables": {
                    "SKILLCTL_STATE_DIR": str(state_dir),
                    "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
                },
                "StartCalendarInterval": {
                    "Weekday": weekday,
                    "Hour": hour,
                    "Minute": minute,
                },
                "RunAtLoad": False,
                "StandardOutPath": str(state_dir / "weekly-updates.stdout.log"),
                "StandardErrorPath": str(state_dir / "weekly-updates.stderr.log"),
            }
            plist_xml = plistlib.dumps(plist_payload, fmt=plistlib.FMT_XML).decode("utf-8")
            atomic_write_text(plist_path, plist_xml)

            uid_domain = f"gui/{getattr(os, 'getuid', lambda: 0)()}"
            try:
                subprocess.run(
                    ["launchctl", "bootout", uid_domain, str(plist_path)],
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                boot_res = subprocess.run(
                    ["launchctl", "bootstrap", uid_domain, str(plist_path)],
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                if boot_res.returncode == 0:
                    launchctl_loaded = True
                else:
                    load_res = subprocess.run(
                        ["launchctl", "load", "-w", str(plist_path)],
                        capture_output=True,
                        text=True,
                        timeout=15,
                    )
                    launchctl_loaded = load_res.returncode == 0
                    if not launchctl_loaded:
                        launchctl_note = (boot_res.stderr or load_res.stderr or "launchctl load failed").strip()
            except (OSError, subprocess.TimeoutExpired) as exc:
                launchctl_loaded = False
                launchctl_note = str(exc)

            payload: dict[str, Any] = {
                "status": "ok",
                "action": "enable",
                "platform": "darwin",
                "read_only": True,
                "auto_update": False,
                "enabled": True,
                "label": LAUNCHD_UPDATES_LABEL,
                "plist_path": str(plist_path),
                "library_root": str(root),
                "report_path": str(report_path),
                "state_path": str(state_path),
                "schedule": {"weekday": weekday, "hour": hour, "minute": minute},
                "launchctl_loaded": launchctl_loaded,
                "launchctl_note": launchctl_note,
                "last_update_check_at": last_at,
                "updates_check_due": updates_due,
            }
        elif action == "disable":
            removed = False
            if plist_path.exists() or plist_path.is_symlink():
                uid_domain = f"gui/{getattr(os, 'getuid', lambda: 0)()}"
                try:
                    bootout_res = subprocess.run(
                        ["launchctl", "bootout", uid_domain, str(plist_path)],
                        capture_output=True,
                        text=True,
                        timeout=15,
                    )
                    if bootout_res.returncode != 0:
                        subprocess.run(
                            ["launchctl", "unload", "-w", str(plist_path)],
                            capture_output=True,
                            text=True,
                            timeout=15,
                        )
                except (OSError, subprocess.TimeoutExpired):
                    pass
                plist_path.unlink(missing_ok=True)
                removed = True

            payload = {
                "status": "ok",
                "action": "disable",
                "platform": "darwin",
                "read_only": True,
                "auto_update": False,
                "enabled": False,
                "removed": removed,
                "label": LAUNCHD_UPDATES_LABEL,
                "plist_path": str(plist_path),
                "library_root": str(root),
                "report_path": str(report_path),
                "state_path": str(state_path),
                "last_update_check_at": last_at,
                "updates_check_due": updates_due,
            }
        else:
            enabled = plist_path.is_file()
            sched_info: dict[str, Any] | None = None
            configured_root: str | None = None
            if enabled:
                try:
                    parsed_plist = plistlib.loads(plist_path.read_bytes())
                    cal = parsed_plist.get("StartCalendarInterval")
                    if isinstance(cal, dict):
                        sched_info = {
                            "weekday": cal.get("Weekday"),
                            "hour": cal.get("Hour"),
                            "minute": cal.get("Minute"),
                        }
                    pargs = parsed_plist.get("ProgramArguments")
                    if isinstance(pargs, list) and "--root" in pargs:
                        ridx = pargs.index("--root")
                        if ridx + 1 < len(pargs):
                            configured_root = str(pargs[ridx + 1])
                except (OSError, plistlib.InvalidFileException, ValueError):
                    pass

            payload = {
                "status": "ok",
                "action": "status",
                "platform": "darwin",
                "read_only": True,
                "auto_update": False,
                "enabled": enabled,
                "label": LAUNCHD_UPDATES_LABEL,
                "plist_path": str(plist_path),
                "library_root": str(root),
                "configured_root": configured_root,
                "report_path": str(report_path),
                "report_exists": report_path.is_file(),
                "state_path": str(state_path),
                "schedule": sched_info,
                "last_update_check_at": last_at,
                "updates_check_due": updates_due,
            }

        if json_out:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            print(f"Weekly Update Check Schedule (macOS LaunchAgent — read-only, never runs update)")
            print(f"  Action:              {payload['action']}")
            print(f"  Enabled:             {payload['enabled']}")
            print(f"  Label:               {LAUNCHD_UPDATES_LABEL}")
            print(f"  Plist path:          {plist_path}")
            print(f"  Library root:        {root}")
            print(f"  Report output:       {report_path}")
            print(f"  Last check:          {last_at or 'never'}")
            print(f"  Updates check due:   {updates_due}")
            if action == "enable" and launchctl_note:
                print(f"  launchctl note:      {launchctl_note} (plist saved; load manually if needed)")
        return 0

    if plat.startswith("linux"):
        payload = {
            "status": "ok",
            "action": action,
            "platform": "linux",
            "read_only": True,
            "auto_update": False,
            "supported_auto_install": False,
            "library_root": str(root),
            "report_path": str(report_path),
            "report_exists": report_path.is_file(),
            "state_path": str(state_path),
            "schedule": {"weekday": weekday, "hour": hour, "minute": minute},
            "crontab_line": crontab_line,
            "last_update_check_at": last_at,
            "updates_check_due": updates_due,
        }
        if json_out:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            print("Weekly Update Check Schedule (Linux crontab — read-only, never runs update)")
            print(f"  Library root:        {root}")
            print(f"  Report output:       {report_path}")
            print(f"  Last check:          {last_at or 'never'}")
            print(f"  Updates check due:   {updates_due}")
            if action == "disable":
                print("  To disable, run `crontab -e` and remove the skillctl check-updates line.")
            else:
                print("  Add this line with `crontab -e`:")
                print(f"    {crontab_line}")
        return 0

    payload = {
        "status": "ok",
        "action": action,
        "platform": plat,
        "read_only": True,
        "auto_update": False,
        "supported_auto_install": False,
        "library_root": str(root),
        "report_path": str(report_path),
        "report_exists": report_path.is_file(),
        "state_path": str(state_path),
        "command": check_argv,
        "last_update_check_at": last_at,
        "updates_check_due": updates_due,
    }
    if json_out:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(f"Weekly Update Check Schedule ({plat} — read-only, never runs update)")
        print(f"  Library root:        {root}")
        print(f"  Report output:       {report_path}")
        print(f"  Last check:          {last_at or 'never'}")
        print(f"  Updates check due:   {updates_due}")
        print("  Read-only command to schedule:")
        print("    " + " ".join(shlex.quote(a) for a in check_argv))
    return 0
