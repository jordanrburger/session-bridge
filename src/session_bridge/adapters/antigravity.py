"""Read-only adapter for Antigravity conversations (`~/.gemini/antigravity*`)."""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .. import paths
from . import format_turns, iso_from_mtime, parse_uri_path, summarize_tool_call, truncate

USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
AGY_TAG_STRIP_RE = re.compile(
    r"<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE)>.*?</(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE)>\s*",
    re.DOTALL,
)


def _clean_agy_user_text(text: str) -> str:
    m = USER_REQUEST_RE.search(text)
    if m:
        return m.group(1).strip()
    return AGY_TAG_STRIP_RE.sub("", text).strip()


def _load_agy_db_summaries(app_dirs: List[Tuple[str, Path]]) -> Dict[str, Dict[str, Any]]:
    summaries: Dict[str, Dict[str, Any]] = {}
    for surface, app_dir in app_dirs:
        db_path = paths.resolve_confined_path(
            app_dir / "conversation_summaries.db", [app_dir], must_be_file=True
        )
        if db_path is None:
            continue
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
            cur = conn.execute(
                """
                SELECT conversation_id, title, preview, step_count, last_modified_time,
                       workspace_uris, status, parent_conversation_id, app_data_dir
                FROM conversation_summaries
                """
            )
            for row in cur.fetchall():
                cid, title, preview, steps, lmt, ws_raw, status, parent_id, _ = row
                try:
                    ws_list = [parse_uri_path(u) for u in json.loads(ws_raw or "[]")]
                except Exception:
                    ws_list = []
                summaries[cid] = {
                    "conversation_id": cid,
                    "surface": surface,
                    "title": title or "",
                    "preview": preview or "",
                    "step_count": steps or 0,
                    "last_modified": str(lmt or ""),
                    "workspaces": ws_list,
                    "status": status or "",
                    "parent_conversation_id": parent_id or "",
                }
            conn.close()
        except Exception:
            continue
    return summaries


def _list_agy_artifacts(brain_dir: Path) -> List[str]:
    artifacts: List[str] = []
    for p in sorted(brain_dir.iterdir()):
        if p.name.startswith(".") or p.name == "scratch":
            continue
        confined = paths.resolve_confined_path(p, [brain_dir], must_be_file=True)
        if confined is not None and confined.suffix.lower() in (".md", ".txt", ".json", ".html"):
            artifacts.append(str(confined))
    return artifacts


def _quick_agy_first_prompt(transcript_path: Path) -> str:
    try:
        with transcript_path.open("r", encoding="utf-8", errors="replace") as f:
            for idx, line in enumerate(f):
                if idx > 20:
                    break
                obj = json.loads(line)
                if obj.get("type") == "USER_INPUT" and obj.get("content"):
                    return _clean_agy_user_text(obj["content"]).splitlines()[0][:140]
    except Exception:
        pass
    return ""


def _build_agy_session(
    surface: str,
    confined_cdir: Path,
    db_map: Dict[str, Dict[str, Any]],
) -> Dict[str, Any]:
    cid = confined_cdir.name
    tpath = paths.resolve_confined_path(
        confined_cdir / ".system_generated" / "logs" / "transcript.jsonl",
        [confined_cdir],
        must_be_file=True,
    )
    has_t = tpath is not None
    mtime = tpath.stat().st_mtime if tpath is not None else confined_cdir.stat().st_mtime
    db_info = db_map.get(cid, {})
    title = db_info.get("title") or db_info.get("preview") or ""
    if not title and tpath is not None:
        title = _quick_agy_first_prompt(tpath)
    return {
        "conversation_id": cid,
        "surface": surface,
        "title": title or "(untitled)",
        "preview": db_info.get("preview") or "",
        "status": db_info.get("status") or ("active_or_recent" if has_t else "unknown"),
        "workspaces": db_info.get("workspaces") or [],
        "step_count": db_info.get("step_count") or 0,
        "parent_conversation_id": db_info.get("parent_conversation_id") or "",
        "updated_ts": mtime,
        "updated_at": iso_from_mtime(mtime),
        "artifacts": _list_agy_artifacts(confined_cdir),
        "transcript_path": str(tpath) if tpath is not None else "",
    }


