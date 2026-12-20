# session-bridge

A zero-dependency Python (3.9+ stdlib) MCP server, SQLite WAL task ledger, cross-agent mailbox, and read-only session inspector connecting **Claude Code**, **Antigravity**, **Codex CLI**, and **Gemini CLI**.

## Why `session-bridge`?

Switching between coding agents shouldn't mean copy-pasting transcripts or guessing which worktree is active:

- **Read-only cross-CLI session adapters**: list, read (`handoff`, `recent`, `full`, `files`/`artifacts`), and search sessions across Claude Code (`~/.claude`), Antigravity (`~/.gemini/antigravity*`), Codex CLI (`~/.codex`), and Gemini CLI (`~/.gemini/tmp`).
- **Shared SQLite WAL task ledger** (`~/.local/share/session-bridge/bridge.db` + auto-rendered `LEDGER.md`): track task `status`, `ball_with`, git `worktree`, `branch`, `commit_sha`, `pr_url`, and warn on active worktree collisions.
- **Cross-agent mailbox with honest wakeup UX**: `bridge_send_message` tracks active `wait-inbox` watcher PIDs and reports either `delivery: "live_wakeup"` (a watcher is running and will return within ~1 s) or `delivery: "queued_for_next_turn"` (stored in `bridge.db` until the recipient's next turn).
- **Sub-5 ms prompt-turn hooks with repo scoping**: surfaces direct (`<role>:<session-id>`) and same-repo (`workspace`) unacknowledged messages per session via `SessionStart` / `UserPromptSubmit` / `PreInvocation` / `BeforeAgent` without distracting unrelated projects.
- **Strict security defaults**: `0700` data directory, `0600` on `bridge.db` + `-wal`/`-shm` + `LEDGER.md`, and canonical root confinement rejecting symlink escapes and `..` traversal.

## Supported CLIs

| Client | Read/List/Search Adapter | MCP Auto-Config | Prompt Hooks | Packaged Skill |
| :--- | :---: | :---: | :---: | :---: |
| **Claude Code** | Yes | `~/.claude.json` | `SessionStart`, `UserPromptSubmit` | `~/.claude/skills/session-handoff/SKILL.md` |
| **Antigravity** | Yes | `~/.gemini/config/mcp_config.json` | `SessionStart`, `PreInvocation` | `~/.gemini/config/skills/session-handoff/SKILL.md` |
| **Codex CLI** | Yes | `~/.codex/config.toml` | n/a | `~/.codex/skills/session-handoff/SKILL.md` |
| **Gemini CLI** | Yes | `~/.gemini/settings.json` | `SessionStart`, `BeforeAgent` | `~/.gemini/skills/session-handoff/SKILL.md` |

## Installation

Install persistently from GitHub with `uv` or `pipx` (recommended so hooks invoke a local binary without cache cold-starts; PyPI packaging is planned):

```bash
uv tool install git+https://github.com/jordanrburger/session-bridge
# or
pipx install git+https://github.com/jordanrburger/session-bridge
```

Or try directly from a local checkout:

```bash
pip install -e .
```

Then register the MCP server, hooks, and skills for whichever coding CLIs exist on your machine:

```bash
session-bridge install
session-bridge doctor
```

Useful flags:

```bash
session-bridge install --dry-run
session-bridge install --clients claude codex
session-bridge uninstall          # preserves ~/.local/share/session-bridge/bridge.db
session-bridge uninstall --purge-data
```

## Honest Delivery Model (`live_wakeup` vs `queued_for_next_turn`)

Sending a message **never wakes an idle peer by itself**. `bridge_send_message` (and `session-bridge send`) inspects active `wait-inbox` watcher PIDs and returns:

- `"live_wakeup"`: at least one matching `session-bridge wait-inbox` process is alive right now (`watcher_pids` populated) and will receive the message within ~1 s.
- `"queued_for_next_turn"`: no watcher is active; the message is queued in `bridge.db` and surfaced on the recipient's next turn by its hook (or when the user asks it to check inbox).

To wait for a reply in the background from any agent or terminal (1800 s default, or `--standby` for 4 hours):

```bash
session-bridge wait-inbox --target claude --session <session-id> --standby
```

### Direct + Same-Repo Inbox Scoping

To keep unrelated coding sessions across different projects quiet:

- **Targeted recipients (`<role>:<session-id>`)** only match that session ID (role prefixes never wildcard-match `claude:<id>` or `antigravity:<id>`).
- **Threaded replies (`reply_to_id` / `--reply-to`)** auto-inherit `recipient` (from the parent's `sender`), `task_slug`, `workspace`, and a `"Re: ..."` `subject` so replies stay accurately routed without manual copying.
- **Repo-scoped role messages** (`workspace="/path/to/repo"` or linked `task_slug` with a `worktree`, canonicalized across git worktrees to the repo root) fire turn hooks **once per session** in that repo and stay invisible to sessions in other repos.
- **Unscoped broadcasts** (bare role with no `workspace`) never fire turn hooks and never auto-ack on generic `bridge_check_inbox(target="claude")` calls; pass `session_id` / `workspace` (or `include_broadcasts=true, ack=true` explicitly) to pull/ack them.

### Symmetric Peer Waking (Antigravity & Claude Code)

Antigravity Desktop App conversations (`~/.gemini/antigravity`) and CLI conversations (`~/.gemini/antigravity-cli`) use separate stores — `agy --conversation <id>` only resumes CLI threads and fails with `trajectory not found` on App threads. `bridge_send_message` surfaces `target_surface`, `dispatcher_pids`, and valid `wake_options`, and `bridge_wake_peer` (`session-bridge wake`) handles both Antigravity and Claude Code safely:

- **Existing-thread standby:** keep an open Antigravity or Claude conversation reachable via `session-bridge wait-inbox --target <role> --session <id> --standby`.
- **In-App `agy-dispatcher`:** run `session-bridge agy-dispatcher` inside an Antigravity App shell; credentials stay strictly in process memory while `wake_request` messages spawn new visible conversations inside the Antigravity App UI via `ConversationService/CreateConversation`.
- **Context-bridged headless wake (Antigravity):** `session-bridge wake --target <id> --mode spawn` (supports `--blind` for blind analysis) runs a fresh headless `agy --print` responder without `--conversation`, reads the waiting inbox message, pulls handoff context (unless `--blind`), replies to the sender, and leaves a summary note for the original thread.
- **Symmetric Claude Code wake:** `session-bridge wake --target claude:<id> --mode auto` resumes idle/closed sessions (`claude --resume`), or runs a fresh headless `claude --print` responder when `blind=true` or when the target Claude session is `busy`.

- **Symmetric 4-CLI wake & quota-aware routing:** `bridge_wake_peer` (`session-bridge wake`) wakes **Claude Code**, **Antigravity**, **Codex CLI**, and **Gemini CLI**, tracks live rate-limit/usage budgets, supports `target="auto"` (`most_headroom`, `burn_expiring`, `priority`), and fails over automatically when a peer hits a limit.

### Quota Telemetry, Auto-Routing & Rate-Limit Failover

Inspect remaining subscription windows and active cooldowns across all 4 CLIs:

- **Codex CLI:** reads `rate_limits` (`primary` 5-hour & `secondary` weekly) from recent `~/.codex/sessions/*.jsonl` files.
- **Antigravity:** runs `agy usage --json` (5-hour & weekly remaining % + reset times; gracefully reports `unknown` when signed out).
- **Claude Code:** detects active rate-limit / reset messages in recent `~/.claude/projects/.../*.jsonl` files (clearing when a later assistant turn succeeds) plus any reported cooldowns in `bridge.db`.
- **Gemini CLI:** detects quota / `RESOURCE_EXHAUSTED` messages, and estimates 24-hour remaining requests when `SESSION_BRIDGE_GEMINI_DAILY_REQUESTS` is set.

```bash
session-bridge budget
session-bridge route --policy burn_expiring
session-bridge wake --target auto --policy burn_expiring --prompt "Review PR #42"
session-bridge wake --target claude --failover --policy most_headroom --prompt "Run tests"
session-bridge report-limit claude --reset-in 1800 --note "5h window hit"
session-bridge report-limit claude --clear
```

Routing policies:
- **`most_headroom`** (default): picks the eligible installed peer with the highest remaining percentage (falling back to `unknown` peers in priority order, then `low` peers).
- **`burn_expiring`**: prefers eligible peers with remaining quota whose reset window is coming up soonest so unused subscription capacity doesn't go to waste.
- **`priority`**: picks in `SESSION_BRIDGE_AGENT_PRIORITY` order (default `claude,codex,antigravity,gemini`), spilling over when a peer is `low` or `rate_limited`.

## MCP Tools (24 total)

| Category | Tools |
| :--- | :--- |
| **Claude Code** | `list_claude_sessions`, `read_claude_session`, `search_claude_sessions` |
| **Antigravity** | `list_antigravity_sessions`, `read_antigravity_session`, `search_antigravity_sessions` |
| **Codex CLI** | `list_codex_sessions`, `read_codex_session`, `search_codex_sessions` |
| **Gemini CLI** | `list_gemini_sessions`, `read_gemini_session`, `search_gemini_sessions` |
| **Task Ledger** | `ledger_upsert_task`, `ledger_list_tasks` |
| **Mailbox & Wake** | `bridge_send_message`, `bridge_check_inbox`, `bridge_ack_messages`, `bridge_wake_peer` |
| **Quota & Routing** | `bridge_get_budgets`, `bridge_report_limit`, `bridge_route_task` |
| **Outbound A2A** | `a2a_discover`, `a2a_send_task`, `a2a_get_task` |

## CLI Quick Reference

```bash
# Inspect peer sessions
session-bridge list-claude --all
session-bridge read-claude <id-or-name> --mode handoff
session-bridge list-agy
session-bridge list-codex
session-bridge list-gemini

# Shared ledger, mailbox & wakeup
session-bridge ledger-upsert my-task --title "Refactor auth" --status needs_review --ball-with claude
session-bridge ledger-list
session-bridge status
session-bridge send --to claude --from antigravity:abc12345 --workspace /path/to/repo --kind review_request --task my-task --subject "Ready for review" --body "See branch feat/auth"
session-bridge send --reply-to 1 --from claude:def67890 --body "LGTM, approved!"
session-bridge wake --target antigravity --mode auto --reply-to claude
session-bridge wake --target claude:def67890 --mode auto --reply-to antigravity
session-bridge wake --target auto --policy burn_expiring --prompt "Check failing tests"
session-bridge budget
session-bridge route --policy most_headroom
session-bridge report-limit claude --reset-in 1800
session-bridge agy-dispatcher --timeout 14400
session-bridge inbox --target claude --workspace /path/to/repo
session-bridge ack 1 2 --by claude:def67890
session-bridge watchers
```

By default, `session-bridge route` exits with status 0 even when no agent is eligible.
Use `session-bridge route --fail-if-none` to exit with status 1 in that case.
The command still prints the routing decision, including when you use `--json`.

## Experimental A2A Support

1. **Inbound A2A Gateway (`a2a-serve`)** — expose `bridge.db` as an **Agent2Agent (A2A)** endpoint (`/.well-known/agent-card.json` + JSON-RPC `message/send`, `message/stream` SSE, `tasks/get`, `tasks/cancel`, `tasks/list`) using pure Python stdlib:

```bash
# Start local A2A gateway (add --allow-wake to permit remote wake triggers)
session-bridge a2a-serve --host 127.0.0.1 --port 8765

# Inspect Agent Card and submit/poll an A2A task
session-bridge a2a-card --url http://127.0.0.1:8765
session-bridge a2a-send --url http://127.0.0.1:8765 --to antigravity --text "Review PR #42" --mirror
session-bridge a2a-get --url http://127.0.0.1:8765 <task-id> --mirror
```

Binding to a non-loopback `--host` requires `--auth-token` (or `SESSION_BRIDGE_A2A_TOKEN`).

2. **Outbound A2A MCP Client (`a2a_discover`, `a2a_send_task`, `a2a_get_task`)** — let any connected coding agent discover external A2A agents, delegate tasks, and mirror remote progress/artifacts straight into local `bridge.db` / `LEDGER.md` (use `auth_env_var` so bearer tokens stay out of transcripts and SQLite).

## Security & Privacy

- **Zero runtime dependencies**: pure Python 3.9+ standard library (`sqlite3`, `json`, `pathlib`, `argparse`, `os`, `signal`).
- **Path confinement**: every transcript, artifact, side-note, and project-root read resolves symlinks and rejects any path outside canonical CLI directories.
- **Strict file permissions**: `~/.local/share/session-bridge` is enforced as `0700`; `bridge.db`, `bridge.db-wal`, `bridge.db-shm`, and `LEDGER.md` are enforced as `0600`.
- **Opt-out env var**: set `SESSION_BRIDGE_DISABLE_HOOK=1` in automated/headless runs to keep hooks completely silent.
- **Custom data directory**: set `SESSION_BRIDGE_DIR=/path/to/dir` to isolate state per environment.

## Development

```bash
pip install -e ".[dev]"
pytest -v
python scripts/privacy_scan.py --git-history
```

## Contributing

Contributions are welcome! Check the open [`good first issue`](https://github.com/jordanrburger/session-bridge/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22) list and read [CONTRIBUTING.md](CONTRIBUTING.md) before opening a PR.

## License

MIT — see [LICENSE](LICENSE).
