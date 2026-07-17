---
id: ITEM-0001-ExampleFeature
title: Example feature — health-check endpoint
type: code
priority: P2
status: draft
depends_on: []
size_tasks: null
file_globs: []
created: '2026-07-17'
updated: '2026-07-17'
---

### Objective
A domain-neutral placeholder item to demonstrate the backlog format. Replace it with your own
work. It describes a tiny, self-contained feature so a first end-to-end run (PLAN → CODE → GATE →
REVIEW) has something concrete to chew on.

Add a `GET /health` endpoint that returns `{"status": "ok"}` with HTTP 200, so uptime checks and
load balancers have a cheap liveness probe.

### Scope
- **In:** the route handler, its wiring into the app, and a test asserting the 200 + body.
- **Out:** readiness/dependency checks (DB, cache), auth, metrics — separate items.

### Notes
- This item exists only as a template. Point `plan.governing_docs` in `config.yaml` at your real
  objectives/architecture docs before planning real work.
