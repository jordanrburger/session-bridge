"""Shared formatting, timestamp, and tool-summarization helpers for session adapters."""

from __future__ import annotations

import datetime
import os
import re
from typing import Any, Dict, List, Optional
from urllib.parse import unquote, urlparse


def iso_from_ms(ms: Optional[Any]) -> str:
    if not ms:
        return ""
    try:
        val = float(ms)
        if val > 1e14:  # nanoseconds
            val /= 1e9
        elif val > 1e11:  # milliseconds
            val /= 1e3
        dt = datetime.datetime.fromtimestamp(val, tz=datetime.timezone.utc).astimezone()
        return dt.strftime("%Y-%m-%d %H:%M:%S %Z")
    except Exception:
        return str(ms)


def iso_from_mtime(ts: float) -> str:
    dt = datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).astimezone()
    return dt.strftime("%Y-%m-%d %H:%M:%S %Z")


def iso_to_epoch(iso_str: str) -> float:
    if not iso_str:
        return 0.0
    try:
        cleaned = iso_str.strip()
        if cleaned.endswith("Z"):
            cleaned = cleaned[:-1] + "+00:00"
        return datetime.datetime.fromisoformat(cleaned).timestamp()
    except Exception:
        return 0.0


from .. import paths


def normalize_filter_text(text: str) -> str:
    """Lowercase text and collapse runs of hyphens, underscores, and whitespace."""
    return re.sub(r"[-_\s]+", " ", text.lower()).strip()


def pid_alive(pid: Optional[int]) -> bool:
    return paths.pid_alive(pid)


def truncate(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 25)] + f"\n... [truncated {len(text) - limit} chars]"


def parse_uri_path(uri: str) -> str:
    if uri.startswith("file://"):
        return unquote(urlparse(uri).path)
    return uri


def summarize_tool_call(name: str, args: Any) -> str:
    if not isinstance(args, dict):
        return f"[{name}]"
    path = (
        args.get("file_path")
        or args.get("path")
        or args.get("Path")
        or args.get("notebook_path")
    )
    cmd = args.get("command") or args.get("CommandLine") or args.get("cmd")
    pattern = args.get("pattern") or args.get("query")
    if cmd:
        short_cmd = str(cmd).strip().strip('"').splitlines()[0]
        if len(short_cmd) > 90:
            short_cmd = short_cmd[:87] + "..."
        return f"[{name}: {short_cmd}]"
    if path:
        return f"[{name}: {path}]"
    if pattern:
        short_p = str(pattern)[:60]
        return f"[{name}: {short_p}]"
    if name in ("Agent", "Task", "invoke_subagent"):
        desc = args.get("description") or args.get("Role") or ""
        return f"[{name}: {str(desc)[:70]}]"
    return f"[{name}]"


def format_turns(turns: List[Dict[str, Any]], max_chars: int, per_turn_cap: int = 3000) -> str:
    if max_chars <= 0:
        return ""
    blocks: List[str] = []
    for idx, tr in enumerate(turns):
        role = tr["role"].upper()
        ts = tr.get("timestamp", "")
        ts_short = ts[11:19] if len(ts) >= 19 else ts
        header = f"--- [{idx}] {role}" + (f" ({ts_short})" if ts_short else "") + " ---"
        parts = [header]
        if tr.get("text"):
            parts.append(truncate(tr["text"], per_turn_cap))
        if tr.get("tools"):
            tools_str = " ".join(tr["tools"][:12])
            if len(tr["tools"]) > 12:
                tools_str += f" (+{len(tr['tools']) - 12} more tools)"
            parts.append(f"Tools: {tools_str}")
        blocks.append("\n".join(parts))

    joined = "\n\n".join(blocks)
    if len(joined) > max_chars:
        omitted = len(joined) - max_chars
        return (
            f"[... omitted earlier {omitted} chars to fit max_chars={max_chars} ...]\n\n"
            + joined[-max_chars:]
        )
    return joined
