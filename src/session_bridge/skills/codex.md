---
name: session-handoff
description: >-
  Coordinate work, check the shared task ledger and cross-agent inbox, and read or hand off
  sessions across Codex CLI, Claude Code, Antigravity, and Gemini CLI via the session-bridge
  MCP server. Use when the user asks to check inbox/ledger or coordinate work with another agent.
---

# Cross-Agent Session Bridge, Ledger & Mailbox (Codex CLI)

You share a live SQLite task ledger and mailbox (`~/.local/share/session-bridge/bridge.db` + `~/.local/share/session-bridge/LEDGER.md`) and read-only session adapters across **Codex CLI**, **Claude Code**, **Antigravity**, and **Gemini CLI** via the `session-bridge` MCP server.

## 1. Checking Inbox & Shared Ledger

Codex CLI does not currently emit turn-start prompt hooks, so check your inbox explicitly at the start of a handoff or whenever the user says *"check inbox"* or *"what's on the ledger"*:
1. Call `bridge_check_inbox(target="codex", session_id="<your-session-id-if-known>", workspace="<repo-root-or-cwd>")` to read and acknowledge direct/same-repo messages (pass `include_broadcasts=true, ack=true` only when pulling unscoped broadcasts).
2. Call `ledger_list_tasks()` to inspect active tasks, `status`, `ball_with`, and claimed `worktree` paths.
3. Read peer sessions with `read_claude_session`, `read_antigravity_session`, or `read_gemini_session` (`mode="handoff"`).

## 2. Honest Delivery & Waking Antigravity

`bridge_send_message` returns `delivery`:
- **`live_wakeup`**: an active `session-bridge wait-inbox` watcher is running for the recipient (`watcher_pids` populated) and will receive the message within ~1 s.
- **`queued_for_next_turn`**: no watcher is running; the message stays queued in `bridge.db` until the recipient takes its next turn or checks its inbox.

Always report `delivery` accurately. Never run `agy --conversation <id>` on an Antigravity App conversation (`surface == "app"`) — it only sees CLI threads. Use `bridge_wake_peer` (`mode="auto"`, `"spawn"`, or `"dispatch"`, plus `blind=true` for blind checks) instead.

To wait on a reply, run:

```bash
session-bridge wait-inbox --target codex --standby
```

## 3. Handing Off or Reviewing

1. Update task metadata via `ledger_upsert_task`.
2. Send the handoff or review via `bridge_send_message(reply_to_id=..., sender="codex:<session-id>", ...)` (pass `reply_to_id` to auto-inherit `recipient`, `task_slug`, `workspace`, and `"Re: ..."` `subject`; or for fresh messages, pass targeted `<role>:<session-id>` or `<role>` with `workspace`/`task_slug`). `bridge_wake_peer` supports waking both Antigravity and Claude Code targets.
3. Report the returned `delivery` state (`live_wakeup` vs `queued_for_next_turn`).

## 4. Quota Routing, Failover & External A2A Agents

- Check peer headroom with `bridge_get_budgets()` or rank candidates with `bridge_route_task(policy="most_headroom"|"burn_expiring"|"priority")`.
- Record hit rate limits with `bridge_report_limit(agent="codex", error_text=...)` so peers route around cooldowns automatically.
- `bridge_wake_peer` supports `claude`, `antigravity`, `codex`, `gemini`, and `target="auto"` (with `failover=true`).
- When you call `bridge_wake_peer`, pass `reply_to="codex:<session-id>"` so the answer comes back to this session.
- You can also discover and delegate to external Agent2Agent (A2A) servers via `a2a_discover(url=...)`, `a2a_send_task(url=..., text=..., auth_env_var=...)`, and `a2a_get_task(url=..., task_id=..., auth_env_var=...)`, mirroring remote progress into `LEDGER.md`.

CLI fallback: `session-bridge <budget|route|report-limit|inbox|send|wait-inbox|wake|a2a-card|a2a-send|a2a-get|ledger-list|ledger-upsert|list-claude|read-claude|list-agy|read-agy|list-gemini|read-gemini> ...`
