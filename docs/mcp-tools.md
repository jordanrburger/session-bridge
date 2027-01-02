# MCP tool parameter reference

All 25 tools exposed by `src/session_bridge/mcp_server.py` (`TOOLS`), grouped by category.
Each section lists the tool's purpose and every argument in its `inputSchema`, with required
status, type, default, and notes. Optional arguments may be omitted; defaults come straight
from the schema.

## Cross-cutting notes

- **`auth_env_var`** (Outbound A2A): pass the *name* of an environment variable holding the
  bearer token, never the token itself, so secrets stay out of transcripts. The name must be
  a valid identifier.
- **`reply_to_id`** (`bridge_send_message`): replying to a parent message auto-inherits its
  `recipient`, `task_slug`, `workspace`, and a `Re:` subject when those are omitted.
- **Safe auto-ack scoping** (`bridge_check_inbox`): an unscoped role-wide read does **not**
  acknowledge broadcasts; only direct messages or reads scoped by `session_id`, `workspace`,
  or `task_slug` auto-acknowledge. Pass `ack=true` to acknowledge explicitly, or `ack=false`
  and call `bridge_ack_messages` with the returned `ids` later.

## Categories

- Claude Code: `list_claude_sessions`, `read_claude_session`, `search_claude_sessions`
- Antigravity: `list_antigravity_sessions`, `read_antigravity_session`, `search_antigravity_sessions`
- Codex CLI: `list_codex_sessions`, `read_codex_session`, `search_codex_sessions`
- Gemini CLI: `list_gemini_sessions`, `read_gemini_session`, `search_gemini_sessions`
- Task Ledger: `ledger_upsert_task`, `ledger_list_tasks`
- Mailbox & Wake: `bridge_send_message`, `bridge_check_inbox`, `bridge_ack_messages`, `bridge_wake_peer`
- Quota & Routing: `bridge_get_budgets`, `bridge_report_limit`, `bridge_route_task`
- Outbound A2A: `a2a_discover`, `a2a_send_task`, `a2a_get_task`, `a2a_cancel_task`

## Claude Code

### `list_claude_sessions`

List Claude Code sessions on this machine with live PID status, name, working directory (including git worktrees), status, session_id, and transcript size.

| Argument | Required | Type | Default | Notes |
| --- | --- | --- | --- | --- |
| `query` | no | `string` | — | Optional substring filter on name, cwd, status, or ID. |
| `cwd_filter` | no | `string` | — | Optional substring filter on working directory. |
| `active_only` | no | `boolean` | true | If true (default), only live sessions. |
| `limit` | no | `integer` | 25 | Maximum sessions to return (default 25). |

### `read_claude_session`

Read a Claude Code session transcript cleanly (stripping API request blobs and system-reminder noise). Supports lookup by session_id, PID, or title substring.

| Argument | Required | Type | Default | Notes |
| --- | --- | --- | --- | --- |
| `session` | yes | `string` | — | Claude session ID (or prefix), PID, or title/cwd substring. |
| `mode` | no | `string` | "handoff" | one of: `handoff`, `recent`, `full`, `files` handoff (initial goal + edited files + latest turns), recent, full, or files. |
| `last_n_turns` | no | `integer` | 8 | Number of latest turns to include (default 8). |
| `include_tool_details` | no | `boolean` | false | Include truncated tool arguments (default false). |
| `max_chars` | no | `integer` | 28000 | Maximum output size in characters (default 28000). |

### `search_claude_sessions`

Search across Claude Code active transcripts, prompt history (~/.claude/history.jsonl), or recent closed transcripts.

| Argument | Required | Type | Default | Notes |
| --- | --- | --- | --- | --- |
| `query` | yes | `string` | — | Case-insensitive search text. |
| `scope` | no | `string` | "active" | one of: `active`, `history`, `recent_transcripts` Where to search (default 'active'). |
| `limit` | no | `integer` | 15 | Max hits to return (default 15). |

## Antigravity

### `list_antigravity_sessions`

