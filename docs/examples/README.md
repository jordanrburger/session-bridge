# Safe dry-run demos

These walkthroughs use disposable homes and `SESSION_BRIDGE_DIR` values. They create synthetic ledger and quota records, then remove all temporary files when they exit. They do not read or write your normal Session Bridge database.

From a checkout, run:

```bash
bash docs/examples/handoff_demo.sh
python docs/examples/failover_demo.py
```

The scripts add this checkout's `src` directory to Python's import path, so no separate package installation is needed.

## Handoff walkthrough

`handoff_demo.sh` creates a task, sends a message from a synthetic Claude session to a synthetic Codex session, replies with `--reply-to`, reads the reply from the inbox, prints ledger status, and acknowledges the reply. It runs no coding CLI.

## Quota routing walkthrough

`failover_demo.py` records synthetic reset windows, displays budgets, routes with `burn_expiring`, and previews `wake --target auto --dry-run`. It puts local stubs for `claude`, `agy`, `codex`, and `gemini` at the front of `PATH`. The stub only returns canned data for `agy usage --json` and `--version`, and exits with an error for any other invocation, so no real or paid CLI can run. The normal budget and route display commands also use `--no-live-cli`.

The demo records Claude as rate-limited and gives Codex a synthetic 55% window with no cooldown. The router should choose Codex and skip Claude. A dry-run prints the proposed wake command but does not launch it.
