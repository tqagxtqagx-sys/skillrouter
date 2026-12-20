"""GitHub source URL parsing, git safety guards, history inspection, and bounded diffs."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlparse

from .constants import (
    ALLOW_LOCAL_GIT_REPOS_ENV,
    CHECK_UPDATES_MAX_DIFF_CHARS,
    CHECK_UPDATES_MAX_DIFF_LINES,
    IGNORE_FILES,
)
from .scanner import is_ignored_directory

_GITHUB_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.-]+$")

_GIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{40,64}$")


def _is_safe_github_segment(segment: str) -> bool:
    return bool(
        segment
        and segment not in {".", ".."}
        and not segment.startswith("-")
        and _GITHUB_SEGMENT_RE.fullmatch(segment)
    )


def _has_traversal_or_backslash(raw_path: str) -> bool:
    if "\\" in raw_path:
        return True
    for seg in raw_path.split("/"):
        if seg == "..":
            return True
    return False


def parse_github_source(source: str) -> tuple[str, str | None, str | None, str | None]:
    """Return (clone_url, branch, subpath, skill_hint) or raise ValueError.

    Accepts only https://github.com URLs (repo root, /tree/<branch>[/<subpath>],
    or /blob/<branch>[/<subpath>[/SKILL.md]]) and owner/repo[@skill] / owner/repo/subpath
    shorthands. Rejects path traversal ('..') and non-https://github.com schemes.
    """
    skill_hint = None
    src = source.strip()
    if not src:
        raise ValueError("Source must not be empty")
    if src.startswith("-"):
        raise ValueError(f"Unsupported source starting with '-': {source}")
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in src):
        raise ValueError(f"Source contains invalid whitespace or control characters: {source!r}")

    lower = src.lower()
    if "::" in lower or lower.startswith(("ext:", "ssh://", "http://", "file://", "git://", "ftp://", "ftps://", "git@")):
        raise ValueError(f"Unsupported source scheme (only https://github.com URLs are allowed): {source}")

    if "://" in src:
        parsed = urlparse(src)
        if parsed.scheme.lower() != "https":
            raise ValueError(f"Unsupported URL scheme {parsed.scheme!r}: only https://github.com URLs are allowed")
        if (parsed.hostname or "").lower() != "github.com" or parsed.port is not None:
            raise ValueError(f"Unsupported host {parsed.netloc!r}: only https://github.com URLs are allowed")
        if parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment:
            raise ValueError("GitHub URL must not contain credentials, query parameters, or fragments")

        raw_path = parsed.path
        decoded_path = unquote(raw_path)
        if _has_traversal_or_backslash(raw_path) or _has_traversal_or_backslash(decoded_path):
            raise ValueError(f"Path traversal is not allowed in GitHub URL: {source}")

        trimmed_path = decoded_path.strip("/")
        parts = trimmed_path.split("/") if trimmed_path else []
        if len(parts) < 2:
            raise ValueError(f"GitHub URL must include owner and repository: {source}")
        owner = parts[0]
        repo = parts[1][:-4] if parts[1].endswith(".git") else parts[1]
        if not _is_safe_github_segment(owner) or not _is_safe_github_segment(repo):
            raise ValueError(f"Invalid GitHub owner or repository name in source: {source}")

        branch: str | None = None
        subpath: str | None = None
        if len(parts) > 2:
            kind = parts[2]
            if kind not in {"tree", "blob"} or len(parts) < 4:
                raise ValueError(
                    "GitHub URL path must be a repository root, /tree/<branch>[/<subpath>], or /blob/<branch>[/<subpath>]"
                )
            branch, br_err = validate_git_branch(parts[3])
            if br_err or not branch or branch in {".", ".."}:
                raise ValueError(f"Invalid branch name in GitHub URL: {parts[3]!r}")
            sub_parts = parts[4:]
            for seg in sub_parts:
                if not seg or seg in {".", ".."} or "\\" in seg:
                    raise ValueError(f"Invalid subpath segment in GitHub URL: {source}")
            if kind == "blob" and sub_parts and sub_parts[-1].lower() == "skill.md":
                sub_parts = sub_parts[:-1]
            subpath = "/".join(sub_parts) if sub_parts else None
        return f"https://github.com/{owner}/{repo}.git", branch, subpath, skill_hint

    if "@" in src:
        repo_part, skill_hint = src.split("@", 1)
        if (
            not skill_hint
            or "/" in skill_hint
            or "\\" in skill_hint
            or skill_hint in {".", ".."}
            or skill_hint.startswith("-")
        ):
            raise ValueError(f"Invalid skill selector in source: {source}")
        src = repo_part

    if _has_traversal_or_backslash(src) or ":" in src:
        raise ValueError(f"Unsupported source format: {source}")

    segs = src.strip("/").split("/") if src.strip("/") else []
    if len(segs) < 2:
        raise ValueError(f"Unsupported source format: {source}")
    owner = segs[0]
    repo = segs[1][:-4] if segs[1].endswith(".git") else segs[1]
    if not _is_safe_github_segment(owner) or not _is_safe_github_segment(repo):
        raise ValueError(f"Unsupported source format: {source}")
    sub_segs = segs[2:]
    for seg in sub_segs:
        if not seg or seg in {".", ".."} or seg.startswith("-"):
            raise ValueError(f"Invalid subpath segment in source: {source}")
    subpath = "/".join(sub_segs) if sub_segs else None
    return f"https://github.com/{owner}/{repo}.git", None, subpath, skill_hint


def git_head_info(repo_dir: Path) -> tuple[str | None, str | None]:
    env = _git_safe_env()
    sha_res = subprocess.run(
        _safe_git_cmd("rev-parse", "HEAD", repo_dir=repo_dir),
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    sha = sha_res.stdout.strip() if sha_res.returncode == 0 else None
    br_res = subprocess.run(
        _safe_git_cmd("symbolic-ref", "--short", "HEAD", repo_dir=repo_dir),
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    br = br_res.stdout.strip() if br_res.returncode == 0 else None
    return sha, br


def _allow_local_git_repos_from_env() -> bool:
    return os.environ.get(ALLOW_LOCAL_GIT_REPOS_ENV, "").strip().lower() in {"1", "true", "yes"}


def validate_git_repo_url(
    repo_url: str,
    *,
    allow_local_repo: bool | None = None,
) -> tuple[str | None, str | None]:
    """Validate a repo_url read from skills.lock.json.

    Allows only https:// remote repositories by default. Local temporary git
    directories are accepted only when explicitly opted in via
    allow_local_repo=True or SKILLCTL_ALLOW_LOCAL_GIT_REPOS=1 (for tests),
    while preserving strict validation against option/scheme injection.
    """
    if not isinstance(repo_url, str) or not repo_url:
        return None, "unsafe repo_url in lockfile: empty value"
    if repo_url.startswith("-"):
        return None, f"unsafe repo_url in lockfile (leading '-'): {repo_url}"
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7f for ch in repo_url):
        return None, f"unsafe repo_url in lockfile (whitespace or control characters): {repo_url!r}"

    lower = repo_url.lower()
    if "::" in lower:
        return None, f"unsafe repo_url in lockfile (disallowed git remote helper scheme): {repo_url}"
    if lower.startswith(("ext:", "ssh://", "http://", "file://", "git://", "ftp://", "ftps://", "git@")):
        return None, f"unsafe repo_url in lockfile (only https:// remote URLs are allowed): {repo_url}"

    if "://" in repo_url:
        parsed = urlparse(repo_url)
        if parsed.scheme.lower() != "https":
            return None, f"unsafe repo_url in lockfile (only https:// remote URLs are allowed): {repo_url}"
        if not parsed.hostname:
            return None, f"unsafe repo_url in lockfile (missing hostname): {repo_url}"
        if parsed.username is not None or parsed.password is not None:
            return None, f"unsafe repo_url in lockfile (embedded credentials are not allowed): {repo_url}"
        if parsed.query or parsed.fragment:
            return None, f"unsafe repo_url in lockfile (query/fragment not allowed): {repo_url}"
        path_parts = [p for p in parsed.path.split("/") if p]
        if not path_parts or any(p in {".", ".."} for p in path_parts):
            return None, f"unsafe repo_url in lockfile (invalid repository path): {repo_url}"
        return repo_url, None

    if re.match(r"^[^/\\]+@[^/\\]+:", repo_url):
        return None, f"unsafe repo_url in lockfile (SSH remote URLs are not allowed): {repo_url}"

    allow_local = _allow_local_git_repos_from_env() if allow_local_repo is None else allow_local_repo
    if allow_local:
        if ":" in repo_url and not re.match(r"^[A-Za-z]:[\\/]", repo_url):
            return None, f"unsafe repo_url in lockfile (disallowed scheme): {repo_url}"
        local_path = Path(repo_url)
        if not local_path.is_absolute():
            return None, f"unsafe repo_url in lockfile (local repo must be an absolute path): {repo_url}"
        if local_path.is_symlink() or not local_path.is_dir():
            return None, f"unsafe repo_url in lockfile (local repo directory not found): {repo_url}"
        is_git_repo = (local_path / ".git").exists() or (
            (local_path / "HEAD").is_file() and (local_path / "objects").is_dir()
        )
        if not is_git_repo:
            return None, f"unsafe repo_url in lockfile (local path is not a git repository): {repo_url}"
        return str(local_path.resolve()), None

    return None, f"unsafe repo_url in lockfile (only https:// remote URLs are allowed): {repo_url}"


def validate_git_branch(branch: str | None) -> tuple[str | None, str | None]:
    if branch is None:
        return None, None
    if not isinstance(branch, str) or not branch:
        return None, "unsafe branch in lockfile: empty value"
    if branch.startswith("-") or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7f for ch in branch):
        return None, f"unsafe branch in lockfile: {branch!r}"
    if ".." in branch or "\\" in branch or branch.startswith("/") or branch.endswith("/"):
        return None, f"unsafe branch in lockfile: {branch!r}"
    return branch, None


def _git_safe_env() -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_LFS_SKIP_SMUDGE"] = "1"
    return env


def _safe_git_cmd(*git_args: str, repo_dir: Path | None = None) -> list[str]:
    cmd = [
        "git",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "submodule.recurse=false",
        "-c",
        "core.quotePath=false",
    ]
    if repo_dir is not None:
        cmd += ["-C", str(repo_dir)]
    cmd.extend(git_args)
    return cmd


def _normalize_repo_subpath(subpath: str | None) -> tuple[str | None, str | None]:
    if subpath is None:
        return None, None
    raw = str(subpath).strip()
    if not raw or raw == ".":
        return None, None
    if "\x00" in raw or "\\" in raw or raw.startswith("/"):
        return None, f"unsafe subpath in lockfile: {subpath}"
    cleaned = raw.strip("/")
    if not cleaned or cleaned == ".":
        return None, None
    parts = PurePosixPath(cleaned).parts
    if any(p in {"..", ""} for p in parts):
        return None, f"unsafe subpath in lockfile: {subpath}"
    return "/".join(parts), None


def _rel_to_subpath(repo_rel_path: str, subpath: str | None) -> str:
    if subpath and repo_rel_path.startswith(subpath + "/"):
        return repo_rel_path[len(subpath) + 1 :]
    return repo_rel_path


def _git_ls_remote_head(
    repo_url: str,
    branch: str | None,
    *,
    timeout: int = 30,
) -> tuple[str | None, str | None, str | None]:
    """Return (latest_sha, resolved_branch, error) using safe read-only git ls-remote."""
    valid_url, url_err = validate_git_repo_url(repo_url)
    if url_err or not valid_url:
        return None, branch, url_err or f"invalid repo_url: {repo_url}"
    valid_branch, br_err = validate_git_branch(branch)
    if br_err:
        return None, branch, br_err

    env = _git_safe_env()
    if valid_branch:
        ref = f"refs/heads/{valid_branch}"
        cmd = _safe_git_cmd("ls-remote", "--", valid_url, ref)
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=timeout)
        except subprocess.TimeoutExpired:
            return None, valid_branch, f"git ls-remote timed out after {timeout}s"
        except OSError as exc:
            return None, valid_branch, f"git ls-remote failed: {exc}"
        if res.returncode != 0:
            err = res.stderr.strip() or res.stdout.strip() or f"exit code {res.returncode}"
            return None, valid_branch, f"git ls-remote failed: {err}"
        for line in res.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) == 2 and parts[1].strip() == ref:
                return parts[0].strip(), valid_branch, None
        return None, valid_branch, f"branch '{valid_branch}' not found in remote"

    cmd = _safe_git_cmd("ls-remote", "--symref", "--", valid_url, "HEAD")
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, None, f"git ls-remote timed out after {timeout}s"
    except OSError as exc:
        return None, None, f"git ls-remote failed: {exc}"
    if res.returncode != 0:
        err = res.stderr.strip() or res.stdout.strip() or f"exit code {res.returncode}"
        return None, None, f"git ls-remote failed: {err}"
    resolved_branch: str | None = None
    head_sha: str | None = None
    for line in res.stdout.splitlines():
        if line.startswith("ref: "):
            m = re.match(r"^ref:\s+refs/heads/([^\t\s]+)\s+HEAD$", line.strip())
            if m:
                resolved_branch = m.group(1)
        else:
            parts = line.split("\t")
            if len(parts) == 2 and parts[1].strip() == "HEAD":
                head_sha = parts[0].strip()
    if not head_sha:
        return None, resolved_branch, "HEAD ref not found in remote"
    return head_sha, resolved_branch, None


def _clone_history_safely(
    repo_url: str,
    branch: str | None,
    repo_dir: Path,
    *,
    timeout: int = 120,
) -> tuple[bool, str | None]:
    """Fetch commit history safely without checking out working tree, running hooks, or recursing submodules."""
    valid_url, url_err = validate_git_repo_url(repo_url)
    if url_err or not valid_url:
        return False, url_err or f"invalid repo_url: {repo_url}"
    valid_branch, br_err = validate_git_branch(branch)
    if br_err:
        return False, br_err

    env = _git_safe_env()
    is_remote = valid_url.lower().startswith("https://")
    attempts: list[list[str]] = []

    def _make_clone_args(use_blobless: bool) -> list[str]:
        args = ["clone", "--no-checkout", "--single-branch", "--no-recurse-submodules"]
        if use_blobless:
            args.append("--filter=blob:none")
        if valid_branch:
            args += ["--branch", valid_branch]
        args += ["--", valid_url, str(repo_dir)]
        return args

    if is_remote:
        attempts.append(_make_clone_args(True))
    attempts.append(_make_clone_args(False))

    last_err = "git clone failed"
    for idx, clone_args in enumerate(attempts):
        if repo_dir.exists():
            shutil.rmtree(repo_dir, ignore_errors=True)
        cmd = _safe_git_cmd(*clone_args)
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=timeout)
        except subprocess.TimeoutExpired:
            last_err = f"git clone timed out after {timeout}s"
            continue
        except OSError as exc:
            last_err = f"git clone failed: {exc}"
            continue
        if res.returncode == 0:
            return True, None
        last_err = res.stderr.strip() or res.stdout.strip() or f"exit code {res.returncode}"
        if idx == len(attempts) - 1:
            break
    return False, f"git clone failed: {last_err}"


def _git_commit_exists(repo_dir: Path, sha: str) -> bool:
    if not sha or not re.fullmatch(r"[0-9a-fA-F]{4,64}", sha):
        return False
    res = subprocess.run(
        _safe_git_cmd("cat-file", "-e", f"{sha}^{{commit}}", repo_dir=repo_dir),
        capture_output=True,
        text=True,
        env=_git_safe_env(),
    )
    return res.returncode == 0


def _git_is_ancestor(repo_dir: Path, old_sha: str, new_sha: str) -> bool:
    res = subprocess.run(
        _safe_git_cmd("merge-base", "--is-ancestor", old_sha, new_sha, repo_dir=repo_dir),
        capture_output=True,
        text=True,
        env=_git_safe_env(),
    )
    return res.returncode == 0


def _git_find_skill_md_path(repo_dir: Path, commit_ref: str, subpath: str | None) -> str | None:
    tree_ref = f"{commit_ref}:{subpath}" if subpath else commit_ref
    res = subprocess.run(
        _safe_git_cmd("ls-tree", "--name-only", tree_ref, repo_dir=repo_dir),
        capture_output=True,
        text=True,
        env=_git_safe_env(),
    )
    if res.returncode != 0:
        return None
    entries = [line.strip() for line in res.stdout.splitlines() if line.strip()]
    match: str | None = None
    for entry in entries:
        if entry == "SKILL.md":
            match = entry
            break
        if entry.lower() == "skill.md" and match is None:
            match = entry
    if match is None:
        return None
    return f"{subpath}/{match}" if subpath else match


def _git_read_file_text(repo_dir: Path, commit_ref: str, repo_rel_path: str) -> str | None:
    res = subprocess.run(
        _safe_git_cmd("show", f"{commit_ref}:{repo_rel_path}", repo_dir=repo_dir),
        capture_output=True,
        env=_git_safe_env(),
    )
    if res.returncode != 0:
        return None
    return res.stdout.decode("utf-8", errors="replace").replace("\r\n", "\n")


def _git_collect_commits(
    repo_dir: Path,
    rev_spec: str,
    subpath: str | None,
    max_commits: int,
) -> tuple[int, list[dict[str, str]], bool]:
    env = _git_safe_env()
    pathspec = ["--", subpath] if subpath else []
    cnt_res = subprocess.run(
        _safe_git_cmd("rev-list", "--count", rev_spec, *pathspec, repo_dir=repo_dir),
        capture_output=True,
        text=True,
        env=env,
    )
    total_count = 0
    if cnt_res.returncode == 0:
        try:
            total_count = int(cnt_res.stdout.strip())
        except ValueError:
            total_count = 0

    log_res = subprocess.run(
        _safe_git_cmd(
            "log",
            "-n",
            str(max_commits),
            "--format=%H%x1f%h%x1f%cs%x1f%s",
            rev_spec,
            *pathspec,
            repo_dir=repo_dir,
        ),
        capture_output=True,
        text=True,
        env=env,
    )
    commits: list[dict[str, str]] = []
    if log_res.returncode == 0:
        for line in log_res.stdout.splitlines():
            if not line.strip():
                continue
            parts = line.split("\x1f", 3)
            if len(parts) == 4:
                commits.append(
                    {
                        "sha": parts[0],
                        "short_sha": parts[1],
                        "date": parts[2],
                        "subject": parts[3],
                    }
                )
    if total_count == 0 and commits:
        total_count = len(commits)
    return total_count, commits, total_count > len(commits)


def _git_collect_changed_files(
    repo_dir: Path,
    old_sha: str,
    latest_sha: str,
    subpath: str | None,
    max_files: int,
) -> tuple[int, list[dict[str, str]], bool]:
    pathspec = ["--", subpath] if subpath else []
    res = subprocess.run(
        _safe_git_cmd("diff", "--name-status", "-z", old_sha, latest_sha, *pathspec, repo_dir=repo_dir),
        capture_output=True,
        text=True,
        env=_git_safe_env(),
    )
    if res.returncode != 0 or not res.stdout:
        return 0, [], False

    tokens = res.stdout.split("\x00")
    if tokens and tokens[-1] == "":
        tokens.pop()
    entries: list[dict[str, str]] = []
    i = 0
    while i < len(tokens):
        status = tokens[i]
        i += 1
        if not status:
            continue
        code = status[:1]
        if code in {"R", "C"} and i + 1 < len(tokens):
            old_p = _rel_to_subpath(tokens[i], subpath)
            new_p = _rel_to_subpath(tokens[i + 1], subpath)
            i += 2
            entries.append({"status": code, "path": new_p, "old_path": old_p})
        elif i < len(tokens):
            p = _rel_to_subpath(tokens[i], subpath)
            i += 1
            entries.append({"status": code, "path": p})
    total = len(entries)
    return total, entries[:max_files], total > max_files


def _git_blob_sha1_of_file(fpath: Path) -> str:
    raw = fpath.read_bytes()
    header = f"blob {len(raw)}\0".encode("ascii")
    return hashlib.sha1(header + raw).hexdigest()


def _compare_local_dir_with_upstream_tree(
    repo_dir: Path,
    latest_sha: str,
    subpath: str | None,
    local_dir: Path | None,
    max_files: int,
) -> tuple[int, list[dict[str, str]], bool]:
    """Compare upstream git tree blob SHA-1s against local files without downloading blobs."""
    tree_ref = f"{latest_sha}:{subpath}" if subpath else latest_sha
    res = subprocess.run(
        _safe_git_cmd("ls-tree", "-r", "-z", tree_ref, repo_dir=repo_dir),
        capture_output=True,
        text=True,
        env=_git_safe_env(),
    )
    upstream_blobs: dict[str, str] = {}
    if res.returncode == 0 and res.stdout:
        for item in res.stdout.split("\x00"):
            if not item or "\t" not in item:
                continue
            meta_part, rel_path = item.split("\t", 1)
            meta_fields = meta_part.split()
            if len(meta_fields) >= 3 and meta_fields[1] == "blob":
                upstream_blobs[rel_path] = meta_fields[2]

    local_blobs: dict[str, str] = {}
    if local_dir is not None and local_dir.is_dir():
        for dirpath, dirnames, filenames in os.walk(local_dir):
            dirnames[:] = sorted(
                d for d in dirnames if not is_ignored_directory(d) and not (Path(dirpath) / d).is_symlink()
            )
            dpath = Path(dirpath)
            for fn in sorted(filenames):
                if fn in IGNORE_FILES or fn.endswith((".pyc", ".pyo")):
                    continue
                fpath = dpath / fn
                if fpath.is_symlink() or not fpath.is_file():
                    continue
                rel = fpath.relative_to(local_dir).as_posix()
                try:
                    local_blobs[rel] = _git_blob_sha1_of_file(fpath)
                except OSError:
                    continue

    entries: list[dict[str, str]] = []
    for rel in sorted(set(upstream_blobs) | set(local_blobs)):
        in_up = rel in upstream_blobs
        in_loc = rel in local_blobs
        if in_up and not in_loc:
            entries.append({"status": "A", "path": rel})
        elif in_loc and not in_up:
            entries.append({"status": "D", "path": rel})
        elif upstream_blobs[rel] != local_blobs[rel]:
            entries.append({"status": "M", "path": rel})
    total = len(entries)
    return total, entries[:max_files], total > max_files


def _format_bounded_diff(
    raw_diff: str,
    *,
    max_lines: int = CHECK_UPDATES_MAX_DIFF_LINES,
    max_chars: int = CHECK_UPDATES_MAX_DIFF_CHARS,
) -> tuple[dict[str, int], str, bool]:
    if not raw_diff.strip():
        return {"added": 0, "removed": 0}, "", False

    lines = raw_diff.splitlines()
    added = 0
    removed = 0
    hunk_start: int | None = None
    for idx, line in enumerate(lines):
        if hunk_start is None and line.startswith("@@ "):
            hunk_start = idx
        if line.startswith("+") and not line.startswith("+++"):
            added += 1
        elif line.startswith("-") and not line.startswith("---"):
            removed += 1

    body = lines[hunk_start:] if hunk_start is not None else [ln for ln in lines if ln.strip()]
    kept: list[str] = []
    char_total = 0
    truncated = False
    for line in body:
        if len(kept) >= max_lines:
            truncated = True
            break
        add_len = len(line) + (1 if kept else 0)
        if char_total + add_len > max_chars:
            if not kept:
                kept.append(line[: max(1, max_chars - 3)] + "...")
            truncated = True
            break
        kept.append(line)
        char_total += add_len

    if truncated:
        kept.append("... (diff truncated)")
    return {"added": added, "removed": removed}, "\n".join(kept), truncated
