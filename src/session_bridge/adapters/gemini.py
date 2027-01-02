"""Read-only adapter for Gemini CLI sessions (`~/.gemini/tmp/*/chats`)."""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .. import paths
from . import format_turns, iso_from_mtime, summarize_tool_call, truncate

SESSION_CTX_RE = re.compile(r"<session_context>.*?</session_context>\s*", re.DOTALL)


def _strip_gemini_context(text: str) -> str:
    return SESSION_CTX_RE.sub("", text).strip()


def _extract_gemini_content(content: Any) -> str:
    if isinstance(content, str):
        return _strip_gemini_context(content)
    if isinstance(content, list):
        parts: List[str] = []
        for item in content:
            if isinstance(item, str):
                cleaned = _strip_gemini_context(item)
                if cleaned:
                    parts.append(cleaned)
            elif isinstance(item, dict) and item.get("text"):
                cleaned = _strip_gemini_context(str(item["text"]))
                if cleaned:
                    parts.append(cleaned)
        return "\n".join(parts)
    return ""


def _load_project_map(roots: Dict[str, Path]) -> Dict[str, str]:
    """Map project directory slug/name back to workspace path from `~/.gemini/projects.json`."""
    pfile = paths.resolve_confined_path(roots["projects_file"], [roots["base_dir"]], must_be_file=True)
    if pfile is None:
        return {}
    try:
        data = json.loads(pfile.read_text(encoding="utf-8"))
    except Exception:
        return {}
    projects = data.get("projects")
    if not isinstance(projects, dict):
        return {}
    return {str(name): str(path) for path, name in projects.items()}


def _resolve_project_cwd(project_dir: Path, tmp_dir: Path, project_map: Dict[str, str]) -> str:
    root_file = paths.resolve_confined_path(project_dir / ".project_root", [tmp_dir], must_be_file=True)
    if root_file is not None:
        try:
            text = root_file.read_text(encoding="utf-8", errors="replace").strip()
            if text:
                return text
        except Exception:
            pass
    if project_dir.name in project_map:
        return project_map[project_dir.name]
    return project_dir.name


def _load_raw_gemini_session(path: Path) -> Dict[str, Any]:
    """Load both legacy single-JSON and newer JSONL (with ``$set`` patch lines) formats."""
    if path.suffix.lower() == ".json":
        try:
            data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(data, dict):
                return data
        except Exception:
            return {}
        return {}

    meta: Dict[str, Any] = {}
    messages: List[Dict[str, Any]] = []
    msg_index: Dict[str, int] = {}

    def _upsert_msg(m: Dict[str, Any]) -> None:
        mid = str(m.get("id") or "")
        if mid and mid in msg_index:
            messages[msg_index[mid]] = m
        else:
            if mid:
                msg_index[mid] = len(messages)
            messages.append(m)

    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if not isinstance(obj, dict):
                    continue
                if "sessionId" in obj and "messages" not in obj and "$set" not in obj:
                    meta.update(obj)
                elif "$set" in obj and isinstance(obj["$set"], dict):
                    patch = obj["$set"]
                    for k, v in patch.items():
                        if k == "messages" and isinstance(v, list):
                            for m in v:
                                if isinstance(m, dict):
                                    _upsert_msg(m)
                        else:
                            meta[k] = v
                elif "messages" in obj and isinstance(obj["messages"], list):
                    for k, v in obj.items():
                        if k != "messages":
                            meta[k] = v
                    for m in obj["messages"]:
                        if isinstance(m, dict):
                            _upsert_msg(m)
                elif obj.get("type") and obj.get("id"):
                    _upsert_msg(obj)
    except Exception:
        return {}

    meta["messages"] = messages
    return meta


