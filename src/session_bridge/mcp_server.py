"""MCP stdio server (JSON-RPC 2.0) exposing session adapters, ledger, and mailbox tools."""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from typing import Any, BinaryIO, Dict, Optional

from . import __version__, a2a, ledger, quota, wake
from .adapters import antigravity, claude, codex, gemini

TOOLS = [
    {
        "name": "list_claude_sessions",
        "description": (
            "List Claude Code sessions on this machine with live PID status, name, "
            "working directory (including git worktrees), status, session_id, and transcript size."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Optional substring filter on name, cwd, status, or ID."},
                "cwd_filter": {"type": "string", "description": "Optional substring filter on working directory."},
                "active_only": {"type": "boolean", "description": "If true (default), only live sessions.", "default": True},
                "limit": {"type": "integer", "description": "Maximum sessions to return (default 25).", "default": 25},
            },
        },
    },
    {
        "name": "read_claude_session",
        "description": (
            "Read a Claude Code session transcript cleanly (stripping API request blobs and "
            "system-reminder noise). Supports lookup by session_id, PID, or title substring."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session": {"type": "string", "description": "Claude session ID (or prefix), PID, or title/cwd substring."},
                "mode": {
                    "type": "string",
                    "enum": ["handoff", "recent", "full", "files"],
                    "description": "handoff (initial goal + edited files + latest turns), recent, full, or files.",
                    "default": "handoff",
                },
                "last_n_turns": {"type": "integer", "description": "Number of latest turns to include (default 8).", "default": 8},
                "include_tool_details": {"type": "boolean", "description": "Include truncated tool arguments (default false).", "default": False},
                "max_chars": {"type": "integer", "description": "Maximum output size in characters (default 28000).", "default": 28000},
            },
            "required": ["session"],
        },
    },
    {
        "name": "search_claude_sessions",
        "description": "Search across Claude Code active transcripts, prompt history (~/.claude/history.jsonl), or recent closed transcripts.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Case-insensitive search text."},
                "scope": {
                    "type": "string",
                    "enum": ["active", "history", "recent_transcripts"],
                    "description": "Where to search (default 'active').",
                    "default": "active",
                },
                "limit": {"type": "integer", "description": "Max hits to return (default 15).", "default": 15},
            },
            "required": ["query"],
        },
    },
    {
        "name": "list_antigravity_sessions",
        "description": (
            "List Antigravity (CLI, App, IDE) conversations with conversation_id, title, "
            "workspaces, status, updated timestamp, and artifact paths."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Optional substring filter on title, preview, workspace, or ID."},
                "workspace_filter": {"type": "string", "description": "Optional substring filter on workspace path."},
                "limit": {"type": "integer", "description": "Maximum sessions to return (default 20).", "default": 20},
                "include_subagents": {"type": "boolean", "description": "Include child subagent conversations (default false).", "default": False},
            },
        },
    },
    {
        "name": "read_antigravity_session",
        "description": (
            "Read an Antigravity conversation transcript and its artifacts cleanly. "
            "Supports lookup by conversation_id (or prefix) or title substring."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session": {"type": "string", "description": "Antigravity conversation ID (or prefix) or title substring."},
                "mode": {
                    "type": "string",
                    "enum": ["handoff", "recent", "full", "artifacts"],
                    "description": "handoff (initial goal + artifacts + latest turns), recent, full, or artifacts.",
                    "default": "handoff",
                },
                "last_n_turns": {"type": "integer", "description": "Number of latest turns to include (default 10).", "default": 10},
                "include_artifacts": {"type": "boolean", "description": "Include markdown artifacts in handoff mode (default true).", "default": True},
                "max_chars": {"type": "integer", "description": "Maximum output size in characters (default 28000).", "default": 28000},
            },
            "required": ["session"],
        },
    },
    {
        "name": "search_antigravity_sessions",
        "description": "Search across Antigravity conversation titles and transcripts.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Case-insensitive search text."},
                "limit": {"type": "integer", "description": "Max hits to return (default 15).", "default": 15},
            },
            "required": ["query"],
        },
    },
    {
        "name": "list_codex_sessions",
        "description": (
            "List OpenAI Codex CLI sessions from ~/.codex/sessions with session_id, title, "
            "working directory, model, git branch, and updated timestamp."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Optional substring filter on title, cwd, model, or ID."},
                "cwd_filter": {"type": "string", "description": "Optional substring filter on working directory."},
                "limit": {"type": "integer", "description": "Maximum sessions to return (default 25).", "default": 25},
            },
        },
    },
    {
        "name": "read_codex_session",
        "description": (
            "Read a Codex CLI session transcript cleanly (stripping environment_context and "
            "encrypted reasoning payloads). Supports lookup by session_id (or prefix) or title/cwd substring."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session": {"type": "string", "description": "Codex session ID (or prefix) or title/cwd substring."},
                "mode": {
                    "type": "string",
                    "enum": ["handoff", "recent", "full", "files"],
                    "description": "handoff, recent, full, or files.",
                    "default": "handoff",
                },
                "last_n_turns": {"type": "integer", "description": "Number of latest turns to include (default 8).", "default": 8},
                "include_tool_details": {"type": "boolean", "description": "Include truncated tool arguments (default false).", "default": False},
                "max_chars": {"type": "integer", "description": "Maximum output size in characters (default 28000).", "default": 28000},
            },
            "required": ["session"],
        },
    },
    {
        "name": "search_codex_sessions",
        "description": "Search across Codex CLI session transcripts or prompt history (~/.codex/history.jsonl).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Case-insensitive search text."},
                "scope": {
                    "type": "string",
                    "enum": ["transcripts", "history"],
                    "description": "Where to search (default 'transcripts').",
                    "default": "transcripts",
                },
                "limit": {"type": "integer", "description": "Max hits to return (default 15).", "default": 15},
            },
            "required": ["query"],
        },
    },
    {
        "name": "list_gemini_sessions",
        "description": (
            "List Gemini CLI sessions from ~/.gemini/tmp/*/chats with session_id, title, "
            "resolved project working directory, model, and updated timestamp."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Optional substring filter on title, cwd, model, or ID."},
                "cwd_filter": {"type": "string", "description": "Optional substring filter on working directory."},
                "limit": {"type": "integer", "description": "Maximum sessions to return (default 25).", "default": 25},
            },
        },
    },
    {
        "name": "read_gemini_session",
        "description": (
            "Read a Gemini CLI session transcript cleanly (supporting both .json and .jsonl formats). "
            "Supports lookup by session_id (or prefix) or title/cwd substring."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session": {"type": "string", "description": "Gemini CLI session ID (or prefix) or title/cwd substring."},
                "mode": {
                    "type": "string",
                    "enum": ["handoff", "recent", "full", "files"],
                    "description": "handoff, recent, full, or files.",
                    "default": "handoff",
                },
                "last_n_turns": {"type": "integer", "description": "Number of latest turns to include (default 8).", "default": 8},
                "include_tool_details": {"type": "boolean", "description": "Include truncated tool arguments (default false).", "default": False},
                "max_chars": {"type": "integer", "description": "Maximum output size in characters (default 28000).", "default": 28000},
            },
            "required": ["session"],
        },
    },
    {
        "name": "search_gemini_sessions",
        "description": "Search across Gemini CLI session titles and transcripts.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Case-insensitive search text."},
                "limit": {"type": "integer", "description": "Max hits to return (default 15).", "default": 15},
            },
            "required": ["query"],
        },
    },
    {
        "name": "ledger_upsert_task",
        "description": (
            "Create or update a task on the shared cross-agent ledger "
            "(~/.local/share/session-bridge/bridge.db & LEDGER.md). Tracks status, who has the ball "
            "('claude', 'antigravity', 'codex', 'gemini', 'user', 'none'), worktree ownership, branch, commit SHA, and next step."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Short unique task identifier (e.g. 'auth-refactor')."},
                "title": {"type": "string", "description": "Human-readable task title."},
                "status": {"type": "string", "enum": list(ledger.VALID_TASK_STATUSES), "description": "Task lifecycle state."},
                "ball_with": {
                    "type": "string",
                    "enum": list(ledger.VALID_BALL_WITH),
                    "description": "Who owns the next action ('claude', 'antigravity', 'codex', 'gemini', 'user', 'none').",
                },
                "owner_session": {"type": "string", "description": "Session/conversation ID currently holding the worktree."},
                "worktree": {"type": "string", "description": "Absolute path to the git worktree (warns on active collision)."},
                "branch": {"type": "string", "description": "Git branch name."},
                "commit_sha": {"type": "string", "description": "Latest commit SHA."},
                "pr_url": {"type": "string", "description": "Optional pull request URL."},
                "summary": {"type": "string", "description": "Concise summary of current state / what was done."},
                "next_step": {"type": "string", "description": "Concrete next step for whoever has the ball."},
                "updated_by": {"type": "string", "description": "Agent + session ID making this update."},
            },
            "required": ["slug"],
        },
    },
    {
        "name": "ledger_list_tasks",
        "description": "List tasks on the shared cross-agent ledger, optionally filtered by status or ball_with.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "description": "Optional status filter."},
                "ball_with": {"type": "string", "description": "Optional filter ('claude', 'antigravity', 'codex', 'gemini', 'user', 'none')."},
                "slug": {"type": "string", "description": "Optional exact task slug."},
                "include_done": {"type": "boolean", "description": "Include completed tasks (default false).", "default": False},
            },
        },
    },
    {
        "name": "bridge_send_message",
        "description": (
            "Send a structured message (handoff, review_request, review_verdict, question, note) "
            "between coding agents via the shared mailbox. Can atomically flip a linked ledger task's "
            "status and ball_with in the same call. Sending does NOT wake the recipient: the result's "
            "`delivery` field is 'live_wakeup' only when an active `wait-inbox` watcher for that recipient "
            "is running right now; otherwise it is 'queued_for_next_turn' and includes `target_surface`, "
            "`dispatcher_pids`, and valid `wake_options`. Report that honestly to the user."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "recipient": {"type": "string", "description": "Targeted role+session (e.g. 'claude:<id>'), session ID, or role ('claude', 'antigravity', 'codex', 'gemini'). Auto-inherited from parent sender when reply_to_id is set."},
                "sender": {"type": "string", "description": "Sender identifier, e.g. 'claude:c5d0ca70' or 'antigravity:d3f8cbbc'."},
                "subject": {"type": "string", "description": "Short one-line summary (auto-prefixed 'Re: ...' from parent when omitted with reply_to_id)."},
                "body": {"type": "string", "description": "Full markdown body (findings, commit/worktree info, verdict, next steps)."},
                "kind": {"type": "string", "enum": list(ledger.VALID_MESSAGE_KINDS), "default": "note"},
                "task_slug": {"type": "string", "description": "Optional linked ledger task slug (inherited from parent when reply_to_id is set; inherits worktree scope if workspace omitted)."},
                "workspace": {"type": "string", "description": "Optional repo/worktree path (canonicalized to git root; inherited from parent when reply_to_id is set)."},
                "reply_to_id": {"type": "integer", "description": "Optional parent message ID to reply to; auto-inherits recipient, task_slug, workspace, and 'Re:' subject when omitted."},
                "update_task_status": {"type": "string", "enum": list(ledger.VALID_TASK_STATUSES), "description": "Optional: update linked task status."},
                "update_ball_with": {"type": "string", "enum": list(ledger.VALID_BALL_WITH), "description": "Optional: update linked task ball_with."},
            },
            "required": ["sender", "body"],
        },
    },
    {
        "name": "bridge_check_inbox",
        "description": (
            "Check the shared mailbox for messages addressed to an agent role ('claude', 'antigravity', "
            "'codex', 'gemini') or a specific session ID. Only auto-acknowledges direct or scoped "
            "(session_id/workspace/task_slug) reads unless ack=true is passed explicitly."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "Agent role or session ID."},
                "session_id": {"type": "string", "description": "Optional current session/conversation ID to match direct messages."},
                "task_slug": {"type": "string", "description": "Optional filter by task slug."},
                "workspace": {"type": "string", "description": "Optional current repo/worktree path (canonicalized to git root) to match same-repo messages."},
                "include_broadcasts": {"type": "boolean", "description": "Include unscoped role-wide broadcasts (defaults true for unscoped checks, false for scoped checks)."},
                "unread_only": {"type": "boolean", "description": "Only return unacknowledged messages (default true).", "default": True},
                "ack": {"type": "boolean", "description": "Mark returned messages acknowledged (defaults to auto-ack only for direct/scoped reads)."},
                "limit": {"type": "integer", "description": "Max messages to return (default 20).", "default": 20},
            },
            "required": ["target"],
        },
    },
    {
        "name": "bridge_ack_messages",
        "description": "Explicitly acknowledge message IDs when bridge_check_inbox was called with ack=false.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ids": {"type": "array", "items": {"type": "integer"}, "description": "Message IDs to acknowledge."},
                "acked_by": {"type": "string", "description": "Agent/session acknowledging the messages."},
            },
            "required": ["ids"],
        },
    },
    {
        "name": "bridge_wake_peer",
        "description": (
            "Wake a coding CLI peer ('claude', 'antigravity', 'codex', 'gemini', or 'auto' for quota-aware routing) "
            "safely according to its surface: 'resume' for CLI/idle sessions, 'dispatch' when an in-App "
            "agy-dispatcher is running (Antigravity only), or 'spawn' for a fresh headless turn (supports blind=true "
            "and automatic rate-limit failover across eligible CLIs)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "Peer role/ID/prefix ('antigravity[:id]', 'claude[:id]', 'codex[:id]', 'gemini[:id]'), session ID, or 'auto'.", "default": "antigravity"},
                "mode": {
                    "type": "string",
                    "enum": list(wake.VALID_WAKE_MODES),
                    "description": "auto (default), resume (CLI/idle session), spawn (fresh headless turn), or dispatch (in-App agy-dispatcher).",
                    "default": "auto",
                },
                "routing_policy": {
                    "type": "string",
                    "enum": list(quota.VALID_ROUTING_POLICIES),
                    "description": "Routing policy for target='auto' or failover ('most_headroom', 'burn_expiring', 'priority').",
                    "default": "most_headroom",
                },
                "failover": {"type": "boolean", "description": "If true, automatically fail over to the next eligible CLI when the peer is rate-limited or cannot start.", "default": False},
                "exclude": {"type": "array", "items": {"type": "string"}, "description": "Optional agent names to exclude from auto-routing/failover."},
                "reply_to": {"type": "string", "description": "Where the peer sends its reply. Pass your own '<role>:<session-id>' so it comes back to this session; otherwise it goes to any session of your role, or a guessed role.", "default": ""},
                "prompt": {"type": "string", "description": "Optional explicit focus prompt."},
                "blind": {"type": "boolean", "description": "If true, instruct responder NOT to read prior conclusions from target session.", "default": False},
                "model": {"type": "string", "description": "Optional model override."},
                "workspace": {"type": "string", "description": "Optional workspace path to pass via --add-dir / -C / --include-directories (and cwd)."},
                "task_slug": {"type": "string", "description": "Optional linked ledger task slug."},
                "title": {"type": "string", "description": "Optional title when dispatching a new App conversation."},
                "timeout_seconds": {"type": "integer", "description": "Execution timeout in seconds (default 300).", "default": 300},
                "background": {"type": "boolean", "description": "Run headless spawn/resume in background and return PID immediately.", "default": False},
                "dry_run": {"type": "boolean", "description": "Return resolved mode and command without executing.", "default": False},
            },
        },
    },
    {
        "name": "bridge_get_budgets",
        "description": (
            "Read unified quota/rate-limit telemetry across Claude Code, Antigravity, Codex CLI, and Gemini CLI, "
            "merged with any reported cooldowns stored in bridge.db."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "agents": {"type": "array", "items": {"type": "string"}, "description": "Optional subset of agents to inspect."},
                "include_live_cli": {"type": "boolean", "description": "Run live CLI usage probes such as `agy usage --json` (default true).", "default": True},
                "model": {"type": "string", "description": "Optional model name to select matching Antigravity quota group.", "default": ""},
            },
        },
    },
    {
        "name": "bridge_report_limit",
        "description": (
            "Record a hit rate limit, cooldown reset time, or remaining quota percentage for an agent in bridge.db "
            "(or clear a stored cooldown with clear=true) so all peers route around it immediately."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent": {"type": "string", "enum": list(quota.SUPPORTED_AGENTS), "description": "Agent name."},
                "reset_in_seconds": {"type": "number", "description": "Optional seconds until quota resets."},
                "resets_at": {"type": "string", "description": "Optional ISO-8601 or UTC epoch reset timestamp."},
                "error_text": {"type": "string", "description": "Optional raw limit/429 message to parse reset time from.", "default": ""},
                "window_left_pct": {"type": "number", "description": "Optional remaining 5h/daily quota percent (0-100)."},
                "weekly_left_pct": {"type": "number", "description": "Optional remaining weekly quota percent (0-100)."},
                "note": {"type": "string", "description": "Optional human-readable note.", "default": ""},
                "clear": {"type": "boolean", "description": "Clear stored quota/cooldown row for this agent.", "default": False},
            },
            "required": ["agent"],
        },
    },
    {
        "name": "bridge_route_task",
        "description": (
            "Rank eligible installed coding CLIs under a routing policy ('most_headroom', 'burn_expiring', "
            "or 'priority') using current quota telemetry and stored cooldowns."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "policy": {"type": "string", "enum": list(quota.VALID_ROUTING_POLICIES), "default": "most_headroom"},
                "exclude": {"type": "array", "items": {"type": "string"}, "description": "Optional agent names to exclude."},
                "candidates": {"type": "array", "items": {"type": "string"}, "description": "Optional candidate subset."},
                "priority_order": {"type": "array", "items": {"type": "string"}, "description": "Optional explicit priority order."},
                "min_headroom_pct": {"type": "number", "description": "Optional minimum preferred remaining percent."},
                "include_live_cli": {"type": "boolean", "description": "Run live CLI usage probes (default true).", "default": True},
            },
        },
    },
    {
        "name": "a2a_discover",
        "description": (
            "Discover an external Agent2Agent (A2A) endpoint by fetching its /.well-known/agent-card.json "
            "and returning its skills, streaming support, push support, and auth requirements."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Base HTTP(S) URL of the remote A2A agent (e.g. 'http://127.0.0.1:8765')."},
                "auth_env_var": {"type": "string", "description": "Optional environment variable name containing bearer token to reveal authenticated card metadata."},
                "timeout_seconds": {"type": "number", "description": "HTTP timeout in seconds (default 10).", "default": 10},
            },
            "required": ["url"],
        },
    },
    {
        "name": "a2a_send_task",
        "description": (
            "Delegate a task to an external A2A agent via JSON-RPC message/send and mirror its status into "
            "local bridge.db / LEDGER.md. Pass auth_env_var (env var name) for bearer auth so secrets never enter transcripts."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Base HTTP(S) URL of the remote A2A agent."},
                "text": {"type": "string", "description": "Task prompt / instruction text."},
                "task_slug": {"type": "string", "description": "Optional task ID / local ledger slug."},
                "target": {"type": "string", "description": "Optional target role if remote is a session-bridge gateway.", "default": "antigravity"},
                "sender": {"type": "string", "description": "Sender identifier.", "default": "a2a-client"},
                "subject": {"type": "string", "description": "Optional short task title/subject."},
                "kind": {"type": "string", "enum": list(ledger.VALID_MESSAGE_KINDS), "default": "handoff"},
                "wake_peer": {"type": "boolean", "description": "Request wake on remote session-bridge A2A gateway.", "default": False},
                "wake_mode": {"type": "string", "enum": list(wake.VALID_WAKE_MODES), "default": "auto"},
                "routing_policy": {"type": "string", "enum": list(quota.VALID_ROUTING_POLICIES), "default": "most_headroom"},
                "failover": {"type": "boolean", "description": "Allow remote wake failover across CLIs when rate-limited.", "default": False},
                "blind": {"type": "boolean", "description": "Request blind mode when waking a remote peer.", "default": False},
                "doorbell_url": {"type": "string", "description": "Optional webhook URL for signed task-update doorbell notification."},
                "auth_env_var": {"type": "string", "description": "Optional environment variable name containing bearer token."},
                "mirror_to_ledger": {"type": "boolean", "description": "Mirror remote task status into local bridge.db (default true).", "default": True},
                "timeout_seconds": {"type": "number", "description": "HTTP timeout in seconds (default 30).", "default": 30},
            },
            "required": ["url", "text"],
        },
    },
    {
        "name": "a2a_get_task",
        "description": (
            "Poll an external A2A agent's task status and artifacts via JSON-RPC tasks/get, "
            "updating the mirrored task in local bridge.db / LEDGER.md."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Base HTTP(S) URL of the remote A2A agent."},
                "task_id": {"type": "string", "description": "Remote A2A task ID."},
                "task_slug": {"type": "string", "description": "Optional local ledger slug if different from task_id."},
                "sender": {"type": "string", "description": "Caller identifier for ledger updates.", "default": "a2a-client"},
                "auth_env_var": {"type": "string", "description": "Optional environment variable name containing bearer token."},
                "mirror_to_ledger": {"type": "boolean", "description": "Mirror remote status into local bridge.db (default true).", "default": True},
                "timeout_seconds": {"type": "number", "description": "HTTP timeout in seconds (default 10).", "default": 10},
            },
            "required": ["url", "task_id"],
        },
    },
    {
        "name": "a2a_cancel_task",
        "description": (
            "Cancel a task on an external A2A agent via JSON-RPC tasks/cancel and optionally mirror "
            "the canceled state into local bridge.db / LEDGER.md."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Base HTTP(S) URL of the remote A2A agent."},
                "task_id": {"type": "string", "description": "Remote A2A task ID."},
                "task_slug": {"type": "string", "description": "Optional local ledger slug if different from task_id."},
                "sender": {"type": "string", "description": "Caller identifier for ledger updates.", "default": "a2a-client"},
                "auth_env_var": {"type": "string", "description": "Optional environment variable name containing bearer token."},
                "mirror_to_ledger": {"type": "boolean", "description": "Mirror canceled status into local bridge.db (default true).", "default": True},
                "timeout_seconds": {"type": "number", "description": "HTTP timeout in seconds (default 10).", "default": 10},
            },
            "required": ["url", "task_id"],
        },
    },
]


