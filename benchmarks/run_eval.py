#!/usr/bin/env -S python3 -B
"""MCP JSON-RPC evaluation harness for skillrouter binaries."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import statistics
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path


class MCPStdioClient:
    def __init__(self, cmd: list[str]) -> None:
        self.proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self._id = 0
        self._initialize()

    def _send(self, obj: dict) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def _recv(self) -> dict:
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

    def request(self, method: str, params: dict | None = None) -> dict:
        self._id += 1
        req = {"jsonrpc": "2.0", "id": self._id, "method": method}
        if params is not None:
            req["params"] = params
        self._send(req)
        return self._recv()

    def _initialize(self) -> None:
        resp = self.request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "skillrouter-eval-harness", "version": "1.0"},
            },
        )
        if "error" in resp:
            raise RuntimeError(f"MCP init error: {resp['error']}")
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def call_tool(self, name: str, arguments: dict) -> tuple[dict, float]:
        t0 = time.perf_counter()
        resp = self.request("tools/call", {"name": name, "arguments": arguments})
        dt_ms = (time.perf_counter() - t0) * 1000.0
        if "error" in resp:
            return {"_rpc_error": resp["error"]}, dt_ms
        result = resp.get("result", {})
        if result.get("isError"):
            return {"_tool_error": result}, dt_ms
        if "structuredContent" in result and result["structuredContent"] is not None:
            return result["structuredContent"], dt_ms
        for item in result.get("content", []):
            if item.get("type") == "text":
                try:
                    return json.loads(item["text"]), dt_ms
                except json.JSONDecodeError:
                    return {"_text": item["text"]}, dt_ms
        return result, dt_ms

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
            self.proc.terminate()
            self.proc.wait(timeout=3)
        except Exception:
            self.proc.kill()


def evaluate_suite(client: MCPStdioClient, suite_path: Path, limit: int = 5, verbose: bool = False) -> dict:
    raw_bytes = suite_path.read_bytes()
    suite_sha = hashlib.sha256(raw_bytes).hexdigest()
    cases = [json.loads(line) for line in raw_bytes.decode("utf-8").splitlines() if line.strip()]

    by_cat: dict[str, dict[str, int]] = defaultdict(lambda: {"pass": 0, "fail": 0, "total": 0})
    latencies: list[float] = []
    failures: list[dict] = []

    for c in cases:
        cat = c["category"]
        by_cat[cat]["total"] += 1
        out, dt_ms = client.call_tool("search_skills", {"query": c["query"], "limit": limit})
        latencies.append(dt_ms)
        cands = out.get("candidates") or []
        names = [x["name"] for x in cands]
        top_pairs = [(x["name"], x.get("score")) for x in cands[:5]]

        passed = False
        if c.get("expect_empty"):
            passed = len(cands) == 0
        elif "expected_top1" in c:
            passed = bool(names) and names[0] in c["expected_top1"]
        elif "expected_all" in c:
            passed = all(req in names[:limit] for req in c["expected_all"])

        if passed:
            by_cat[cat]["pass"] += 1
        else:
            by_cat[cat]["fail"] += 1
            failures.append(
                {
                    "id": c["id"],
                    "category": cat,
                    "query": c["query"],
                    "expected": c.get("expected_top1") or c.get("expected_all") or "EMPTY",
                    "got": top_pairs,
                }
            )

    total_pass = sum(v["pass"] for v in by_cat.values())
    total_cases = len(cases)
    pos_cats = [k for k in by_cat if k not in {"no_skill", "ambiguous"}]
    neg_cats = [k for k in by_cat if k in {"no_skill", "ambiguous"}]

    pos_pass = sum(by_cat[k]["pass"] for k in pos_cats)
    pos_total = sum(by_cat[k]["total"] for k in pos_cats)
    neg_pass = sum(by_cat[k]["pass"] for k in neg_cats)
    neg_total = sum(by_cat[k]["total"] for k in neg_cats)

    summary = {
        "suite": str(suite_path),
        "suite_sha256": suite_sha,
        "total": total_cases,
        "passed": total_pass,
        "failed": total_cases - total_pass,
        "overall_pct": round(100.0 * total_pass / total_cases, 2) if total_cases else 0.0,
        "positive_accuracy_pct": round(100.0 * pos_pass / pos_total, 2) if pos_total else 0.0,
        "positive_passed": pos_pass,
        "positive_total": pos_total,
        "abstention_pct": round(100.0 * neg_pass / neg_total, 2) if neg_total else 0.0,
        "abstention_passed": neg_pass,
        "abstention_total": neg_total,
        "latency_ms": {
            "median": round(statistics.median(latencies), 2) if latencies else 0.0,
            "p95": round(sorted(latencies)[int(0.95 * (len(latencies) - 1))], 2) if latencies else 0.0,
            "max": round(max(latencies), 2) if latencies else 0.0,
        },
        "by_category": dict(by_cat),
    }
    if verbose:
        summary["failures"] = failures
    return summary


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--binary", required=True)
    ap.add_argument(
        "--skills-dir",
        default=os.environ.get("SKILL_LIBRARY_ROOT", str(Path.home() / "SkillLibrary")),
    )
    ap.add_argument("--suite", required=True)
    ap.add_argument("--limit", type=int, default=5)
    ap.add_argument("--verbose", action="store_true", help="Include failure details (use ONLY on dev set or final report)")
    args = ap.parse_args()

    client = MCPStdioClient([args.binary, "--skills-dir", args.skills_dir])
    try:
        health, h_ms = client.call_tool("health", {})
        res = evaluate_suite(client, Path(args.suite), limit=args.limit, verbose=args.verbose)
        res["health"] = health
        res["health_ms"] = round(h_ms, 2)
        print(json.dumps(res, indent=2, ensure_ascii=False))
    finally:
        client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
