#!/usr/bin/env -S python3 -B
"""Reproducible MCP token-cost benchmark for SkillRouter.

Spins up a self-contained temporary SkillLibrary (20 realistic skills backed by
local Git repositories; zero network access and zero writes outside temp dirs),
runs real stdio MCP JSON-RPC calls against a compiled `skillrouter` binary, and
measures exact UTF-8 character counts and deterministic token estimates
(`ceil(chars / 4)`) across 4 core scenarios plus MCP session bootstrap overhead:

  0. mcp_bootstrap  — `initialize` instructions + `tools/list` LLM tool schemas
  1. search_skills  — 3 multi-match queries using server default limit
  2. read_skill     — first load + repeat load (auto-uses `if_none_match` when
                      `content_hash` is returned) + optional huge-skill section
  3. check_updates  — 20 tracked skills (1 upstream update, 19 up-to-date)
  4. install_flow   — 2-step `install_skill` preview (`dry_run=true`) + apply
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXED_GIT_DATE = "2026-04-01T12:00:00Z"
FIXED_GIT_DATE_V2 = "2026-04-10T12:00:00Z"


def est_tokens(text: str) -> int:
    """Deterministic zero-dependency token estimate: ceil(len(text) / 4)."""
    n = len(text)
    return (n + 3) // 4


def compact_json(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False, sort_keys=True)


class MCPBenchClient:
    """Minimal stdio JSON-RPC client capturing exact wire payloads."""

    def __init__(self, cmd: list[str], env: dict[str, str]) -> None:
        self.proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            env=env,
        )
        self._id = 0
        self.init_result = self._initialize()
        self.tools = self._list_tools()

    def _send(self, obj: dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def _recv(self) -> dict[str, Any]:
        assert self.proc.stdout is not None
        while True:
            line = self.proc.stdout.readline()
            if not line:
                err = self.proc.stderr.read() if self.proc.stderr else ""
                raise RuntimeError(f"MCP server closed stdout unexpectedly. stderr={err}")
            line = line.strip()
            if not line:
                continue
            msg = json.loads(line)
            if "id" in msg:
                return msg

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._id += 1
        req: dict[str, Any] = {"jsonrpc": "2.0", "id": self._id, "method": method}
        if params is not None:
            req["params"] = params
        self._send(req)
        return self._recv()

    def _initialize(self) -> dict[str, Any]:
        resp = self.request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "skillrouter-token-bench", "version": "1.0"},
            },
        )
        if "error" in resp:
            raise RuntimeError(f"MCP initialize error: {resp['error']}")
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return resp["result"]

    def _list_tools(self) -> list[dict[str, Any]]:
        resp = self.request("tools/list", {})
        if "error" in resp:
            raise RuntimeError(f"MCP tools/list error: {resp['error']}")
        tools = resp["result"].get("tools", [])
        return sorted(tools, key=lambda t: t.get("name", ""))

    def tool_input_props(self, tool_name: str) -> set[str]:
        for t in self.tools:
            if t.get("name") == tool_name:
                props = t.get("inputSchema", {}).get("properties", {})
                return set(props.keys())
        return set()

    def call_tool(self, name: str, arguments: dict[str, Any]) -> tuple[dict[str, Any], str]:
        """Call a tool and return (parsed_payload, exact_text_sent_to_model)."""
        resp = self.request("tools/call", {"name": name, "arguments": arguments})
        if "error" in resp:
            raise RuntimeError(f"RPC error calling {name}: {resp['error']}")
        result = resp.get("result", {})
        if result.get("isError"):
            raise RuntimeError(f"Tool error calling {name}: {result}")
        text_parts = [
            item["text"]
            for item in result.get("content", [])
            if item.get("type") == "text" and isinstance(item.get("text"), str)
        ]
        raw_text = "\n".join(text_parts)
        if "structuredContent" in result and result["structuredContent"] is not None:
            parsed = result["structuredContent"]
            if not raw_text:
                raw_text = compact_json(parsed)
            return parsed, raw_text
        parsed = json.loads(raw_text) if raw_text else {}
        return parsed, raw_text

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
            self.proc.terminate()
            self.proc.wait(timeout=3)
        except Exception:
            self.proc.kill()


def _run(cmd: list[str], cwd: Path | None = None, env: dict[str, str] | None = None) -> str:
    res = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"Command failed ({res.returncode}): {' '.join(cmd)}\nstdout: {res.stdout}\nstderr: {res.stderr}")
    return res.stdout.strip()


def _make_huge_skill_body() -> str:
    sections = [
        (
            "Architecture Overview",
            "Define explicit service boundaries, stateless API tiers, and event-driven async workers. "
            "Every bounded context owns its primary datastore and exposes versioned contracts over HTTP or gRPC. "
            "Document data ownership, synchronous latency budgets, and failure isolation domains before creating new services.",
        ),
        (
            "Networking and Ingress",
            "Terminate TLS 1.3 at the edge proxy, enforce strict HSTS headers, and propagate W3C Trace-Context headers "
            "across every internal hop. Configure connection pool limits, explicit connect/read/write timeouts, "
            "and bounded exponential backoff with full jitter on idempotent retries.",
        ),
        (
            "Authentication and Authorization",
            "Validate short-lived JWT access tokens using pinned JWKS rotation with explicit issuer and audience checks. "
            "Enforce resource-level authorization close to the data boundary rather than relying solely on gateway routing. "
            "Audit every privileged mutation with actor identity, request ID, and before/after state references.",
        ),
        (
            "Storage and Migrations",
            "Use expand-and-contract schema migrations so old and new application binaries run safely side by side. "
            "Avoid full-table locks during peak traffic by creating indexes concurrently and backfilling in bounded batches. "
            "Verify point-in-time recovery restores on an isolated staging database every quarter.",
        ),
        (
            "Observability and SLOs",
            "Instrument golden signals (latency histograms, traffic rate, error ratio, saturation) with bounded label cardinality. "
            "Define burn-rate alerts tied to 30-day error budgets instead of noisy CPU threshold alarms. "
            "Emit structured JSON logs with correlation IDs while redacting credentials, tokens, and PII.",
        ),
        (
            "Deployment and Rollouts",
            "Promote immutable container digests built from pinned lockfiles through staging, canary, and production waves. "
            "Gate each rollout stage on automated health checks, synthetic probes, and error-budget regression guards. "
            "Keep one-command rollback playbooks tested so operators can revert within five minutes.",
        ),
        (
            "Incident Response",
            "Declare an incident commander immediately when customer-facing SLOs breach burn-rate thresholds. "
            "Prioritize mitigation over root-cause analysis: shed non-critical load, disable broken feature flags, or roll back. "
            "Capture a timestamped timeline and publish a blameless postmortem with concrete prevention owners within 48 hours.",
        ),
        (
            "Cost and Capacity Controls",
            "Track unit economics per tenant or per thousand requests alongside p95 latency metrics. "
            "Set hard autoscaling ceilings, log retention TTLs, and anomaly budgets to prevent runaway cloud spend. "
            "Review idle compute, oversized instances, and cross-zone data transfer charges monthly.",
        ),
    ]
    lines = [
        "# Platform Architecture Handbook",
        "",
        "Comprehensive engineering guide for designing, operating, and scaling multi-service production platforms.",
        "",
    ]
    for idx, (title, prose) in enumerate(sections, 1):
        lines.append(f"## {title}")
        lines.append("")
        lines.append(prose)
        lines.append("")
        for step in range(1, 7):
            lines.append(
                f"{step}. **Rule {idx}.{step} ({title}):** Verify automated checks, explicit timeouts, "
                f"deterministic configuration, and observable telemetry before promoting changes in this domain."
            )
        lines.append("")
        lines.append(f"### {title} Checklist")
        lines.append("")
        lines.append(f"- Confirm runbooks for {title.lower()} are current and reviewed.")
        lines.append(f"- Verify staging soak tests exercise failure modes for {title.lower()}.")
        lines.append(f"- Ensure dashboards link directly to alerts covering {title.lower()}.")
        lines.append("")
    return "\n".join(lines).strip() + "\n"


def _fixture_skills() -> list[dict[str, Any]]:
    """Return 20 deterministic, realistic skills spanning 4 domain clusters."""
    api_example = (REPO_ROOT / "examples" / "api-design" / "SKILL.md.example").read_text(encoding="utf-8")
    api_checklist = (REPO_ROOT / "examples" / "api-design" / "references" / "checklist.md").read_text(encoding="utf-8")
    review_example = (REPO_ROOT / "examples" / "code-review" / "SKILL.md.example").read_text(encoding="utf-8")
    review_sev = (REPO_ROOT / "examples" / "code-review" / "references" / "severity-guide.md").read_text(encoding="utf-8")

    def std_skill(name: str, desc: str, keywords: list[str], body: str, refs: dict[str, str] | None = None) -> dict[str, Any]:
        kw_block = "\n".join(f"  - {k}" for k in keywords)
        skill_md = f"---\nname: {name}\ndescription: {desc}\nkeywords:\n{kw_block}\n---\n\n{body.strip()}\n"
        return {"name": name, "skill_md": skill_md, "refs": refs or {}}

    return [
        # Cluster A: API / REST / HTTP (6 skills)
        {
            "name": "api-design",
            "skill_md": api_example,
            "refs": {"references/checklist.md": api_checklist},
            "has_upstream_update": True,
        },
        std_skill(
            "api-versioning",
            "Plan backward-compatible REST API versioning, deprecation headers, and HTTP contract evolution with structured error responses.",
            ["rest", "api", "http", "versioning", "deprecation", "error"],
            "# API Versioning\n\nManage REST API contract lifecycles safely.\n\n## Rules\n\n"
            "1. Prefer additive fields over breaking payload changes.\n"
            "2. Publish Sunset and Deprecation HTTP headers 90 days before removal.\n"
            "3. Return structured error envelopes on unsupported API versions.\n",
        ),
        std_skill(
            "api-rate-limiting",
            "Design REST API rate limiting, HTTP 429 error handling, token buckets, and cursor pagination stability under throttling.",
            ["rest", "api", "http", "rate-limit", "pagination", "error"],
            "# API Rate Limiting\n\nProtect HTTP endpoints with fair quotas and clear error handling.\n\n## Steps\n\n"
            "1. Enforce per-key and per-tenant token buckets.\n"
            "2. Emit Retry-After and X-RateLimit-Remaining headers.\n"
            "3. Keep cursor pagination tokens valid across retry windows.\n",
        ),
        std_skill(
            "api-error-handling",
            "Standardize REST API error handling, HTTP status code mapping, RFC 9457 problem details, and pagination edge cases.",
            ["rest", "api", "http", "error", "handling", "pagination"],
            "# API Error Handling\n\nDefine consistent HTTP error contracts across REST services.\n\n## Checklist\n\n"
            "1. Map validation failures to 422 and bad syntax to 400.\n"
            "2. Include stable machine-readable error codes and request_id.\n"
            "3. Never leak stack traces or internal SQL errors to clients.\n",
        ),
        std_skill(
            "api-pagination-patterns",
            "Implement keyset and cursor pagination for high-throughput REST API endpoints with stable ordering and HTTP error handling.",
            ["rest", "api", "pagination", "cursor", "http", "design"],
            "# API Pagination Patterns\n\nAvoid deep offset scans on mutable REST API collections.\n\n## Guidelines\n\n"
            "1. Encode opaque base64url cursors over deterministic sort keys.\n"
            "2. Bound max page size strictly (e.g. 100 items).\n"
            "3. Return clear 400 errors on malformed or expired cursors.\n",
        ),
        std_skill(
            "api-auth-oauth",
            "Design REST API authentication with OAuth 2.1, scoped JWT validation, and clean HTTP 401/403 error handling.",
            ["rest", "api", "oauth", "http", "error", "design"],
            "# API Auth and OAuth\n\nSecure REST APIs with least-privilege scopes.\n\n## Principles\n\n"
            "1. Distinguish 401 Unauthenticated from 403 Forbidden.\n"
            "2. Rotate signing keys via JWKS with bounded cache TTL.\n"
            "3. Validate aud, iss, exp, and required scope claims on every call.\n",
        ),
        # Cluster B: Code Review / Security / Diff (5 skills)
        {
            "name": "code-review",
            "skill_md": review_example,
            "refs": {"references/severity-guide.md": review_sev},
        },
        std_skill(
            "security-code-audit",
            "Audit pull request diffs and source code for security vulnerabilities, auth bypasses, injection risks, and secret leaks.",
            ["code", "review", "security", "diff", "pull request", "audit"],
            "# Security Code Audit\n\nReview diffs systematically for exploitable defects.\n\n## Focus Areas\n\n"
            "1. Untrusted input crossing shell, SQL, template, or filesystem boundaries.\n"
            "2. Missing authorization checks on state-mutating endpoints.\n"
            "3. Hardcoded secrets or unsafe deserialization in pull requests.\n",
        ),
        std_skill(
            "pr-diff-checklist",
            "Structured pull request diff review checklist covering correctness, security regressions, edge cases, and test coverage.",
            ["pull request", "diff", "code", "review", "security", "checklist"],
            "# Pull Request Diff Checklist\n\nKeep code reviews thorough and fast.\n\n## Order\n\n"
            "1. Verify scope matches ticket requirements.\n"
            "2. Check boundary values, nil/empty inputs, and error propagation.\n"
            "3. Confirm deterministic regression tests cover every new branch.\n",
        ),
        std_skill(
            "dependency-cve-review",
            "Review pull request lockfile diffs for supply-chain security risks, known CVEs, and license incompatibilities.",
            ["security", "diff", "review", "pull request", "cve", "dependencies"],
            "# Dependency CVE Review\n\nInspect package upgrades in pull requests.\n\n## Checks\n\n"
            "1. Verify checksum pinning and trusted registries.\n"
            "2. Flag transitive vulnerabilities and postinstall scripts.\n"
            "3. Confirm license compatibility before merging.\n",
        ),
        std_skill(
            "sql-injection-review",
            "Review database queries in pull request diffs for SQL injection security bugs, unsafe string interpolation, and missing parameterization.",
            ["sql", "security", "code", "review", "diff", "pull request"],
            "# SQL Injection Review\n\nEliminate dynamic SQL construction risks during code review.\n\n## Verification\n\n"
            "1. Require bound parameters for every user-supplied value.\n"
            "2. Allowlist dynamic identifiers such as sort columns.\n"
            "3. Add negative security tests with malicious payloads.\n",
        ),
        # Cluster C: Database / Migrations / Schema (5 skills)
        std_skill(
            "db-migration-safe",
            "Plan and execute safe zero-downtime database schema migrations using expand-and-contract steps and lock timeouts.",
            ["database", "schema", "migration", "zero downtime", "sql"],
            "# Safe Database Migrations\n\nShip relational schema changes without production outages.\n\n## Workflow\n\n"
            "1. Add nullable columns or new tables first (expand).\n"
            "2. Dual-write and backfill in small throttled batches.\n"
            "3. Switch readers, enforce constraints with NOT VALID + VALIDATE, then drop legacy columns (contract).\n"
            "4. Set explicit lock_timeout and statement_timeout on every DDL statement.\n",
        ),
        std_skill(
            "schema-zero-downtime",
            "Design zero-downtime database schema evolution for PostgreSQL and MySQL migrations with backward-compatible rollouts.",
            ["database", "schema", "migration", "zero downtime", "postgres"],
            "# Zero-Downtime Schema Evolution\n\nKeep old and new app versions compatible during database migrations.\n\n"
            "## Rules\n\n1. Never rename or drop active columns in a single deploy.\n"
            "2. Build indexes CONCURRENTLY.\n"
            "3. Rehearse rollback scripts against production-like row counts.\n",
        ),
        std_skill(
            "postgres-index-tuning",
            "Optimize PostgreSQL database indexes, schema design, and zero-downtime concurrent index migrations for query latency.",
            ["database", "postgres", "schema", "migration", "index", "zero downtime"],
            "# PostgreSQL Index Tuning\n\nSpeed up slow queries safely.\n\n## Steps\n\n"
            "1. Inspect EXPLAIN (ANALYZE, BUFFERS) before adding indexes.\n"
            "2. Create indexes CONCURRENTLY to avoid write blocking.\n"
            "3. Drop redundant unused indexes to reduce write amplification.\n",
        ),
        std_skill(
            "query-plan-analysis",
            "Diagnose slow SQL database queries, schema bottlenecks, and post-migration execution plan regressions.",
            ["database", "schema", "migration", "query", "sql", "performance"],
            "# Query Plan Analysis\n\nFind root causes of database latency spikes.\n\n## Checklist\n\n"
            "1. Compare estimated vs actual rows in EXPLAIN ANALYZE.\n"
            "2. Check stale statistics after large schema migrations.\n"
            "3. Eliminate N+1 query loops and unnecessary sorts.\n",
        ),
        std_skill(
            "backup-recovery-drill",
            "Run deterministic database backup verification, schema restore drills, and pre-migration snapshot checks for zero-downtime safety.",
            ["database", "schema", "migration", "backup", "zero downtime", "recovery"],
            "# Backup and Recovery Drill\n\nProve backups restore cleanly before risky database migrations.\n\n## Steps\n\n"
            "1. Capture verified logical and physical snapshots.\n"
            "2. Restore into an isolated environment and run checksum queries.\n"
            "3. Record RTO and RPO timings.\n",
        ),
        # Cluster D: DevOps / Architecture / Huge skill (4 skills)
        std_skill(
            "docker-multistage-build",
            "Author minimal reproducible multi-stage Dockerfiles with non-root runtime images and pinned base digests.",
            ["docker", "container", "build", "security", "ci"],
            "# Multi-Stage Docker Builds\n\nKeep production container images small and secure.\n\n## Steps\n\n"
            "1. Compile in a builder stage and copy only static artifacts.\n"
            "2. Run as a non-root UID with read-only root filesystem.\n"
            "3. Pin base image digests and scan before publishing.\n",
        ),
        std_skill(
            "ci-pipeline-hardening",
            "Harden GitHub Actions CI workflows with minimal token permissions, pinned commit SHAs, and reproducible builds.",
            ["ci", "github actions", "security", "pipeline", "supply chain"],
            "# CI Pipeline Hardening\n\nLock down automated build pipelines.\n\n## Controls\n\n"
            "1. Set default permissions to contents: read.\n"
            "2. Pin third-party actions to full 40-char commit SHAs.\n"
            "3. Separate untrusted PR execution from release credentials.\n",
        ),
        std_skill(
            "observability-slo-guide",
            "Define service-level objectives, multi-window burn-rate alerts, and structured telemetry for production backends.",
            ["observability", "slo", "metrics", "alerts", "tracing"],
            "# Observability and SLO Guide\n\nAlert on user impact rather than infrastructure noise.\n\n## Guidelines\n\n"
            "1. Measure availability and latency at the service boundary.\n"
            "2. Page only on fast burn-rate alerts consuming error budget.\n"
            "3. Propagate trace IDs across HTTP and queue boundaries.\n",
        ),
        std_skill(
            "platform-architecture-handbook",
            "Comprehensive multi-section platform architecture handbook covering networking, auth, migrations, observability, rollouts, incident response, and cost controls.",
            ["architecture", "platform", "incident response", "observability", "handbook"],
            _make_huge_skill_body(),
        ),
    ]


def _setup_fixture_workspace(work_dir: Path, skillctl_path: Path) -> dict[str, Path]:
    """Create deterministic SkillLibrary + local git upstream repo + install candidate."""
    lib_dir = work_dir / "SkillLibrary"
    state_dir = work_dir / "state"
    upstream_repo = work_dir / "upstream-skills-repo"
    candidate_dir = work_dir / "incoming" / "release-checklist"

    git_env = os.environ.copy()
    git_env.update(
        {
            "GIT_AUTHOR_NAME": "bench",
            "GIT_AUTHOR_EMAIL": "bench@example.com",
            "GIT_COMMITTER_NAME": "bench",
            "GIT_COMMITTER_EMAIL": "bench@example.com",
            "GIT_AUTHOR_DATE": FIXED_GIT_DATE,
            "GIT_COMMITTER_DATE": FIXED_GIT_DATE,
            "SKILLCTL_STATE_DIR": str(state_dir),
            "SKILLCTL_ALLOW_LOCAL_GIT_REPOS": "1",
        }
    )

    skills = _fixture_skills()
    upstream_repo.mkdir(parents=True, exist_ok=True)
    _run(["git", "init", "-b", "main"], cwd=upstream_repo, env=git_env)
    _run(["git", "config", "user.name", "bench"], cwd=upstream_repo, env=git_env)
    _run(["git", "config", "user.email", "bench@example.com"], cwd=upstream_repo, env=git_env)

    # Write all 20 skills into upstream_repo/skills/<name>/ and into SkillLibrary/<name>/
    _run([sys.executable, "-B", str(skillctl_path), "init", "--library", str(lib_dir)], env=git_env)
    for sk in skills:
        for base in (upstream_repo / "skills" / sk["name"], lib_dir / sk["name"]):
            base.mkdir(parents=True, exist_ok=True)
            (base / "SKILL.md").write_text(sk["skill_md"], encoding="utf-8")
            for rel, content in sk["refs"].items():
                target = base / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")

    _run(["git", "add", "-A"], cwd=upstream_repo, env=git_env)
    _run(["git", "commit", "-m", "initial 20 skills"], cwd=upstream_repo, env=git_env)
    sha1 = _run(["git", "rev-parse", "HEAD"], cwd=upstream_repo, env=git_env)

    # Sync lockfile/inventory/routing and bind all 20 skills to upstream_repo at sha1
    _run([sys.executable, "-B", str(skillctl_path), "--root", str(lib_dir), "sync-all"], env=git_env)
    lock_path = lib_dir / "skills.lock.json"
    lock_doc = json.loads(lock_path.read_text(encoding="utf-8"))
    for sk in skills:
        entry = lock_doc["skills"][sk["name"]]
        entry["source_type"] = "github"
        entry["source"] = str(upstream_repo)
        entry["repo_url"] = str(upstream_repo)
        entry["branch"] = "main"
        entry["subpath"] = f"skills/{sk['name']}"
        entry["commit_sha"] = sha1
    lock_path.write_text(json.dumps(lock_doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # Commit one realistic upstream update to api-design only (leaving 19 skills unchanged in subpath)
    git_env_v2 = dict(git_env)
    git_env_v2["GIT_AUTHOR_DATE"] = FIXED_GIT_DATE_V2
    git_env_v2["GIT_COMMITTER_DATE"] = FIXED_GIT_DATE_V2
    api_up_skill = upstream_repo / "skills" / "api-design" / "SKILL.md"
    api_up_skill.write_text(
        api_up_skill.read_text(encoding="utf-8").replace(
            "5. **Backward-compatible evolution:** Prefer additive fields; version breaking contract changes explicitly.",
            "5. **Backward-compatible evolution:** Prefer additive fields; version breaking contract changes explicitly.\n"
            "6. **Explicit rate limits:** Return `429` with standard `Retry-After` headers on throttled endpoints.",
        ),
        encoding="utf-8",
    )
    api_up_ref = upstream_repo / "skills" / "api-design" / "references" / "checklist.md"
    api_up_ref.write_text(
        api_up_ref.read_text(encoding="utf-8") + "\n- [ ] `429` responses include `Retry-After` headers.\n",
        encoding="utf-8",
    )
    _run(["git", "add", "-A"], cwd=upstream_repo, env=git_env_v2)
    _run(
        ["git", "commit", "-m", "docs(api-design): add rate-limit Retry-After guidance"],
        cwd=upstream_repo,
        env=git_env_v2,
    )

    # Create local candidate skill for the install_skill flow
    candidate_dir.mkdir(parents=True, exist_ok=True)
    (candidate_dir / "SKILL.md").write_text(
        "---\n"
        "name: release-checklist\n"
        "description: Pre-release verification checklist covering tests, changelogs, checksums, and rollback safety.\n"
        "keywords:\n"
        "  - release\n"
        "  - checklist\n"
        "  - verification\n"
        "---\n\n"
        "# Release Checklist\n\n"
        "Run before tagging any release.\n\n"
        "1. Confirm full test suite and linters pass.\n"
        "2. Verify checksums and release notes match the tagged commit.\n"
        "3. Confirm rollback procedure is documented.\n",
        encoding="utf-8",
    )

    return {
        "lib_dir": lib_dir,
        "state_dir": state_dir,
        "upstream_repo": upstream_repo,
        "candidate_dir": candidate_dir,
    }


def run_benchmark(binary: Path, skillctl_path: Path, label: str) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="sr-tbench-") as tmp_raw:
        work_dir = Path(tmp_raw).resolve()
        paths = _setup_fixture_workspace(work_dir, skillctl_path)

        env = os.environ.copy()
        env["SKILLCTL_STATE_DIR"] = str(paths["state_dir"])
        env["SKILLCTL_ALLOW_LOCAL_GIT_REPOS"] = "1"
        env["SKILLROUTER_SKILLCTL"] = str(skillctl_path)

        client = MCPBenchClient([str(binary), "--skills-dir", str(paths["lib_dir"])], env=env)
        try:
            server_info = client.init_result.get("serverInfo", {})

            # 0. MCP session bootstrap overhead (instructions + LLM-facing tool definitions)
            instructions_text = client.init_result.get("instructions", "")
            llm_tool_defs = [
                {
                    "name": t.get("name", ""),
                    "description": t.get("description", ""),
                    "inputSchema": t.get("inputSchema", {}),
                }
                for t in client.tools
            ]
            tool_defs_text = compact_json(llm_tool_defs)
            full_tools_list_text = compact_json(client.tools)
            bootstrap_chars = len(instructions_text) + len(tool_defs_text)
            bootstrap_tokens = est_tokens(instructions_text) + est_tokens(tool_defs_text)

            # 1. search_skills (3 realistic multi-match queries using default limit)
            search_queries = [
                "REST API design pagination error handling",
                "code review pull request security diff",
                "database schema migration zero downtime",
            ]
            search_runs = []
            for q in search_queries:
                parsed, raw_text = client.call_tool("search_skills", {"query": q})
                cands = parsed.get("candidates") or []
                search_runs.append(
                    {
                        "query": q,
                        "candidates": len(cands),
                        "top1": cands[0]["name"] if cands else None,
                        "chars": len(raw_text),
                        "est_tokens": est_tokens(raw_text),
                    }
                )
            search_total_chars = sum(r["chars"] for r in search_runs)
            search_total_tokens = sum(r["est_tokens"] for r in search_runs)

            # 2. read_skill (first load + repeat load on 2 skills: with resources & without resources)
            read_targets = ["api-design", "db-migration-safe"]
            first_loads = []
            repeat_loads = []
            for skill_name in read_targets:
                p1, t1 = client.call_tool("read_skill", {"name": skill_name})
                first_loads.append(
                    {
                        "skill": skill_name,
                        "chars": len(t1),
                        "est_tokens": est_tokens(t1),
                        "instructions_chars": len(p1.get("instructions", "")),
                        "has_content_hash": bool(p1.get("content_hash")),
                    }
                )
                repeat_args: dict[str, Any] = {"name": skill_name}
                if p1.get("content_hash"):
                    repeat_args["if_none_match"] = p1["content_hash"]
                p2, t2 = client.call_tool("read_skill", repeat_args)
                repeat_loads.append(
                    {
                        "skill": skill_name,
                        "used_if_none_match": "if_none_match" in repeat_args,
                        "not_modified": bool(p2.get("not_modified")),
                        "chars": len(t2),
                        "est_tokens": est_tokens(t2),
                    }
                )

            read_first_chars = sum(r["chars"] for r in first_loads)
            read_first_tokens = sum(r["est_tokens"] for r in first_loads)
            read_repeat_chars = sum(r["chars"] for r in repeat_loads)
            read_repeat_tokens = sum(r["est_tokens"] for r in repeat_loads)

            # 2b. Optional huge-skill section load (toc_only + section when supported; full read otherwise)
            huge_name = "platform-architecture-handbook"
            huge_full_parsed, huge_full_text = client.call_tool("read_skill", {"name": huge_name})
            read_props = client.tool_input_props("read_skill")
            if "toc_only" in read_props and "section" in read_props:
                _, toc_text = client.call_tool("read_skill", {"name": huge_name, "toc_only": True})
                sec_parsed, sec_text = client.call_tool(
                    "read_skill", {"name": huge_name, "section": "Incident Response"}
                )
                assert "Incident Response" in sec_parsed.get("instructions", "")
                huge_targeted = {
                    "mode": "toc_only+section",
                    "toc_chars": len(toc_text),
                    "section_chars": len(sec_text),
                    "chars": len(toc_text) + len(sec_text),
                    "est_tokens": est_tokens(toc_text) + est_tokens(sec_text),
                    "default_full_instructions_chars": len(huge_full_parsed.get("instructions", "")),
                    "default_full_chars": len(huge_full_text),
                    "default_full_est_tokens": est_tokens(huge_full_text),
                }
            else:
                huge_targeted = {
                    "mode": "full_load_only",
                    "chars": len(huge_full_text),
                    "est_tokens": est_tokens(huge_full_text),
                    "default_full_instructions_chars": len(huge_full_parsed.get("instructions", "")),
                    "default_full_chars": len(huge_full_text),
                    "default_full_est_tokens": est_tokens(huge_full_text),
                }

            # 3. check_updates (20 tracked skills: 1 updated, 19 up-to-date)
            chk_parsed, chk_text = client.call_tool("check_updates", {})
            assert chk_parsed.get("updates_available") == 1, f"expected 1 update, got {chk_parsed}"
            assert chk_parsed.get("up_to_date_count") == 19, f"expected 19 up_to_date, got {chk_parsed}"
            check_updates_res = {
                "checked_skills": chk_parsed.get("checked_skills"),
                "updates_available": chk_parsed.get("updates_available"),
                "up_to_date_count": chk_parsed.get("up_to_date_count"),
                "up_to_date_items_returned": len(chk_parsed.get("up_to_date") or []),
                "chars": len(chk_text),
                "est_tokens": est_tokens(chk_text),
            }

            # 3b. list_skills (compact paginated listing when supported; measured on 20-skill fixture)
            tool_names = {t.get("name") for t in client.tools}
            list_skills_res: dict[str, Any] | None = None
            if "list_skills" in tool_names:
                ls_all_parsed, ls_all_text = client.call_tool("list_skills", {})
                ls_all_items = ls_all_parsed.get("skills") or []
                assert len(ls_all_items) == 20, f"expected 20 skills in default list_skills, got {len(ls_all_items)}"
                assert ls_all_parsed.get("total") == 20
                max_desc_len = max((len(it.get("description", "")) for it in ls_all_items), default=0)
                assert max_desc_len <= 160, f"description exceeded 160 chars: {max_desc_len}"

                ls_filt_parsed, ls_filt_text = client.call_tool(
                    "list_skills", {"prefix": "api-", "limit": 5}
                )
                ls_filt_items = ls_filt_parsed.get("skills") or []
                assert len(ls_filt_items) == 5 and ls_filt_parsed.get("total") == 6
                assert ls_filt_parsed.get("truncated") is True and ls_filt_parsed.get("next_offset") == 5

                list_skills_res = {
                    "default_page": {
                        "skills_returned": len(ls_all_items),
                        "total": ls_all_parsed.get("total"),
                        "max_description_chars": max_desc_len,
                        "chars": len(ls_all_text),
                        "est_tokens": est_tokens(ls_all_text),
                        "avg_tokens_per_skill": round(est_tokens(ls_all_text) / len(ls_all_items), 1),
                    },
                    "filtered_page": {
                        "prefix": "api-",
                        "limit": 5,
                        "skills_returned": len(ls_filt_items),
                        "total": ls_filt_parsed.get("total"),
                        "truncated": ls_filt_parsed.get("truncated"),
                        "chars": len(ls_filt_text),
                        "est_tokens": est_tokens(ls_filt_text),
                    },
                    "chars": len(ls_all_text),
                    "est_tokens": est_tokens(ls_all_text),
                }

            # 4. install_skill flow (default dry_run=true preview + explicit dry_run=false apply)
            prev_parsed, prev_text = client.call_tool(
                "install_skill", {"source": str(paths["candidate_dir"])}
            )
            assert prev_parsed.get("status") == "dry-run"
            app_parsed, app_text = client.call_tool(
                "install_skill", {"source": str(paths["candidate_dir"]), "dry_run": False}
            )
            assert app_parsed.get("status") == "ok" and app_parsed.get("reloaded") is True
            install_res = {
                "preview_chars": len(prev_text),
                "preview_est_tokens": est_tokens(prev_text),
                "apply_chars": len(app_text),
                "apply_est_tokens": est_tokens(app_text),
                "chars": len(prev_text) + len(app_text),
                "est_tokens": est_tokens(prev_text) + est_tokens(app_text),
            }

            # Combined default workflow total (excludes optional huge-skill toc+section)
            combined_chars = (
                bootstrap_chars
                + search_total_chars
                + read_first_chars
                + read_repeat_chars
                + check_updates_res["chars"]
                + install_res["chars"]
            )
            combined_tokens = (
                bootstrap_tokens
                + search_total_tokens
                + read_first_tokens
                + read_repeat_tokens
                + check_updates_res["est_tokens"]
                + install_res["est_tokens"]
            )

            scenarios: dict[str, Any] = {
                "mcp_bootstrap": {
                    "instructions_chars": len(instructions_text),
                    "instructions_est_tokens": est_tokens(instructions_text),
                    "tool_defs_chars": len(tool_defs_text),
                    "tool_defs_est_tokens": est_tokens(tool_defs_text),
                    "tools_list_full_chars": len(full_tools_list_text),
                    "chars": bootstrap_chars,
                    "est_tokens": bootstrap_tokens,
                },
                "search_skills": {
                    "runs": search_runs,
                    "chars": search_total_chars,
                    "est_tokens": search_total_tokens,
                },
                "read_skill_first_load": {
                    "runs": first_loads,
                    "chars": read_first_chars,
                    "est_tokens": read_first_tokens,
                },
                "read_skill_repeat_load": {
                    "runs": repeat_loads,
                    "chars": read_repeat_chars,
                    "est_tokens": read_repeat_tokens,
                },
                "read_skill_huge_optional_section": huge_targeted,
                "check_updates": check_updates_res,
                "install_flow": install_res,
            }
            if list_skills_res is not None:
                scenarios["list_skills"] = list_skills_res

            return {
                "label": label,
                "server_version": server_info.get("version", "unknown"),
                "tokenizer": "ceil(chars/4)",
                "fixture": {
                    "skills": 20,
                    "tracked_github_skills": 20,
                    "updates_available": 1,
                    "up_to_date_skills": 19,
                    "search_queries": len(search_queries),
                    "read_skills": read_targets,
                    "huge_skill": huge_name,
                },
                "scenarios": scenarios,
                "combined_default_workflow": {
                    "chars": combined_chars,
                    "est_tokens": combined_tokens,
                },
            }
        finally:
            client.close()


def format_comparison_markdown(before: dict[str, Any], after: dict[str, Any]) -> str:
    rows = [
        ("MCP bootstrap (`instructions` + tool schemas)", "mcp_bootstrap"),
        ("`search_skills` (3 multi-match queries, default limit)", "search_skills"),
        ("`read_skill` first load (2 skills, lossless full body)", "read_skill_first_load"),
        ("`read_skill` repeat load (2 unchanged skills)", "read_skill_repeat_load"),
        ("`check_updates` (20 tracked: 1 update, 19 up-to-date)", "check_updates"),
        ("`install_skill` flow (preview + apply)", "install_flow"),
    ]
    before_label = before.get("label") or "v0.7.1"
    after_label = after.get("label") or "current"
    lines = [
        f"| Scenario | Before (`{before_label}`) | After (`{after_label}`) | Delta | Savings |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    for title, key in rows:
        b = before["scenarios"][key]["est_tokens"]
        a = after["scenarios"][key]["est_tokens"]
        delta = a - b
        pct = ((b - a) / b * 100.0) if b else 0.0
        sign = "+" if delta > 0 else ""
        lines.append(f"| {title} | {b:,} tok | {a:,} tok | {sign}{delta:,} tok | {pct:.1f}% |")

    bt = before["combined_default_workflow"]["est_tokens"]
    at = after["combined_default_workflow"]["est_tokens"]
    td = at - bt
    tpct = ((bt - at) / bt * 100.0) if bt else 0.0
    tsign = "+" if td > 0 else ""
    lines.append(
        f"| **Total default workflow** | **{bt:,} tok** | **{at:,} tok** | **{tsign}{td:,} tok** | **{tpct:.1f}%** |"
    )

    # Optional huge-skill row separated explicitly
    bh = before["scenarios"]["read_skill_huge_optional_section"]["est_tokens"]
    ah = after["scenarios"]["read_skill_huge_optional_section"]["est_tokens"]
    hd = ah - bh
    hpct = ((bh - ah) / bh * 100.0) if bh else 0.0
    hsign = "+" if hd > 0 else ""
    lines.append(
        f"| *Optional huge skill (`toc_only` + `section`, opt-in only)* | *{bh:,} tok* | *{ah:,} tok* | *{hsign}{hd:,} tok* | *{hpct:.1f}%* |"
    )

    if "list_skills" in after.get("scenarios", {}):
        al = after["scenarios"]["list_skills"]
        al_tok = al["default_page"]["est_tokens"]
        al_avg = al["default_page"]["avg_tokens_per_skill"]
        af_tok = al["filtered_page"]["est_tokens"]
        if "list_skills" in before.get("scenarios", {}):
            bl_tok = before["scenarios"]["list_skills"]["default_page"]["est_tokens"]
            ld = al_tok - bl_tok
            lpct = ((bl_tok - al_tok) / bl_tok * 100.0) if bl_tok else 0.0
            lsign = "+" if ld > 0 else ""
            lines.append(
                f"| *`list_skills` (20 skills page; `{al_avg}` tok/skill)* | *{bl_tok:,} tok* | *{al_tok:,} tok* | *{lsign}{ld:,} tok* | *{lpct:.1f}%* |"
            )
        else:
            lines.append(
                f"| *`list_skills` (new: 20-skill page `{al_avg}` tok/skill; `prefix=api-` 5-item page `{af_tok}` tok)* | *N/A* | *{al_tok:,} tok* | *—* | *—* |"
            )
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="Reproducible SkillRouter MCP token benchmark")
    ap.add_argument("--binary", help="Path to compiled skillrouter binary (auto-builds ./cmd/skillrouter if omitted)")
    ap.add_argument("--skillctl", default=str(REPO_ROOT / "tools" / "skillctl.py"), help="Path to skillctl.py")
    ap.add_argument("--label", default="current", help="Run label recorded in output JSON")
    ap.add_argument("--out", help="Write JSON results to this file path")
    ap.add_argument("--compare", help="Compare current run against a baseline JSON file and print Markdown table")
    args = ap.parse_args()

    tmp_bin_dir: tempfile.TemporaryDirectory[str] | None = None
    try:
        if args.binary:
            bin_path = Path(args.binary).expanduser().resolve()
        else:
            tmp_bin_dir = tempfile.TemporaryDirectory(prefix="sr-bin-")
            bin_path = Path(tmp_bin_dir.name) / ("skillrouter.exe" if os.name == "nt" else "skillrouter")
            _run(["go", "build", "-o", str(bin_path), "./cmd/skillrouter"], cwd=REPO_ROOT)

        result = run_benchmark(bin_path, Path(args.skillctl).expanduser().resolve(), args.label)

        if args.out:
            out_path = Path(args.out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

        if args.compare:
            baseline = json.loads(Path(args.compare).read_text(encoding="utf-8"))
            print(format_comparison_markdown(baseline, result))
        else:
            print(json.dumps(result, indent=2, ensure_ascii=False))
    finally:
        if tmp_bin_dir is not None:
            tmp_bin_dir.cleanup()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
