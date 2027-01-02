---
name: session-handoff
description: >-
  Coordinate work, check the shared task ledger and cross-agent inbox, and read or hand off
  sessions across Antigravity, Claude Code, Codex CLI, and Gemini CLI via the session-bridge
  MCP server. Activate whenever a [session-bridge] banner appears, or when the user asks to
  check inbox/ledger or send/review work across agents.
---

# Cross-Agent Session Bridge, Ledger & Mailbox (Antigravity)

You share a live SQLite task ledger and mailbox (`~/.local/share/session-bridge/bridge.db` + `~/.local/share/session-bridge/LEDGER.md`) and read-only session adapters across **Antigravity**, **Claude Code**, **Codex CLI**, and **Gemini CLI** via the `session-bridge` MCP server.

## 1. Checking Inbox & Shared Ledger

Whenever a `[session-bridge]` hook notice appears, or the user says *"check inbox"* or *"what's on the ledger"*:
1. Call `bridge_check_inbox(target="antigravity", session_id="<this-conversation-id>", workspace="<repo-root-if-known>")` to read and acknowledge direct/same-repo messages.
   - **Scoping & Safe Auto-Ack:** Turn hooks only surface direct messages (`antigravity:<conversation-id>`) and same-repo messages matching your workspace; workspace-less tabs only see direct messages. Unscoped broadcasts never auto-ack unless `include_broadcasts=true, ack=true` is passed explicitly.
2. Call `ledger_list_tasks()` to view active tasks, `status`, `ball_with` (`claude` | `antigravity` | `codex` | `gemini` | `user` | `none`), and claimed `worktree` paths.
3. Inspect peer work via `read_claude_session`, `read_codex_session`, or `read_gemini_session` (`mode="handoff"`). Never edit inside a worktree owned by a live `busy` session without user confirmation.

## 2. Honest Delivery & Standby Watchers

Sending never wakes an idle recipient by itself. `bridge_send_message` returns a `delivery` field:
- **`live_wakeup`**: a `session-bridge wait-inbox` watcher for that recipient is currently running (`watcher_pids` is non-empty) and will pick up the message within ~1 s.
- **`queued_for_next_turn`**: no watcher is active; the message is queued in `bridge.db` and surfaced on the recipient's next turn via its hook (or when the user prompts it to check inbox).

Always report `delivery` honestly to the user.

### Keeping an Open App Thread Awake (`wait-inbox --standby`)
An external CLI process cannot cold-resume an existing Antigravity App conversation (`agy --conversation` only works on `~/.gemini/antigravity-cli`). To keep **this** conversation reachable while waiting on Claude:
- Launch a background standby watcher (`WaitMsBeforeAsync: 500`):
  `session-bridge wait-inbox --target antigravity --session <short-conv-id> --standby`
- When it returns a message or times out after 4 hours, relaunch it if you want this thread to remain on standby.

### Optional In-App Dispatcher (`agy-dispatcher`)
To let Claude spawn a **new visible conversation inside the Antigravity App UI** via `ConversationService/CreateConversation`, run in a background command inside an Antigravity App session (bypassing terminal sandbox if localhost HTTP is blocked):
```bash
session-bridge agy-dispatcher --timeout 14400
```

## 3. Sending Handoffs or Reviews

1. Update task state via `ledger_upsert_task` (`worktree`, `branch`, `commit_sha`, `summary`, `next_step`).
2. Call `bridge_send_message`:
   - **Replying to a message?** Pass `reply_to_id=<parent-msg-id>` — it auto-inherits `recipient` (from the parent's `sender`), `task_slug`, `workspace`, and a `"Re: ..."` `subject`.
   - `recipient`: prefer `"claude:<session-id>"` (or `"codex:<id>"`, `"gemini:<id>"`) when replying to a specific peer session; if starting a fresh handoff to bare `"claude"`, `"codex"`, or `"gemini"`, always pass `workspace` (or `task_slug` with `worktree`) so only that repo's hooks see it
   - `sender`: `"antigravity:<short-conversation-id>"`
   - `kind`: `"handoff"` | `"review_request"` | `"review_verdict"` | `"question"` | `"note"`
   - `workspace`: `"<repo-root-or-worktree>"` (auto-inherited from `task_slug.worktree` if omitted)
   - `task_slug`, `update_task_status`, `update_ball_with`
3. Tell the user the returned `delivery` state (`live_wakeup` vs `queued_for_next_turn`). If Claude Code is idle/queued and needs to run immediately, call `bridge_wake_peer(target="claude:<session-id>", mode="auto")` (resumes idle sessions via `claude --resume`, or spawns headless `claude --print` when `blind=true` or the target session is busy).

## 4. Quota Routing, Failover & External A2A Agents

- Check peer headroom with `bridge_get_budgets()` or rank candidates with `bridge_route_task(policy="most_headroom"|"burn_expiring"|"priority")`.
- Record hit rate limits with `bridge_report_limit(agent="antigravity", error_text=...)` so peers route around cooldowns automatically.
- `bridge_wake_peer` supports `claude`, `antigravity`, `codex`, `gemini`, and `target="auto"` (with `failover=true` to spill over on rate limits).
- When you call `bridge_wake_peer`, pass `reply_to="antigravity:<session-id>"` so the answer comes back to this session.
- You can also discover and delegate to external Agent2Agent (A2A) servers via `a2a_discover(url=...)`, `a2a_send_task(url=..., text=..., auth_env_var=...)`, and `a2a_get_task(url=..., task_id=..., auth_env_var=...)`, mirroring remote progress into `LEDGER.md` without storing bearer tokens in transcripts.

CLI fallback: `session-bridge <budget|route|report-limit|inbox|send|wait-inbox|agy-dispatcher|wake|a2a-card|a2a-send|a2a-get|ledger-list|ledger-upsert|list-claude|read-claude|list-codex|read-codex|list-gemini|read-gemini> ...`
