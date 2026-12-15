# REST API Contract Checklist

- [ ] Path uses lowercase plural nouns without trailing slashes.
- [ ] `GET` endpoints are safe, idempotent, and free of side effects.
- [ ] List endpoints enforce a bounded `limit` (e.g., default 25, max 100) and return `next_cursor`.
- [ ] State-creating `POST` endpoints support `Idempotency-Key` with a documented replay window.
- [ ] Validation errors return `422` or `400` with field-level `details` array.
- [ ] Rate limits expose standard `Retry-After` headers on `429`.
- [ ] Timestamps use RFC 3339 UTC strings (`2026-01-15T12:00:00Z`).
