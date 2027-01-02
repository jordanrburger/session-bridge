# Changelog

All notable changes to `session-bridge` are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed

- `wake` now sends the peer's reply back to the session that asked when that
  session can be detected, and reports the destination as `reply_to`.
- Routing skips a CLI that is installed but cannot start, and `--failover` also
  moves on when the peer never started.
- `wake` warns when Gemini CLI probably doesn't trust the target folder, and
  explains the fix when Gemini refuses to run there.

## [0.2.0] - 2026-12-31

First release on PyPI, as `session-bridge-hub`. The commands are still
`session-bridge` and `session-bridge-mcp`. If you installed v0.1.0 from GitHub,
run `uv tool uninstall session-bridge` or `pipx uninstall session-bridge` before
installing the new package.

### Added

- Scoped A2A peer pairing (`session-bridge a2a-pair create | list | revoke`) with
  SHA-256-hashed bearer tokens, `allowed_targets`, per-peer `allow_wake`
  enforcement, redacted unauthenticated Agent Cards, `--public-url`, untrusted
  remote context framing, quota routing (`routing_policy`, `failover`) on A2A
  wake, signed HMAC-SHA256 doorbell webhooks (`--allow-push`), SSE client
  streaming (`a2a-send --stream`), and `a2a-cancel --mirror` / `a2a_cancel_task`
  (25 MCP tools total).
- Quota telemetry, auto-routing, and rate-limit failover across connected
  coding CLIs (`bridge_get_budgets`, `bridge_report_limit`, `bridge_route_task`).
- `docs/quota-routing.md` guide covering the quota readers, routing policies,
  and failover behavior.
- `session-bridge ack` command, and `route --fail-if-none` for scripts that need
  a non-zero exit when no agent is available.
- `docs/mcp-tools.md` parameter reference for all 25 MCP tools, plus
  troubleshooting, A2A, and dry-run demo guides.

### Fixed

- Concurrent partial task updates no longer overwrite each other's fields.
- `uninstall --clients all` now covers every client, and an unknown `--clients`
  value is reported as a usage error.
- Invalid limits, message IDs, status filters, inbox targets, ports, timeouts,
  quota values, and routing priorities are rejected instead of silently accepted.
- An unreadable Antigravity brain directory is skipped instead of failing the
  whole listing.
- Process liveness checks and file-mode checks work on Windows.

## [0.1.0] - 2026-12-18

### Added

- Zero-dependency Python 3.9+ MCP server connecting Claude Code, Antigravity,
  Codex CLI, and Gemini CLI.
- Read-only session adapters to list, read, and search sessions across all
  four supported CLIs.
- Shared SQLite WAL task ledger (`bridge.db` + auto-rendered `LEDGER.md`)
  tracking task status, ownership, worktree, branch, and PR links, with
  worktree-collision warnings.
- Cross-agent mailbox with `wait-inbox` watcher tracking and prompt-turn hooks
  scoped to direct and same-repo messages.
- Installer (`session-bridge install` / `doctor`) registering the MCP server,
  hooks, and packaged `session-handoff` skill for each detected CLI.
- Strict security defaults: `0700` data directory, `0600` ledger files, and
  canonical root confinement rejecting symlink escapes and `..` traversal.
- Experimental A2A support: an inbound gateway (`a2a-serve`, Agent Card at
  `/.well-known/agent-card.json`, JSON-RPC `message/send`, SSE `message/stream`,
  `tasks/get`, `tasks/cancel`, `tasks/list`) and outbound MCP client tools
  (`a2a_discover`, `a2a_send_task`, `a2a_get_task`) that
  mirror remote task progress into the local ledger.
- App surface-aware wake modes and the `agy-dispatcher` wake-request dispatcher
  for Antigravity conversations.
- Symmetric peer waking between Antigravity and Claude Code, with honest
  `live_wakeup` vs `queued_for_next_turn` delivery reporting.