def _parse_gemini_session_file(path: Path, include_tool_details: bool = False) -> Dict[str, Any]:
    raw = _load_raw_gemini_session(path)
    session_id = str(raw.get("sessionId") or path.stem)
    start_time = str(raw.get("startTime") or "")
    last_updated = str(raw.get("lastUpdated") or "")
    turns: List[Dict[str, Any]] = []
    files_edited: List[str] = []
    commands: List[str] = []
    model = ""
    first_prompt = ""

    for msg in raw.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        mtype = msg.get("type")
        ts = str(msg.get("timestamp") or "")
        if mtype == "user":
            txt = _extract_gemini_content(msg.get("content"))
            if txt:
                if not first_prompt:
                    first_prompt = txt.splitlines()[0][:120]
                turns.append({
                    "role": "user",
                    "timestamp": ts,
                    "text": txt,
                    "tools": [],
                })
        elif mtype == "gemini":
            if msg.get("model"):
                model = str(msg["model"])
            txt = _extract_gemini_content(msg.get("content"))
            tools: List[str] = []
            for tc in msg.get("toolCalls") or []:
                if not isinstance(tc, dict):
                    continue
                tname = str(tc.get("name") or "tool")
                targs = tc.get("args") or {}
                summary = summarize_tool_call(tname, targs)
                if include_tool_details and isinstance(targs, dict):
                    summary = f"{summary} {truncate(json.dumps(targs, ensure_ascii=False), 240)}"
                tools.append(summary)
                if isinstance(targs, dict):
                    fp = targs.get("file_path") or targs.get("path")
                    if tname in ("write_file", "replace", "edit_file", "write_to_file") and fp:
                        if str(fp) not in files_edited:
                            files_edited.append(str(fp))
                    elif tname in ("run_shell_command", "shell") and targs.get("command"):
                        commands.append(str(targs["command"]).strip().splitlines()[0][:120])
            if txt or tools:
                turns.append({
                    "role": "assistant",
                    "timestamp": ts,
                    "text": txt,
                    "tools": tools,
                })

    return {
        "session_id": session_id,
        "start_time": start_time,
        "last_updated": last_updated,
        "model": model,
        "title": first_prompt or "(untitled)",
        "files_edited": files_edited,
        "recent_commands": commands[-15:],
        "turns": turns,
    }


def list_gemini_sessions(
    query: str = "",
    cwd_filter: str = "",
    limit: int = 25,
    home: Optional[Path] = None,
) -> Dict[str, Any]:
    if limit < 1:
        raise ValueError("limit must be >= 1")
    roots = paths.gemini_roots(home)
    tmp_dir = roots["tmp_dir"]
    if not tmp_dir.is_dir():
        return {"total_matched": 0, "sessions": []}

    project_map = _load_project_map(roots)
    candidates: List[Tuple[float, Path, str]] = []

    for proj_dir in tmp_dir.iterdir():
        confined_proj = paths.resolve_confined_path(proj_dir, [tmp_dir], must_be_dir=True)
        if confined_proj is None:
            continue
        chats_dir = paths.resolve_confined_path(confined_proj / "chats", [tmp_dir], must_be_dir=True)
        if chats_dir is None:
            continue
        cwd = _resolve_project_cwd(confined_proj, tmp_dir, project_map)
        for p in chats_dir.iterdir():
            if p.suffix.lower() not in (".json", ".jsonl"):
                continue
            confined_p = paths.resolve_confined_path(p, [tmp_dir], must_be_file=True)
            if confined_p is None:
                continue
            try:
                candidates.append((confined_p.stat().st_mtime, confined_p, cwd))
            except OSError:
                continue

    candidates.sort(key=lambda x: x[0], reverse=True)
    by_sid: Dict[str, Dict[str, Any]] = {}
    for mtime, p, cwd in candidates[: max(limit * 3, 60)]:
        parsed = _parse_gemini_session_file(p)
        sid = parsed["session_id"]
        if sid in by_sid:
            continue
        by_sid[sid] = {
            "session_id": sid,
            "title": parsed["title"],
            "cwd": cwd,
            "model": parsed["model"],
            "turn_count": len(parsed["turns"]),
            "updated_ts": mtime,
            "updated_at": iso_from_mtime(mtime),
            "transcript_path": str(p),
            "transcript_kb": round(p.stat().st_size / 1024, 1),
        }

    q = query.strip().lower()
    cf = cwd_filter.strip().lower()
    filtered = []
    for s in by_sid.values():
        if cf and cf not in s["cwd"].lower():
            continue
        if q:
            hay = " ".join([
                s["session_id"],
                s["title"],
                s["cwd"],
                s["model"],
            ]).lower()
            if q not in hay:
                continue
        filtered.append(s)

    filtered.sort(key=lambda s: s["updated_ts"], reverse=True)
    return {
        "total_matched": len(filtered),
        "sessions": filtered[:limit],
    }


def _resolve_gemini_session(
    selector: str,
    home: Optional[Path] = None,
) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    sel = selector.strip().lower()
    if not sel:
        return None, []
    all_sessions = list_gemini_sessions(limit=200, home=home)["sessions"]

    exact = [
        s for s in all_sessions
        if s["session_id"].lower() == sel
        or (len(sel) >= 6 and s["session_id"].lower().startswith(sel))
    ]
    if len(exact) == 1:
        return exact[0], []

    matches = [
        s for s in all_sessions
        if sel in s["title"].lower() or sel in s["cwd"].lower()
    ]
    if len(matches) == 1:
        return matches[0], []
    if len(matches) > 1:
        return None, matches[:10]
    return None, []