def list_antigravity_sessions(
    query: str = "",
    workspace_filter: str = "",
    limit: int = 20,
    include_subagents: bool = False,
    home: Optional[Path] = None,
) -> Dict[str, Any]:
    if limit < 1:
        raise ValueError("limit must be >= 1")
    app_dirs = paths.antigravity_app_dirs(home)
    db_map = _load_agy_db_summaries(app_dirs)
    sessions_by_id: Dict[str, Dict[str, Any]] = {}

    for surface, app_dir in app_dirs:
        brain_root = app_dir / "brain"
        try:
            if not brain_root.is_dir():
                continue
            entries = list(brain_root.iterdir())
        except OSError:
            # Unreadable brain directory (sandbox/permissions): skip this
            # surface instead of crashing the whole listing.
            continue
        for cdir in entries:
            if cdir.name.startswith("."):
                continue
            confined_cdir = paths.resolve_confined_path(cdir, [brain_root], must_be_dir=True)
            if confined_cdir is None:
                continue
            cid = confined_cdir.name
            sessions_by_id[cid] = _build_agy_session(surface, confined_cdir, db_map)

    results = list(sessions_by_id.values())
    if not include_subagents:
        results = [r for r in results if not r.get("parent_conversation_id")]

    q = query.strip().lower()
    wf = workspace_filter.strip().lower()
    filtered = []
    for r in results:
        if wf and not any(wf in w.lower() for w in r.get("workspaces", [])):
            continue
        if q:
            hay = " ".join([
                r["conversation_id"],
                r["title"],
                r["preview"],
                " ".join(r.get("workspaces", [])),
            ]).lower()
            if q not in hay:
                continue
        filtered.append(r)

    filtered.sort(key=lambda r: r["updated_ts"], reverse=True)
    return {
        "total_matched": len(filtered),
        "sessions": filtered[:limit],
    }


def _resolve_agy_session(
    selector: str,
    home: Optional[Path] = None,
) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    sel = selector.strip().lower()
    if not sel:
        return None, []
    all_sessions = list_antigravity_sessions(limit=200, include_subagents=True, home=home)["sessions"]

    exact = [
        s for s in all_sessions
        if s["conversation_id"].lower() == sel
        or (len(sel) >= 6 and s["conversation_id"].lower().startswith(sel))
    ]
    if len(exact) == 1:
        return exact[0], []

    if not exact:
        app_dirs = paths.antigravity_app_dirs(home)
        matched_dirs: Dict[str, Tuple[str, Path]] = {}
        for surface, app_dir in app_dirs:
            brain_root = app_dir / "brain"
            try:
                if not brain_root.is_dir():
                    continue
                entries = list(brain_root.iterdir())
            except OSError:
                continue
            for cdir in entries:
                if cdir.name.startswith("."):
                    continue
                cid_low = cdir.name.lower()
                if not (cid_low == sel or (len(sel) >= 6 and cid_low.startswith(sel))):
                    continue
                confined_cdir = paths.resolve_confined_path(cdir, [brain_root], must_be_dir=True)
                if confined_cdir is not None:
                    matched_dirs[confined_cdir.name] = (surface, confined_cdir)
        if len(matched_dirs) == 1:
            surface, confined_cdir = next(iter(matched_dirs.values()))
            db_map = _load_agy_db_summaries(app_dirs)
            return _build_agy_session(surface, confined_cdir, db_map), []

    matches = [
        s for s in all_sessions
        if sel in s["title"].lower() or sel in s["preview"].lower()
    ]
    if len(matches) == 1:
        return matches[0], []
    if len(matches) > 1:
        return None, matches[:10]
    return None, []