List Antigravity (CLI, App, IDE) conversations with conversation_id, title, workspaces, status, updated timestamp, and artifact paths.

| Argument | Required | Type | Default | Notes |
| --- | --- | --- | --- | --- |
| `query` | no | `string` | — | Optional substring filter on title, preview, workspace, or ID. |
| `workspace_filter` | no | `string` | — | Optional substring filter on workspace path. |
| `limit` | no | `integer` | 20 | Maximum sessions to return (default 20). |
| `include_subagents` | no | `boolean` | false | Include child subagent conversations (default false). |

### `read_antigravity_session`

Read an Antigravity conversation transcript and its artifacts cleanly. Supports lookup by conversation_id (or prefix) or title substring.

| Argument | Required | Type | Default | Notes |
| --- | --- | --- | --- | --- |
| `session` | yes | `string` | — | Antigravity conversation ID (or prefix) or title substring. |
| `mode` | no | `string` | "handoff" | one of: `handoff`, `recent`, `full`, `artifacts` handoff (initial goal + artifacts + latest turns), recent, full, or artifacts. |
| `last_n_turns` | no | `integer` | 10 | Number of latest turns to include (default 10). |
| `include_artifacts` | no | `boolean` | true | Include markdown artifacts in handoff mode (default true). |
| `max_chars` | no | `integer` | 28000 | Maximum output size in characters (default 28000). |

### `search_antigravity_sessions`

Search across Antigravity conversation titles and transcripts.

| Argument | Required | Type | Default | Notes |
| --- | --- | --- | --- | --- |
| `query` | yes | `string` | — | Case-insensitive search text. |
| `limit` | no | `integer` | 15 | Max hits to return (default 15). |

## Codex CLI

### `list_codex_sessions`

List OpenAI Codex CLI sessions from ~/.codex/sessions with session_id, title, working directory, model, git branch, and updated timestamp.

| Argument | Required | Type | Default | Notes |
| --- | --- | --- | --- | --- |
| `query` | no | `string` | — | Optional substring filter on title, cwd, model, or ID. |
| `cwd_filter` | no | `string` | — | Optional substring filter on working directory. |
| `limit` | no | `integer` | 25 | Maximum sessions to return (default 25). |

### `read_codex_session`

Read a Codex CLI session transcript cleanly (stripping environment_context and encrypted reasoning payloads). Supports lookup by session_id (or prefix) or title/cwd substring.

| Argument | Required | Type | Default | Notes |
| --- | --- | --- | --- | --- |
| `session` | yes | `string` | — | Codex session ID (or prefix) or title/cwd substring. |
| `mode` | no | `string` | "handoff" | one of: `handoff`, `recent`, `full`, `files` handoff, recent, full, or files. |
| `last_n_turns` | no | `integer` | 8 | Number of latest turns to include (default 8). |
| `include_tool_details` | no | `boolean` | false | Include truncated tool arguments (default false). |
| `max_chars` | no | `integer` | 28000 | Maximum output size in characters (default 28000). |

### `search_codex_sessions`

Search across Codex CLI session transcripts or prompt history (~/.codex/history.jsonl).

| Argument | Required | Type | Default | Notes |
| --- | --- | --- | --- | --- |
| `query` | yes | `string` | — | Case-insensitive search text. |
| `scope` | no | `string` | "transcripts" | one of: `transcripts`, `history` Where to search (default 'transcripts'). |
| `limit` | no | `integer` | 15 | Max hits to return (default 15). |

## Gemini CLI

### `list_gemini_sessions`

