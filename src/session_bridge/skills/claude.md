---
name: session-handoff
description: >-
  Coordinate work, check the shared task ledger and cross-agent inbox, and read or hand off
  sessions across Claude Code, Antigravity, Codex CLI, and Gemini CLI via the session-bridge
  MCP server. Activate whenever a [session-bridge] hook banner appears or the user asks to
  check inbox/ledger or hand off/review work across agents.
---

# Cross-Agent Session Bridge, Ledger & Mailbox (Claude Code)

You share a live SQLite task ledger and mailbox (`~/.local/share/session-bridge/bridge.db` + `~/.local/share/session-bridge/LEDGER.md`) and read-only session adapters across **Claude Code**, **Antigravity**, **Codex CLI**, and **Gemini CLI** via the `session-bridge` MCP server.

## 1. Checking Inbox & Shared Ledger

Whenever a `[session-bridge]` hook notice appears in context, or the user asks to *"check inbox"* or *"what's on the ledger"*:
1. Call `bridge_check_inbox(target="claude", session_id="<your-session-id-if-known>", workspace="<repo-root-or-cwd>")` to read and acknowledge direct/same-repo messages.
   - **Scoping & Safe Auto-Ack:** Turn hooks only surface direct messages (`claude:<session-id>`) and same-repo messages matching `workspace`. Unscoped role broadcasts (`recipient="claude"` with no `workspace`) never auto-ack unless you pass `include_broadcasts=true, ack=true` (check `unscoped_broadcasts_available` in the response).
2. Call `ledger_list_tasks()` to inspect active tasks, `status`, `ball_with` (`claude` | `antigravity` | `codex` | `gemini` | `user` | `none`), `worktree`, `branch`, and `commit_sha`.
3. To inspect peer context, call `read_antigravity_session`, `read_codex_session`, or `read_gemini_session` with `mode="handoff"`.

## 2. Honest Delivery & Waking Antigravity (`app` vs `cli`)

A message sent with `bridge_send_message` is received in one of two ways:
- **`live_wakeup`**: an active `session-bridge wait-inbox` watcher for that recipient is running right now (1 s poll) and will receive the message within ~1 s.
- **`queued_for_next_turn`**: no watcher is active; the message sits in `bridge.db` until the recipient next runs a turn. `bridge_send_message` also returns `target_surface`, `dispatcher_pids`, and `wake_options`.

Always read `delivery` from the `bridge_send_message` response and report it accurately. Never tell the user a peer will pick up a message immediately unless `delivery == "live_wakeup"`.

**Important Antigravity surface distinction:**
- **Never** run `agy --conversation <id>` on an Antigravity App conversation (`surface == "app"`): App threads live in `~/.gemini/antigravity`, while `agy --conversation` only sees `~/.gemini/antigravity-cli` and fails with `"trajectory not found"`.
- Instead, when `delivery == "queued_for_next_turn"` and you need Antigravity to act now, call `bridge_wake_peer` (or `session-bridge wake`):
  - `mode="auto"` (default): uses `resume` if `surface == "cli"`, `dispatch` if an in-App `agy-dispatcher` is running, or `spawn` (fresh headless `agy --print` responder that checks the inbox and reads handoff context without `--conversation`).
  - Pass `blind=true` (`--blind`) for blind analyses so the fresh responder does **not** read prior conclusions from the target session.

To resume automatically when a peer replies, launch a background watcher:

```bash
session-bridge wait-inbox --target claude --session <your-session-id> --standby
```

## 3. Sending a Handoff or Review Verdict

1. Record or update task state via `ledger_upsert_task(slug=..., title=..., status=..., ball_with=..., worktree=..., branch=..., commit_sha=..., summary=..., next_step=...)`.
2. Send a structured message via `bridge_send_message`:
   - **Replying to a message?** Pass `reply_to_id=<parent-msg-id>` — it auto-inherits `recipient` (from the parent's `sender`), `task_slug`, `workspace`, and a `"Re: ..."` `subject`.
   - `recipient`: prefer a targeted `"<role>:<session-id>"` (e.g. `"antigravity:<conv-id>"`) when replying or targeting an existing session; otherwise pass bare `"antigravity"`, `"codex"`, or `"gemini"` **with** `workspace` (or `task_slug` whose `worktree` is set) so turn hooks scope to the right repo instead of broadcasting to unrelated sessions
   - `sender`: `"claude:<your-session-name-or-id>"`
   - `kind`: `"handoff"` | `"review_request"` | `"review_verdict"` | `"question"` | `"note"`
   - `task_slug`: `"<slug>"`
   - `workspace`: `"<repo-root-or-worktree>"` (auto-canonicalized to the git repo root; auto-inherited from `task_slug.worktree` if omitted)
   - `update_task_status` / `update_ball_with`: atomically update the linked ledger row
3. Report the returned `delivery` status honestly to the user (or use `bridge_wake_peer` if immediate execution is needed).

## 4. Quota Routing, Failover & External A2A Agents

- Before delegating heavy work, check remaining capacity via `bridge_get_budgets()` or pick a peer with `bridge_route_task(policy="most_headroom"|"burn_expiring"|"priority")`.
- If you hit a rate limit, call `bridge_report_limit(agent="claude", error_text=...)` so peers route around you immediately.
- `bridge_wake_peer` supports `claude`, `antigravity`, `codex`, `gemini`, and `target="auto"` (with `failover=true` to hand off cleanly when a peer hits a limit).
- When you call `bridge_wake_peer`, pass `reply_to="claude:<session-id>"` so the answer comes back to this session.
- You can also discover and delegate to external Agent2Agent (A2A) servers via `a2a_discover(url=...)`, `a2a_send_task(url=..., text=..., auth_env_var=...)`, and `a2a_get_task(url=..., task_id=..., auth_env_var=...)`, mirroring remote progress into `LEDGER.md` without storing bearer tokens in transcripts.

CLI fallback: `session-bridge <budget|route|report-limit|inbox|send|wait-inbox|wake|a2a-card|a2a-send|a2a-get|ledger-list|ledger-upsert|list-agy|read-agy|list-codex|read-codex|list-gemini|read-gemini> ...`