def resolve_antigravity_target(
    selector: str,
    home: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    """Resolve an Antigravity conversation ID or prefix (len >= 6) to its surface metadata."""
    sel = selector.strip().lower()
    if len(sel) < 6:
        return None
    all_sessions = list_antigravity_sessions(limit=200, include_subagents=True, home=home)["sessions"]
    exact = [
        s for s in all_sessions
        if s["conversation_id"].lower() == sel or s["conversation_id"].lower().startswith(sel)
    ]
    if len(exact) != 1:
        return None
    s = exact[0]
    return {
        "conversation_id": s["conversation_id"],
        "surface": s["surface"],
        "title": s["title"],
        "workspaces": s.get("workspaces") or [],
        "status": s.get("status") or "",
    }


def _parse_agy_transcript(path: Path) -> Dict[str, Any]:
    turns: List[Dict[str, Any]] = []
    files_edited: List[str] = []
    commands: List[str] = []

    with path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                obj = json.loads(line)
            except Exception:
                continue
            t = obj.get("type")
            ts = obj.get("created_at", "")

            if t == "USER_INPUT":
                txt = _clean_agy_user_text(obj.get("content") or "")
                if txt:
                    turns.append({
                        "role": "user",
                        "timestamp": ts,
                        "text": txt,
                        "tools": [],
                    })
            elif t == "PLANNER_RESPONSE":
                txt = (obj.get("content") or "").strip()
                tools: List[str] = []
                for tc in obj.get("tool_calls") or []:
                    tname = tc.get("name") or "tool"
                    targs = tc.get("args") or {}
                    tools.append(summarize_tool_call(tname, targs))
                    fp = targs.get("Path") or targs.get("file_path") or targs.get("path")
                    if fp:
                        fp = str(fp).strip('"')
                    if (
                        tname
                        in ("edit_file", "write_file", "multi_replace_file_content", "replace_file_content", "write_to_file")
                        and fp
                    ):
                        if fp not in files_edited:
                            files_edited.append(fp)
                    elif tname == "run_command" and targs.get("CommandLine"):
                        cmd_first = str(targs["CommandLine"]).strip().strip('"').splitlines()[0][:120]
                        commands.append(cmd_first)
                if txt or tools:
                    turns.append({
                        "role": "assistant",
                        "timestamp": ts,
                        "text": txt,
                        "tools": tools,
                    })

    return {
        "files_edited": files_edited,
        "recent_commands": commands[-15:],
        "turns": turns,
    }


def read_antigravity_session(
    session: str,
    mode: str = "handoff",
    last_n_turns: int = 10,
    include_artifacts: bool = True,
    max_chars: int = 28000,
    home: Optional[Path] = None,
) -> str:
    meta, ambiguous = _resolve_agy_session(session, home=home)
    if meta is None:
        if ambiguous:
            lines = [f"Multiple Antigravity sessions matched '{session}'. Specify a conversation_id:"]
            for s in ambiguous:
                lines.append(f"- {s['conversation_id']} | {s['surface']} | {s['title']} | {s['updated_at']}")
            return "\n".join(lines)
        return f"No Antigravity session found matching '{session}'. Use list_antigravity_sessions to see available sessions."

    brain_roots = [app_dir / "brain" for _, app_dir in paths.antigravity_app_dirs(home)]
    tpath_str = meta.get("transcript_path") or ""
    confined_tpath = (
        paths.resolve_confined_path(Path(tpath_str), brain_roots, must_be_file=True)
        if tpath_str
        else None
    )
    if confined_tpath is None:
        return json.dumps({"warning": "No confined transcript.jsonl found for session.", "session": meta}, indent=2)

    parsed = _parse_agy_transcript(confined_tpath)
    turns = parsed["turns"]
    header_lines = [
        f"# Antigravity Session: {meta['title']}",
        f"- **Conversation ID:** `{meta['conversation_id']}` ({meta['surface']})",
        f"- **Status:** `{meta['status']}` | **Updated:** {meta['updated_at']} | **Turns:** {len(turns)}",
    ]
    if meta.get("workspaces"):
        header_lines.append("- **Workspaces:** " + ", ".join(f"`{w}`" for w in meta["workspaces"]))
    if parsed["files_edited"]:
        header_lines.append(f"- **Files Edited/Written ({len(parsed['files_edited'])}):**")
        for fp in parsed["files_edited"][:25]:
            header_lines.append(f"  - `{fp}`")
    if meta.get("artifacts"):
        header_lines.append(f"- **Artifacts ({len(meta['artifacts'])}):**")
        for ap in meta["artifacts"]:
            header_lines.append(f"  - `{ap}`")
    header_lines.append(f"- **Transcript:** `{confined_tpath}`")

    header = "\n".join(header_lines)
    budget = max(4000, max_chars - len(header) - 200)

    if mode == "artifacts":
        sections = [header]
        for ap in meta.get("artifacts", []):
            confined_ap = paths.resolve_confined_path(Path(ap), brain_roots, must_be_file=True)
            if confined_ap is None:
                continue
            try:
                content = confined_ap.read_text(encoding="utf-8", errors="replace")
                sections.append(
                    f"## Artifact: {confined_ap.name}\n\n"
                    + truncate(content, max(2000, budget // max(1, len(meta["artifacts"]))))
                )
            except Exception as e:
                sections.append(f"## Artifact: {confined_ap.name}\nError reading: {e}")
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
        sections.append("## Initial Prompt / Goal\n\n" + truncate(first_user["text"], min(4000, budget // 3)))
        budget -= min(4000, budget // 3)
    if include_artifacts and meta.get("artifacts"):
        art_budget = min(5000, budget // 3)
        art_parts = []
        for ap in meta["artifacts"][:3]:
            confined_ap = paths.resolve_confined_path(Path(ap), brain_roots, must_be_file=True)
            if confined_ap is None:
                continue
            try:
                txt = confined_ap.read_text(encoding="utf-8", errors="replace")
                art_parts.append(
                    f"### {confined_ap.name}\n"
                    + truncate(txt, art_budget // max(1, min(3, len(meta["artifacts"]))))
                )
            except Exception:
                continue
        if art_parts:
            sections.append("## Artifacts\n\n" + "\n\n".join(art_parts))
            budget -= art_budget
    sections.append(
        f"## Latest Activity (last {len(recent_slice)} of {len(turns)} turns)\n\n"
        + format_turns(recent_slice, max_chars=budget, per_turn_cap=3500)
    )
    return "\n\n".join(sections)


def search_antigravity_sessions(
    query: str,
    limit: int = 15,
    home: Optional[Path] = None,
) -> Dict[str, Any]:
    q = query.strip()
    if not q:
        return {"error": "query must be non-empty"}
    q_low = q.lower()
    hits: List[Dict[str, Any]] = []
    brain_roots = [app_dir / "brain" for _, app_dir in paths.antigravity_app_dirs(home)]

    for s in list_antigravity_sessions(limit=100, include_subagents=False, home=home)["sessions"]:
        if len(hits) >= limit:
            break
        cid = s["conversation_id"]
        if q_low in s["title"].lower() or q_low in s["preview"].lower():
            hits.append({
                "conversation_id": cid,
                "title": s["title"],
                "surface": s["surface"],
                "updated_at": s["updated_at"],
                "match_in": "metadata",
                "snippet": s["title"],
            })
            continue
        tpath_str = s.get("transcript_path")
        if not tpath_str:
            continue
        confined_tpath = paths.resolve_confined_path(Path(tpath_str), brain_roots, must_be_file=True)
        if confined_tpath is None:
            continue
        try:
            with confined_tpath.open("r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if q_low not in line.lower():
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    if obj.get("type") not in ("USER_INPUT", "PLANNER_RESPONSE"):
                        continue
                    content = obj.get("content") or ""
                    idx = content.lower().find(q_low)
                    if idx >= 0:
                        start = max(0, idx - 80)
                        end = min(len(content), idx + len(q) + 120)
                        hits.append({
                            "conversation_id": cid,
                            "title": s["title"],
                            "surface": s["surface"],
                            "updated_at": s["updated_at"],
                            "match_in": obj.get("type"),
                            "snippet": content[start:end],
                        })
                        break
        except Exception:
            continue

    return {"query": q, "hits": hits}