def dispatch_tool(
    name: str,
    args: Dict[str, Any],
    *,
    home: Optional[Path] = None,
    data_dir: Optional[Path] = None,
) -> str:
    if name == "list_claude_sessions":
        res = claude.list_claude_sessions(
            query=args.get("query", ""),
            cwd_filter=args.get("cwd_filter", ""),
            active_only=bool(args.get("active_only", True)),
            limit=int(args.get("limit", 25)),
            home=home,
        )
        return json.dumps(res, indent=2, ensure_ascii=False)
    if name == "read_claude_session":
        return claude.read_claude_session(
            session=str(args["session"]),
            mode=str(args.get("mode", "handoff")),
            last_n_turns=int(args.get("last_n_turns", 8)),
            include_tool_details=bool(args.get("include_tool_details", False)),
            max_chars=int(args.get("max_chars", 28000)),
            home=home,
        )
    if name == "search_claude_sessions":
        res = claude.search_claude_sessions(
            query=str(args["query"]),
            scope=str(args.get("scope", "active")),
            limit=int(args.get("limit", 15)),
            home=home,
        )
        return json.dumps(res, indent=2, ensure_ascii=False)

    if name == "list_antigravity_sessions":
        res = antigravity.list_antigravity_sessions(
            query=args.get("query", ""),
            workspace_filter=args.get("workspace_filter", ""),
            limit=int(args.get("limit", 20)),
            include_subagents=bool(args.get("include_subagents", False)),
            home=home,
        )
        return json.dumps(res, indent=2, ensure_ascii=False)
    if name == "read_antigravity_session":
        return antigravity.read_antigravity_session(
            session=str(args["session"]),
            mode=str(args.get("mode", "handoff")),
            last_n_turns=int(args.get("last_n_turns", 10)),
            include_artifacts=bool(args.get("include_artifacts", True)),
            max_chars=int(args.get("max_chars", 28000)),
            home=home,
        )
    if name == "search_antigravity_sessions":
        res = antigravity.search_antigravity_sessions(
            query=str(args["query"]),
            limit=int(args.get("limit", 15)),
            home=home,
        )
        return json.dumps(res, indent=2, ensure_ascii=False)

    if name == "list_codex_sessions":
        res = codex.list_codex_sessions(
            query=args.get("query", ""),
            cwd_filter=args.get("cwd_filter", ""),
            limit=int(args.get("limit", 25)),
            home=home,
        )
        return json.dumps(res, indent=2, ensure_ascii=False)
    if name == "read_codex_session":
        return codex.read_codex_session(
            session=str(args["session"]),
            mode=str(args.get("mode", "handoff")),
            last_n_turns=int(args.get("last_n_turns", 8)),
            include_tool_details=bool(args.get("include_tool_details", False)),
            max_chars=int(args.get("max_chars", 28000)),
            home=home,
        )
    if name == "search_codex_sessions":
        res = codex.search_codex_sessions(
            query=str(args["query"]),
            scope=str(args.get("scope", "transcripts")),
            limit=int(args.get("limit", 15)),
            home=home,
        )
        return json.dumps(res, indent=2, ensure_ascii=False)

    if name == "list_gemini_sessions":
        res = gemini.list_gemini_sessions(
            query=args.get("query", ""),
            cwd_filter=args.get("cwd_filter", ""),
            limit=int(args.get("limit", 25)),
            home=home,
        )
        return json.dumps(res, indent=2, ensure_ascii=False)
    if name == "read_gemini_session":
        return gemini.read_gemini_session(
            session=str(args["session"]),
            mode=str(args.get("mode", "handoff")),
            last_n_turns=int(args.get("last_n_turns", 8)),
            include_tool_details=bool(args.get("include_tool_details", False)),
            max_chars=int(args.get("max_chars", 28000)),
            home=home,
        )
    if name == "search_gemini_sessions":
        res = gemini.search_gemini_sessions(
            query=str(args["query"]),
            limit=int(args.get("limit", 15)),
            home=home,
        )
        return json.dumps(res, indent=2, ensure_ascii=False)

    if name == "ledger_upsert_task":
        res = ledger.upsert_task(
            slug=str(args["slug"]),
            title=args.get("title"),
            status=args.get("status"),
            ball_with=args.get("ball_with"),
            owner_session=args.get("owner_session"),
            worktree=args.get("worktree"),
            branch=args.get("branch"),
            commit_sha=args.get("commit_sha"),
            pr_url=args.get("pr_url"),
            summary=args.get("summary"),
            next_step=args.get("next_step"),
            updated_by=str(args.get("updated_by", "")),
            data_dir=data_dir,
        )
        return json.dumps(res, indent=2, ensure_ascii=False)
    if name == "ledger_list_tasks":
        res = ledger.list_tasks(
            status=str(args.get("status", "")),
            ball_with=str(args.get("ball_with", "")),
            slug=str(args.get("slug", "")),
            include_done=bool(args.get("include_done", False)),
            data_dir=data_dir,
        )
        return json.dumps(res, indent=2, ensure_ascii=False)
    if name == "bridge_send_message":
        raw_reply_to = args.get("reply_to_id")
        res = ledger.send_message(
            recipient=str(args.get("recipient") or ""),
            sender=str(args["sender"]),
            subject=str(args.get("subject") or ""),
            body=str(args["body"]),
            kind=str(args.get("kind", "note")),
            task_slug=str(args.get("task_slug", "")),
            workspace=str(args.get("workspace", "")),
            reply_to_id=int(raw_reply_to) if raw_reply_to is not None else None,
            update_task_status=args.get("update_task_status"),
            update_ball_with=args.get("update_ball_with"),
            data_dir=data_dir,
            home=home,
        )
        return json.dumps(res, indent=2, ensure_ascii=False)
    if name == "bridge_check_inbox":
        raw_ack = args.get("ack")
        raw_bcast = args.get("include_broadcasts")
        res = ledger.check_inbox(
            target=str(args["target"]),
            session_id=str(args.get("session_id", "")),
            task_slug=str(args.get("task_slug", "")),
            unread_only=bool(args.get("unread_only", True)),
            ack=None if raw_ack is None else bool(raw_ack),
            limit=int(args.get("limit", 20)),
            workspace=str(args.get("workspace", "")),
            include_broadcasts=None if raw_bcast is None else bool(raw_bcast),
            data_dir=data_dir,
        )
        return json.dumps(res, indent=2, ensure_ascii=False)
    if name == "bridge_ack_messages":
        res = ledger.ack_messages(
            ids=list(args.get("ids") or []),
            acked_by=str(args.get("acked_by", "")),
            data_dir=data_dir,
        )
        return json.dumps(res, indent=2, ensure_ascii=False)
    if name == "bridge_wake_peer":
        res = wake.wake_peer(
            target=str(args.get("target", "antigravity")),
            mode=str(args.get("mode", "auto")),
            reply_to=str(args.get("reply_to", "")),
            caller=wake.detect_caller(role_only=True),
            prompt=str(args.get("prompt", "")),
            blind=bool(args.get("blind", False)),
            model=str(args.get("model", "")),
            workspace=str(args.get("workspace", "")),
            task_slug=str(args.get("task_slug", "")),
            title=str(args.get("title", "")),
            timeout_seconds=int(args.get("timeout_seconds", 300)),
            dry_run=bool(args.get("dry_run", False)),
            background=bool(args.get("background", False)),
            routing_policy=str(args.get("routing_policy", "most_headroom")),
            failover=bool(args.get("failover", False)),
            exclude=list(args.get("exclude") or []),
            home=home,
            data_dir=data_dir,
        )
        return json.dumps(res, indent=2, ensure_ascii=False)
    if name == "bridge_get_budgets":
        res = quota.get_agent_budgets(
            agents=list(args["agents"]) if args.get("agents") else None,
            home=home,
            data_dir=data_dir,
            include_live_cli=bool(args.get("include_live_cli", True)),
            model=str(args.get("model", "")),
        )
        return json.dumps(res, indent=2, ensure_ascii=False)
    if name == "bridge_report_limit":
        raw_reset_in = args.get("reset_in_seconds")
        raw_win = args.get("window_left_pct")
        raw_week = args.get("weekly_left_pct")
        res = quota.report_agent_limit(
            agent=str(args["agent"]),
            reset_in_seconds=float(raw_reset_in) if raw_reset_in is not None else None,
            resets_at=str(args["resets_at"]) if args.get("resets_at") is not None else None,
            error_text=str(args.get("error_text", "")),
            window_left_pct=float(raw_win) if raw_win is not None else None,
            weekly_left_pct=float(raw_week) if raw_week is not None else None,
            note=str(args.get("note", "")),
            clear=bool(args.get("clear", False)),
            data_dir=data_dir,
        )
        return json.dumps(res, indent=2, ensure_ascii=False)
    if name == "bridge_route_task":
        raw_min = args.get("min_headroom_pct")
        res = quota.select_best_agent(
            policy=str(args.get("policy", "most_headroom")),
            exclude=list(args.get("exclude") or []),
            candidates=list(args["candidates"]) if args.get("candidates") else None,
            priority_order=list(args["priority_order"]) if args.get("priority_order") else None,
            min_headroom_pct=float(raw_min) if raw_min is not None else None,
            include_live_cli=bool(args.get("include_live_cli", True)),
            home=home,
            data_dir=data_dir,
        )
        return json.dumps(res, indent=2, ensure_ascii=False)
    if name == "a2a_discover":
        res = a2a.discover_a2a_agent(
            str(args["url"]),
            auth_env_var=str(args.get("auth_env_var", "")),
            timeout=float(args.get("timeout_seconds", 10.0)),
        )
        return json.dumps(res, indent=2, ensure_ascii=False)
    if name == "a2a_send_task":
        res = a2a.delegate_a2a_task(
            str(args["url"]),
            str(args["text"]),
            task_slug=str(args.get("task_slug", "")),
            target=str(args.get("target", "antigravity")),
            sender=str(args.get("sender", "a2a-client")),
            kind=str(args.get("kind", "handoff")),
            subject=str(args.get("subject", "")),
            wake_peer=bool(args.get("wake_peer", False)),
            wake_mode=str(args.get("wake_mode", "auto")),
            blind=bool(args.get("blind", False)),
            routing_policy=str(args.get("routing_policy", "most_headroom")),
            failover=bool(args.get("failover", False)),
            doorbell_url=str(args.get("doorbell_url", "")),
            auth_env_var=str(args.get("auth_env_var", "")),
            mirror_to_ledger=bool(args.get("mirror_to_ledger", True)),
            timeout=float(args.get("timeout_seconds", 30.0)),
            data_dir=data_dir,
        )
        return json.dumps(res, indent=2, ensure_ascii=False)
    if name == "a2a_get_task":
        res = a2a.poll_a2a_task(
            str(args["url"]),
            str(args["task_id"]),
            task_slug=str(args.get("task_slug", "")),
            sender=str(args.get("sender", "a2a-client")),
            auth_env_var=str(args.get("auth_env_var", "")),
            mirror_to_ledger=bool(args.get("mirror_to_ledger", True)),
            timeout=float(args.get("timeout_seconds", 10.0)),
            data_dir=data_dir,
        )
        return json.dumps(res, indent=2, ensure_ascii=False)
    if name == "a2a_cancel_task":
        res = a2a.cancel_remote_a2a_task(
            str(args["url"]),
            str(args["task_id"]),
            task_slug=str(args.get("task_slug", "")),
            sender=str(args.get("sender", "a2a-client")),
            auth_env_var=str(args.get("auth_env_var", "")),
            mirror_to_ledger=bool(args.get("mirror_to_ledger", True)),
            timeout=float(args.get("timeout_seconds", 10.0)),
            data_dir=data_dir,
        )
        return json.dumps(res, indent=2, ensure_ascii=False)
    raise ValueError(f"Unknown tool: {name}")


