"""Unified CLI entrypoint (`session-bridge`) for server, installer, hooks, and adapters."""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import __version__, a2a, dispatcher, hook, installer, ledger, mcp_server, quota, wake
from .adapters import antigravity, claude, codex, gemini


def _positive_seconds(value: str) -> float:
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("expected a finite number greater than 0")
    return seconds


def _percentage(value: str) -> float:
    percent = float(value)
    if not 0 <= percent <= 100:
        raise argparse.ArgumentTypeError("expected a percentage between 0 and 100")
    return percent


def _a2a_port(value: str) -> int:
    try:
        port = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected an integer") from exc
    try:
        a2a.validate_port(port)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc
    return port


def _print_install_summary(res: Dict[str, Any]) -> None:
    prefix = "[dry-run] " if res.get("dry_run") else ""
    print(f"{prefix}session-bridge v{res['version']} installer (home={res['home']})")
    print(f"Data dir: {res['data_dir']}")
    if res["command"].get("warning"):
        print(f"Warning: {res['command']['warning']}")
    if not res["clients"]:
        print("No supported coding CLIs detected. Pass --clients claude antigravity codex gemini to force.")
        return
    for item in res["clients"]:
        hooks_str = ", ".join(item["hooks"]) if item["hooks"] else "none (unsupported by client)"
        print(
            f"- {item['client']}: MCP={item['mcp_config']} | hooks=[{hooks_str}] | skill={item['skill_file']}"
        )


def _print_doctor_summary(res: Dict[str, Any]) -> None:
    st = res["storage"]
    print(f"session-bridge v{res['version']} | Python {res['python']} | home={res['home']}")
    print(
        f"Storage: {st['data_dir']} | perms_ok={st['permissions_ok']} | "
        f"modes={st['modes']} | active_watchers={st['active_watchers']}"
    )
    print("Clients:")
    for name, info in res["clients"].items():
        hooks = "n/a" if info["hooks"] is None else (",".join(info["hooks"]) or "missing")
        print(
            f"  - {name:11s} detected={str(info['detected']):5s} "
            f"mcp={str(info['mcp']):5s} hooks={hooks:28s} skill={info['skill']}"
        )


def _print_uninstall_summary(res: Dict[str, Any]) -> None:
    prefix = "[dry-run] " if res.get("dry_run") else ""
    print(f"{prefix}session-bridge uninstall (home={res['home']})")
    for item in res["clients"]:
        removed = ", ".join(item["removed"]) if item["removed"] else "nothing to remove"
        print(f"- {item['client']}: {removed}")
    if res["data_purged"]:
        print(f"Purged data dir: {res['data_dir']}")
    else:
        print(f"Preserved data dir: {res['data_dir']} (use --purge-data to delete)")


def _print_message_group(label: str, msgs: List[Dict[str, Any]]) -> None:
    if not msgs:
        return
    print(f"  {label} ({len(msgs)}):")
    for m in msgs:
        tpart = f" [task: {m['task_slug']}]" if m.get("task_slug") else ""
        wpart = f" [ws: {Path(m['workspace']).name or m['workspace']}]" if m.get("workspace") else ""
        print(f"    - #{m['id']} [{m['kind']}] {m['sender']} -> {m['recipient']}{tpart}{wpart}: {m['subject']}")


def _print_status_summary(res: Dict[str, Any]) -> None:
    tasks = res["active_tasks"]
    unread = res["unread_messages"]
    watchers = res["watchers"]
    dispatchers = res["dispatchers"]

    print(f"session-bridge status | ledger={res['ledger_markdown']}")
    print(f"Active tasks ({len(tasks)}):")
    if not tasks:
        print("  (none)")
    else:
        for t in tasks:
            extras = [p for p in (t.get("branch") or "", t.get("worktree") or "") if p]
            extra_str = f" ({', '.join(extras)})" if extras else ""
            print(f"  - {t['slug']} [{t['status']}] ball_with={t['ball_with']}{extra_str}")

    print(f"Unread messages ({unread['total']}):")
    if unread["total"] == 0:
        print("  (inbox clear)")
    else:
        _print_message_group("Direct", unread["direct"])
        _print_message_group("Workspace-scoped", unread["workspace_scoped"])
        _print_message_group("Unscoped broadcasts", unread["unscoped_broadcasts"])

    print(f"Live watchers ({len(watchers)}) | In-App dispatchers ({len(dispatchers)}):")
    for w in watchers:
        sp = f":{w['session_prefix'][:8]}" if w.get("session_prefix") else ""
        ws = f" ws={Path(w['workspace']).name}" if w.get("workspace") else ""
        print(f"  - watcher pid={w['pid']} target={w['target']}{sp}{ws}")
    for d in dispatchers:
        print(f"  - dispatcher pid={d['pid']} target={d['target']}")
    if not watchers and not dispatchers:
        print("  (none)")

    stored_quotas = res.get("agent_quotas") or {}
    if stored_quotas:
        print(f"Stored agent quotas / cooldowns ({len(stored_quotas)}):")
        for name, qinfo in stored_quotas.items():
            parts = [f"status={qinfo.get('status', 'unknown')}"]
            if qinfo.get("window_left_pct") is not None:
                parts.append(f"5h={float(qinfo['window_left_pct']):.0f}%")
            if qinfo.get("weekly_left_pct") is not None:
                parts.append(f"week={float(qinfo['weekly_left_pct']):.0f}%")
            if qinfo.get("blocked_until") is not None:
                iso_b = quota._iso_utc(qinfo["blocked_until"])
                if iso_b:
                    parts.append(f"blocked_until={iso_b}")
            print(f"  - {name:11s} {' | '.join(parts)}")


