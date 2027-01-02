# CLI command reference

All commands registered by `build_parser()` in `src/session_bridge/cli.py`, grouped by purpose.
Defaults come directly from the argument parser. Use placeholder paths and environment variable names for tokens (`--auth-env BRIDGE_TOKEN`), never real secrets.

## Exit codes

- `0` — command succeeded.
- `1` — `session-bridge route --fail-if-none` selected no eligible agent.

See [MCP Tool Parameter Reference](mcp-tools.md) for the matching MCP tool arguments.

## Setup

### `serve`

Run the MCP server over stdio.

_No options._

```bash
session-bridge serve
```

### `install`

Install hooks and MCP configuration for supported AI CLI clients.

| Option | Default | Notes |
| --- | --- | --- |
| `--clients` | none | Explicit clients (claude, antigravity, codex, gemini, or all). |
| `--home` | none | Override home directory. |
| `--dry-run` | `False` | Preview changes without writing files. |
| `--python` | none | Explicit Python executable path. |
| `--json` | `False` | Output JSON. |

```bash
session-bridge install --clients all --dry-run
```

### `doctor`

Check local Python, client configs, and bridge health.

| Option | Default | Notes |
| --- | --- | --- |
| `--home` | none | Override home directory. |
| `--json` | `False` | Output JSON. |

```bash
session-bridge doctor --json
```

### `uninstall`

Remove hooks and MCP configuration (and optionally purge stored data).

| Option | Default | Notes |
| --- | --- | --- |
| `--clients` | none | Explicit clients to uninstall. |
| `--home` | none | Override home directory. |
| `--dry-run` | `False` | Preview removals without modifying files. |
| `--purge-data` | `False` | Also delete ~/.local/share/session-bridge. |
| `--json` | `False` | Output JSON. |

```bash
session-bridge uninstall --clients codex --dry-run
```

### `hook`

Run the client lifecycle hook handler for `claude`, `antigravity`, or `gemini`.

| Option | Default | Notes |
| --- | --- | --- |
| `mode` | none | Choices: `claude`, `antigravity`, `gemini`. |

```bash
session-bridge hook claude
```

## Sessions

### `list-claude`

List recent Claude Code sessions.

| Option | Default | Notes |
| --- | --- | --- |
| `--query` | `""` | — |
| `--cwd` | `""` | — |
| `--all` | `False` | — |
| `--limit` | `25` | — |

```bash
session-bridge list-claude --limit 10
```

### `read-claude`

Read a Claude Code session transcript.

| Option | Default | Notes |
| --- | --- | --- |
| `session` | none | — |
| `--mode` | `handoff` | Choices: `handoff`, `recent`, `full`, `files`. |
| `--last` | `8` | — |
| `--tools` | `False` | — |
| `--max-chars` | `28000` | — |

```bash
session-bridge read-claude SESSION_ID --mode handoff
```

### `search-claude`

Search Claude Code sessions and history.

| Option | Default | Notes |
| --- | --- | --- |
| `query` | none | — |
| `--scope` | `active` | Choices: `active`, `history`, `recent_transcripts`. |
| `--limit` | `15` | — |

```bash
session-bridge search-claude "timeout" --scope active
```

### `list-agy`

List recent Antigravity sessions.

| Option | Default | Notes |
| --- | --- | --- |
| `--query` | `""` | — |
| `--workspace` | `""` | — |
| `--limit` | `20` | — |
| `--subagents` | `False` | — |

```bash
session-bridge list-agy --limit 10
```

### `read-agy`

Read an Antigravity session transcript and artifacts.

| Option | Default | Notes |
| --- | --- | --- |
| `session` | none | — |
| `--mode` | `handoff` | Choices: `handoff`, `recent`, `full`, `artifacts`. |
| `--last` | `10` | — |
| `--no-artifacts` | `False` | — |
| `--max-chars` | `28000` | — |

```bash
session-bridge read-agy SESSION_ID --mode handoff
```

### `search-agy`

Search Antigravity sessions.

| Option | Default | Notes |
| --- | --- | --- |
| `query` | none | — |
| `--limit` | `15` | — |

```bash
session-bridge search-agy "timeout"
```

### `list-codex`

List recent Codex CLI sessions.

| Option | Default | Notes |
| --- | --- | --- |
| `--query` | `""` | — |
| `--cwd` | `""` | — |
| `--limit` | `25` | — |

```bash
session-bridge list-codex --limit 10
```

### `read-codex`

Read a Codex CLI session transcript.

