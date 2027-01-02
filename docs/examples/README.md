# Safe dry-run demos

These walkthroughs use disposable homes and `SESSION_BRIDGE_DIR` values. They create synthetic ledger and quota records, then remove all temporary files when they exit. They do not read or write your normal Session Bridge database.

From a checkout, run:

```bash
bash docs/examples/handoff_demo.sh
python docs/examples/failover_demo.py
python docs/examples/a2a_demo.py
```

The scripts add this checkout's `src` directory to Python's import path, so no separate package installation is needed.

## Handoff walkthrough

`handoff_demo.sh` creates a task, sends a message from a synthetic Claude session to a synthetic Codex session, replies with `--reply-to`, reads the reply from the inbox, prints ledger status, and acknowledges the reply. It runs no coding CLI.

## Quota routing walkthrough

`failover_demo.py` records synthetic reset windows, displays budgets, routes with `burn_expiring`, and previews `wake --target auto --dry-run`. It puts local stubs for `claude`, `agy`, `codex`, and `gemini` at the front of `PATH`. The stub only returns canned data for `agy usage --json` and `--version`, and exits with an error for any other invocation, so no real or paid CLI can run. The normal budget and route display commands also use `--no-live-cli`.

The demo records Claude as rate-limited and gives Codex a synthetic 55% window with no cooldown. The router should choose Codex and skip Claude. A dry-run prints the proposed wake command but does not launch it.

## A2A pairing, SSE streaming, and doorbell walkthrough

`a2a_demo.py` starts an ephemeral loopback A2A server (`127.0.0.1` on an OS-assigned port with `allow_push=True`) and a loopback webhook receiver inside a temporary `SESSION_BRIDGE_DIR`. It pairs a scoped peer with `a2a-pair create`, streams a synthetic task update over Server-Sent Events (`stream_a2a_message`), verifies the HMAC-SHA256 `X-Session-Bridge-Signature` header on the delivered doorbell webhook, revokes the peer with `a2a-pair revoke`, and shuts down all servers and temporary files on exit. It launches no coding CLI and makes no external network requests.
