# Agent2Agent (A2A) Walkthrough

> **Experimental.** The A2A gateway and client are experimental. They are
> implemented with the Python 3.9+ standard library only (no extra
> dependencies) on top of the same `bridge.db` task ledger and mailbox used
> by the rest of session-bridge.

session-bridge speaks A2A in both directions:

1. **Inbound** — `session-bridge a2a-serve` exposes your local `bridge.db`
   as an A2A endpoint: an Agent Card for discovery, plus JSON-RPC 2.0
   methods (`message/send`, `message/stream`, `tasks/get`, `tasks/cancel`,
   `tasks/list`) over HTTP. Remote agents can delegate work to your local
   coding agents and poll for the result.
2. **Outbound** — the CLI commands `a2a-card`, `a2a-send`, and `a2a-get`,
   and the MCP tools `a2a_discover`, `a2a_send_task`, and `a2a_get_task`,
   let you (or a connected coding agent) discover an external A2A agent,
   delegate a task to it, and mirror its progress back into your local
   `bridge.db`.

This walkthrough starts a gateway, discovers it, delegates a task three
ways (raw HTTP/SSE, CLI, MCP), and explains how A2A task states map to
`bridge.db` statuses.

## 1. Start the gateway

```bash
session-bridge a2a-serve --host 127.0.0.1 --port 8765
```

`127.0.0.1:8765` is the default bind address. The server prints the listen
URL and Agent Card URL to stderr and runs until interrupted (Ctrl-C or
SIGTERM).

### Token authentication

On loopback (`127.0.0.1`, `localhost`, `::1`) the gateway can run without
a token. **Binding to any non-loopback `--host` requires a token** — the
server refuses to start otherwise. Provide one with `--auth-token` or,
preferably, the `SESSION_BRIDGE_A2A_TOKEN` environment variable so the
token stays out of your shell history and process list:

```bash
export SESSION_BRIDGE_A2A_TOKEN='<replace-with-a-long-random-token>'
session-bridge a2a-serve --host 127.0.0.1 --port 8765
```

When a token is configured, every JSON-RPC `POST /` must carry it as a
bearer token; requests without a matching header get `401 Unauthorized`:

```http
Authorization: Bearer <replace-with-a-long-random-token>
```

Two caveats worth knowing:

- The Agent Card and `/health` endpoints are `GET`s and are served without
  authentication (the card advertises the `bearerAuth` scheme when a token
  is set, but fetching the card itself does not require it). The card
  includes which local clients were detected and how many watchers and
  dispatchers are active, so treat the gateway port as sensitive even
  though task submission requires the token.
- A token does not encrypt traffic. If you bind beyond loopback, put the
  gateway behind TLS or a private network rather than exposing plain HTTP.

### Optional: allow remote wake triggers

By default, a remote task is recorded in `bridge.db` and delivered to the
target's mailbox, but it does not wake an idle peer. Adding
`--allow-wake` permits inbound requests that ask for a wake to actually
trigger one:

```bash
session-bridge a2a-serve --host 127.0.0.1 --port 8765 --allow-wake
```

Without `--allow-wake`, a wake request is not an error — the task is still
created, and the response metadata explains the skip with
`wake_skipped_reason: "Server started without --allow-wake"`. Only enable
`--allow-wake` when you trust everyone who can reach the gateway (and, in
practice, only together with a token), because it lets a remote caller
start local agent sessions.

## 2. Discover the Agent Card

Fetch `/.well-known/agent-card.json` (the legacy
`/.well-known/agent.json` path is also served, and the built-in client
falls back to it on a 404):

```bash
curl http://127.0.0.1:8765/.well-known/agent-card.json
# or, with the built-in client:
session-bridge a2a-card --url http://127.0.0.1:8765
```

The card reports `protocolVersion` `0.3.0`, the gateway `url`, and
capabilities: `streaming` is `true`, while `pushNotifications` and
`stateTransitionHistory` are `false` — so clients should stream or poll,
not expect callbacks. It advertises three skills (`session-handoff`,
`blind-analysis`, `ledger-query`) and a `sessionBridge` extension block
with `experimental`, `detectedClients`, `activeWatchers`,
`activeDispatchers`, and `allowWake`, so a caller can tell before sending
anything whether wake triggers will be honored. `GET /health` returns a
small `{"status": "ok", ...}` payload for liveness checks.

## 3. Delegate a task over HTTP

All JSON-RPC methods are `POST`ed to `/`. A `message/send` call creates (or
updates) a task in `bridge.db`, delivers the message to the target agent's
mailbox, and returns the A2A task object:

