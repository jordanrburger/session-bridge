# Quota Telemetry, Routing Policies & Rate-Limit Failover

`session-bridge` can see roughly how much subscription quota each of the four
supported coding CLIs has left, pick the best peer for a task, and fail over to
the next peer when one hits a rate limit. This guide explains the pieces end
to end: where the numbers come from, how the three routing policies rank
peers, and how to drive it all from the CLI or MCP.

## Where the numbers come from

Each CLI gets a budget snapshot with a status of `available`, `low`,
`rate_limited`, or `unknown`, plus remaining percentages and reset times when
they can be determined.

| CLI | What is inspected |
| :--- | :--- |
| **Codex** | `rate_limits` (`primary` 5-hour and `secondary` weekly windows) in recent `~/.codex/sessions/*.jsonl` files. |
| **Antigravity** | `agy usage --json` for 5-hour and weekly remaining percentages and reset times. |
| **Claude Code** | Recent `~/.claude/projects/.../*.jsonl` transcripts for active rate-limit / reset messages (cleared once a later assistant turn succeeds), plus any cooldowns recorded in `bridge.db`. |
| **Gemini CLI** | Quota / `RESOURCE_EXHAUSTED` messages in recent transcripts, plus an estimated 24-hour remaining-request percentage when `SESSION_BRIDGE_GEMINI_DAILY_REQUESTS` is set. |

When telemetry is unavailable — the CLI is not installed, is signed out, or
has no recent session data — the peer is reported as `unknown` rather than
guessed at. `unknown` peers stay eligible for routing; they simply rank below
peers with confirmed headroom (see the policies below). Pass `--no-live-cli`
to `budget` or `route` to skip live probes such as `agy usage --json`.

## Inspecting budgets

```bash
session-bridge budget                 # all four CLIs
session-bridge budget --agent claude  # filter to one agent
session-bridge budget --json          # machine-readable output
```

## Recording a rate limit manually

If a peer tells you it is limited before telemetry notices, record the
cooldown yourself. Routing will treat the peer as `rate_limited` until the
reset time passes:

```bash
session-bridge report-limit claude --reset-in 1800 --note "5h window hit"
session-bridge report-limit claude --clear   # remove the stored cooldown
```

`--resets-at` accepts an ISO-8601 or UTC epoch timestamp instead of
`--reset-in` seconds, and `--window-left` / `--weekly-left` record remaining
percentages when you know them.

## Routing policies

```bash
session-bridge route                              # most_headroom (default)
session-bridge route --policy burn_expiring
session-bridge route --policy priority --priority codex,claude,antigravity,gemini
```

- **`most_headroom`** (default): picks the eligible installed peer with the
  highest remaining percentage, falling back to `unknown` peers in priority
  order, then to `low` peers.
- **`burn_expiring`**: prefers eligible peers with remaining quota whose reset
  window is coming up soonest, so unused subscription capacity is spent
  before it expires.
- **`priority`**: picks in priority order (default
  `claude,codex,antigravity,gemini`), spilling over when a peer is `low` or
  `rate_limited`.

`route` only ranks peers — it does not wake anyone. It does run
`<cli> --version` on the top pick, and skips it as `cannot_start` if that fails;
`--no-live-cli` turns this check off. Antigravity isn't checked this way. Use `--exclude` to drop
agents from the ranking and `--min-headroom` to set a preferred remaining
percentage floor.

## Waking with routing and failover

```bash
# Let routing choose the peer:
session-bridge wake --target auto --policy burn_expiring --prompt "Review the diff"

# Wake a specific peer, but fail over if it is rate-limited:
session-bridge wake --target claude --failover --policy most_headroom --prompt "Run tests"
```

With `--failover`, if the target is (or becomes) rate-limited or cannot start,
the wake is retried against the next eligible CLI under the chosen policy
instead of failing outright. A peer that started and then failed is not
retried, because it may already have changed files. Add `--dry-run` to preview the routing decision without
invoking any CLI.

The reply goes to the session that ran `wake` when it can be detected (Claude
Code, Antigravity, or Codex). Otherwise, pass `--reply-to <role>:<session-id>`.
The result's `reply_to` field shows where the reply will go. Agents using
`bridge_wake_peer` should always pass `reply_to`.

Gemini CLI won't run headlessly in a folder it doesn't trust. `--dry-run` shows
a `warning` when that looks likely, and a refused wake explains how to fix it.

## Environment variables

| Variable | Effect |
| :--- | :--- |
| `SESSION_BRIDGE_LOW_QUOTA_PCT` | Remaining-percentage threshold below which a peer counts as `low` (default `15`). |
| `SESSION_BRIDGE_AGENT_PRIORITY` | Comma-separated priority order, e.g. `codex,claude,antigravity,gemini`. Unknown names are ignored and missing agents are appended in default order. |
| `SESSION_BRIDGE_GEMINI_DAILY_REQUESTS` | Your Gemini daily request allowance; enables the estimated 24-hour remaining percentage. |

## MCP tools

The same features are available to connected agents over MCP:

- `bridge_get_budgets` — the `budget` snapshot.
- `bridge_report_limit` — record or clear a cooldown, like `report-limit`.
- `bridge_route_task` — rank peers under a policy, like `route`.
- `bridge_wake_peer` — wake a peer, including `target="auto"` routing and
  failover, like `wake`.