| Option | Default | Notes |
| --- | --- | --- |
| `session` | none | — |
| `--mode` | `handoff` | Choices: `handoff`, `recent`, `full`, `files`. |
| `--last` | `8` | — |
| `--tools` | `False` | — |
| `--max-chars` | `28000` | — |

```bash
session-bridge read-codex SESSION_ID --mode handoff
```

### `search-codex`

Search Codex CLI sessions and history.

| Option | Default | Notes |
| --- | --- | --- |
| `query` | none | — |
| `--scope` | `transcripts` | Choices: `transcripts`, `history`. |
| `--limit` | `15` | — |

```bash
session-bridge search-codex "timeout"
```

### `list-gemini`

List recent Gemini CLI sessions.

| Option | Default | Notes |
| --- | --- | --- |
| `--query` | `""` | — |
| `--cwd` | `""` | — |
| `--limit` | `25` | — |

```bash
session-bridge list-gemini --limit 10
```

### `read-gemini`

Read a Gemini CLI session transcript.

| Option | Default | Notes |
| --- | --- | --- |
| `session` | none | — |
| `--mode` | `handoff` | Choices: `handoff`, `recent`, `full`, `files`. |
| `--last` | `8` | — |
| `--tools` | `False` | — |
| `--max-chars` | `28000` | — |

```bash
session-bridge read-gemini SESSION_ID --mode handoff
```

### `search-gemini`

Search Gemini CLI sessions.

| Option | Default | Notes |
| --- | --- | --- |
| `query` | none | — |
| `--limit` | `15` | — |

```bash
session-bridge search-gemini "timeout"
```

## Ledger and mailbox

### `ledger-upsert`

Create or update a task entry in the shared ledger.

| Option | Default | Notes |
| --- | --- | --- |
| `slug` | none | — |
| `--title` | none | — |
| `--status` | none | Choices: `in_progress`, `needs_review`, `changes_requested`, `approved`, `blocked`, `done`. |
| `--ball-with` | none | Choices: `claude`, `antigravity`, `codex`, `gemini`, `user`, `none`. |
| `--owner-session` | none | — |
| `--worktree` | none | — |
| `--branch` | none | — |
| `--commit-sha` | none | — |
| `--pr-url` | none | — |
| `--summary` | none | — |
| `--next-step` | none | — |
| `--updated-by` | `""` | — |

```bash
session-bridge ledger-upsert demo-task --title "Demo task" --status in_progress --ball-with codex
```

### `ledger-list`

List tasks stored in the shared ledger.

| Option | Default | Notes |
| --- | --- | --- |
| `--status` | `""` | — |
| `--ball-with` | `""` | — |
| `--slug` | `""` | — |
| `--all` | `False` | — |

```bash
session-bridge ledger-list --status in_progress
```

### `send`

Send a message through the bridge mailbox.

| Option | Default | Notes |
| --- | --- | --- |
| `--to` | `""` | — |
| `--from` | none | — |
| `--subject` | `""` | — |
| `--body` | none | — |
| `--kind` | `note` | Choices: `handoff`, `review_request`, `review_verdict`, `question`, `note`, `wake_request`. |
| `--task` | `""` | — |
| `--workspace` | `""` | — |
| `--reply-to` | none | Parent message ID to reply to (inherits recipient, task, workspace, subject). |
| `--set-status` | none | Choices: `in_progress`, `needs_review`, `changes_requested`, `approved`, `blocked`, `done`. |
| `--set-ball` | none | Choices: `claude`, `antigravity`, `codex`, `gemini`, `user`, `none`. |

```bash
session-bridge send --to codex --subject "Handoff" --body "Ready for review." --task demo-task
```

### `inbox`

Read mailbox messages for a target role or session.

| Option | Default | Notes |
| --- | --- | --- |
| `--target` | none | — |
| `--session` | `""` | — |
| `--task` | `""` | — |
| `--workspace` | `""` | — |
| `--include-broadcasts` | `False` | — |
| `--all` | `False` | — |
| `--ack` | none | — |
| `--no-ack` | `True` | — |

```bash
session-bridge inbox --target codex --task demo-task
```

### `wait-inbox`

Wait for matching mailbox messages until a message arrives or timeout expires.

| Option | Default | Notes |
| --- | --- | --- |
| `--target` | none | — |
| `--session` | `""` | — |
| `--task` | `""` | — |
| `--workspace` | `""` | — |
| `--timeout` | `1800` | — |
| `--standby` | `False` | Wait up to 4 hours (14400s) for standby replies. |
| `--ack` | `False` | — |