```bash
curl -s http://127.0.0.1:8765/ \
  -H 'Content-Type: application/json' \
  -H 'Authorization: Bearer <replace-with-a-long-random-token>' \
  -d '{
    "jsonrpc": "2.0",
    "id": 1,
    "method": "message/send",
    "params": {
      "message": {
        "role": "user",
        "messageId": "msg-example-1",
        "parts": [
          {"kind": "text", "text": "Review the latest changes and reply with your verdict."},
          {"kind": "data", "data": {"target": "antigravity", "kind": "review_request"}}
        ]
      }
    }
  }'
```

The `text` part becomes the message body. The optional `data` part steers
routing; the fields the gateway reads are:

| Field | Meaning | Default |
| :--- | :--- | :--- |
| `target` | Recipient agent/mailbox for the handoff | `antigravity` |
| `sender` | Recorded sender name | `a2a-client` |
| `kind` | Mailbox message kind (invalid values fall back) | `handoff` |
| `subject` / `title` | Message subject / task title | First line of the text |
| `task_slug` | Stable task id (also accepted as `taskId` in `params`) | Generated `a2a-<random>` |
| `ball_with` | Who owns the next step in the ledger | Derived from `target` |
| `worktree` / `branch` / `commit_sha` | Ledger context for the task | — |
| `wake` | Ask the gateway to wake the target peer | `false` |
| `wake_mode` / `blind` / `model` / `workspace` | Wake options (only with `--allow-wake`) | `auto` / `false` / — / — |