def read_gemini_session(
    session: str,
    mode: str = "handoff",
    last_n_turns: int = 8,
    include_tool_details: bool = False,
    max_chars: int = 28000,
    home: Optional[Path] = None,
) -> str:
    roots = paths.gemini_roots(home)
    meta, ambiguous = _resolve_gemini_session(session, home=home)
    if meta is None:
        if ambiguous:
            lines = [f"Multiple Gemini CLI sessions matched '{session}'. Specify a session_id:"]
            for s in ambiguous:
                lines.append(f"- {s['session_id']} | {s['title']} | {s['cwd']} | {s['updated_at']}")
            return "\n".join(lines)
        return f"No Gemini CLI session found matching '{session}'. Use list_gemini_sessions to see available sessions."

    tpath_str = meta.get("transcript_path") or ""
    confined_tpath = (
        paths.resolve_confined_path(Path(tpath_str), [roots["tmp_dir"]], must_be_file=True)
        if tpath_str
        else None
    )
    if confined_tpath is None:
        return json.dumps({"warning": "No confined Gemini CLI transcript found.", "session": meta}, indent=2)

    parsed = _parse_gemini_session_file(confined_tpath, include_tool_details=include_tool_details)
    turns = parsed["turns"]

    header_lines = [
        f"# Gemini CLI Session: {meta['title']}",
        f"- **Session ID:** `{meta['session_id']}`",
        f"- **Working Directory (cwd):** `{meta['cwd']}`",
    ]
    if parsed["model"]:
        header_lines.append(f"- **Model:** `{parsed['model']}`")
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


def search_gemini_sessions(
    query: str,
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
    roots = paths.gemini_roots(home)

    for s in list_gemini_sessions(limit=100, home=home)["sessions"]:
        if len(hits) >= limit:
            break
        if q_low in s["title"].lower() or q_low in s["cwd"].lower():
            hits.append({
                "session_id": s["session_id"],
                "title": s["title"],
                "cwd": s["cwd"],
                "updated_at": s["updated_at"],
                "match_in": "metadata",
                "snippet": s["title"],
            })
            continue
        tpath_str = s.get("transcript_path")
        if not tpath_str:
            continue
        confined_tpath = paths.resolve_confined_path(
            Path(tpath_str), [roots["tmp_dir"]], must_be_file=True
        )
        if confined_tpath is None:
            continue
        parsed = _parse_gemini_session_file(confined_tpath)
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
                    "updated_at": s["updated_at"],
                    "match_in": tr["role"],
                    "snippet": txt[start:end],
                })
                break

    return {"query": q, "hits": hits}


def resolve_gemini_target(
    session_ref: str,
    *,
    home: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    """Resolve a Gemini CLI session ID or >=6-char prefix to session metadata."""
    needle = (session_ref or "").strip().lower()
    if len(needle) < 6:
        return None
    sessions = list_gemini_sessions(limit=200, home=home).get("sessions") or []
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


UNTRUSTED_FOLDER_EXIT_CODE = 55
TRUST_HELP = (
    "Open `gemini` in that folder once and choose to trust it, or set "
    "GEMINI_CLI_TRUST_WORKSPACE=true if you trust its contents."
)


def _comparable_path(raw: str) -> str:
    path = os.path.realpath(os.path.expanduser(raw))
    return path.lower() if sys.platform in ("win32", "darwin") else path


def folder_trust_warning(folder: str, *, home: Optional[Path] = None) -> Optional[str]:
    """Warn when headless Gemini CLI would probably refuse to start in ``folder``.

    Mirrors Gemini's own lookup (environment, settings.json, trustedFolders.json).
    Advisory only: unreadable files give no warning, and an IDE can override it.
    """
    env_trust = os.environ.get("GEMINI_CLI_TRUST_WORKSPACE", "").strip()
    if env_trust == "true":
        return None
    warning = f"Gemini CLI does not appear to trust `{folder}`, so it may refuse to start. {TRUST_HELP}"
    if env_trust == "false":
        return warning

    roots = paths.gemini_roots(home)
    trust_file = Path(
        os.environ.get("GEMINI_CLI_TRUSTED_FOLDERS_PATH", "").strip() or roots["base_dir"] / "trustedFolders.json"
    )
    try:
        settings = json.loads(roots["settings_file"].read_text(encoding="utf-8")) if roots["settings_file"].is_file() else {}
        rules = json.loads(trust_file.read_text(encoding="utf-8")) if trust_file.is_file() else {}
        if settings.get("security", {}).get("folderTrust", {}).get("enabled", True) is False:
            return None
        rule_items = list(rules.items())
    except (OSError, ValueError, AttributeError):
        return None

    target = _comparable_path(folder)
    best_len, best_level = -1, ""
    for raw_path, level in rule_items:
        root = _comparable_path(os.path.dirname(raw_path) if level == "TRUST_PARENT" else raw_path)
        inside = target == root or target.startswith(root.rstrip(os.sep) + os.sep)
        if inside and len(raw_path) > best_len:
            best_len, best_level = len(raw_path), str(level)
    return None if best_level in ("TRUST_FOLDER", "TRUST_PARENT") else warning
