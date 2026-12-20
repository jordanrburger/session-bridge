#!/bin/sh
# Demonstrate task handoff using a temporary HOME and SESSION_BRIDGE_DIR.
set -eu

PYTHON=${PYTHON:-python3}
repo_root=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
demo_root=$(mktemp -d "${TMPDIR:-/tmp}/session-bridge-handoff.XXXXXX")
trap 'rm -rf "$demo_root"' EXIT HUP INT TERM
mkdir -p "$demo_root/home" "$demo_root/data"
export HOME="$demo_root/home"
export SESSION_BRIDGE_DIR="$demo_root/data"
export PYTHONPATH="$repo_root/src${PYTHONPATH:+:$PYTHONPATH}"

run_cli() {
    printf '\n$ session-bridge %s\n' "$*"
    "$PYTHON" -m session_bridge "$@"
}

capture_cli() {
    printf '\n$ session-bridge %s\n' "$*" >&2
    "$PYTHON" -m session_bridge "$@"
}

run_cli ledger-upsert demo-handoff \
    --title "Demo handoff" \
    --status in_progress \
    --ball-with claude \
    --summary "A synthetic task in temporary storage" \
    --next-step "Review the reply"

parent_json=$(capture_cli send \
    --to codex:demo \
    --from claude:demo \
    --task demo-handoff \
    --kind handoff \
    --subject "Review demo change" \
    --body "Please review the synthetic change.")
printf '%s\n' "$parent_json"
parent_id=$(printf '%s' "$parent_json" | "$PYTHON" -c 'import json,sys; print(json.load(sys.stdin)["message_id"])')

reply_json=$(capture_cli send \
    --from codex:demo \
    --reply-to "$parent_id" \
    --body "The synthetic change looks good.")
printf '%s\n' "$reply_json"
reply_id=$(printf '%s' "$reply_json" | "$PYTHON" -c 'import json,sys; print(json.load(sys.stdin)["message_id"])')

run_cli inbox --target claude --session demo --task demo-handoff --no-ack
run_cli status --json
run_cli ack "$reply_id" --by claude:demo
