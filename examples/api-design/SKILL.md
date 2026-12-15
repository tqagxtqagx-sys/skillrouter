---
name: api-design
description: Design consistent HTTP REST APIs with resource naming, cursor pagination, idempotency keys, and structured error responses.
keywords:
  - rest
  - http
  - pagination
  - idempotency
  - openapi
---

# REST API Design

Use this workflow when designing or reviewing HTTP API contracts.

## Core Principles

1. **Resource-oriented URIs:** Use plural nouns (`/v1/orders`, `/v1/orders/{id}/items`) and standard HTTP verbs (`GET`, `POST`, `PUT`, `PATCH`, `DELETE`).
2. **Cursor pagination by default:** Return `{ "items": [...], "next_cursor": "..." }` instead of deep offset pagination on mutable collections.
3. **Idempotent writes:** Require `Idempotency-Key` headers on non-idempotent `POST` endpoints that mutate state or trigger billing.
4. **Consistent error envelopes:** Return machine-readable error codes (`code`, `message`, `details`, `request_id`) with accurate `4xx`/`5xx` status codes.
5. **Backward-compatible evolution:** Prefer additive fields; version breaking contract changes explicitly.

## On-Demand Reference

Load [references/checklist.md](references/checklist.md) via `read_resource` only when reviewing a concrete endpoint specification before implementation.
