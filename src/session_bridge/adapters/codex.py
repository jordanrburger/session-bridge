"""Read-only adapter for OpenAI Codex CLI sessions (`~/.codex`)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .. import paths
from . import (
    format_turns,
    iso_from_ms,
    iso_from_mtime,
    summarize_tool_call,
    truncate,
)

ENV_CTX_RE = re.compile(r"<environment_context>.*?</environment_context>\s*", re.DOTALL)
INSTRUCTIONS_RE = re.compile(r"<INSTRUCTIONS>.*?</INSTRUCTIONS>\s*", re.DOTALL)
ROLLOUT_UUID_RE = re.compile(
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$",
    re.IGNORECASE,
)


def _strip_codex_boilerplate(text: str) -> str:
    cleaned = ENV_CTX_RE.sub("", text)
    cleaned = INSTRUCTIONS_RE.sub("", cleaned)
    return cleaned.strip()


def _extract_message_text(content: Any) -> str:
    if isinstance(content, str):
        return _strip_codex_boilerplate(content)
    if isinstance(content, list):
        parts: List[str] = []
        for item in content:
            if not isinstance(item, dict):
                continue
            if item.get("type") in ("input_text", "output_text", "text"):
                txt = _strip_codex_boilerplate(str(item.get("text") or ""))
                if txt:
                    parts.append(txt)
        return "\n".join(parts)
    return ""


def _session_id_from_filename(path: Path) -> str:
    m = ROLLOUT_UUID_RE.search(path.stem)
    return m.group(1) if m else path.stem


def _quick_codex_meta(path: Path) -> Dict[str, Any]:
    session_id = _session_id_from_filename(path)
    cwd = ""
    model = ""
    cli_version = ""
    provider = ""
    git_branch = ""
    first_prompt = ""

    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for idx, line in enumerate(f):
                if idx > 100 and cwd and first_prompt and model:
                    break
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                etype = obj.get("type")
                payload = obj.get("payload") or {}
                if not isinstance(payload, dict):
                    continue
                if etype == "session_meta":
                    session_id = str(payload.get("id") or session_id)
                    cwd = str(payload.get("cwd") or cwd)
                    cli_version = str(payload.get("cli_version") or cli_version)
                    provider = str(payload.get("model_provider") or provider)
                    git_info = payload.get("git")
                    if isinstance(git_info, dict) and git_info.get("branch"):
                        git_branch = str(git_info["branch"])
                elif etype == "turn_context":
                    if not cwd and payload.get("cwd"):
                        cwd = str(payload["cwd"])
                    if not model and payload.get("model"):
                        model = str(payload["model"])
                elif etype == "event_msg" and payload.get("type") == "user_message" and not first_prompt:
                    msg = _strip_codex_boilerplate(str(payload.get("message") or ""))
                    if msg:
                        first_prompt = msg.splitlines()[0][:120]
                elif etype == "response_item" and payload.get("type") == "message" and payload.get("role") == "user" and not first_prompt:
                    txt = _extract_message_text(payload.get("content"))
                    if txt:
                        first_prompt = txt.splitlines()[0][:120]
    except Exception:
        pass

    return {
        "session_id": session_id,
        "title": first_prompt or "(untitled)",
        "cwd": cwd,
        "model": model,
        "cli_version": cli_version,
        "model_provider": provider,
        "git_branch": git_branch,
    }


def _build_codex_session(path: Path, mtime: float) -> Dict[str, Any]:
    meta = _quick_codex_meta(path)
    return {
        "session_id": meta["session_id"],
        "title": meta["title"],
        "cwd": meta["cwd"],
        "model": meta["model"],
        "cli_version": meta["cli_version"],
        "model_provider": meta["model_provider"],
        "git_branch": meta["git_branch"],
        "updated_ts": mtime,
        "updated_at": iso_from_mtime(mtime),
        "transcript_path": str(path),
        "transcript_kb": round(path.stat().st_size / 1024, 1),
    }


def list_codex_sessions(
    query: str = "",
    cwd_filter: str = "",
    limit: int = 25,
    home: Optional[Path] = None,
) -> Dict[str, Any]:
    if limit < 1:
        raise ValueError("limit must be >= 1")
    roots = paths.codex_roots(home)
    sessions_dir = roots["sessions_dir"]
    if not sessions_dir.is_dir():
        return {"total_matched": 0, "sessions": []}

    candidates: List[Tuple[float, Path]] = []
    for p in sessions_dir.rglob("*.jsonl"):
        confined_p = paths.resolve_confined_path(p, [sessions_dir], must_be_file=True)
        if confined_p is None:
            continue
        try:
            candidates.append((confined_p.stat().st_mtime, confined_p))
        except OSError:
            continue

    candidates.sort(key=lambda x: x[0], reverse=True)
    results: List[Dict[str, Any]] = [
        _build_codex_session(p, mtime)
        for mtime, p in candidates[: max(limit * 3, 60)]
    ]

    q = query.strip().lower()
    cf = cwd_filter.strip().lower()
    filtered = []
    for s in results:
        if cf and cf not in s["cwd"].lower():
            continue
        if q:
            hay = " ".join([
                s["session_id"],
                s["title"],
                s["cwd"],
                s["model"],
                s["git_branch"],
            ]).lower()
            if q not in hay:
                continue
        filtered.append(s)

    return {
        "total_matched": len(filtered),
        "sessions": filtered[:limit],
    }


def _resolve_codex_session(
    selector: str,
    home: Optional[Path] = None,
) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    sel = selector.strip().lower()
    if not sel:
        return None, []
    all_sessions = list_codex_sessions(limit=200, home=home)["sessions"]

    exact = [
        s for s in all_sessions
        if s["session_id"].lower() == sel
        or (len(sel) >= 6 and s["session_id"].lower().startswith(sel))
    ]
    if len(exact) == 1:
        return exact[0], []

    if not exact:
        sessions_dir = paths.codex_roots(home)["sessions_dir"]
        if sessions_dir.is_dir():
            matched: List[Tuple[float, Path]] = []
            for p in sessions_dir.rglob("*.jsonl"):
                confined_p = paths.resolve_confined_path(p, [sessions_dir], must_be_file=True)
                if confined_p is None:
                    continue
                sid_from_name = _session_id_from_filename(confined_p).lower()
                is_match = sid_from_name == sel or (len(sel) >= 6 and sid_from_name.startswith(sel))
                if not is_match and not ROLLOUT_UUID_RE.search(confined_p.stem):
                    meta_sid = _quick_codex_meta(confined_p)["session_id"].lower()
                    is_match = meta_sid == sel or (len(sel) >= 6 and meta_sid.startswith(sel))
                if is_match:
                    try:
                        matched.append((confined_p.stat().st_mtime, confined_p))
                    except OSError:
                        continue
            if len(matched) == 1:
                mtime, match_path = matched[0]
                return _build_codex_session(match_path, mtime), []

    matches = [
        s for s in all_sessions
        if sel in s["title"].lower() or sel in s["cwd"].lower()
    ]
    if len(matches) == 1:
        return matches[0], []
    if len(matches) > 1:
        return None, matches[:10]
    return None, []


def _parse_codex_transcript(path: Path, include_tool_details: bool = False) -> Dict[str, Any]:
    turns: List[Dict[str, Any]] = []
    pending_tools: List[str] = []
    files_edited: List[str] = []
    commands: List[str] = []
    cwd = ""
    model = ""
    git_branch = ""
    cli_version = ""

    def _append_turn(role: str, ts: str, text: str, tools: Optional[List[str]] = None) -> None:
        nonlocal pending_tools
        if turns and turns[-1]["role"] == role and turns[-1]["text"] == text and not tools and not pending_tools:
            return
        attached_tools = list(tools or [])
        if role == "assistant" and pending_tools:
            attached_tools = pending_tools + attached_tools
            pending_tools = []
        turns.append({
            "role": role,
            "timestamp": ts,
            "text": text,
            "tools": attached_tools,
        })

    with path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                obj = json.loads(line)
            except Exception:
                continue
            etype = obj.get("type")
            ts = obj.get("timestamp", "")
            payload = obj.get("payload") or {}
            if not isinstance(payload, dict):
                continue

            if etype == "session_meta":
                cwd = str(payload.get("cwd") or cwd)
                cli_version = str(payload.get("cli_version") or cli_version)
                git_info = payload.get("git")
                if isinstance(git_info, dict) and git_info.get("branch"):
                    git_branch = str(git_info["branch"])
                continue

            if etype == "turn_context":
                if payload.get("cwd"):
                    cwd = str(payload["cwd"])
                if payload.get("model"):
                    model = str(payload["model"])
                continue

            if etype == "event_msg":
                ptype = payload.get("type")
                if ptype == "user_message":
                    txt = _strip_codex_boilerplate(str(payload.get("message") or ""))
                    if txt:
                        _append_turn("user", ts, txt)
                elif ptype == "agent_message":
                    txt = str(payload.get("message") or "").strip()
                    if txt:
                        _append_turn("assistant", ts, txt)
                continue

            if etype == "response_item":
                ptype = payload.get("type")
                if ptype == "message":
                    role = payload.get("role")
                    if role in ("user", "assistant"):
                        txt = _extract_message_text(payload.get("content"))
                        if txt:
                            _append_turn(role, ts, txt)
                elif ptype in ("function_call", "custom_tool_call"):
                    tname = str(payload.get("name") or "tool")
                    raw_args = payload.get("arguments") or payload.get("input") or {}
                    if isinstance(raw_args, str):
                        try:
                            parsed_args = json.loads(raw_args)
                        except Exception:
                            parsed_args = {"raw": raw_args}
                    elif isinstance(raw_args, dict):
                        parsed_args = raw_args
                    else:
                        parsed_args = {}

                    summary = summarize_tool_call(tname, parsed_args)
                    if include_tool_details:
                        summary = f"{summary} {truncate(json.dumps(parsed_args, ensure_ascii=False), 240)}"
                    pending_tools.append(summary)

                    fp = parsed_args.get("file_path") or parsed_args.get("path")
                    if tname in ("apply_patch", "write_file", "edit_file") and fp:
                        if str(fp) not in files_edited:
                            files_edited.append(str(fp))
                    elif tname in ("shell", "shell_command", "exec_command"):
                        cmd = parsed_args.get("command") or parsed_args.get("cmd")
                        if isinstance(cmd, list):
                            cmd_str = " ".join(str(x) for x in cmd)
                        else:
                            cmd_str = str(cmd or "")
                        if cmd_str.strip():
                            commands.append(cmd_str.strip().splitlines()[0][:120])

    if pending_tools:
        turns.append({
            "role": "assistant",
            "timestamp": "",
            "text": "",
            "tools": pending_tools,
        })

    return {
        "cwd": cwd,
        "model": model,
        "git_branch": git_branch,
        "cli_version": cli_version,
        "files_edited": files_edited,
        "recent_commands": commands[-15:],
        "turns": turns,
    }


def read_codex_session(
    session: str,
    mode: str = "handoff",
    last_n_turns: int = 8,
    include_tool_details: bool = False,
    max_chars: int = 28000,
    home: Optional[Path] = None,
) -> str:
    roots = paths.codex_roots(home)
    meta, ambiguous = _resolve_codex_session(session, home=home)
    if meta is None:
        if ambiguous:
            lines = [f"Multiple Codex sessions matched '{session}'. Specify a session_id:"]
            for s in ambiguous:
                lines.append(f"- {s['session_id']} | {s['title']} | {s['cwd']} | {s['updated_at']}")
            return "\n".join(lines)
        return f"No Codex CLI session found matching '{session}'. Use list_codex_sessions to see available sessions."

    tpath_str = meta.get("transcript_path") or ""
    confined_tpath = (
        paths.resolve_confined_path(Path(tpath_str), [roots["sessions_dir"]], must_be_file=True)
        if tpath_str
        else None
    )
    if confined_tpath is None:
        return json.dumps({"warning": "No confined Codex transcript found.", "session": meta}, indent=2)

    parsed = _parse_codex_transcript(confined_tpath, include_tool_details=include_tool_details)
    turns = parsed["turns"]
    cwd = meta.get("cwd") or parsed["cwd"]
    model = meta.get("model") or parsed["model"]
    branch = meta.get("git_branch") or parsed["git_branch"]

    header_lines = [
        f"# Codex CLI Session: {meta['title']}",
        f"- **Session ID:** `{meta['session_id']}`",
        f"- **Working Directory (cwd):** `{cwd}`",
    ]
    if model:
        header_lines.append(f"- **Model:** `{model}`")
    if branch:
        header_lines.append(f"- **Git Branch:** `{branch}`")
    header_lines.append(
        f"- **Updated:** {meta.get('updated_at', '')} | **Transcript:** `{confined_tpath}` ({meta.get('transcript_kb', 0)} KB, {len(turns)} parsed turns)"
    )
    if parsed["files_edited"]:
        header_lines.append(f"- **Files Edited/Written ({len(parsed['files_edited'])}):**")
        for fp in parsed["files_edited"][:25]:
            header_lines.append(f"  - `{fp}`")

    header = "\n".join(header_lines)
    budget = max(4000, max_chars - len(header) - 200)

    if mode == "files":
        sections = [header]
        if parsed["recent_commands"]:
            sections.append("## Recent Commands\n" + "\n".join(f"- `{c}`" for c in parsed["recent_commands"]))
        return "\n\n".join(sections)

    if mode == "full":
        body = format_turns(turns, max_chars=budget, per_turn_cap=4000)
        return f"{header}\n\n## Transcript (Full, {len(turns)} turns)\n\n{body}"

    if mode == "recent":
        recent = turns[-last_n_turns:] if last_n_turns > 0 else turns
        body = format_turns(recent, max_chars=budget, per_turn_cap=4000)
        return f"{header}\n\n## Recent Turns (last {len(recent)} of {len(turns)})\n\n{body}"

    sections = [header]
    first_user = next((tr for tr in turns if tr["role"] == "user" and tr.get("text")), None)
    recent_slice = turns[-last_n_turns:] if last_n_turns > 0 else turns
    if first_user and first_user not in recent_slice:
        sections.append("## Initial Prompt / Goal\n\n" + truncate(first_user["text"], min(4500, budget // 3)))
        budget -= min(4500, budget // 3)
    if parsed["recent_commands"]:
        sections.append("## Recent Commands\n" + "\n".join(f"- `{c}`" for c in parsed["recent_commands"][-8:]))
    sections.append(
        f"## Latest Activity (last {len(recent_slice)} of {len(turns)} turns)\n\n"
        + format_turns(recent_slice, max_chars=budget, per_turn_cap=3500)
    )
    return "\n\n".join(sections)


def search_codex_sessions(
    query: str,
    scope: str = "transcripts",
    limit: int = 15,
    home: Optional[Path] = None,
) -> Dict[str, Any]:
    if limit < 1:
        raise ValueError("limit must be >= 1")
    q = query.strip()
    if not q:
        return {"error": "query must be non-empty"}
    q_low = q.lower()
    hits: List[Dict[str, Any]] = []
    roots = paths.codex_roots(home)

    if scope == "history":
        hfile = paths.resolve_confined_path(roots["history_file"], [roots["base_dir"]], must_be_file=True)
        if hfile is not None:
            try:
                lines = hfile.read_text(encoding="utf-8", errors="replace").splitlines()
                for line in reversed(lines):
                    if q_low not in line.lower():
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    text = str(obj.get("text") or "")
                    if q_low in text.lower():
                        hits.append({
                            "session_id": obj.get("session_id", ""),
                            "timestamp": iso_from_ms(obj.get("ts")),
                            "snippet": truncate(text, 240),
                        })
                        if len(hits) >= limit:
                            break
            except Exception as exc:
                return {"error": str(exc)}
        return {"scope": scope, "query": q, "hits": hits}

    sessions = list_codex_sessions(limit=50, home=home)["sessions"]
    for s in sessions:
        if len(hits) >= limit:
            break
        if q_low in s["title"].lower() or q_low in s["cwd"].lower():
            hits.append({
                "session_id": s["session_id"],
                "title": s["title"],
                "cwd": s["cwd"],
                "match_in": "metadata",
                "snippet": s["title"],
            })
            continue
        tpath_str = s.get("transcript_path")
        if not tpath_str:
            continue
        confined_tpath = paths.resolve_confined_path(
            Path(tpath_str), [roots["sessions_dir"]], must_be_file=True
        )
        if confined_tpath is None:
            continue
        parsed = _parse_codex_transcript(confined_tpath)
        for tr in parsed["turns"]:
            txt = tr.get("text") or ""
            idx = txt.lower().find(q_low)
            if idx >= 0:
                start = max(0, idx - 80)
                end = min(len(txt), idx + len(q) + 120)
                hits.append({
                    "session_id": s["session_id"],
                    "title": s["title"],
                    "cwd": s["cwd"],
                    "match_in": tr["role"],
                    "snippet": txt[start:end],
                })
                break

    return {"scope": scope, "query": q, "hits": hits}


def resolve_codex_target(
    session_ref: str,
    *,
    home: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    """Resolve a Codex session ID or >=6-char prefix to session metadata."""
    needle = (session_ref or "").strip().lower()
    if len(needle) < 6:
        return None
    sessions = list_codex_sessions(limit=200, home=home).get("sessions") or []
    exact = None
    prefix_match = None
    for s in sessions:
        sid = str(s.get("session_id") or "").lower()
        if not sid:
            continue
        if sid == needle:
            exact = s
            break
        if prefix_match is None and sid.startswith(needle):
            prefix_match = s
    return exact or prefix_match
