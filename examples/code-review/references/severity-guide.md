# Review Severity Guide

- **P0 (Blocker):** Data loss, security vulnerability, auth bypass, crash in production path.
- **P1 (High):** Broken core requirement, race condition, silent corruption, missing validation on external input.
- **P2 (Medium):** Edge-case bug, missing test coverage on changed logic, noticeable performance regression.
- **P3 (Low):** Minor clarity or maintainability improvement; non-blocking.