```bash
session-bridge wait-inbox --target codex --timeout 60
```

### `ack`

Acknowledge one or more mailbox messages by ID.

| Option | Default | Notes |
| --- | --- | --- |
| `ids` | none | Message ID(s) to acknowledge. |
| `--by` | `cli` | Identifier recorded in acked_by. |

```bash
session-bridge ack MSG_ID --by cli
```

### `watchers`

List active mailbox watchers.

_No options._

```bash
session-bridge watchers
```

### `status`

Show bridge database, ledger, and watcher status.

| Option | Default | Notes |
| --- | --- | --- |
| `--json` | `False` | Output JSON. |

```bash
session-bridge status --json
```

## Quota and routing

### `budget`

Report remaining quota/cooldown budgets across agents.

| Option | Default | Notes |
| --- | --- | --- |
| `--agent` | none | Filter to specific agents. Choices: `claude`, `antigravity`, `codex`, `gemini`. |
| `--home` | none | Override home directory. |
| `--no-live-cli` | `False` | Skip live CLI probes (e.g. agy usage --json). |
| `--json` | `False` | Output JSON. |

```bash
session-bridge budget --no-live-cli --json
```

### `report-limit`

Record or clear a rate-limit/cooldown observation for an agent.

| Option | Default | Notes |
| --- | --- | --- |
| `agent` | none | Choices: `claude`, `antigravity`, `codex`, `gemini`. |
| `--reset-in` | none | Seconds until limit resets. |
| `--resets-at` | none | ISO-8601 or UTC epoch reset timestamp. |
| `--window-left` | none | Remaining 5h/daily window percent (0-100). |
| `--weekly-left` | none | Remaining weekly window percent (0-100). |
| `--note` | `""` | Optional context note. |
| `--clear` | `False` | Clear stored quota/cooldown row for this agent. |
| `--json` | `False` | Output JSON. |

```bash
session-bridge report-limit codex --reset-in 3600 --note "rate limited"
```

### `route`

Select the best available agent under a routing policy. Exits with status `1` when `--fail-if-none` is passed and no agent is selected.

| Option | Default | Notes |
| --- | --- | --- |
| `--policy` | `most_headroom` | Choices: `most_headroom`, `burn_expiring`, `priority`. |
| `--exclude` | `[]` | Agents to exclude from ranking. |
| `--priority` | `""` | Comma-separated agent priority override. |
| `--min-headroom` | none | Minimum preferred remaining percent. |
| `--home` | none | Override home directory. |
| `--no-live-cli` | `False` | Skip live CLI probes. |
| `--fail-if-none` | `False` | Exit with status 1 if no agent is selected. |
| `--json` | `False` | Output JSON. |

```bash
session-bridge route --policy most_headroom --fail-if-none --json
```

## Wake

### `wake`

Wake or dispatch a peer CLI session (optionally with quota-aware routing and failover).

| Option | Default | Notes |
| --- | --- | --- |
| `--target` | `antigravity` | Target role/session ID or 'auto' for quota-aware routing. |
| `--mode` | `auto` | Choices: `auto`, `resume`, `spawn`, `dispatch`. |
| `--policy` | `most_headroom` | Choices: `most_headroom`, `burn_expiring`, `priority`. |
| `--failover` | `False` | Fail over to the next eligible CLI if rate-limited. |
| `--exclude` | `[]` | Agents to exclude when routing/failing over. |
| `--reply-to` | `""` | — |
| `--prompt` | `""` | — |
| `--blind` | `False` | Do not read prior conclusions from target session. |
| `--model` | `""` | — |
| `--workspace` | `""` | — |
| `--task` | `""` | — |
| `--title` | `""` | — |
| `--timeout` | `300` | — |
| `--background` | `False` | — |
| `--dry-run` | `False` | — |

```bash
session-bridge wake --target auto --prompt "Review PR" --dry-run
```

### `agy-dispatcher`

Run the Antigravity dispatch loop for queued wake requests.

| Option | Default | Notes |
| --- | --- | --- |
| `--model` | `flash` | — |
| `--project-id` | `""` | — |
| `--timeout` | `14400` | — |
| `--poll` | `1.0` | — |
| `--max-per-hour` | `20` | — |
| `--min-interval` | `5.0` | — |
| `--once` | `False` | — |

```bash
session-bridge agy-dispatcher --once
```

## A2A

### `a2a-serve`

Serve the A2A HTTP endpoint and Agent Card.