The returned task object has `id` and `contextId` set to the task slug, a
`status.state` (see [state mapping](#6-how-a2a-states-map-to-bridgedb-statuses)),
the message `history`, any reply `artifacts`, and `metadata` carrying the
raw `bridge_status`, `ball_with`, and delivery details. Keep the returned
`id` — it is how you poll.

To poll, cancel, or list tasks:

```bash
# tasks/get — params.id is required
curl -s http://127.0.0.1:8765/ -H 'Content-Type: application/json' \
  -H 'Authorization: Bearer <replace-with-a-long-random-token>' \
  -d '{"jsonrpc":"2.0","id":2,"method":"tasks/get","params":{"id":"<task-id>"}}'

# tasks/cancel — marks the task done/canceled in bridge.db
curl -s http://127.0.0.1:8765/ -H 'Content-Type: application/json' \
  -H 'Authorization: Bearer <replace-with-a-long-random-token>' \
  -d '{"jsonrpc":"2.0","id":3,"method":"tasks/cancel","params":{"id":"<task-id>"}}'

# tasks/list — pass "includeDone": true to include finished tasks
curl -s http://127.0.0.1:8765/ -H 'Content-Type: application/json' \
  -H 'Authorization: Bearer <replace-with-a-long-random-token>' \
  -d '{"jsonrpc":"2.0","id":4,"method":"tasks/list","params":{"includeDone":false}}'
```

An unknown task id returns a JSON-RPC error (`-32001`, "Task not found").
Request bodies are capped at 1 MiB.

### Streaming with `message/stream` (SSE)

`message/stream` does everything `message/send` does, then keeps the
connection open as Server-Sent Events (`Content-Type: text/event-stream`)
instead of returning a single response. Use `curl -N` to watch it live:

```bash
curl -N http://127.0.0.1:8765/ \
  -H 'Content-Type: application/json' \
  -H 'Authorization: Bearer <replace-with-a-long-random-token>' \
  -d '{
    "jsonrpc": "2.0",
    "id": 1,
    "method": "message/stream",
    "params": {
      "message": {
        "role": "user",
        "messageId": "msg-example-2",
        "parts": [
          {"kind": "text", "text": "Review the latest changes and reply with your verdict."},
          {"kind": "data", "data": {"target": "antigravity", "kind": "review_request"}}
        ]
      }
    }
  }'
```

Each event is a `data:` line containing a JSON-RPC response whose
`result.kind` is one of:

1. **`status-update` with `"final": false`** — sent immediately, with the
   new task's `taskId`, `status`, and `metadata`.
2. **`artifact-update`** — sent when the local agent replies (a reply
   addressed to `a2a:<task-id>`, or a review verdict, becomes an artifact).
   The reply text is in the artifact's `parts`.
3. **`status-update` with `"final": true`** — the stream then closes. This
   happens when a reply arrives (reported as `completed` if the task is
   still `working`), when the task reaches `completed`/`canceled`, or when
   the stream times out — the server default is 300 seconds — in which
   case the final event's metadata contains `"timed_out": true` and the
   current state, and you should fall back to polling with `tasks/get`.

Streaming does not change delivery semantics: without `--allow-wake` and
a wake request, the task still waits in the mailbox until the target agent
next checks its inbox, so a stream may sit idle until it times out.

## 4. Delegate and poll from the CLI

The CLI wraps the same protocol for talking to *any* A2A endpoint,
including your own gateway:

```bash
# Inspect the remote Agent Card
session-bridge a2a-card --url http://127.0.0.1:8765

# Delegate a task; --mirror records it in your local bridge.db
session-bridge a2a-send --url http://127.0.0.1:8765 --to antigravity \
  --text "Review the latest changes and reply with your verdict." --mirror

# Poll it later (use the task id from the a2a-send result)
session-bridge a2a-get --url http://127.0.0.1:8765 <task-id> --mirror
```

With `--mirror`, the remote task is mirrored into your local ledger: its
state is translated to a `bridge.db` status (see below), the latest
artifact text becomes the task summary, and an unfinished task's
`next_step` reminds you how to poll it again. Without `--mirror` the
commands are pure protocol calls and leave your ledger untouched.

## 5. Delegate and poll from an agent (MCP)

Connected coding agents get the same outbound flow as MCP tools:

| Tool | Purpose |
| :--- | :--- |
| `a2a_discover` | Fetch and summarize a remote Agent Card (name, protocol version, streaming support, whether auth is required, advertised skills). |
| `a2a_send_task` | Delegate a task to a remote A2A endpoint and mirror it into local `bridge.db`. |
| `a2a_get_task` | Poll a remote task's state/artifacts and update the local mirror. |

A typical agent flow is: `a2a_discover` the endpoint, `a2a_send_task` with
the task text and target, then `a2a_get_task` with the returned task id
until the state is terminal. Mirrored tasks even record the exact follow-up
call in their `next_step`, e.g.
`Poll via a2a_get_task(url='http://127.0.0.1:8765', task_id='<task-id>')`,
so any agent reading the ledger knows how to check on it.

For endpoints that require a bearer token, pass `auth_env_var` — the
*name* of an environment variable holding the token (for example
`SESSION_BRIDGE_A2A_TOKEN`) — instead of the token itself. The token is
read from the environment at call time, so it stays out of
agent transcripts and out of SQLite. If the named variable is unset or
empty, the call fails with an explicit error rather than silently sending
an unauthenticated request.

## 6. How A2A states map to `bridge.db` statuses

The gateway translates in both directions, and the mapping is deliberately
lossy — A2A states are coarser than ledger statuses. The raw ledger status
is always preserved in the task object's `metadata.bridge_status`.

**Inbound** (your `bridge.db` task, as reported to A2A callers):

| `bridge.db` status | A2A `status.state` |
| :--- | :--- |
| `in_progress` | `working` |
| `needs_review` | `submitted` |
| `changes_requested` | `input-required` |
| `blocked` | `input-required` |
| `approved` | `completed` |
| `done` | `completed` |
| any status with `next_step` starting `[canceled]` | `canceled` |
| anything else / unknown | `submitted` |

Note that `canceled` is not a ledger status: `tasks/cancel` sets the task
to `done` with `ball_with` `none` and a `[canceled]`-prefixed `next_step`,
and that prefix is what the gateway reports as `canceled`.

**Outbound** (a remote task mirrored into your `bridge.db` via `--mirror`
or the MCP tools):

| Remote A2A state | Mirrored `bridge.db` status |
| :--- | :--- |
| `completed` | `done` |
| `canceled` | `done` |
| `failed` | `blocked` |
| `rejected` | `blocked` |
| `input-required` | `blocked` |
| anything else (incl. `submitted`, `working`) | `in_progress` |

Mirroring never produces `needs_review`, `changes_requested`, or
`approved` — those are local review-workflow states. A mirrored `blocked`
task gets `ball_with` `user` (it needs your attention); other mirrored
tasks get `ball_with` `none`.

## Troubleshooting

- **`401 Unauthorized`** — the gateway has a token configured and the
  request's `Authorization: Bearer ...` header is missing or does not
  match. Check that the client token equals the server's
  `--auth-token` / `SESSION_BRIDGE_A2A_TOKEN`.
- **Server refuses to start on a non-loopback host** — set
  `SESSION_BRIDGE_A2A_TOKEN` (or pass `--auth-token`), or bind to
  `127.0.0.1` instead.
- **Task created but nothing happens** — delivery is queued, not a wakeup.
  The target agent picks the task up on its next turn, unless the gateway
  was started with `--allow-wake` *and* the request asked for a wake.
  Check the response `metadata` for `wake_skipped_reason`.
- **Stream ends with `"timed_out": true`** — no reply arrived within the
  stream window. The task is not lost; poll it with `tasks/get`,
  `a2a-get`, or `a2a_get_task`.
- **`auth_env_var` error** — the named environment variable is unset or
  empty in the environment of the process making the call. Export it
  before starting your agent/CLI.
