<div align="center">
  <img src="https://raw.githubusercontent.com/jordanrburger/session-bridge/main/docs/assets/hero-banner.svg" alt="session-bridge connecting Claude Code, Antigravity, Codex CLI, and Gemini CLI through MCP, SQLite WAL, quota routing, and an A2A gateway with signed doorbell webhooks" width="100%">

  <p>
    <strong>Cross-agent MCP server, SQLite WAL task ledger, quota-aware router, and A2A gateway</strong><br>
    connecting <strong>Claude Code</strong>, <strong>Antigravity</strong>, <strong>Codex CLI</strong>, and <strong>Gemini CLI</strong> — with zero runtime dependencies.
  </p>

  <p>
    <a href="https://github.com/jordanrburger/session-bridge/actions/workflows/ci.yml"><img src="https://github.com/jordanrburger/session-bridge/actions/workflows/ci.yml/badge.svg" alt="CI status"></a>
    <a href="https://pypi.org/project/session-bridge-hub/"><img src="https://img.shields.io/badge/python-3.9%2B-3776ab?logo=python&logoColor=white" alt="Python 3.9+"></a>
    <img src="https://img.shields.io/badge/runtime%20deps-0%20(stdlib)-10b981" alt="Zero runtime dependencies">
    <img src="https://img.shields.io/badge/MCP%20tools-25-6366f1" alt="25 MCP tools">
    <img src="https://img.shields.io/badge/A2A-0.3.0%20%2B%20doorbell-0ea5e9" alt="A2A 0.3.0">
    <a href="https://github.com/jordanrburger/session-bridge/blob/main/LICENSE"><img src="https://img.shields.io/badge/license-MIT-f59e0b" alt="MIT License"></a>
  </p>

  <p>
    <a href="https://jordanrburger.github.io/session-bridge/"><strong>Website</strong></a> ·
    <a href="#quickstart">Quickstart</a> ·
    <a href="#architecture">Architecture</a> ·
    <a href="https://github.com/jordanrburger/session-bridge/blob/main/docs/quota-routing.md">Quota Routing</a> ·
    <a href="https://github.com/jordanrburger/session-bridge/blob/main/docs/a2a.md">A2A &amp; Doorbell Guide</a> ·
    <a href="https://github.com/jordanrburger/session-bridge/blob/main/docs/examples/README.md">Demos</a> ·
    <a href="https://github.com/jordanrburger/session-bridge/blob/main/CONTRIBUTING.md">Contribute</a>
  </p>
</div>

---

Switching between coding agents shouldn't mean copy-pasting transcripts, stepping on another agent's worktree, or burning out your last 5% on one subscription while three others sit idle.

- **Read-only cross-CLI session adapters:** list, read (`handoff`, `recent`, `full`, `files`/`artifacts`), and search sessions across Claude Code (`~/.claude`), Antigravity (`~/.gemini/antigravity*`), Codex CLI (`~/.codex`), and Gemini CLI (`~/.gemini/tmp`).
- **Shared SQLite WAL task ledger:** track `status`, `ball_with`, git `worktree`, `branch`, `commit_sha`, and `pr_url` in `~/.local/share/session-bridge/bridge.db` (+ auto-rendered `LEDGER.md`), with active worktree-collision warnings.
- **Honest mailbox & repo-scoped hooks:** `bridge_send_message` reports `delivery: "live_wakeup"` only when a matching `wait-inbox` watcher PID is live, otherwise `"queued_for_next_turn"`. Sub-5 ms prompt hooks surface direct and same-repo messages without spamming unrelated projects.
- **Quota telemetry & automatic failover:** inspect remaining 5-hour/weekly windows across all 4 CLIs and route with `most_headroom`, `burn_expiring`, or `priority` policies.
- **A2A 0.3.0 gateway + `bot2bot`-style trust:** expose `bridge.db` over HTTP/JSON-RPC + SSE (`/.well-known/agent-card.json`) with scoped SHA-256-hashed peer tokens (`a2a-pair`), redacted unauthenticated Agent Cards, untrusted-context wake framing, and HMAC-SHA256 signed doorbell webhooks (`--allow-push`).
- **Strict security defaults:** `0700` data directory, `0600` on `bridge.db` / `-wal` / `-shm` / `LEDGER.md`, and canonical root confinement rejecting symlink escapes and `..` traversal.