List Gemini CLI sessions from ~/.gemini/tmp/*/chats with session_id, title, resolved project working directory, model, and updated timestamp.

| Argument | Required | Type | Default | Notes |
| --- | --- | --- | --- | --- |
| `query` | no | `string` | — | Optional substring filter on title, cwd, model, or ID. |
| `cwd_filter` | no | `string` | — | Optional substring filter on working directory. |
| `limit` | no | `integer` | 25 | Maximum sessions to return (default 25). |

### `read_gemini_session`

Read a Gemini CLI session transcript cleanly (supporting both .json and .jsonl formats). Supports lookup by session_id (or prefix) or title/cwd substring.

| Argument | Required | Type | Default | Notes |
| --- | --- | --- | --- | --- |
| `session` | yes | `string` | — | Gemini CLI session ID (or prefix) or title/cwd substring. |
| `mode` | no | `string` | "handoff" | one of: `handoff`, `recent`, `full`, `files` handoff, recent, full, or files. |
| `last_n_turns` | no | `integer` | 8 | Number of latest turns to include (default 8). |
| `include_tool_details` | no | `boolean` | false | Include truncated tool arguments (default false). |
| `max_chars` | no | `integer` | 28000 | Maximum output size in characters (default 28000). |

### `search_gemini_sessions`

Search across Gemini CLI session titles and transcripts.

| Argument | Required | Type | Default | Notes |
| --- | --- | --- | --- | --- |
| `query` | yes | `string` | — | Case-insensitive search text. |
| `limit` | no | `integer` | 15 | Max hits to return (default 15). |

## Task Ledger

### `ledger_upsert_task`

Create or update a task on the shared cross-agent ledger (~/.local/share/session-bridge/bridge.db & LEDGER.md). Tracks status, who has the ball ('claude', 'antigravity', 'codex', 'gemini', 'user', 'none'), worktree ownership, branch, commit SHA, and next step.

| Argument | Required | Type | Default | Notes |
| --- | --- | --- | --- | --- |
| `slug` | yes | `string` | — | Short unique task identifier (e.g. 'auth-refactor'). |
| `title` | no | `string` | — | Human-readable task title. |
| `status` | no | `string` | — | one of: `in_progress`, `needs_review`, `changes_requested`, `approved`, `blocked`, `done` Task lifecycle state. |
| `ball_with` | no | `string` | — | one of: `claude`, `antigravity`, `codex`, `gemini`, `user`, `none` Who owns the next action ('claude', 'antigravity', 'codex', 'gemini', 'user', 'none'). |
| `owner_session` | no | `string` | — | Session/conversation ID currently holding the worktree. |
| `worktree` | no | `string` | — | Absolute path to the git worktree (warns on active collision). |
| `branch` | no | `string` | — | Git branch name. |
| `commit_sha` | no | `string` | — | Latest commit SHA. |
| `pr_url` | no | `string` | — | Optional pull request URL. |
| `summary` | no | `string` | — | Concise summary of current state / what was done. |
| `next_step` | no | `string` | — | Concrete next step for whoever has the ball. |
| `updated_by` | no | `string` | — | Agent + session ID making this update. |

### `ledger_list_tasks`

List tasks on the shared cross-agent ledger, optionally filtered by status or ball_with.

| Argument | Required | Type | Default | Notes |
| --- | --- | --- | --- | --- |
| `status` | no | `string` | — | Optional status filter. |
| `ball_with` | no | `string` | — | Optional filter ('claude', 'antigravity', 'codex', 'gemini', 'user', 'none'). |
| `slug` | no | `string` | — | Optional exact task slug. |
| `include_done` | no | `boolean` | false | Include completed tasks (default false). |

## Mailbox & Wake

### `bridge_send_message`

Send a structured message (handoff, review_request, review_verdict, question, note) between coding agents via the shared mailbox. Can atomically flip a linked ledger task's status and ball_with in the same call. Sending does NOT wake the recipient: the result's `delivery` field is 'live_wakeup' only when an active `wait-inbox` watcher for that recipient is running right now; otherwise it is 'queued_for_next_turn' and includes `target_surface`, `dispatcher_pids`, and valid `wake_options`. Report that honestly to the user.

| Argument | Required | Type | Default | Notes |
| --- | --- | --- | --- | --- |
| `sender` | yes | `string` | — | Sender identifier, e.g. 'claude:c5d0ca70' or 'antigravity:d3f8cbbc'. |
| `body` | yes | `string` | — | Full markdown body (findings, commit/worktree info, verdict, next steps). |
| `recipient` | no | `string` | — | Targeted role+session (e.g. 'claude:<id>'), session ID, or role ('claude', 'antigravity', 'codex', 'gemini'). Auto-inherited from parent sender when reply_to_id is set. |
| `subject` | no | `string` | — | Short one-line summary (auto-prefixed 'Re: ...' from parent when omitted with reply_to_id). |
| `kind` | no | `string` | "note" | one of: `handoff`, `review_request`, `review_verdict`, `question`, `note`, `wake_request` |
| `task_slug` | no | `string` | — | Optional linked ledger task slug (inherited from parent when reply_to_id is set; inherits worktree scope if workspace omitted). |
| `workspace` | no | `string` | — | Optional repo/worktree path (canonicalized to git root; inherited from parent when reply_to_id is set). |
| `reply_to_id` | no | `integer` | — | Optional parent message ID to reply to; auto-inherits recipient, task_slug, workspace, and 'Re:' subject when omitted. |
| `update_task_status` | no | `string` | — | one of: `in_progress`, `needs_review`, `changes_requested`, `approved`, `blocked`, `done` Optional: update linked task status. |
| `update_ball_with` | no | `string` | — | one of: `claude`, `antigravity`, `codex`, `gemini`, `user`, `none` Optional: update linked task ball_with. |

### `bridge_check_inbox`

Check the shared mailbox for messages addressed to an agent role ('claude', 'antigravity', 'codex', 'gemini') or a specific session ID. Only auto-acknowledges direct or scoped (session_id/workspace/task_slug) reads unless ack=true is passed explicitly.

| Argument | Required | Type | Default | Notes |
| --- | --- | --- | --- | --- |
| `target` | yes | `string` | — | Agent role or session ID. |
| `session_id` | no | `string` | — | Optional current session/conversation ID to match direct messages. |
| `task_slug` | no | `string` | — | Optional filter by task slug. |
| `workspace` | no | `string` | — | Optional current repo/worktree path (canonicalized to git root) to match same-repo messages. |
| `include_broadcasts` | no | `boolean` | — | Include unscoped role-wide broadcasts (defaults true for unscoped checks, false for scoped checks). |
| `unread_only` | no | `boolean` | true | Only return unacknowledged messages (default true). |
| `ack` | no | `boolean` | — | Mark returned messages acknowledged (defaults to auto-ack only for direct/scoped reads). |
| `limit` | no | `integer` | 20 | Max messages to return (default 20). |

### `bridge_ack_messages`

Explicitly acknowledge message IDs when bridge_check_inbox was called with ack=false.

| Argument | Required | Type | Default | Notes |
| --- | --- | --- | --- | --- |
| `ids` | yes | `array of integer` | — | Message IDs to acknowledge. |
| `acked_by` | no | `string` | — | Agent/session acknowledging the messages. |

### `bridge_wake_peer`

Wake a coding CLI peer ('claude', 'antigravity', 'codex', 'gemini', or 'auto' for quota-aware routing) safely according to its surface: 'resume' for CLI/idle sessions, 'dispatch' when an in-App agy-dispatcher is running (Antigravity only), or 'spawn' for a fresh headless turn (supports blind=true and automatic rate-limit failover across eligible CLIs).

| Argument | Required | Type | Default | Notes |
| --- | --- | --- | --- | --- |
| `target` | no | `string` | "antigravity" | Peer role/ID/prefix ('antigravity[:id]', 'claude[:id]', 'codex[:id]', 'gemini[:id]'), session ID, or 'auto'. |
| `mode` | no | `string` | "auto" | one of: `auto`, `resume`, `spawn`, `dispatch` auto (default), resume (CLI/idle session), spawn (fresh headless turn), or dispatch (in-App agy-dispatcher). |
| `routing_policy` | no | `string` | "most_headroom" | one of: `most_headroom`, `burn_expiring`, `priority` Routing policy for target='auto' or failover ('most_headroom', 'burn_expiring', 'priority'). |
| `failover` | no | `boolean` | false | If true, automatically fail over to the next eligible CLI when the peer is rate-limited or cannot start. |
| `exclude` | no | `array of string` | — | Optional agent names to exclude from auto-routing/failover. |
| `reply_to` | no | `string` | "" | Where the peer sends its reply. Pass your own '<role>:<session-id>' so it comes back to this session; otherwise it goes to any session of your role, or a guessed role. |
| `prompt` | no | `string` | — | Optional explicit focus prompt. |
| `blind` | no | `boolean` | false | If true, instruct responder NOT to read prior conclusions from target session. |
| `model` | no | `string` | — | Optional model override. |
| `workspace` | no | `string` | — | Optional workspace path to pass via --add-dir / -C / --include-directories (and cwd). |
| `task_slug` | no | `string` | — | Optional linked ledger task slug. |
| `title` | no | `string` | — | Optional title when dispatching a new App conversation. |
| `timeout_seconds` | no | `integer` | 300 | Execution timeout in seconds (default 300). |
| `background` | no | `boolean` | false | Run headless spawn/resume in background and return PID immediately. |
| `dry_run` | no | `boolean` | false | Return resolved mode and command without executing. |

## Quota & Routing

### `bridge_get_budgets`

Read unified quota/rate-limit telemetry across Claude Code, Antigravity, Codex CLI, and Gemini CLI, merged with any reported cooldowns stored in bridge.db.

| Argument | Required | Type | Default | Notes |
| --- | --- | --- | --- | --- |
| `agents` | no | `array of string` | — | Optional subset of agents to inspect. |
| `include_live_cli` | no | `boolean` | true | Run live CLI usage probes such as `agy usage --json` (default true). |
| `model` | no | `string` | "" | Optional model name to select matching Antigravity quota group. |

### `bridge_report_limit`

Record a hit rate limit, cooldown reset time, or remaining quota percentage for an agent in bridge.db (or clear a stored cooldown with clear=true) so all peers route around it immediately.

| Argument | Required | Type | Default | Notes |
| --- | --- | --- | --- | --- |
| `agent` | yes | `string` | — | one of: `claude`, `antigravity`, `codex`, `gemini` Agent name. |
| `reset_in_seconds` | no | `number` | — | Optional seconds until quota resets. |
| `resets_at` | no | `string` | — | Optional ISO-8601 or UTC epoch reset timestamp. |
| `error_text` | no | `string` | "" | Optional raw limit/429 message to parse reset time from. |
| `window_left_pct` | no | `number` | — | Optional remaining 5h/daily quota percent (0-100). |
| `weekly_left_pct` | no | `number` | — | Optional remaining weekly quota percent (0-100). |
| `note` | no | `string` | "" | Optional human-readable note. |
| `clear` | no | `boolean` | false | Clear stored quota/cooldown row for this agent. |

### `bridge_route_task`

Rank eligible installed coding CLIs under a routing policy ('most_headroom', 'burn_expiring', or 'priority') using current quota telemetry and stored cooldowns.

| Argument | Required | Type | Default | Notes |
| --- | --- | --- | --- | --- |
| `policy` | no | `string` | "most_headroom" | one of: `most_headroom`, `burn_expiring`, `priority` |
| `exclude` | no | `array of string` | — | Optional agent names to exclude. |
| `candidates` | no | `array of string` | — | Optional candidate subset. |
| `priority_order` | no | `array of string` | — | Optional explicit priority order. |
| `min_headroom_pct` | no | `number` | — | Optional minimum preferred remaining percent. |
| `include_live_cli` | no | `boolean` | true | Run live CLI usage probes (default true). |

## Outbound A2A

### `a2a_discover`

Discover an external Agent2Agent (A2A) endpoint by fetching its /.well-known/agent-card.json and returning its skills, streaming support, push support, and auth requirements.

| Argument | Required | Type | Default | Notes |
| --- | --- | --- | --- | --- |
| `url` | yes | `string` | — | Base HTTP(S) URL of the remote A2A agent (e.g. 'http://127.0.0.1:8765'). |
| `auth_env_var` | no | `string` | — | Optional environment variable name containing bearer token to reveal authenticated card metadata. |
| `timeout_seconds` | no | `number` | 10 | HTTP timeout in seconds (default 10). |

### `a2a_send_task`

Delegate a task to an external A2A agent via JSON-RPC message/send and mirror its status into local bridge.db / LEDGER.md. Pass auth_env_var (env var name) for bearer auth so secrets never enter transcripts.

| Argument | Required | Type | Default | Notes |
| --- | --- | --- | --- | --- |
| `url` | yes | `string` | — | Base HTTP(S) URL of the remote A2A agent. |
| `text` | yes | `string` | — | Task prompt / instruction text. |
| `task_slug` | no | `string` | — | Optional task ID / local ledger slug. |
| `target` | no | `string` | "antigravity" | Optional target role if remote is a session-bridge gateway. |
| `sender` | no | `string` | "a2a-client" | Sender identifier. |
| `subject` | no | `string` | — | Optional short task title/subject. |
| `kind` | no | `string` | "handoff" | one of: `handoff`, `review_request`, `review_verdict`, `question`, `note`, `wake_request` |
| `wake_peer` | no | `boolean` | false | Request wake on remote session-bridge A2A gateway. |
| `wake_mode` | no | `string` | "auto" | one of: `auto`, `resume`, `spawn`, `dispatch` |
| `routing_policy` | no | `string` | "most_headroom" | one of: `most_headroom`, `burn_expiring`, `priority` |
| `failover` | no | `boolean` | false | Allow remote wake failover across CLIs when rate-limited. |
| `blind` | no | `boolean` | false | Request blind mode when waking a remote peer. |
| `doorbell_url` | no | `string` | — | Optional webhook URL for signed task-update doorbell notification. |
| `auth_env_var` | no | `string` | — | Optional environment variable name containing bearer token. |
| `mirror_to_ledger` | no | `boolean` | true | Mirror remote task status into local bridge.db (default true). |
| `timeout_seconds` | no | `number` | 30 | HTTP timeout in seconds (default 30). |

### `a2a_get_task`

Poll an external A2A agent's task status and artifacts via JSON-RPC tasks/get, updating the mirrored task in local bridge.db / LEDGER.md.

| Argument | Required | Type | Default | Notes |
| --- | --- | --- | --- | --- |
| `url` | yes | `string` | — | Base HTTP(S) URL of the remote A2A agent. |
| `task_id` | yes | `string` | — | Remote A2A task ID. |
| `task_slug` | no | `string` | — | Optional local ledger slug if different from task_id. |
| `sender` | no | `string` | "a2a-client" | Caller identifier for ledger updates. |
| `auth_env_var` | no | `string` | — | Optional environment variable name containing bearer token. |
| `mirror_to_ledger` | no | `boolean` | true | Mirror remote status into local bridge.db (default true). |
| `timeout_seconds` | no | `number` | 10 | HTTP timeout in seconds (default 10). |

### `a2a_cancel_task`

Cancel a task on an external A2A agent via JSON-RPC tasks/cancel and optionally mirror the canceled state into local bridge.db / LEDGER.md.

| Argument | Required | Type | Default | Notes |
| --- | --- | --- | --- | --- |
| `url` | yes | `string` | — | Base HTTP(S) URL of the remote A2A agent. |
| `task_id` | yes | `string` | — | Remote A2A task ID. |
| `task_slug` | no | `string` | — | Optional local ledger slug if different from task_id. |
| `sender` | no | `string` | "a2a-client" | Caller identifier for ledger updates. |
| `auth_env_var` | no | `string` | — | Optional environment variable name containing bearer token. |
| `mirror_to_ledger` | no | `boolean` | true | Mirror canceled status into local bridge.db (default true). |
| `timeout_seconds` | no | `number` | 10 | HTTP timeout in seconds (default 10). |
