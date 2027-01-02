"""Read-only adapter for Claude Code sessions (`~/.claude`)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .. import paths
from . import (
    format_turns,
    iso_from_ms,
    iso_from_mtime,
    normalize_filter_text,
    pid_alive,
    summarize_tool_call,
    truncate,
)

# Fast line-level type filter for huge Claude Code JSONL transcripts.
# Skips massive api-request-blob / attachment / file-history lines before json.loads().
CLAUDE_RELEVANT_TYPES = (
    '"type":"user"',
    '"type": "user"',
    '"type":"assistant"',
    '"type": "assistant"',
    '"type":"custom-title"',
    '"type": "custom-title"',
    '"type":"pr-link"',
    '"type": "pr-link"',
    '"type":"summary"',
    '"type": "summary"',
)

SYSTEM_REMINDER_RE = re.compile(r"<system-reminder>.*?</system-reminder>\s*", re.DOTALL)
SIDE_NOTES_RE = re.compile(r"(/[^\s\"']+side-session-notes/[^\s\"']+)")


def _encode_claude_cwd(cwd: str) -> str:
    return re.sub(r"[^A-Za-z0-9-]", "-", cwd)


def _strip_system_reminders(text: str) -> Tuple[str, List[str]]:
    notes_paths = SIDE_NOTES_RE.findall(text)
    cleaned = SYSTEM_REMINDER_RE.sub("", text).strip()
    return cleaned, notes_paths


def _allowed_roots(roots: Dict[str, Path]) -> List[Path]:
    return [
        roots["sessions_dir"],
        roots["projects_dir"],
        roots["history_file"],
        roots["side_notes_dir"],
    ]


def _find_claude_transcript(
    roots: Dict[str, Path],
    session_id: str,
    cwd: str = "",
) -> Optional[Path]:
    projects_dir = roots["projects_dir"]
    if not projects_dir.is_dir() or not session_id:
        return None
    if cwd:
        candidate = projects_dir / _encode_claude_cwd(cwd) / f"{session_id}.jsonl"
        confined = paths.resolve_confined_path(candidate, [projects_dir], must_be_file=True)
        if confined is not None:
            return confined
    for match in projects_dir.glob("*/*.jsonl"):
        if match.stem == session_id:
            confined = paths.resolve_confined_path(match, [projects_dir], must_be_file=True)
            if confined is not None:
                return confined
    return None


def _load_live_claude_sessions(roots: Dict[str, Path]) -> List[Dict[str, Any]]:
    sessions: List[Dict[str, Any]] = []
    sessions_dir = roots["sessions_dir"]
    side_notes_root = roots["side_notes_dir"]
    if not sessions_dir.is_dir():
        return sessions

    for p in sessions_dir.glob("*.json"):
        confined_p = paths.resolve_confined_path(p, [sessions_dir], must_be_file=True)
        if confined_p is None:
            continue
        try:
            data = json.loads(confined_p.read_text(encoding="utf-8"))
        except Exception:
            continue
        pid = data.get("pid")
        live = pid_alive(pid)
        sid = str(data.get("sessionId") or "")
        cwd = str(data.get("cwd") or "")
        tpath = _find_claude_transcript(roots, sid, cwd) if sid else None
        host_sid = str(data.get("hostSessionId") or "")
        side_notes = None
        if host_sid:
            cand = side_notes_root / host_sid
            confined_notes = paths.resolve_confined_path(cand, [side_notes_root], must_be_dir=True)
            if confined_notes is not None:
                side_notes = str(confined_notes)
        updated_ms = data.get("updatedAt") or data.get("statusUpdatedAt") or data.get("startedAt") or 0
        sessions.append({
            "session_id": sid,
            "pid": pid,
            "live": live,
            "name": data.get("name") or "(untitled)",
            "status": data.get("status") or ("unknown" if live else "exited"),
            "waiting_for": data.get("waitingFor") or "",
            "cwd": cwd,
            "entrypoint": data.get("entrypoint") or "",
            "host_session_id": host_sid,
            "side_notes_dir": side_notes,
            "updated_ms": updated_ms,
            "updated_at": iso_from_ms(updated_ms),
            "transcript_path": str(tpath) if tpath else "",
            "transcript_mb": round(tpath.stat().st_size / (1024 * 1024), 2) if tpath else 0.0,
        })
    sessions.sort(key=lambda s: (s["live"], s["updated_ms"]), reverse=True)
    return sessions


def _quick_claude_transcript_meta(path: Path, projects_dir: Path) -> Dict[str, Any]:
    title = ""
    cwd = ""
    branch = ""
    first_prompt = ""
    ct_cand = path.with_suffix("") / "custom-title.json"
    ct_file = paths.resolve_confined_path(ct_cand, [projects_dir], must_be_file=True)
    if ct_file is not None:
        try:
            ct = json.loads(ct_file.read_text(encoding="utf-8"))
            title = ct.get("customTitle") or ct.get("title") or ""
        except Exception:
            pass
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for idx, line in enumerate(f):
                if idx > 80 and cwd and first_prompt:
                    break
                if not any(tok in line for tok in CLAUDE_RELEVANT_TYPES):
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                t = obj.get("type")
                if not cwd and obj.get("cwd"):
                    cwd = obj["cwd"]
                if not branch and obj.get("gitBranch"):
                    branch = obj["gitBranch"]
                if t == "custom-title" and obj.get("customTitle"):
                    title = obj["customTitle"]
                elif t == "user" and not first_prompt:
                    msg = obj.get("message", {})
                    content = msg.get("content")
                    if isinstance(content, str):
                        cleaned, _ = _strip_system_reminders(content)
                        if cleaned:
                            first_prompt = cleaned.splitlines()[0][:120]
                    elif isinstance(content, list):
                        for b in content:
                            if isinstance(b, dict) and b.get("type") == "text":
                                cleaned, _ = _strip_system_reminders(b.get("text", ""))
                                if cleaned:
                                    first_prompt = cleaned.splitlines()[0][:120]
                                    break
    except Exception:
        pass
    return {
        "name": title or first_prompt or "(untitled)",
        "cwd": cwd,
        "git_branch": branch,
    }


def list_claude_sessions(
    query: str = "",
    cwd_filter: str = "",
    active_only: bool = True,
    limit: int = 25,
    home: Optional[Path] = None,
) -> Dict[str, Any]:
    if limit < 1:
        raise ValueError("limit must be >= 1")
    roots = paths.claude_roots(home)
    projects_dir = roots["projects_dir"]
    live_sessions = _load_live_claude_sessions(roots)
    seen_ids = {s["session_id"] for s in live_sessions if s["session_id"]}
    results = [s for s in live_sessions if (s["live"] or not active_only)]

    if not active_only and projects_dir.is_dir():
        candidates: List[Tuple[float, Path]] = []
        for p in projects_dir.glob("*/*.jsonl"):
            confined_p = paths.resolve_confined_path(p, [projects_dir], must_be_file=True)
            if confined_p is None:
                continue
            if confined_p.stem in seen_ids:
                continue
            try:
                st = confined_p.stat()
                candidates.append((st.st_mtime, confined_p))
            except OSError:
                continue
        candidates.sort(key=lambda x: x[0], reverse=True)
        for mtime, p in candidates[: max(limit * 3, 60)]:
            meta = _quick_claude_transcript_meta(p, projects_dir)
            results.append({
                "session_id": p.stem,
                "pid": None,
                "live": False,
                "name": meta["name"],
                "status": "closed",
                "waiting_for": "",
                "cwd": meta["cwd"],
                "git_branch": meta["git_branch"],
                "entrypoint": "",
                "host_session_id": "",
                "side_notes_dir": None,
                "updated_ms": int(mtime * 1000),
                "updated_at": iso_from_mtime(mtime),
                "transcript_path": str(p),
                "transcript_mb": round(p.stat().st_size / (1024 * 1024), 2),
            })

    q = normalize_filter_text(query)
    cf = cwd_filter.strip().lower()
    filtered = []
    for s in results:
        if cf and cf not in (s.get("cwd") or "").lower():
            continue
        if q:
            hay = normalize_filter_text(" ".join([
                s.get("name", ""),
                s.get("session_id", ""),
                s.get("cwd", ""),
                s.get("status", ""),
                str(s.get("pid") or ""),
            ]))
            if q not in hay:
                continue
        filtered.append(s)

    filtered.sort(key=lambda s: (s["live"], s["updated_ms"]), reverse=True)
    return {
        "total_matched": len(filtered),
        "live_count": sum(1 for s in live_sessions if s["live"]),
        "sessions": filtered[:limit],
    }


def _resolve_claude_session(
    selector: str,
    roots: Dict[str, Path],
    home: Optional[Path] = None,
) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    sel = selector.strip()
    sel_low = sel.lower()
    if not sel_low:
        return None, []
    live_all = _load_live_claude_sessions(roots)

    exact = [
        s for s in live_all
        if s["session_id"].lower() == sel_low
        or (len(sel_low) >= 6 and s["session_id"].lower().startswith(sel_low))
        or (sel.isdigit() and s.get("pid") == int(sel))
    ]
    if len(exact) == 1:
        return exact[0], []

    live_matches = [
        s for s in live_all
        if s["live"] and (sel_low in s["name"].lower() or sel_low in s["cwd"].lower())
    ]
    if len(live_matches) == 1:
        return live_matches[0], []
    if len(live_matches) > 1:
        exact_name = [s for s in live_matches if s["name"].lower() == sel_low]
        if len(exact_name) == 1:
            return exact_name[0], []
        return None, live_matches[:10]

    projects_dir = roots["projects_dir"]
    if projects_dir.is_dir():
        matched_paths: List[Path] = []
        for p in projects_dir.glob("*/*.jsonl"):
            confined_p = paths.resolve_confined_path(p, [projects_dir], must_be_file=True)
            if confined_p is None:
                continue
            stem_low = confined_p.stem.lower()
            if stem_low == sel_low or (len(sel_low) >= 6 and stem_low.startswith(sel_low)):
                matched_paths.append(confined_p)
        if len(matched_paths) == 1:
            match = matched_paths[0]
            meta = _quick_claude_transcript_meta(match, projects_dir)
            st = match.stat()
            return {
                "session_id": match.stem,
                "pid": None,
                "live": False,
                "name": meta["name"],
                "status": "closed",
                "waiting_for": "",
                "cwd": meta["cwd"],
                "git_branch": meta["git_branch"],
                "host_session_id": "",
                "side_notes_dir": None,
                "updated_ms": int(st.st_mtime * 1000),
                "updated_at": iso_from_mtime(st.st_mtime),
                "transcript_path": str(match),
                "transcript_mb": round(st.st_size / (1024 * 1024), 2),
            }, []

    closed = list_claude_sessions(query=sel, active_only=False, limit=10, home=home)["sessions"]
    if len(closed) == 1:
        return closed[0], []
    return None, closed


def _parse_claude_transcript(
    path: Path,
    roots: Dict[str, Path],
    include_tool_details: bool = False,
) -> Dict[str, Any]:
    turns: List[Dict[str, Any]] = []
    assistant_by_msg_id: Dict[str, Dict[str, Any]] = {}

    title = ""
    cwd = ""
    branch = ""
    pr_links: List[Dict[str, Any]] = []
    seen_prs = set()
    files_edited: List[str] = []
    files_read: List[str] = []
    bash_commands: List[str] = []
    side_notes_dirs: List[str] = []

    projects_dir = roots["projects_dir"]
    side_notes_root = roots["side_notes_dir"]

    with path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            if not any(tok in line for tok in CLAUDE_RELEVANT_TYPES):
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue

            t = obj.get("type")
            if obj.get("cwd") and not cwd:
                cwd = obj["cwd"]
            if obj.get("gitBranch"):
                branch = obj["gitBranch"]

            if t == "custom-title" and obj.get("customTitle"):
                title = obj["customTitle"]
                continue

            if t == "pr-link":
                pr_url = obj.get("prUrl") or ""
                if pr_url and pr_url not in seen_prs:
                    seen_prs.add(pr_url)
                    pr_links.append({
                        "number": obj.get("prNumber"),
                        "url": pr_url,
                        "repo": obj.get("prRepository"),
                    })
                continue

            if t == "summary" and obj.get("summary"):
                turns.append({
                    "role": "summary",
                    "timestamp": obj.get("timestamp", ""),
                    "text": str(obj.get("summary")),
                    "tools": [],
                })
                continue

            if t == "user":
                if obj.get("isSidechain"):
                    continue
                msg = obj.get("message", {})
                content = msg.get("content")
                text_parts: List[str] = []
                if isinstance(content, str):
                    cleaned, notes = _strip_system_reminders(content)
                    side_notes_dirs.extend(notes)
                    if cleaned:
                        text_parts.append(cleaned)
                elif isinstance(content, list):
                    for b in content:
                        if not isinstance(b, dict):
                            continue
                        if b.get("type") == "text":
                            cleaned, notes = _strip_system_reminders(b.get("text", ""))
                            side_notes_dirs.extend(notes)
                            if cleaned:
                                text_parts.append(cleaned)
                if text_parts:
                    turns.append({
                        "role": "user",
                        "timestamp": obj.get("timestamp", ""),
                        "text": "\n".join(text_parts),
                        "tools": [],
                    })
                continue

            if t == "assistant":
                if obj.get("isSidechain"):
                    continue
                msg = obj.get("message", {})
                msg_id = msg.get("id") or obj.get("uuid") or f"anon-{len(turns)}"
                content = msg.get("content")
                if not isinstance(content, list):
                    continue

                entry = assistant_by_msg_id.get(msg_id)
                if entry is None:
                    entry = {
                        "role": "assistant",
                        "timestamp": obj.get("timestamp", ""),
                        "text_parts": [],
                        "tools": [],
                        "_seen_tool_ids": set(),
                    }
                    assistant_by_msg_id[msg_id] = entry
                    turns.append(entry)

                for b in content:
                    if not isinstance(b, dict):
                        continue
                    bt = b.get("type")
                    if bt == "text":
                        txt = (b.get("text") or "").strip()
                        if txt and (not entry["text_parts"] or entry["text_parts"][-1] != txt):
                            entry["text_parts"].append(txt)
                    elif bt == "tool_use":
                        tid = b.get("id") or ""
                        if tid and tid in entry["_seen_tool_ids"]:
                            continue
                        if tid:
                            entry["_seen_tool_ids"].add(tid)
                        tname = b.get("name") or "tool"
                        tinput = b.get("input") or {}
                        summary = summarize_tool_call(tname, tinput)
                        if include_tool_details:
                            detail = truncate(json.dumps(tinput, ensure_ascii=False), 240)
                            entry["tools"].append(f"{summary} {detail}")
                        else:
                            entry["tools"].append(summary)

                        fp = tinput.get("file_path") or tinput.get("notebook_path")
                        if tname in ("Edit", "Write", "MultiEdit", "NotebookEdit") and fp:
                            if fp not in files_edited:
                                files_edited.append(fp)
                        elif tname == "Read" and fp:
                            if fp not in files_read:
                                files_read.append(fp)
                        elif tname == "Bash" and tinput.get("command"):
                            cmd_first = str(tinput["command"]).strip().splitlines()[0][:120]
                            bash_commands.append(cmd_first)

    clean_turns: List[Dict[str, Any]] = []
    for tr in turns:
        if tr["role"] == "assistant":
            text = "\n".join(tr.get("text_parts", [])).strip()
            tools = tr.get("tools", [])
            if not text and not tools:
                continue
            clean_turns.append({
                "role": "assistant",
                "timestamp": tr["timestamp"],
                "text": text,
                "tools": tools,
            })
        else:
            clean_turns.append(tr)

    subagents: List[Dict[str, Any]] = []
    sub_dir = paths.resolve_confined_path(path.with_suffix("") / "subagents", [projects_dir], must_be_dir=True)
    if sub_dir is not None:
        for sp in sorted(sub_dir.glob("*.jsonl"), key=lambda x: x.stat().st_mtime, reverse=True):
            confined_sp = paths.resolve_confined_path(sp, [projects_dir], must_be_file=True)
            if confined_sp is None:
                continue
            subagents.append({
                "id": confined_sp.stem,
                "path": str(confined_sp),
                "size_kb": round(confined_sp.stat().st_size / 1024, 1),
            })

    dedup_notes_dirs: List[str] = []
    for nd in side_notes_dirs:
        confined_nd = paths.resolve_confined_path(Path(nd), [side_notes_root], must_be_dir=True)
        if confined_nd is not None and str(confined_nd) not in dedup_notes_dirs:
            dedup_notes_dirs.append(str(confined_nd))

    return {
        "title": title,
        "cwd": cwd,
        "git_branch": branch,
        "pr_links": pr_links,
        "files_edited": files_edited,
        "files_read_count": len(files_read),
        "files_read_sample": files_read[:20],
        "recent_bash_commands": bash_commands[-15:],
        "subagents": subagents,
        "side_notes_dirs": dedup_notes_dirs,
        "turns": clean_turns,
    }


def read_claude_session(
    session: str,
    mode: str = "handoff",
    last_n_turns: int = 8,
    include_tool_details: bool = False,
    max_chars: int = 28000,
    home: Optional[Path] = None,
) -> str:
    roots = paths.claude_roots(home)
    meta, ambiguous = _resolve_claude_session(session, roots, home=home)
    if meta is None:
        if ambiguous:
            lines = [f"Multiple Claude sessions matched '{session}'. Specify a session_id or more specific name:"]
            for s in ambiguous:
                lines.append(
                    f"- {s['session_id']} | {'LIVE' if s['live'] else 'closed'} ({s['status']}) | {s['name']} | {s['cwd']}"
                )
            return "\n".join(lines)
        return f"No Claude Code session found matching '{session}'. Use list_claude_sessions to see available sessions."

    tpath_str = meta.get("transcript_path") or ""
    confined_tpath = (
        paths.resolve_confined_path(Path(tpath_str), [roots["projects_dir"]], must_be_file=True)
        if tpath_str
        else None
    )
    if confined_tpath is None:
        return json.dumps({
            "warning": "Session metadata found, but no confined transcript .jsonl exists on disk yet.",
            "session": meta,
        }, indent=2)

    parsed = _parse_claude_transcript(confined_tpath, roots, include_tool_details=include_tool_details)
    name = meta.get("name") or parsed["title"] or "(untitled)"
    cwd = meta.get("cwd") or parsed["cwd"]
    notes_dirs = list(parsed["side_notes_dirs"])
    if meta.get("side_notes_dir") and meta["side_notes_dir"] not in notes_dirs:
        confined_meta_nd = paths.resolve_confined_path(
            Path(meta["side_notes_dir"]), [roots["side_notes_dir"]], must_be_dir=True
        )
        if confined_meta_nd is not None:
            notes_dirs.insert(0, str(confined_meta_nd))

    side_notes_files: List[str] = []
    for nd in notes_dirs:
        for fp in sorted(Path(nd).glob("*")):
            confined_fp = paths.resolve_confined_path(fp, [roots["side_notes_dir"]], must_be_file=True)
            if confined_fp is not None:
                side_notes_files.append(str(confined_fp))

    turns = parsed["turns"]
    header_lines = [
        f"# Claude Code Session: {name}",
        f"- **Session ID:** `{meta['session_id']}`",
        f"- **Status:** `{'LIVE' if meta['live'] else 'closed'}` / `{meta['status']}`"
        + (f" (waiting for: {meta['waiting_for']})" if meta.get("waiting_for") else "")
        + (f" | PID `{meta['pid']}`" if meta.get("pid") else ""),
        f"- **Working Directory (cwd):** `{cwd}`",
    ]
    if parsed["git_branch"]:
        header_lines.append(f"- **Git Branch:** `{parsed['git_branch']}`")
    header_lines.append(
        f"- **Updated:** {meta.get('updated_at', '')} | **Transcript:** `{confined_tpath}` ({meta.get('transcript_mb', 0)} MB, {len(turns)} parsed turns)"
    )
    if parsed["pr_links"]:
        recent_prs = parsed["pr_links"][-12:]
        prs = ", ".join(f"#{p['number']} ({p['url']})" for p in recent_prs)
        extra = (
            f" (+{len(parsed['pr_links']) - len(recent_prs)} earlier)"
            if len(parsed["pr_links"]) > len(recent_prs)
            else ""
        )
        header_lines.append(f"- **Linked PRs ({len(parsed['pr_links'])}):** {prs}{extra}")
    if parsed["files_edited"]:
        header_lines.append(f"- **Files Edited/Written ({len(parsed['files_edited'])}):**")
        for fp in parsed["files_edited"][:25]:
            header_lines.append(f"  - `{fp}`")
        if len(parsed["files_edited"]) > 25:
            header_lines.append(f"  - ... (+{len(parsed['files_edited']) - 25} more)")
    if side_notes_files:
        header_lines.append("- **Linked Side-Session Notes:**")
        for sf in side_notes_files[:15]:
            header_lines.append(f"  - `{sf}`")
    if parsed["subagents"]:
        header_lines.append(
            f"- **Subagent Transcripts:** {len(parsed['subagents'])} in `{confined_tpath.with_suffix('') / 'subagents'}`"
        )

    header = "\n".join(header_lines)
    budget = max(4000, max_chars - len(header) - 200)

    if mode == "files":
        sections = [header]
        if parsed["files_read_sample"]:
            sections.append("## Sample Files Read\n" + "\n".join(f"- `{p}`" for p in parsed["files_read_sample"]))
        if parsed["recent_bash_commands"]:
            sections.append("## Recent Bash Commands\n" + "\n".join(f"- `{c}`" for c in parsed["recent_bash_commands"]))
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
    if parsed["recent_bash_commands"]:
        sections.append("## Recent Commands\n" + "\n".join(f"- `{c}`" for c in parsed["recent_bash_commands"][-8:]))
    sections.append(
        f"## Latest Activity (last {len(recent_slice)} of {len(turns)} turns)\n\n"
        + format_turns(recent_slice, max_chars=budget, per_turn_cap=3500)
    )
    return "\n\n".join(sections)


def search_claude_sessions(
    query: str,
    scope: str = "active",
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
    roots = paths.claude_roots(home)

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
                    disp = obj.get("display", "")
                    if q_low in disp.lower() or q_low in (obj.get("project") or "").lower():
                        hits.append({
                            "timestamp": iso_from_ms(obj.get("timestamp")),
                            "project": obj.get("project", ""),
                            "session_id": obj.get("sessionId", ""),
                            "snippet": truncate(disp, 240),
                        })
                        if len(hits) >= limit:
                            break
            except Exception as e:
                return {"error": str(e)}
        return {"scope": scope, "query": q, "hits": hits}

    sessions = list_claude_sessions(active_only=(scope == "active"), limit=40, home=home)["sessions"]
    for s in sessions:
        if len(hits) >= limit:
            break
        if q_low in s["name"].lower() or q_low in s["cwd"].lower():
            hits.append({
                "session_id": s["session_id"],
                "name": s["name"],
                "live": s["live"],
                "cwd": s["cwd"],
                "match_in": "metadata",
                "snippet": s["name"],
            })
            continue
        tpath_str = s.get("transcript_path")
        if not tpath_str:
            continue
        confined_tpath = paths.resolve_confined_path(
            Path(tpath_str), [roots["projects_dir"]], must_be_file=True
        )
        if confined_tpath is None:
            continue
        try:
            with confined_tpath.open("r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if q_low not in line.lower():
                        continue
                    if not any(tok in line for tok in CLAUDE_RELEVANT_TYPES):
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    if obj.get("type") not in ("user", "assistant"):
                        continue
                    msg_txt = json.dumps(obj.get("message", {}).get("content", ""), ensure_ascii=False)
                    idx = msg_txt.lower().find(q_low)
                    if idx >= 0:
                        start = max(0, idx - 80)
                        end = min(len(msg_txt), idx + len(q) + 120)
                        hits.append({
                            "session_id": s["session_id"],
                            "name": s["name"],
                            "live": s["live"],
                            "cwd": s["cwd"],
                            "match_in": obj.get("type"),
                            "snippet": msg_txt[start:end],
                        })
                        break
        except Exception:
            continue

    return {"scope": scope, "query": q, "hits": hits}


def resolve_claude_target(
    selector: str,
    *,
    home: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    """Resolve a Claude Code session ID, 6+ char prefix, name, or PID."""
    clean_sel = (selector or "").strip()
    if clean_sel.lower().startswith("claude:"):
        clean_sel = clean_sel.split(":", 1)[1].strip()
    if not clean_sel or clean_sel.lower() == "claude":
        return None
    roots = paths.claude_roots(home)
    match, _ = _resolve_claude_session(clean_sel, roots, home=home)
    if not match:
        return None
    return {
        "session_id": str(match.get("session_id") or ""),
        "name": str(match.get("name") or ""),
        "cwd": str(match.get("cwd") or ""),
        "live": bool(match.get("live")),
        "status": str(match.get("status") or ""),
        "pid": match.get("pid"),
        "surface": "claude",
    }