<p align="center">
  <img src="https://raw.githubusercontent.com/jordanrburger/session-bridge/main/docs/assets/workflow-demo.svg" alt="Terminal demo of session-bridge budget, quota-aware wake routing, A2A peer pairing, and SSE streaming" width="100%">
</p>

## Quickstart

Install persistently with `uv` or `pipx` (recommended so hooks run a local binary without cold-start delays):

```bash
uv tool install session-bridge-hub
# or
pipx install session-bridge-hub
```

The PyPI package is `session-bridge-hub`; the command it installs is `session-bridge`. If you installed v0.1.0 from GitHub, remove it first with `uv tool uninstall session-bridge` or `pipx uninstall session-bridge`. Your ledger is kept.

Or from a local checkout:

```bash
pip install -e .
```

Register the MCP server, prompt-turn hooks, and packaged `session-handoff` skill for whichever coding CLIs exist on your machine:

```bash
session-bridge install
session-bridge doctor
```

Useful installer flags:

```bash
session-bridge install --dry-run
session-bridge install --clients claude codex
session-bridge uninstall          # preserves ~/.local/share/session-bridge/bridge.db
session-bridge uninstall --purge-data
```

Want to try it without touching your real home directory? See [the dry-run demos](https://github.com/jordanrburger/session-bridge/blob/main/docs/examples/README.md).

## Architecture

```mermaid
flowchart LR
  subgraph CLIs["Local Coding CLIs"]
    C["Claude Code"]
    A["Antigravity"]
    X["Codex CLI"]
    G["Gemini CLI"]
  end

  subgraph Core["session-bridge (Python 3.9+ stdlib)"]
    M["MCP stdio server (25 tools)"]
    H["Prompt hooks (direct + repo scoped)"]
    DB["bridge.db (SQLite WAL, 0600)"]
    Q["Quota telemetry & router"]
    GW["A2A HTTP/SSE gateway"]
  end

  R["Remote A2A peers & webhooks"]

  CLIs <--> M
  CLIs --> H
  M <--> DB
  H --> DB
  M --> Q
  Q --> CLIs
  DB <--> GW
  GW <-->|"JSON-RPC / SSE / HMAC doorbell"| R
```

## Supported CLIs

| Client | Read / List / Search Adapter | MCP Auto-Config | Prompt Hooks | Packaged Skill |
| :--- | :---: | :---: | :---: | :---: |
| **Claude Code** | Yes | `~/.claude.json` | `SessionStart`, `UserPromptSubmit` | `~/.claude/skills/session-handoff/SKILL.md` |
| **Antigravity** | Yes | `~/.gemini/config/mcp_config.json` | `SessionStart`, `PreInvocation` | `~/.gemini/config/skills/session-handoff/SKILL.md` |
| **Codex CLI** | Yes | `~/.codex/config.toml` | n/a | `~/.codex/skills/session-handoff/SKILL.md` |
| **Gemini CLI** | Yes | `~/.gemini/settings.json` | `SessionStart`, `BeforeAgent` | `~/.gemini/skills/session-handoff/SKILL.md` |

## Honest Delivery, Scoping & Symmetric Wake

Sending a message **never wakes an idle peer by itself**. `bridge_send_message` (and `session-bridge send`) inspects active `wait-inbox` watcher PIDs and returns:

- `"live_wakeup"` — at least one matching `session-bridge wait-inbox` process is alive (`watcher_pids` populated) and returns within ~1 s.
- `"queued_for_next_turn"` — stored in `bridge.db` until the recipient's next turn (or explicit wake).

Keep any session reachable in standby (1800 s default, `--standby` for 4 hours):

```bash
session-bridge wait-inbox --target claude --session <session-id> --standby
```

- **Targeted recipients (`<role>:<session-id>`)** only match that session ID (role prefixes never wildcard-match `claude:<id>` or `antigravity:<id>`).
- **Threaded replies (`reply_to_id` / `--reply-to`)** auto-inherit `recipient`, `task_slug`, `workspace`, and a `"Re: ..."` `subject`.
- **Repo-scoped role messages** fire hooks once per session in the same git repo root and stay invisible to unrelated projects.
- **Unscoped broadcasts** never fire turn hooks and never auto-ack on generic `bridge_check_inbox(target="claude")` calls.
- **Symmetric 4-CLI wake:** `bridge_wake_peer` (`session-bridge wake`) handles Antigravity App vs CLI surfaces (`agy-dispatcher` for visible App conversations, `agy --print` for headless/blind turns), Claude Code (`claude --resume` or headless `--print`), Codex CLI, and Gemini CLI.

## Quota Telemetry, Auto-Routing & Failover

| CLI | Telemetry Source |
| :--- | :--- |
| **Codex CLI** | `rate_limits` (`primary` 5-hour & `secondary` weekly) from recent `~/.codex/sessions/*.jsonl` |
| **Antigravity** | `agy usage --json` (5-hour & weekly remaining % + reset times; `unknown` when signed out) |
| **Claude Code** | Recent limit/reset messages in `~/.claude/projects/.../*.jsonl` + stored cooldowns in `bridge.db` |
| **Gemini CLI** | Quota / `RESOURCE_EXHAUSTED` signals + optional `SESSION_BRIDGE_GEMINI_DAILY_REQUESTS` |

```bash
session-bridge budget
session-bridge route --policy burn_expiring
session-bridge wake --target auto --policy burn_expiring --prompt "Review PR #42"
session-bridge wake --target claude --failover --policy most_headroom --prompt "Run tests"
session-bridge report-limit claude --reset-in 1800 --note "5h window hit"
session-bridge report-limit claude --clear
```

Policies: `most_headroom` (default), `burn_expiring`, and `priority` (`SESSION_BRIDGE_AGENT_PRIORITY`). Full reference: [docs/quota-routing.md](https://github.com/jordanrburger/session-bridge/blob/main/docs/quota-routing.md).

## A2A Gateway, Peer Pairing & Doorbell Webhooks

Expose `bridge.db` as an **Agent2Agent (A2A) 0.3.0** endpoint using pure Python stdlib:

```bash
# Pair a scoped peer token (SHA-256 hashed in bridge.db; never listed again)
session-bridge a2a-pair create ci-bot --targets codex gemini
session-bridge a2a-pair create laptop --allow-wake \
  --doorbell-url https://laptop.example.com/doorbell

# Start gateway (non-loopback --host requires auth token; --public-url sets advertised card URL)
session-bridge a2a-serve --host 127.0.0.1 --port 8765 --allow-wake --allow-push \
  --public-url https://bridge.example.com

# Discover, stream SSE updates, poll, or cancel & mirror locally
session-bridge a2a-card --url http://127.0.0.1:8765 --auth-env SESSION_BRIDGE_A2A_TOKEN
session-bridge a2a-send --url http://127.0.0.1:8765 --to auto --policy burn_expiring \
  --failover --wake --stream --text "Review PR #42"
session-bridge a2a-cancel --url http://127.0.0.1:8765 <task-id> --mirror
```

- When auth is enabled (admin token or active paired peers), unauthenticated Agent Cards redact `detectedClients`, `activeWatchers`, `activeDispatchers`, `allowWake`, and `allowPush` (`"redacted": true`).
- Paired non-admin callers cannot spoof `sender`, are restricted to `allowed_targets` (JSON-RPC `-32003`), and cannot trigger `wake_peer` unless both server and peer enable `--allow-wake`.
- Inbound A2A wake prompts carry an explicit untrusted-context framing header (`"trust_boundary": "untrusted_remote_context"`).
- Doorbell webhooks (`--allow-push`) require `https://` for non-loopback hosts and sign payloads with HMAC-SHA256 (`X-Session-Bridge-Signature: sha256=...`).

Full walkthrough: [docs/a2a.md](https://github.com/jordanrburger/session-bridge/blob/main/docs/a2a.md).

## MCP Tools (25 total)

| Category | Tools |
| :--- | :--- |
| **Claude Code** | `list_claude_sessions`, `read_claude_session`, `search_claude_sessions` |
| **Antigravity** | `list_antigravity_sessions`, `read_antigravity_session`, `search_antigravity_sessions` |
| **Codex CLI** | `list_codex_sessions`, `read_codex_session`, `search_codex_sessions` |
| **Gemini CLI** | `list_gemini_sessions`, `read_gemini_session`, `search_gemini_sessions` |
| **Task Ledger** | `ledger_upsert_task`, `ledger_list_tasks` |
| **Mailbox & Wake** | `bridge_send_message`, `bridge_check_inbox`, `bridge_ack_messages`, `bridge_wake_peer` |
| **Quota & Routing** | `bridge_get_budgets`, `bridge_report_limit`, `bridge_route_task` |
| **Outbound A2A** | `a2a_discover`, `a2a_send_task`, `a2a_get_task`, `a2a_cancel_task` |

## Documentation

- [Website](https://jordanrburger.github.io/session-bridge/) — what it does, a worked handoff, and a routing demo
- [A2A & Doorbell Walkthrough](https://github.com/jordanrburger/session-bridge/blob/main/docs/a2a.md)
- [CLI Command Reference](https://github.com/jordanrburger/session-bridge/blob/main/docs/cli.md)
- [MCP Tool Parameter Reference](https://github.com/jordanrburger/session-bridge/blob/main/docs/mcp-tools.md)
- [Quota Telemetry & Routing Guide](https://github.com/jordanrburger/session-bridge/blob/main/docs/quota-routing.md)
- [Troubleshooting](https://github.com/jordanrburger/session-bridge/blob/main/docs/troubleshooting.md)
- [Dry-Run Demos](https://github.com/jordanrburger/session-bridge/blob/main/docs/examples/README.md)
- [Security Policy](https://github.com/jordanrburger/session-bridge/blob/main/SECURITY.md) · [Changelog](https://github.com/jordanrburger/session-bridge/blob/main/CHANGELOG.md) · [Contributing](https://github.com/jordanrburger/session-bridge/blob/main/CONTRIBUTING.md)

## Security & Privacy

- **Zero runtime dependencies:** pure Python 3.9+ standard library.
- **Path confinement:** every transcript, artifact, side-note, and project-root read resolves symlinks and rejects paths outside canonical CLI roots.
- **Strict file permissions:** `~/.local/share/session-bridge` is `0700`; `bridge.db`, `-wal`, `-shm`, and `LEDGER.md` are `0600`.
- **Opt-out & isolation:** `SESSION_BRIDGE_DISABLE_HOOK=1` silences hooks; `SESSION_BRIDGE_DIR=/path/to/dir` isolates state.

## Development

```bash
pip install -e ".[dev]"
pytest -v
python scripts/privacy_scan.py --git-history
```

## Contributing

Contributions are welcome! Browse open [`good first issue`](https://github.com/jordanrburger/session-bridge/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22) items and read [CONTRIBUTING.md](https://github.com/jordanrburger/session-bridge/blob/main/CONTRIBUTING.md) before opening a PR.

## License

MIT — see [LICENSE](https://github.com/jordanrburger/session-bridge/blob/main/LICENSE).
