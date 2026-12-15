---
name: code-review
description: Review pull requests and diffs for correctness bugs, security risks, concurrency hazards, and missing regression tests.
keywords:
  - pull request
  - diff
  - security
  - regression
  - correctness
---

# Code Review

Use this workflow when reviewing a pull request, commit range, or local diff.

## Review Order

1. **Correctness & edge cases:** Verify boundary conditions, error handling, nil/empty inputs, and state transitions.
2. **Security & data boundaries:** Check authentication, authorization, input validation, path traversal, and secret handling.
3. **Concurrency & resource safety:** Look for data races, unclosed handles, lock ordering issues, and partial failure states.
4. **Tests & maintainability:** Confirm new behavior and bug fixes include focused, deterministic regression tests.

## Output Format

Report findings ordered by severity (`P0` → `P3`), each with:
- Exact file path and line range
- Concrete failure scenario
- Minimal suggested fix

Load [references/severity-guide.md](references/severity-guide.md) via `read_resource` only when calibrating severity labels.