def _tools_for_list() -> List[Dict[str, Any]]:
    ball_choices = list(ledger.valid_ball_with())
    tools = copy.deepcopy(TOOLS)
    for t in tools:
        props = (t.get("inputSchema") or {}).get("properties") or {}
        if "ball_with" in props:
            props["ball_with"]["enum"] = ball_choices
        if "update_ball_with" in props:
            props["update_ball_with"]["enum"] = ball_choices
    return tools


def _write_mcp_message(stdout: BinaryIO, msg: Dict[str, Any], use_content_length: bool = False) -> None:
    payload = json.dumps(msg, ensure_ascii=False).encode("utf-8")
    if use_content_length:
        header = f"Content-Length: {len(payload)}\r\n\r\n".encode("ascii")
        stdout.write(header + payload)
    else:
        stdout.write(payload + b"\n")
    stdout.flush()


def run_mcp_server(
    stdin: Optional[BinaryIO] = None,
    stdout: Optional[BinaryIO] = None,
    *,
    home: Optional[Path] = None,
    data_dir: Optional[Path] = None,
) -> None:
    in_stream = stdin if stdin is not None else sys.stdin.buffer
    out_stream = stdout if stdout is not None else sys.stdout.buffer
    use_cl = False

    while True:
        raw_line = in_stream.readline()
        if not raw_line:
            break
        line = raw_line.strip()
        if not line:
            continue

        if line.lower().startswith(b"content-length:"):
            use_cl = True
            length = int(line.split(b":", 1)[1].strip())
            while True:
                h = in_stream.readline()
                if not h or h in (b"\r\n", b"\n"):
                    break
            body = in_stream.read(length)
            try:
                req = json.loads(body.decode("utf-8"))
            except Exception:
                continue
        else:
            try:
                req = json.loads(line.decode("utf-8"))
            except Exception:
                continue

        req_id = req.get("id")
        method = req.get("method", "")
        params = req.get("params") or {}

        if req_id is None:
            continue

        try:
            if method == "initialize":
                proto = params.get("protocolVersion") or "2025-03-26"
                result = {
                    "protocolVersion": proto,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "session-bridge", "version": __version__},
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": _tools_for_list()}
            elif method == "tools/call":
                tname = params.get("name", "")
                targs = params.get("arguments") or {}
                try:
                    text = dispatch_tool(tname, targs, home=home, data_dir=data_dir)
                    result = {"content": [{"type": "text", "text": text}], "isError": False}
                except Exception as exc:
                    result = {"content": [{"type": "text", "text": f"Error: {exc}"}], "isError": True}
            elif method == "resources/list":
                result = {"resources": []}
            elif method == "prompts/list":
                result = {"prompts": []}
            else:
                _write_mcp_message(
                    out_stream,
                    {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}},
                    use_content_length=use_cl,
                )
                continue

            _write_mcp_message(out_stream, {"jsonrpc": "2.0", "id": req_id, "result": result}, use_content_length=use_cl)
        except Exception as exc:
            _write_mcp_message(
                out_stream,
                {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": str(exc)}},
                use_content_length=use_cl,
            )


def main() -> int:
    run_mcp_server()
    return 0