| Option | Default | Notes |
| --- | --- | --- |
| `--host` | `127.0.0.1` | — |
| `--port` | `8765` | — |
| `--auth-token` | `""` | Bearer token (or set SESSION_BRIDGE_A2A_TOKEN). |
| `--public-url` | `""` | Advertised public base URL in the Agent Card. |
| `--stream-timeout` | `300.0` | — |
| `--allow-wake` | `False` | Allow A2A clients to trigger wake_peer. |
| `--allow-push` | `False` | Enable signed doorbell push notification webhooks. |
| `--public-card-details` | `False` | Expose client/watcher counts on unauthenticated Agent Cards. |

```bash
session-bridge a2a-serve --host 127.0.0.1 --port 8765
```

### `a2a-card`

Fetch and display a remote A2A Agent Card.

| Option | Default | Notes |
| --- | --- | --- |
| `--url` | `http://127.0.0.1:8765` | — |
| `--auth-token` | `""` | — |
| `--auth-env` | `""` | Env var name containing bearer token. |

```bash
session-bridge a2a-card --url http://127.0.0.1:8765 --auth-env BRIDGE_TOKEN
```

### `a2a-send`

Send an A2A task to a remote peer.

| Option | Default | Notes |
| --- | --- | --- |
| `--url` | `http://127.0.0.1:8765` | — |
| `--to` | `antigravity` | — |
| `--text` | none | — |
| `--task` | `""` | — |
| `--subject` | `""` | — |
| `--kind` | `handoff` | Choices: `handoff`, `review_request`, `review_verdict`, `question`, `note`, `wake_request`. |
| `--wake` | `False` | — |
| `--wake-mode` | `auto` | Choices: `auto`, `resume`, `spawn`, `dispatch`. |
| `--policy` | `most_headroom` | Choices: `most_headroom`, `burn_expiring`, `priority`. |
| `--failover` | `False` | Allow remote wake failover across CLIs. |
| `--blind` | `False` | — |
| `--stream` | `False` | Stream SSE events via message/stream. |
| `--doorbell-url` | `""` | Webhook URL for signed task-update doorbell. |
| `--doorbell-token` | `""` | Optional bearer token for the doorbell webhook. |
| `--auth-token` | `""` | — |
| `--auth-env` | `""` | Env var name containing bearer token. |
| `--mirror` | `False` | Mirror remote task into local bridge.db. |

```bash
session-bridge a2a-send --url http://127.0.0.1:8765 --to antigravity --text "Status check" --auth-env BRIDGE_TOKEN
```

### `a2a-get`

Fetch the status of a remote A2A task.

| Option | Default | Notes |
| --- | --- | --- |
| `task_id` | none | — |
| `--url` | `http://127.0.0.1:8765` | — |
| `--auth-token` | `""` | — |
| `--auth-env` | `""` | Env var name containing bearer token. |
| `--mirror` | `False` | Mirror remote status into local bridge.db. |

```bash
session-bridge a2a-get TASK_ID --url http://127.0.0.1:8765 --auth-env BRIDGE_TOKEN
```

### `a2a-cancel`

Cancel a remote A2A task.

| Option | Default | Notes |
| --- | --- | --- |
| `task_id` | none | — |
| `--url` | `http://127.0.0.1:8765` | — |
| `--auth-token` | `""` | — |
| `--auth-env` | `""` | Env var name containing bearer token. |
| `--mirror` | `False` | Mirror cancellation into local bridge.db. |

```bash
session-bridge a2a-cancel TASK_ID --url http://127.0.0.1:8765 --auth-env BRIDGE_TOKEN
```

### `a2a-pair`

Manage paired A2A peers (`create`, `list`, `revoke`).

_No options._

#### `a2a-pair create`

| Option | Default | Notes |
| --- | --- | --- |
| `name` | none | — |
| `--allow-wake` | `False` | Allow this peer to trigger wake_peer. |
| `--targets` | none | Restrict peer to specific target roles. |
| `--doorbell-url` | `""` | Default signed webhook URL for this peer. |
| `--doorbell-secret` | `""` | Optional HMAC secret for doorbell webhooks. |
| `--json` | `False` | Output JSON. |

#### `a2a-pair list`

| Option | Default | Notes |
| --- | --- | --- |
| `--all` | `False` | Include revoked peers. |
| `--json` | `False` | Output JSON. |

#### `a2a-pair revoke`

| Option | Default | Notes |
| --- | --- | --- |
| `peer` | none | — |
| `--json` | `False` | Output JSON. |

```bash
session-bridge a2a-pair list --json
```