def _print_budget_summary(res: Dict[str, Any]) -> None:
    print(
        f"session-bridge budget | checked={res['checked_at']} | low_threshold={res['low_threshold_pct']:.0f}%"
    )
    for name, info in res["agents"].items():
        bar = quota.format_budget_bar(info.get("min_left_pct"))
        pct_str = f"{info['min_left_pct']:5.1f}%" if info.get("min_left_pct") is not None else "   n/a"
        inst = "installed" if info.get("installed") else "missing"
        details: List[str] = [f"status={info['status']}", inst]
        if info.get("window_left_pct") is not None:
            details.append(f"5h={info['window_left_pct']:.0f}%")
        if info.get("weekly_left_pct") is not None:
            details.append(f"week={info['weekly_left_pct']:.0f}%")
        if info.get("blocked_until"):
            details.append(f"blocked_until={info['blocked_until']}")
        elif info.get("resets_at"):
            details.append(f"resets={info['resets_at']}")
        print(f"  {name:11s} {bar} {pct_str} | {' | '.join(details)}")
        if info.get("note"):
            print(f"              note: {info['note']}")


def _print_route_summary(res: Dict[str, Any]) -> None:
    sel = res.get("selected") or "(none)"
    print(f"session-bridge route | policy={res['policy']} | selected={sel}")
    print(f"  reason: {res.get('reason', '')}")
    if res.get("ranked"):
        print(f"  ranked: {', '.join(res['ranked'])}")
    if res.get("earliest_reset"):
        print(f"  earliest_reset: {res['earliest_reset']}")
    if res.get("skipped"):
        skip_str = ", ".join(f"{k}={v}" for k, v in res["skipped"].items())
        print(f"  skipped: {skip_str}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="session-bridge",
        description="Cross-agent MCP server, SQLite ledger/mailbox, and session adapters.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("serve", help="Run the MCP stdio server.")

    p_inst = sub.add_parser("install", help="Register MCP server, hooks, and skills for detected CLIs.")
    p_inst.add_argument("--clients", nargs="+", help="Explicit clients (claude, antigravity, codex, gemini, or all).")
    p_inst.add_argument("--home", type=Path, default=None, help="Override home directory.")
    p_inst.add_argument("--dry-run", action="store_true", help="Preview changes without writing files.")
    p_inst.add_argument("--python", default=None, help="Explicit Python executable path.")
    p_inst.add_argument("--json", action="store_true", help="Output JSON.")

    p_doc = sub.add_parser("doctor", help="Check installation, permissions, and watcher health.")
    p_doc.add_argument("--home", type=Path, default=None, help="Override home directory.")
    p_doc.add_argument("--json", action="store_true", help="Output JSON.")

    p_un = sub.add_parser("uninstall", help="Remove MCP registrations, hooks, and skills.")
    p_un.add_argument("--clients", nargs="+", help="Explicit clients to uninstall.")
    p_un.add_argument("--home", type=Path, default=None, help="Override home directory.")
    p_un.add_argument("--dry-run", action="store_true", help="Preview removals without modifying files.")
    p_un.add_argument("--purge-data", action="store_true", help="Also delete ~/.local/share/session-bridge.")
    p_un.add_argument("--json", action="store_true", help="Output JSON.")

    p_hk = sub.add_parser("hook", help="Run prompt-turn inbox hook (used by CLI configs).")
    p_hk.add_argument("mode", choices=["claude", "antigravity", "gemini"])

    # Claude Code adapters
    def described_command(name: str, summary: str) -> argparse.ArgumentParser:
        return sub.add_parser(name, help=summary, description=summary)

    p_lc = described_command("list-claude", "List recent Claude Code sessions.")
    p_lc.add_argument("--query", default="")
    p_lc.add_argument("--cwd", default="")
    p_lc.add_argument("--all", action="store_true")
    p_lc.add_argument("--limit", type=int, default=25)

    p_rc = described_command("read-claude", "Read messages from a Claude Code session.")
    p_rc.add_argument("session")
    p_rc.add_argument("--mode", default="handoff", choices=["handoff", "recent", "full", "files"])
    p_rc.add_argument("--last", type=int, default=8)
    p_rc.add_argument("--tools", action="store_true")
    p_rc.add_argument("--max-chars", type=int, default=28000)

    p_sc = described_command("search-claude", "Search Claude Code sessions for matching text.")
    p_sc.add_argument("query")
    p_sc.add_argument("--scope", default="active", choices=["active", "history", "recent_transcripts"])
    p_sc.add_argument("--limit", type=int, default=15)

    # Antigravity adapters
    p_la = described_command("list-agy", "List recent Antigravity sessions.")
    p_la.add_argument("--query", default="")
    p_la.add_argument("--workspace", default="")
    p_la.add_argument("--limit", type=int, default=20)
    p_la.add_argument("--subagents", action="store_true")

    p_ra = described_command("read-agy", "Read messages from a Antigravity session.")
    p_ra.add_argument("session")
    p_ra.add_argument("--mode", default="handoff", choices=["handoff", "recent", "full", "artifacts"])
    p_ra.add_argument("--last", type=int, default=10)
    p_ra.add_argument("--no-artifacts", action="store_true")
    p_ra.add_argument("--max-chars", type=int, default=28000)

    p_sa = described_command("search-agy", "Search Antigravity sessions for matching text.")
    p_sa.add_argument("query")
    p_sa.add_argument("--limit", type=int, default=15)

    # Codex CLI adapters
    p_lx = described_command("list-codex", "List recent Codex sessions.")
    p_lx.add_argument("--query", default="")
    p_lx.add_argument("--cwd", default="")
    p_lx.add_argument("--limit", type=int, default=25)

    p_rx = described_command("read-codex", "Read messages from a Codex session.")
    p_rx.add_argument("session")
    p_rx.add_argument("--mode", default="handoff", choices=["handoff", "recent", "full", "files"])
    p_rx.add_argument("--last", type=int, default=8)
    p_rx.add_argument("--tools", action="store_true")
    p_rx.add_argument("--max-chars", type=int, default=28000)

    p_sx = described_command("search-codex", "Search Codex sessions for matching text.")
    p_sx.add_argument("query")
    p_sx.add_argument("--scope", default="transcripts", choices=["transcripts", "history"])
    p_sx.add_argument("--limit", type=int, default=15)

    # Gemini CLI adapters
    p_lg = described_command("list-gemini", "List recent Gemini sessions.")
    p_lg.add_argument("--query", default="")
    p_lg.add_argument("--cwd", default="")
    p_lg.add_argument("--limit", type=int, default=25)

    p_rg = described_command("read-gemini", "Read messages from a Gemini session.")
    p_rg.add_argument("session")
    p_rg.add_argument("--mode", default="handoff", choices=["handoff", "recent", "full", "files"])
    p_rg.add_argument("--last", type=int, default=8)
    p_rg.add_argument("--tools", action="store_true")
    p_rg.add_argument("--max-chars", type=int, default=28000)

    p_sg = described_command("search-gemini", "Search Gemini sessions for matching text.")
    p_sg.add_argument("query")
    p_sg.add_argument("--limit", type=int, default=15)

    # Ledger & Mailbox
    p_lu = described_command("ledger-upsert", "Create or update a task in the shared ledger.")
    p_lu.add_argument("slug")
    p_lu.add_argument("--title")
    p_lu.add_argument("--status", choices=list(ledger.VALID_TASK_STATUSES))
    p_lu.add_argument("--ball-with", choices=list(ledger.valid_ball_with()))
    p_lu.add_argument("--owner-session")
    p_lu.add_argument("--worktree")
    p_lu.add_argument("--branch")
    p_lu.add_argument("--commit-sha")
    p_lu.add_argument("--pr-url")
    p_lu.add_argument("--summary")
    p_lu.add_argument("--next-step")
    p_lu.add_argument("--updated-by", default="")

    p_ll = described_command("ledger-list", "List tasks matching the ledger filters.")
    p_ll.add_argument("--status", default="")
    p_ll.add_argument("--ball-with", default="")
    p_ll.add_argument("--slug", default="")
    p_ll.add_argument("--all", action="store_true")

    p_sm = described_command("send", "Send a message to a peer or reply to a message.")
    p_sm.add_argument("--to", default="")
    p_sm.add_argument("--from", dest="sender", required=True)
    p_sm.add_argument("--subject", default="")
    p_sm.add_argument("--body", required=True)
    p_sm.add_argument("--kind", default="note", choices=list(ledger.VALID_MESSAGE_KINDS))
    p_sm.add_argument("--task", default="")
    p_sm.add_argument("--workspace", default="")
    p_sm.add_argument("--reply-to", type=int, default=None, help="Parent message ID to reply to (inherits recipient, task, workspace, subject).")
    p_sm.add_argument("--set-status", choices=list(ledger.VALID_TASK_STATUSES))
    p_sm.add_argument("--set-ball", choices=list(ledger.valid_ball_with()))

    p_in = described_command("inbox", "Read messages from the selected inbox.")
    p_in.add_argument("--target", required=True)
    p_in.add_argument("--session", default="")
    p_in.add_argument("--task", default="")
    p_in.add_argument("--workspace", default="")
    p_in.add_argument("--include-broadcasts", action="store_true")
    p_in.add_argument("--all", action="store_true")
    ack_grp = p_in.add_mutually_exclusive_group()
    ack_grp.add_argument("--ack", action="store_true", dest="ack_flag", default=None)
    ack_grp.add_argument("--no-ack", action="store_false", dest="ack_flag")

    p_wi = described_command("wait-inbox", "Wait for a matching inbox message or a timeout.")
    p_wi.add_argument("--target", required=True)
    p_wi.add_argument("--session", default="")
    p_wi.add_argument("--task", default="")
    p_wi.add_argument("--workspace", default="")
    p_wi.add_argument("--timeout", type=int, default=1800)
    p_wi.add_argument("--standby", action="store_true", help="Wait up to 4 hours (14400s) for standby replies.")
    p_wi.add_argument("--ack", action="store_true")

    p_ack = sub.add_parser("ack", help="Acknowledge one or more message IDs.")
    p_ack.add_argument("ids", nargs="+", type=int, help="Message ID(s) to acknowledge.")
    p_ack.add_argument("--by", dest="acked_by", default="cli", help="Identifier recorded in acked_by.")

    sub.add_parser("watchers", help="List currently live wait-inbox and dispatcher watcher PIDs.")

    p_st = sub.add_parser("status", help="Show active tasks, grouped unread messages, and live watchers.")
    p_st.add_argument("--json", action="store_true", help="Output JSON.")

    p_bg = sub.add_parser("budget", help="Show unified quota/cooldown telemetry across coding CLIs.")
    p_bg.add_argument(
        "--agent", nargs="*", type=lambda name: name.strip().lower(),
        choices=quota.SUPPORTED_AGENTS, help="Filter to specific agents.",
    )
    p_bg.add_argument("--home", type=Path, default=None, help="Override home directory.")
    p_bg.add_argument("--no-live-cli", action="store_true", help="Skip live CLI probes (e.g. agy usage --json).")
    p_bg.add_argument("--json", action="store_true", help="Output JSON.")

    p_rl = sub.add_parser("report-limit", help="Record or clear a rate-limit cooldown for an agent.")
    p_rl.add_argument("agent", choices=list(quota.SUPPORTED_AGENTS))
    p_rl.add_argument("--reset-in", type=_positive_seconds, default=None, help="Seconds until limit resets.")
    p_rl.add_argument("--resets-at", default=None, help="ISO-8601 or UTC epoch reset timestamp.")
    p_rl.add_argument("--window-left", type=_percentage, default=None, help="Remaining 5h/daily window percent (0-100).")
    p_rl.add_argument("--weekly-left", type=_percentage, default=None, help="Remaining weekly window percent (0-100).")
    p_rl.add_argument("--note", default="", help="Optional context note.")
    p_rl.add_argument("--clear", action="store_true", help="Clear stored quota/cooldown row for this agent.")
    p_rl.add_argument("--json", action="store_true", help="Output JSON.")

    p_rt = sub.add_parser("route", help="Rank eligible coding CLIs using quota-aware routing policies.")
    p_rt.add_argument("--policy", default="most_headroom", choices=list(quota.VALID_ROUTING_POLICIES))
    p_rt.add_argument("--exclude", nargs="*", default=[], help="Agents to exclude from ranking.")
    p_rt.add_argument("--priority", default="", help="Comma-separated agent priority override.")
    p_rt.add_argument("--min-headroom", type=_percentage, default=None, help="Minimum preferred remaining percent.")
    p_rt.add_argument("--home", type=Path, default=None, help="Override home directory.")
    p_rt.add_argument("--no-live-cli", action="store_true", help="Skip live CLI probes.")
    p_rt.add_argument("--fail-if-none", action="store_true", help="Exit with status 1 if no agent is selected.")
    p_rt.add_argument("--json", action="store_true", help="Output JSON.")

    p_wk = sub.add_parser("wake", help="Wake a peer (claude, antigravity, codex, gemini, or auto) with optional failover.")
    p_wk.add_argument("--target", default="antigravity", help="Target role/session ID or 'auto' for quota-aware routing.")
    p_wk.add_argument("--mode", default="auto", choices=list(wake.VALID_WAKE_MODES))
    p_wk.add_argument("--policy", default="most_headroom", choices=list(quota.VALID_ROUTING_POLICIES))
    p_wk.add_argument("--failover", action="store_true", help="Fail over to the next eligible CLI if rate-limited.")
    p_wk.add_argument("--exclude", nargs="*", default=[], help="Agents to exclude when routing/failing over.")
    p_wk.add_argument("--reply-to", default="")
    p_wk.add_argument("--prompt", default="")
    p_wk.add_argument("--blind", action="store_true", help="Do not read prior conclusions from target session.")
    p_wk.add_argument("--model", default="")
    p_wk.add_argument("--workspace", default="")
    p_wk.add_argument("--task", default="")
    p_wk.add_argument("--title", default="")
    p_wk.add_argument("--timeout", type=int, default=300)
    p_wk.add_argument("--background", action="store_true")
    p_wk.add_argument("--dry-run", action="store_true")

    p_dp = sub.add_parser("agy-dispatcher", help="Run in-App ConversationService wake-request dispatcher.")
    p_dp.add_argument("--model", default="flash")
    p_dp.add_argument("--project-id", default="")
    p_dp.add_argument("--timeout", type=int, default=14400)
    p_dp.add_argument("--poll", type=float, default=1.0)
    p_dp.add_argument("--max-per-hour", type=int, default=20)
    p_dp.add_argument("--min-interval", type=float, default=5.0)
    p_dp.add_argument("--once", action="store_true")

    p_a2a_s = sub.add_parser("a2a-serve", help="Run experimental A2A HTTP/JSON-RPC + SSE gateway.")
    p_a2a_s.add_argument("--host", default="127.0.0.1")
    p_a2a_s.add_argument("--port", type=_a2a_port, default=8765)
    p_a2a_s.add_argument("--auth-token", default="", help="Bearer token (or set SESSION_BRIDGE_A2A_TOKEN).")
    p_a2a_s.add_argument("--public-url", default="", help="Advertised public base URL in the Agent Card.")
    p_a2a_s.add_argument("--stream-timeout", type=float, default=300.0)
    p_a2a_s.add_argument("--allow-wake", action="store_true", help="Allow A2A clients to trigger wake_peer.")
    p_a2a_s.add_argument("--allow-push", action="store_true", help="Enable signed doorbell push notification webhooks.")
    p_a2a_s.add_argument("--public-card-details", action="store_true", help="Expose client/watcher counts on unauthenticated Agent Cards.")

    p_a2a_c = sub.add_parser("a2a-card", help="Fetch /.well-known/agent-card.json from an A2A endpoint.")
    p_a2a_c.add_argument("--url", default="http://127.0.0.1:8765")
    p_a2a_c.add_argument("--auth-token", default="")
    p_a2a_c.add_argument("--auth-env", default="", help="Env var name containing bearer token.")

    p_a2a_send = sub.add_parser("a2a-send", help="Send an A2A message/send or message/stream request.")
    p_a2a_send.add_argument("--url", default="http://127.0.0.1:8765")
    p_a2a_send.add_argument("--to", default="antigravity")
    p_a2a_send.add_argument("--text", required=True)
    p_a2a_send.add_argument("--task", default="")
    p_a2a_send.add_argument("--subject", default="")
    p_a2a_send.add_argument("--kind", default="handoff", choices=list(ledger.VALID_MESSAGE_KINDS))
    p_a2a_send.add_argument("--wake", action="store_true")
    p_a2a_send.add_argument("--wake-mode", default="auto", choices=list(wake.VALID_WAKE_MODES))
    p_a2a_send.add_argument("--policy", default="most_headroom", choices=list(quota.VALID_ROUTING_POLICIES))
    p_a2a_send.add_argument("--failover", action="store_true", help="Allow remote wake failover across CLIs.")
    p_a2a_send.add_argument("--blind", action="store_true")
    p_a2a_send.add_argument("--stream", action="store_true", help="Stream SSE events via message/stream.")
    p_a2a_send.add_argument("--doorbell-url", default="", help="Webhook URL for signed task-update doorbell.")
    p_a2a_send.add_argument("--doorbell-token", default="", help="Optional bearer token for the doorbell webhook.")
    p_a2a_send.add_argument("--auth-token", default="")
    p_a2a_send.add_argument("--auth-env", default="", help="Env var name containing bearer token.")
    p_a2a_send.add_argument("--mirror", action="store_true", help="Mirror remote task into local bridge.db.")

    p_a2a_get = sub.add_parser("a2a-get", help="Fetch A2A task status and artifacts via tasks/get.")
    p_a2a_get.add_argument("task_id")
    p_a2a_get.add_argument("--url", default="http://127.0.0.1:8765")
    p_a2a_get.add_argument("--auth-token", default="")
    p_a2a_get.add_argument("--auth-env", default="", help="Env var name containing bearer token.")
    p_a2a_get.add_argument("--mirror", action="store_true", help="Mirror remote status into local bridge.db.")

    p_a2a_can = sub.add_parser("a2a-cancel", help="Cancel an A2A task via tasks/cancel.")
    p_a2a_can.add_argument("task_id")
    p_a2a_can.add_argument("--url", default="http://127.0.0.1:8765")
    p_a2a_can.add_argument("--auth-token", default="")
    p_a2a_can.add_argument("--auth-env", default="", help="Env var name containing bearer token.")
    p_a2a_can.add_argument("--mirror", action="store_true", help="Mirror cancellation into local bridge.db.")

    p_a2a_pair = sub.add_parser("a2a-pair", help="Manage scoped A2A peer pairing tokens.")
    pair_sub = p_a2a_pair.add_subparsers(dest="pair_cmd", required=True)
    p_pair_create = pair_sub.add_parser("create", help="Create a paired peer token.")
    p_pair_create.add_argument("name")
    p_pair_create.add_argument("--allow-wake", action="store_true", help="Allow this peer to trigger wake_peer.")
    p_pair_create.add_argument("--targets", nargs="*", default=None, help="Restrict peer to specific target roles.")
    p_pair_create.add_argument("--doorbell-url", default="", help="Default signed webhook URL for this peer.")
    p_pair_create.add_argument("--doorbell-secret", default="", help="Optional HMAC secret for doorbell webhooks.")
    p_pair_create.add_argument("--json", action="store_true", help="Output JSON.")
    p_pair_list = pair_sub.add_parser("list", help="List paired peers.")
    p_pair_list.add_argument("--all", action="store_true", help="Include revoked peers.")
    p_pair_list.add_argument("--json", action="store_true", help="Output JSON.")
    p_pair_rev = pair_sub.add_parser("revoke", help="Revoke a paired peer by ID or name.")
    p_pair_rev.add_argument("peer")
    p_pair_rev.add_argument("--json", action="store_true", help="Output JSON.")

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    raw_argv = sys.argv[1:] if argv is None else argv
    if raw_argv and raw_argv[0] == "--cli":
        raw_argv = raw_argv[1:]

    parser = build_parser()
    ns = parser.parse_args(raw_argv)

    if ns.cmd == "serve":
        mcp_server.run_mcp_server()
        return 0
    if ns.cmd == "install":
        try:
            res = installer.install(
                home=ns.home,
                clients=ns.clients,
                dry_run=ns.dry_run,
                python_path=ns.python,
            )
        except ValueError as exc:
            parser.error(str(exc))
        if ns.json:
            print(json.dumps(res, indent=2))
        else:
            _print_install_summary(res)
        return 0
    if ns.cmd == "doctor":
        res = installer.doctor(home=ns.home)
        if ns.json:
            print(json.dumps(res, indent=2))
        else:
            _print_doctor_summary(res)
        return 0 if res["storage"]["permissions_ok"] else 1
    if ns.cmd == "uninstall":
        try:
            res = installer.uninstall(
                home=ns.home,
                clients=ns.clients,
                dry_run=ns.dry_run,
                purge_data=ns.purge_data,
            )
        except ValueError as exc:
            parser.error(str(exc))
        if ns.json:
            print(json.dumps(res, indent=2))
        else:
            _print_uninstall_summary(res)
        return 0
    if ns.cmd == "hook":
        return hook.main([ns.mode])

    if ns.cmd == "list-claude":
        print(json.dumps(claude.list_claude_sessions(ns.query, ns.cwd, not ns.all, ns.limit), indent=2))
    elif ns.cmd == "read-claude":
        print(claude.read_claude_session(ns.session, ns.mode, ns.last, ns.tools, ns.max_chars))
    elif ns.cmd == "search-claude":
        print(json.dumps(claude.search_claude_sessions(ns.query, ns.scope, ns.limit), indent=2))
    elif ns.cmd == "list-agy":
        print(json.dumps(antigravity.list_antigravity_sessions(ns.query, ns.workspace, ns.limit, ns.subagents), indent=2))
    elif ns.cmd == "read-agy":
        print(antigravity.read_antigravity_session(ns.session, ns.mode, ns.last, not ns.no_artifacts, ns.max_chars))
    elif ns.cmd == "search-agy":
        print(json.dumps(antigravity.search_antigravity_sessions(ns.query, ns.limit), indent=2))
    elif ns.cmd == "list-codex":
        print(json.dumps(codex.list_codex_sessions(ns.query, ns.cwd, ns.limit), indent=2))
    elif ns.cmd == "read-codex":
        print(codex.read_codex_session(ns.session, ns.mode, ns.last, ns.tools, ns.max_chars))
    elif ns.cmd == "search-codex":
        print(json.dumps(codex.search_codex_sessions(ns.query, ns.scope, ns.limit), indent=2))
    elif ns.cmd == "list-gemini":
        print(json.dumps(gemini.list_gemini_sessions(ns.query, ns.cwd, ns.limit), indent=2))
    elif ns.cmd == "read-gemini":
        print(gemini.read_gemini_session(ns.session, ns.mode, ns.last, ns.tools, ns.max_chars))
    elif ns.cmd == "search-gemini":
        try:
            results = gemini.search_gemini_sessions(ns.query, ns.limit)
        except ValueError as exc:
            parser.error(str(exc))
        print(json.dumps(results, indent=2))
    elif ns.cmd == "ledger-upsert":
        print(
            json.dumps(
                ledger.upsert_task(
                    slug=ns.slug,
                    title=ns.title,
                    status=ns.status,
                    ball_with=ns.ball_with,
                    owner_session=ns.owner_session,
                    worktree=ns.worktree,
                    branch=ns.branch,
                    commit_sha=ns.commit_sha,
                    pr_url=ns.pr_url,
                    summary=ns.summary,
                    next_step=ns.next_step,
                    updated_by=ns.updated_by,
                ),
                indent=2,
            )
        )
    elif ns.cmd == "ledger-list":
        print(json.dumps(ledger.list_tasks(ns.status, ns.ball_with, ns.slug, ns.all), indent=2))
    elif ns.cmd == "send":
        print(
            json.dumps(
                ledger.send_message(
                    recipient=ns.to,
                    sender=ns.sender,
                    subject=ns.subject,
                    body=ns.body,
                    kind=ns.kind,
                    task_slug=ns.task,
                    workspace=ns.workspace,
                    reply_to_id=ns.reply_to,
                    update_task_status=ns.set_status,
                    update_ball_with=ns.set_ball,
                ),
                indent=2,
            )
        )
    elif ns.cmd == "inbox":
        print(
            json.dumps(
                ledger.check_inbox(
                    ns.target,
                    ns.session,
                    ns.task,
                    not ns.all,
                    ns.ack_flag,
                    workspace=ns.workspace,
                    include_broadcasts=True if ns.include_broadcasts else None,
                ),
                indent=2,
            )
        )
    elif ns.cmd == "wait-inbox":
        eff_timeout = 14400 if ns.standby and ns.timeout == 1800 else ns.timeout
        print(
            json.dumps(
                ledger.wait_for_inbox(
                    ns.target,
                    ns.session,
                    ns.task,
                    eff_timeout,
                    ack=ns.ack,
                    workspace=ns.workspace,
                ),
                indent=2,
            )
        )
    elif ns.cmd == "ack":
        print(json.dumps(ledger.ack_messages(ns.ids, acked_by=ns.acked_by), indent=2))
    elif ns.cmd == "watchers":
        print(json.dumps({"watchers": ledger.list_watchers()}, indent=2))
    elif ns.cmd == "status":
        st = ledger.bridge_status()
        if ns.json:
            print(json.dumps(st, indent=2))
        else:
            _print_status_summary(st)
    elif ns.cmd == "budget":
        res = quota.get_agent_budgets(
            agents=ns.agent or None,
            home=ns.home,
            include_live_cli=not ns.no_live_cli,
        )
        if ns.json:
            print(json.dumps(res, indent=2))
        else:
            _print_budget_summary(res)
    elif ns.cmd == "report-limit":
        res = quota.report_agent_limit(
            ns.agent,
            reset_in_seconds=ns.reset_in,
            resets_at=ns.resets_at,
            window_left_pct=ns.window_left,
            weekly_left_pct=ns.weekly_left,
            note=ns.note,
            clear=ns.clear,
        )
        print(json.dumps(res, indent=2))
    elif ns.cmd == "route":
        prio_list = [p.strip() for p in ns.priority.split(",") if p.strip()] if ns.priority else None
        try:
            res = quota.select_best_agent(
                policy=ns.policy,
                exclude=ns.exclude,
                priority_order=prio_list,
                min_headroom_pct=ns.min_headroom,
                home=ns.home,
                include_live_cli=not ns.no_live_cli,
            )
        except ValueError as exc:
            parser.error(str(exc))
        if ns.json:
            print(json.dumps(res, indent=2))
        else:
            _print_route_summary(res)
        if ns.fail_if_none and res["selected"] is None:
            return 1
    elif ns.cmd == "wake":
        res = wake.wake_peer(
            target=ns.target,
            mode=ns.mode,
            reply_to=ns.reply_to,
            prompt=ns.prompt,
            blind=ns.blind,
            model=ns.model,
            workspace=ns.workspace,
            task_slug=ns.task,
            title=ns.title,
            timeout_seconds=ns.timeout,
            dry_run=ns.dry_run,
            background=ns.background,
            routing_policy=ns.policy,
            failover=ns.failover,
            exclude=ns.exclude,
        )
        print(json.dumps(res, indent=2))
    elif ns.cmd == "agy-dispatcher":
        res = dispatcher.run_dispatcher(
            default_model=ns.model,
            project_id=ns.project_id,
            timeout_seconds=ns.timeout,
            poll_interval=ns.poll,
            max_dispatches_per_hour=ns.max_per_hour,
            min_interval_seconds=ns.min_interval,
            once=ns.once,
        )
        print(json.dumps(res, indent=2))
    elif ns.cmd == "a2a-serve":
        a2a.serve_a2a(
            host=ns.host,
            port=ns.port,
            auth_token=ns.auth_token,
            public_url=ns.public_url,
            allow_wake=ns.allow_wake,
            allow_push=ns.allow_push,
            public_card_details=ns.public_card_details,
            stream_timeout=ns.stream_timeout,
        )
    elif ns.cmd == "a2a-card":
        print(
            json.dumps(
                a2a.discover_a2a_agent(
                    ns.url,
                    auth_token=ns.auth_token,
                    auth_env_var=ns.auth_env,
                ),
                indent=2,
            )
        )
    elif ns.cmd == "a2a-send":
        if ns.stream:
            for event in a2a.stream_a2a_message(
                ns.url,
                ns.text,
                task_id=ns.task,
                target=ns.to,
                kind=ns.kind,
                subject=ns.subject,
                wake_peer=ns.wake,
                wake_mode=ns.wake_mode,
                blind=ns.blind,
                routing_policy=ns.policy,
                failover=ns.failover,
                doorbell_url=ns.doorbell_url,
                doorbell_token=ns.doorbell_token,
                auth_token=ns.auth_token,
                auth_env_var=ns.auth_env,
            ):
                print(json.dumps(event))
        elif ns.mirror or ns.auth_env:
            res = a2a.delegate_a2a_task(
                ns.url,
                ns.text,
                task_slug=ns.task,
                target=ns.to,
                kind=ns.kind,
                subject=ns.subject,
                wake_peer=ns.wake,
                wake_mode=ns.wake_mode,
                blind=ns.blind,
                routing_policy=ns.policy,
                failover=ns.failover,
                doorbell_url=ns.doorbell_url,
                doorbell_token=ns.doorbell_token,
                auth_token=ns.auth_token,
                auth_env_var=ns.auth_env,
                mirror_to_ledger=ns.mirror,
            )
            print(json.dumps(res, indent=2))
        else:
            res = a2a.send_a2a_message(
                ns.url,
                ns.text,
                task_id=ns.task,
                target=ns.to,
                kind=ns.kind,
                subject=ns.subject,
                wake_peer=ns.wake,
                wake_mode=ns.wake_mode,
                blind=ns.blind,
                routing_policy=ns.policy,
                failover=ns.failover,
                doorbell_url=ns.doorbell_url,
                doorbell_token=ns.doorbell_token,
                auth_token=ns.auth_token,
            )
            print(json.dumps(res, indent=2))
    elif ns.cmd == "a2a-get":
        if ns.mirror or ns.auth_env:
            res = a2a.poll_a2a_task(
                ns.url,
                ns.task_id,
                auth_token=ns.auth_token,
                auth_env_var=ns.auth_env,
                mirror_to_ledger=ns.mirror,
            )
        else:
            res = a2a.get_a2a_task(ns.url, ns.task_id, auth_token=ns.auth_token)
        print(json.dumps(res, indent=2))
    elif ns.cmd == "a2a-cancel":
        if ns.mirror or ns.auth_env:
            res = a2a.cancel_remote_a2a_task(
                ns.url,
                ns.task_id,
                auth_token=ns.auth_token,
                auth_env_var=ns.auth_env,
                mirror_to_ledger=ns.mirror,
            )
        else:
            res = a2a.cancel_a2a_task(ns.url, ns.task_id, auth_token=ns.auth_token)
        print(json.dumps(res, indent=2))
    elif ns.cmd == "a2a-pair":
        if ns.pair_cmd == "create":
            peer = ledger.create_a2a_peer(
                ns.name,
                allow_wake=ns.allow_wake,
                allowed_targets=ns.targets,
                doorbell_url=ns.doorbell_url,
                doorbell_secret=ns.doorbell_secret,
            )
            print(json.dumps(peer, indent=2))
        elif ns.pair_cmd == "list":
            res = ledger.list_a2a_peers(include_revoked=ns.all)
            if ns.json:
                print(json.dumps(res, indent=2))
            else:
                peers = res["peers"]
                if not peers:
                    print("No paired A2A peers.")
                for p in peers:
                    t_str = ",".join(p["allowed_targets"]) or "any"
                    state = "revoked" if p["revoked_at"] else "active"
                    print(
                        f"- {p['peer_id']} ({p['name']}) [{state}] prefix={p['token_prefix']} "
                        f"allow_wake={p['allow_wake']} targets={t_str}"
                    )
        elif ns.pair_cmd == "revoke":
            res = ledger.revoke_a2a_peer(ns.peer)
            print(json.dumps(res, indent=2))

    return 0
