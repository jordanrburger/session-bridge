"""Cross-CLI quota telemetry, rate-limit detection, and budget-aware routing.

Reads local rate-limit/usage signals from Codex CLI, Antigravity (`agy usage --json`),
Claude Code, and Gemini CLI, merges them with persisted cooldowns in `bridge.db`, and
ranks eligible peers under pluggable routing policies.

Python 3.9+ stdlib only.
"""

from __future__ import annotations

import datetime
import json
import math
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from . import ledger, paths

SUPPORTED_AGENTS = ("claude", "antigravity", "codex", "gemini")
VALID_ROUTING_POLICIES = ("most_headroom", "burn_expiring", "priority")
DEFAULT_PRIORITY_ORDER = ("claude", "codex", "antigravity", "gemini")
DEFAULT_LOW_THRESHOLD_PCT = 15.0
DEFAULT_COOLDOWN_SECONDS = 900
DEFAULT_TAIL_BYTES = 262144
VERSION_PROBE_TIMEOUT_SECONDS = 5.0

_AGENT_BINARIES = {
    "claude": "claude",
    "antigravity": "agy",
    "codex": "codex",
    "gemini": "gemini",
}

_ALWAYS_LIMIT_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"hit your (?:[\w-]+\s+){0,3}limit", re.IGNORECASE),
    re.compile(r"\b(?:usage|session|5-hour|hour|weekly|daily|monthly|go|plan)\s+limit\s+(?:was\s+|has\s+been\s+)?(?:reached|exceeded)", re.IGNORECASE),
    re.compile(r"rate[- ]limit(?:ed(?:\s+(?:you|by)\b|[^\w\s]|$)|\s+(?:exceeded|reached))", re.IGNORECASE | re.MULTILINE),
    re.compile(r"(?:^|error:?\s*)quota\s+(?:exceeded|exhausted)", re.IGNORECASE | re.MULTILINE),
    re.compile(r"exceeded your current quota", re.IGNORECASE),
    re.compile(r"(?:\"resource_exhausted\"|resource_exhausted:)", re.IGNORECASE),
    re.compile(
        r"\b(?:you(?:'re|\u2019re| are(?: all)?|'ve run|\u2019ve run| have run| ran)|your (?:account|workspace) is)\s+out of (?:credits|tokens|usage)\b",
        re.IGNORECASE,
    ),
)

_FAILURE_ONLY_LIMIT_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"too many requests", re.IGNORECASE),
    re.compile(r"\b(?:(?:error|status|code|http)(?:\s+code)?\W{0,3}|http/[\d.]+\s+)429\b", re.IGNORECASE),
)

_EPOCH_RESET_RE = re.compile(r"(?:\|\s*|resets?_at\"?\s*[:=]\s*)(\d{10})\b", re.IGNORECASE)
_DATED_RESET_RE = re.compile(
    r"(?:(?:try again|retry)\s+(?:at|after)|resets?\s+at|available\s+at)\s+"
    r"(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)\s*"
    r"(?:(?:UTC)?([+-]\d{2}:?\d{2})|UTC|Z)?\b",
    re.IGNORECASE,
)
_RELATIVE_SPAN_RE = re.compile(
    r"(?:try again in|resets? in|refresh(?:es)? in|available in|retry in|retry after|try again after|wait)\s+"
    r"((?:\d+(?:\.\d+)?\s*[a-z]+(?:[\s,]+(?:and\s+)?)?)+)",
    re.IGNORECASE,
)
_SPAN_PART_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([a-z]+)", re.IGNORECASE)
_CLOCK_RESET_RE = re.compile(
    r"(?:resets?\s+(?:at\s+)?|try again\s+at\s+)(\d{1,2})(?::(\d{2}))?\s*(am|pm)?(?:\s*(UTC))?\b",
    re.IGNORECASE,
)


def _clamp_pct(value: float) -> float:
    return max(0.0, min(100.0, float(value)))


def _iso_utc(epoch: Optional[float]) -> Optional[str]:
    if epoch is None:
        return None
    try:
        dt = datetime.datetime.fromtimestamp(float(epoch), tz=datetime.timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OSError, OverflowError, ValueError, TypeError):
        return None


def _parse_tz_offset(raw: Optional[str]) -> datetime.timezone:
    if not raw:
        return datetime.timezone.utc
    clean = raw.strip().replace(":", "")
    if len(clean) != 5 or clean[0] not in ("+", "-"):
        return datetime.timezone.utc
    try:
        sign = 1 if clean[0] == "+" else -1
        hours = int(clean[1:3])
        mins = int(clean[3:5])
        return datetime.timezone(datetime.timedelta(minutes=sign * (hours * 60 + mins)))
    except ValueError:
        return datetime.timezone.utc


def _parse_iso_timestamp(raw: str) -> Optional[float]:
    """Parse ISO-8601 / UTC-suffixed timestamps into UTC epoch seconds (Python 3.9-safe)."""
    text = (raw or "").strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass

    normalized = text
    if normalized.endswith(("Z", "z")):
        normalized = normalized[:-1] + "+00:00"
    elif normalized.upper().endswith(" UTC"):
        normalized = normalized[:-4].strip() + "+00:00"
    elif " " in normalized and "T" not in normalized:
        normalized = normalized.replace(" ", "T", 1)

    # Python 3.9/3.10 fromisoformat only accepts 3 or 6 fractional digits.
    frac_match = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})\.(\d+)(.*)$", normalized)
    if frac_match:
        head, frac, tail = frac_match.groups()
        frac_padded = (frac + "000000")[:6]
        normalized = f"{head}.{frac_padded}{tail}"

    # Normalize compact timezone offsets like +0300 -> +03:00 for Python 3.9/3.10.
    normalized = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", normalized)

    try:
        dt = datetime.datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.timestamp()


def format_budget_bar(pct: Optional[float], width: int = 12) -> str:
    """Render an ASCII-only remaining quota bar safe for Windows cp1252 terminals."""
    w = max(4, int(width))
    if pct is None or not math.isfinite(float(pct)):
        return "[" + ("." * w) + "]"
    clamped = _clamp_pct(float(pct))
    filled = int(round((clamped / 100.0) * w))
    filled = max(0, min(w, filled))
    return "[" + ("#" * filled) + ("." * (w - filled)) + "]"


def _read_tail_text(path: Path, max_bytes: int = DEFAULT_TAIL_BYTES) -> str:
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            start = max(0, size - max_bytes)
            fh.seek(start)
            raw = fh.read()
        return raw.decode("utf-8", errors="replace")
    except OSError:
        return ""


def _parse_relative_duration_seconds(span_text: str) -> Optional[float]:
    total = 0.0
    matched_any = False
    for num_str, unit_raw in _SPAN_PART_RE.findall(span_text):
        try:
            amount = float(num_str)
        except ValueError:
            continue
        unit = unit_raw.lower()
        if unit in ("d", "day", "days"):
            total += amount * 86400.0
            matched_any = True
        elif unit in ("h", "hr", "hrs", "hour", "hours"):
            total += amount * 3600.0
            matched_any = True
        elif unit in ("m", "min", "mins", "minute", "minutes"):
            total += amount * 60.0
            matched_any = True
        elif unit in ("s", "sec", "secs", "second", "seconds"):
            total += amount
            matched_any = True
        elif unit in ("ms", "msec", "millisecond", "milliseconds"):
            total += amount / 1000.0
            matched_any = True
        else:
            break
    if not matched_any or total <= 0:
        return None
    return total


def parse_reset_timestamp(text: str, *, now: Optional[float] = None) -> Optional[float]:
    """Extract a rate-limit reset UTC epoch from CLI/API output when present."""
    if not text:
        return None
    ref_now = time.time() if now is None else float(now)
    window = text[-4000:]

    epoch_matches = _EPOCH_RESET_RE.findall(window)
    if epoch_matches:
        try:
            return float(int(epoch_matches[-1]))
        except ValueError:
            pass

    best_dated: Optional[float] = None
    remaining = window
    for m in _DATED_RESET_RE.finditer(window):
        date_part, time_part, tz_part = m.groups()
        iso_candidate = f"{date_part}T{time_part}"
        if tz_part:
            tz = _parse_tz_offset(tz_part)
            parsed = _parse_iso_timestamp(iso_candidate)
            if parsed is not None:
                dt_naive = datetime.datetime.fromtimestamp(parsed, tz=datetime.timezone.utc).replace(tzinfo=None)
                best_dated = dt_naive.replace(tzinfo=tz).timestamp()
                remaining = window[m.end():]
        else:
            parsed = _parse_iso_timestamp(iso_candidate + "Z")
            if parsed is not None:
                best_dated = parsed
                remaining = window[m.end():]

    if best_dated is not None:
        for m in _RELATIVE_SPAN_RE.finditer(remaining):
            secs = _parse_relative_duration_seconds(m.group(1))
            if secs is not None:
                return ref_now + secs
        return best_dated

    for m in _RELATIVE_SPAN_RE.finditer(window):
        secs = _parse_relative_duration_seconds(m.group(1))
        if secs is not None:
            return ref_now + secs

    clock_matches = list(_CLOCK_RESET_RE.finditer(window))
    if clock_matches:
        cm = clock_matches[-1]
        hour_raw, min_raw, ampm, tz_label = cm.groups()
        try:
            hour = int(hour_raw)
            minute = int(min_raw) if min_raw else 0
        except ValueError:
            return None
        if minute < 0 or minute > 59:
            return None
        if ampm:
            ap = ampm.lower()
            if hour < 1 or hour > 12:
                return None
            if ap == "am":
                hour = 0 if hour == 12 else hour
            else:
                hour = 12 if hour == 12 else hour + 12
        elif hour < 0 or hour > 23:
            return None

        # A naive datetime uses local timezone rules for the candidate date
        # when converted to a timestamp, including a change in DST overnight.
        tz = datetime.timezone.utc if tz_label and tz_label.upper() == "UTC" else None
        ref_dt = datetime.datetime.fromtimestamp(ref_now, tz=tz)
        candidate = ref_dt.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate.timestamp() <= ref_now:
            candidate = candidate + datetime.timedelta(days=1)
        return candidate.timestamp()

    return None


def _extract_match_snippet(text: str, start: int, end: int) -> str:
    line_start = text.rfind("\n", 0, start)
    line_end = text.find("\n", end)
    if line_start < 0:
        line_start = max(0, start - 60)
    else:
        line_start += 1
    if line_end < 0:
        line_end = min(len(text), end + 100)
    snippet = " ".join(text[line_start:line_end].split())
    if len(snippet) > 160:
        return snippet[:157] + "..."
    return snippet


def detect_rate_limit(
    text: str,
    *,
    exit_code: int = 1,
    now: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """Detect rate-limit / quota-exhaustion text and compute cooldown metadata."""
    if not text:
        return None
    if exit_code == 0 and len(text) > 4096:
        return None
    ref_now = time.time() if now is None else float(now)
    window = text[-4000:]

    match = None
    for pat in _ALWAYS_LIMIT_PATTERNS:
        m = pat.search(window)
        if m:
            match = m
            break
    if match is None and exit_code != 0:
        for pat in _FAILURE_ONLY_LIMIT_PATTERNS:
            m = pat.search(window)
            if m:
                match = m
                break
    if match is None:
        return None

    resets_at = parse_reset_timestamp(window, now=ref_now)
    blocked_until = resets_at if (resets_at is not None and resets_at > ref_now) else ref_now + DEFAULT_COOLDOWN_SECONDS
    return {
        "matched": True,
        "reason": _extract_match_snippet(window, match.start(), match.end()),
        "resets_at": resets_at,
        "blocked_until": blocked_until,
    }


def resolve_agent_binary(agent: str, override: Optional[str] = None) -> Optional[str]:
    """Locate the executable for a supported coding CLI agent."""
    clean_agent = (agent or "").strip().lower()
    if override:
        return override
    exe_name = _AGENT_BINARIES.get(clean_agent)
    if not exe_name:
        return None
    found = shutil.which(exe_name)
    if found:
        return found

    home = Path.home()
    candidates: List[Path] = [
        home / ".local" / "bin" / exe_name,
        Path("/opt/homebrew/bin") / exe_name,
        Path("/usr/local/bin") / exe_name,
    ]
    if clean_agent == "antigravity":
        candidates.insert(1, home / ".gemini" / "antigravity" / "bin" / "agy")
    for cand in candidates:
        try:
            if cand.is_file():
                return str(cand)
        except OSError:
            continue
    return None


def probe_start_error(agent: str, executable: str) -> Optional[str]:
    """Return why ``executable`` cannot start, or ``None`` if it can or that is unclear.

    Runs ``<cli> --version``, which needs no sign-in and uses no quota. A timeout
    counts as unclear. ``agy`` is left out because its ``--version`` is unverified.
    """
    if agent not in ("claude", "codex", "gemini"):
        return None
    try:
        proc = subprocess.run(
            [executable, "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=VERSION_PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return None
    except OSError as exc:
        return f"`{executable}` could not start: {exc}"
    if proc.returncode == 0:
        return None
    lines = [ln.strip() for ln in (proc.stderr or proc.stdout or "").splitlines() if ln.strip()]
    detail = next((ln for ln in lines if "error: " in ln.lower() or "enoent" in ln.lower()), lines[0] if lines else "")
    return f"`{executable} --version` exited {proc.returncode}: {detail[:200] or 'no output'}. Try reinstalling it."


def _newest_confined_files(
    root: Path,
    exts: Sequence[str],
    *,
    max_files: int = 6,
    max_age_days: int = 14,
    now: float,
    require_parent_name: Optional[str] = None,
) -> Tuple[List[Path], bool]:
    """Return newest confined files matching extensions within ``max_age_days``.

    Returns ``(files, had_error)``.
    """
    if not root.exists():
        return [], False
    cutoff = now - (max_age_days * 86400.0)
    ext_set = {e.lower() for e in exts}
    found: List[Tuple[float, Path]] = []
    had_error = False

    try:
        for dirpath, _dirnames, filenames in os.walk(root):
            dp = Path(dirpath)
            if require_parent_name and dp.name != require_parent_name:
                continue
            for fname in filenames:
                fp = dp / fname
                if fp.suffix.lower() not in ext_set:
                    continue
                confined = paths.resolve_confined_path(fp, [root], must_be_file=True)
                if confined is None:
                    continue
                try:
                    mtime = confined.stat().st_mtime
                except OSError:
                    had_error = True
                    continue
                if mtime >= cutoff:
                    found.append((mtime, confined))
    except OSError:
        had_error = True

    found.sort(key=lambda item: item[0], reverse=True)
    return [p for _, p in found[:max_files]], had_error


def _find_nested_key(obj: Any, target_key: str) -> Any:
    if isinstance(obj, dict):
        if target_key in obj:
            return obj[target_key]
        for v in obj.values():
            res = _find_nested_key(v, target_key)
            if res is not None:
                return res
    elif isinstance(obj, list):
        for item in obj:
            res = _find_nested_key(item, target_key)
            if res is not None:
                return res
    return None


def parse_codex_rate_limits_file(path: Path, *, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """Parse the latest ``rate_limits`` object from a Codex CLI JSONL session file."""
    ref_now = time.time() if now is None else float(now)
    tail = _read_tail_text(path, DEFAULT_TAIL_BYTES)
    if not tail:
        return None
    limits_obj = None
    for line in reversed(tail.splitlines()):
        if "\"rate_limits\"" not in line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        cand = _find_nested_key(obj, "rate_limits")
        if isinstance(cand, dict):
            limits_obj = cand
            break
    if limits_obj is None:
        return None

    def _window(key: str) -> Optional[Tuple[float, Optional[float]]]:
        w = limits_obj.get(key)
        if not isinstance(w, dict):
            return None
        used_raw = w.get("used_percent")
        if used_raw is None or isinstance(used_raw, bool):
            return None
        try:
            used = float(used_raw)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(used):
            return None
        reset_raw = w.get("resets_at")
        reset_epoch: Optional[float] = None
        if isinstance(reset_raw, (int, float)) and not isinstance(reset_raw, bool):
            reset_epoch = float(reset_raw)
        elif isinstance(reset_raw, str):
            reset_epoch = _parse_iso_timestamp(reset_raw)
        return used, reset_epoch

    window_left_pct: Optional[float] = None
    weekly_left_pct: Optional[float] = None
    resets_at: Optional[float] = None
    blocked_until: Optional[float] = None

    primary = _window("primary")
    if primary is not None:
        used, reset_epoch = primary
        expired = reset_epoch is not None and reset_epoch <= ref_now
        window_left_pct = 100.0 if expired else _clamp_pct(100.0 - used)
        if reset_epoch is not None and not expired:
            resets_at = reset_epoch
            if used >= 100.0:
                blocked_until = reset_epoch

    secondary = _window("secondary")
    if secondary is not None:
        used, reset_epoch = secondary
        expired = reset_epoch is not None and reset_epoch <= ref_now
        weekly_left_pct = 100.0 if expired else _clamp_pct(100.0 - used)
        if reset_epoch is not None and not expired and used >= 100.0:
            blocked_until = max(blocked_until, reset_epoch) if blocked_until is not None else reset_epoch

    if limits_obj.get("rate_limit_reached_type") and blocked_until is None:
        blocked_until = resets_at if (resets_at is not None and resets_at > ref_now) else ref_now + DEFAULT_COOLDOWN_SECONDS

    return {
        "window_left_pct": window_left_pct,
        "weekly_left_pct": weekly_left_pct,
        "resets_at": resets_at,
        "blocked_until": blocked_until,
        "source": "codex_sessions",
        "note": f"from {path.name}",
    }


def _read_codex_quota(home: Optional[Path], now: float) -> Dict[str, Any]:
    sessions_dir = paths.codex_roots(home)["sessions_dir"]
    files, _ = _newest_confined_files(sessions_dir, (".jsonl",), max_files=6, max_age_days=14, now=now)
    for fp in files:
        parsed = parse_codex_rate_limits_file(fp, now=now)
        if parsed is not None:
            return parsed
    return {"source": "codex_sessions", "note": "no rate_limits telemetry found in recent Codex sessions"}


def _parse_agy_bucket(bucket: Dict[str, Any], now: float) -> Optional[Tuple[float, Optional[float], bool]]:
    frac_raw = bucket.get("remaining_fraction")
    if frac_raw is None or isinstance(frac_raw, bool):
        return None
    try:
        frac = float(frac_raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(frac):
        return None
    left = max(0.0, min(1.0, frac)) * 100.0
    reset_raw = str(bucket.get("reset_time") or "").strip()
    reset_epoch = _parse_iso_timestamp(reset_raw) if reset_raw else None
    expired = reset_epoch is not None and reset_epoch <= now
    return (100.0 if expired else left, reset_epoch, expired)


def _select_agy_group(groups: Sequence[Dict[str, Any]], model: str, now: float) -> Optional[Dict[str, Any]]:
    needle = (model or "").strip().lower()
    if needle:
        for g in groups:
            name = str(g.get("name") or "").lower()
            desc = str(g.get("description") or "").lower()
            if needle in name or needle in desc:
                return g
        family: Optional[Tuple[str, str]] = None
        if "claude" in needle or "gpt" in needle:
            family = ("claude", "gpt")
        elif "gemini" in needle:
            family = ("gemini", "gemini")
        if family is not None:
            a, b = family
            for g in groups:
                name = str(g.get("name") or "").lower()
                if a in name or b in name:
                    return g

    best: Optional[Dict[str, Any]] = None
    best_min = float("inf")
    for g in groups:
        buckets = g.get("buckets")
        if not isinstance(buckets, list):
            continue
        vals: List[float] = []
        for b in buckets:
            if not isinstance(b, dict):
                continue
            parsed = _parse_agy_bucket(b, now)
            if parsed is not None:
                vals.append(parsed[0])
        g_min = min(vals) if vals else float("inf")
        if best is None or g_min < best_min:
            best = g
            best_min = g_min
    return best if best is not None else (groups[0] if groups else None)


def parse_agy_usage_json(
    text: str,
    *,
    model: str = "",
    now: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """Parse ``agy usage --json`` output into normalized quota metrics."""
    ref_now = time.time() if now is None else float(now)
    try:
        data = json.loads(text)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    status_val = data.get("status")
    if status_val is not None and str(status_val) != "SUCCESS":
        return None
    cmd_obj = data.get("command")
    if not isinstance(cmd_obj, dict):
        return None
    cmd_data = cmd_obj.get("data")
    if not isinstance(cmd_data, dict):
        return None
    raw_groups = cmd_data.get("groups")
    if not isinstance(raw_groups, list) or not raw_groups:
        return None
    groups = [g for g in raw_groups if isinstance(g, dict)]
    if not groups:
        return None

    group = _select_agy_group(groups, model, ref_now)
    if group is None:
        return None
    raw_buckets = group.get("buckets")
    if not isinstance(raw_buckets, list):
        return None
    buckets = [b for b in raw_buckets if isinstance(b, dict)]

    window_left_pct: Optional[float] = None
    weekly_left_pct: Optional[float] = None
    resets_at: Optional[float] = None
    blocked_until: Optional[float] = None

    primary = next((b for b in buckets if str(b.get("window") or "") == "5h"), None)
    if primary is None:
        primary = next((b for b in buckets if str(b.get("window") or "") != "weekly"), None)
    if primary is not None:
        parsed_p = _parse_agy_bucket(primary, ref_now)
        if parsed_p is not None:
            left, reset_epoch, expired = parsed_p
            window_left_pct = left
            if reset_epoch is not None and not expired:
                resets_at = reset_epoch
                if left <= 0.0:
                    blocked_until = reset_epoch

    weekly = next((b for b in buckets if str(b.get("window") or "") == "weekly"), None)
    if weekly is not None:
        parsed_w = _parse_agy_bucket(weekly, ref_now)
        if parsed_w is not None:
            left, reset_epoch, expired = parsed_w
            weekly_left_pct = left
            if reset_epoch is not None and not expired and left <= 0.0:
                blocked_until = max(blocked_until, reset_epoch) if blocked_until is not None else reset_epoch

    gname = str(group.get("name") or "").strip()
    note = f"group={gname}" if gname else "from agy usage --json"
    return {
        "window_left_pct": window_left_pct,
        "weekly_left_pct": weekly_left_pct,
        "resets_at": resets_at,
        "blocked_until": blocked_until,
        "source": "agy_usage_cli",
        "note": note,
    }


def _read_antigravity_quota(
    home: Optional[Path],
    now: float,
    *,
    agy_bin: Optional[str] = None,
    model: str = "",
    include_live_cli: bool = True,
) -> Dict[str, Any]:
    _ = home
    if not include_live_cli:
        return {"source": "agy_usage_cli", "note": "live CLI check skipped (--no-live-cli)"}
    agy_exe = resolve_agent_binary("antigravity", agy_bin)
    if not agy_exe:
        return {"source": "agy_usage_cli", "note": "agy executable not found"}
    try:
        proc = subprocess.run(
            [agy_exe, "usage", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=4.0,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {"source": "agy_usage_cli", "note": "agy usage --json timed out"}
    except OSError as exc:
        return {"source": "agy_usage_cli", "note": f"agy usage failed: {exc}"}

    if proc.returncode != 0:
        err_line = ((proc.stderr or proc.stdout or "").strip().splitlines() or ["non-zero exit"])[0]
        return {"source": "agy_usage_cli", "note": err_line[:140]}

    parsed = parse_agy_usage_json(proc.stdout or "", model=model, now=now)
    if parsed is None:
        return {"source": "agy_usage_cli", "note": "could not parse agy usage --json output"}
    return parsed


def _claude_message_text(obj: Dict[str, Any]) -> str:
    msg = obj.get("message")
    if not isinstance(msg, dict):
        return ""
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("text"):
                parts.append(str(item["text"]))
            elif isinstance(item, str):
                parts.append(item)
        return " ".join(parts)
    return ""


def _read_claude_quota(home: Optional[Path], now: float) -> Dict[str, Any]:
    projects_dir = paths.claude_roots(home)["projects_dir"]
    files, _ = _newest_confined_files(projects_dir, (".jsonl",), max_files=6, max_age_days=7, now=now)
    latest_blocked: Optional[float] = None
    latest_reset: Optional[float] = None
    latest_note = ""

    for fp in files:
        tail = _read_tail_text(fp, DEFAULT_TAIL_BYTES)
        if not tail:
            continue
        try:
            fallback_ts = fp.stat().st_mtime
        except OSError:
            fallback_ts = now
        for line in reversed(tail.splitlines()[-400:]):
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            is_error = bool(obj.get("isApiErrorMessage")) or (obj.get("error") is not None)
            if not is_error:
                if obj.get("type") == "assistant":
                    break
                continue
            msg_text = _claude_message_text(obj)
            if not msg_text and isinstance(obj.get("error"), str):
                msg_text = str(obj["error"])
            if not msg_text or len(msg_text) > 1000:
                continue
            ts_raw = obj.get("timestamp")
            event_ts = _parse_iso_timestamp(str(ts_raw)) if ts_raw else None
            ref_ts = event_ts if event_ts is not None else fallback_ts
            hit = detect_rate_limit(msg_text, exit_code=1, now=ref_ts)
            if hit is not None:
                cand_blocked = float(hit["blocked_until"])
                if cand_blocked > now and (latest_blocked is None or cand_blocked > latest_blocked):
                    latest_blocked = cand_blocked
                    latest_reset = hit.get("resets_at")
                    latest_note = str(hit["reason"])
                break

    if latest_blocked is not None:
        return {
            "blocked_until": latest_blocked,
            "resets_at": latest_reset,
            "source": "claude_sessions",
            "note": latest_note,
        }
    return {"source": "claude_sessions", "note": "no active rate-limit messages in recent Claude sessions"}


def _gemini_extract_records(path: Path, since_epoch: float, now: float) -> Tuple[Set[str], Optional[Dict[str, Any]], bool]:
    """Return ``(reply_ids_last_24h, active_limit_hit, had_error)`` for a Gemini session file."""
    ids: Set[str] = set()
    limit_hit: Optional[Dict[str, Any]] = None
    try:
        with path.open(encoding="utf-8", errors="replace") as session:
            fallback_ts = os.fstat(session.fileno()).st_mtime
            text = session.read()
    except OSError:
        return ids, None, True
    if not text.strip():
        return ids, None, True

    def _inspect_msg(msg: Dict[str, Any]) -> None:
        nonlocal limit_hit
        mtype = str(msg.get("type") or msg.get("role") or "").lower()
        ts_raw = msg.get("timestamp") or msg.get("created_at") or ""
        ts_epoch = _parse_iso_timestamp(str(ts_raw)) if ts_raw else None
        if ts_epoch is not None and not math.isfinite(ts_epoch):
            ts_epoch = None
        if mtype in ("gemini", "model", "assistant") and ts_epoch is not None and ts_epoch >= since_epoch:
            mid = str(msg.get("id") or f"{path.name}:{ts_raw}")
            ids.add(mid)
        if mtype in ("error", "system") or msg.get("error"):
            err_text = str(msg.get("error") or msg.get("content") or "")
            if err_text:
                ref_ts = ts_epoch if ts_epoch is not None else fallback_ts
                hit = detect_rate_limit(err_text, exit_code=1, now=ref_ts)
                if hit is not None and float(hit["blocked_until"]) > now:
                    if limit_hit is None or float(hit["blocked_until"]) > float(limit_hit["blocked_until"]):
                        limit_hit = hit

    if path.suffix.lower() == ".json":
        try:
            obj = json.loads(text)
        except Exception:
            return set(), None, True
        if not isinstance(obj, dict):
            return set(), None, True
        messages = obj.get("messages")
        if isinstance(messages, list):
            for m in messages:
                if isinstance(m, dict):
                    _inspect_msg(m)
        return ids, limit_hit, False

    for line in text.splitlines():
        clean = line.strip()
        if not clean:
            continue
        try:
            obj = json.loads(clean)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        if isinstance(obj.get("$set"), dict):
            patch_msgs = obj["$set"].get("messages")
            if isinstance(patch_msgs, list):
                for m in patch_msgs:
                    if isinstance(m, dict):
                        _inspect_msg(m)
        elif isinstance(obj.get("messages"), list):
            for m in obj["messages"]:
                if isinstance(m, dict):
                    _inspect_msg(m)
        elif "type" in obj or "role" in obj:
            _inspect_msg(obj)
    return ids, limit_hit, False


def _resolve_gemini_daily_limit(explicit: Optional[int]) -> Optional[int]:
    if explicit is not None:
        return int(explicit) if int(explicit) > 0 else None
    raw = os.environ.get("SESSION_BRIDGE_GEMINI_DAILY_REQUESTS", "").strip()
    if not raw:
        return None
    try:
        val = int(raw)
        return val if val > 0 else None
    except ValueError:
        return None


def _read_gemini_quota(
    home: Optional[Path],
    now: float,
    *,
    daily_requests: Optional[int] = None,
) -> Dict[str, Any]:
    tmp_dir = paths.gemini_roots(home)["tmp_dir"]
    limit = _resolve_gemini_daily_limit(daily_requests)
    since = now - 86400.0
    files, walk_err = _newest_confined_files(
        tmp_dir,
        (".json", ".jsonl"),
        max_files=500,
        max_age_days=2,
        now=now,
        require_parent_name="chats",
    )
    seen_ids: Set[str] = set()
    latest_hit: Optional[Dict[str, Any]] = None
    read_err = walk_err

    for fp in files:
        # Also catch directories masquerading as session-*.json
        if not fp.is_file():
            read_err = True
            continue
        f_ids, f_hit, f_err = _gemini_extract_records(fp, since, now)
        if f_err:
            read_err = True
        seen_ids.update(f_ids)
        if f_hit is not None:
            if latest_hit is None or float(f_hit["blocked_until"]) > float(latest_hit["blocked_until"]):
                latest_hit = f_hit

    result: Dict[str, Any] = {"source": "gemini_sessions"}
    if latest_hit is not None:
        result["blocked_until"] = float(latest_hit["blocked_until"])
        result["resets_at"] = latest_hit.get("resets_at")
        result["note"] = str(latest_hit["reason"])

    if limit is not None:
        if read_err:
            if "note" not in result:
                result["note"] = "could not read every Gemini session file; omitting daily estimate"
        else:
            used = len(seen_ids)
            pct_left = _clamp_pct(((limit - used) / float(limit)) * 100.0)
            result["window_left_pct"] = round(pct_left, 1)
            est_note = f"{used} of {limit} requests in last 24h"
            result["note"] = f"{result['note']}; {est_note}" if "note" in result else est_note
    elif "note" not in result:
        result["note"] = "no active rate-limit messages; set SESSION_BRIDGE_GEMINI_DAILY_REQUESTS for % estimate"

    return result


def _get_low_threshold(explicit: Optional[float]) -> float:
    if explicit is not None:
        val = float(explicit)
        if not math.isfinite(val) or val < 0.0 or val > 100.0:
            raise ValueError(f"low_threshold must be finite and between 0 and 100, got {explicit!r}")
        return val
    raw = os.environ.get("SESSION_BRIDGE_LOW_QUOTA_PCT", "").strip()
    if raw:
        try:
            val = float(raw)
            if math.isfinite(val) and 0.0 <= val <= 100.0:
                return val
        except ValueError:
            pass
    return DEFAULT_LOW_THRESHOLD_PCT


def _compute_min_pct(window_left: Optional[float], weekly_left: Optional[float]) -> Optional[float]:
    if window_left is not None and weekly_left is not None:
        return min(window_left, weekly_left)
    return window_left if window_left is not None else weekly_left


def _derive_status(
    *,
    min_left_pct: Optional[float],
    blocked_until: Optional[float],
    low_threshold: float,
    now: float,
) -> str:
    if blocked_until is not None and blocked_until > now:
        return "rate_limited"
    if min_left_pct is not None:
        if min_left_pct <= 0.0:
            return "rate_limited"
        if min_left_pct < low_threshold:
            return "low"
        return "available"
    return "unknown"


def get_agent_budgets(
    *,
    agents: Optional[Sequence[str]] = None,
    home: Optional[Path] = None,
    data_dir: Optional[Path] = None,
    include_live_cli: bool = True,
    low_threshold: Optional[float] = None,
    model: str = "",
    agy_bin: Optional[str] = None,
    claude_bin: Optional[str] = None,
    codex_bin: Optional[str] = None,
    gemini_bin: Optional[str] = None,
    gemini_daily_requests: Optional[int] = None,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Collect unified quota/cooldown telemetry for the requested coding CLI agents."""
    ref_now = time.time() if now is None else float(now)
    threshold = _get_low_threshold(low_threshold)

    if agents:
        requested: List[str] = []
        for a in agents:
            clean = (a or "").strip().lower()
            if clean not in SUPPORTED_AGENTS:
                raise ValueError(f"Unsupported agent {a!r}; expected one of {SUPPORTED_AGENTS}")
            if clean not in requested:
                requested.append(clean)
    else:
        requested = list(SUPPORTED_AGENTS)

    bin_overrides = {
        "claude": claude_bin,
        "antigravity": agy_bin,
        "codex": codex_bin,
        "gemini": gemini_bin,
    }
    stored_map = ledger.get_stored_agent_quotas(data_dir=data_dir)
    out_agents: Dict[str, Dict[str, Any]] = {}

    for agent in requested:
        exe = resolve_agent_binary(agent, bin_overrides.get(agent))
        installed = bool(exe)

        if agent == "codex":
            passive = _read_codex_quota(home, ref_now)
        elif agent == "antigravity":
            passive = _read_antigravity_quota(
                home,
                ref_now,
                agy_bin=agy_bin,
                model=model,
                include_live_cli=include_live_cli,
            )
        elif agent == "claude":
            passive = _read_claude_quota(home, ref_now)
        else:
            passive = _read_gemini_quota(home, ref_now, daily_requests=gemini_daily_requests)

        window_left = passive.get("window_left_pct")
        weekly_left = passive.get("weekly_left_pct")
        resets_at = passive.get("resets_at")
        blocked_until = passive.get("blocked_until")
        source = str(passive.get("source") or "passive")
        note = str(passive.get("note") or "")

        stored = stored_map.get(agent)
        if stored:
            st_blocked = stored.get("blocked_until")
            st_reset = stored.get("resets_at")
            st_win = stored.get("window_left_pct")
            st_week = stored.get("weekly_left_pct")
            st_source = str(stored.get("source") or "manual")
            st_note = str(stored.get("note") or "")

            if st_blocked is not None and float(st_blocked) > ref_now:
                if blocked_until is None or float(st_blocked) >= float(blocked_until):
                    blocked_until = float(st_blocked)
                    source = st_source
                    if st_note:
                        note = st_note
                if st_reset is not None and float(st_reset) > ref_now:
                    resets_at = float(st_reset)
                elif resets_at is None or float(resets_at) <= ref_now:
                    resets_at = float(st_blocked)
            if window_left is None and st_win is not None:
                window_left = float(st_win)
                source = st_source
            if weekly_left is None and st_week is not None:
                weekly_left = float(st_week)
                source = st_source
            if resets_at is None and st_reset is not None and float(st_reset) > ref_now:
                resets_at = float(st_reset)

        if resets_at is not None and float(resets_at) <= ref_now:
            resets_at = None
        if blocked_until is not None and float(blocked_until) <= ref_now:
            blocked_until = None

        min_left = _compute_min_pct(window_left, weekly_left)
        status = _derive_status(
            min_left_pct=min_left,
            blocked_until=blocked_until,
            low_threshold=threshold,
            now=ref_now,
        )
        out_agents[agent] = {
            "agent": agent,
            "installed": installed,
            "executable": exe or "",
            "status": status,
            "eligible": bool(installed and status != "rate_limited"),
            "window_left_pct": window_left,
            "weekly_left_pct": weekly_left,
            "min_left_pct": min_left,
            "resets_at": _iso_utc(resets_at),
            "resets_at_epoch": resets_at,
            "blocked_until": _iso_utc(blocked_until),
            "blocked_until_epoch": blocked_until,
            "source": source,
            "note": note,
        }

    return {
        "checked_at": _iso_utc(ref_now),
        "low_threshold_pct": threshold,
        "agents": out_agents,
    }


def report_agent_limit(
    agent: str,
    *,
    reset_in_seconds: Optional[float] = None,
    resets_at: Optional[str] = None,
    error_text: str = "",
    window_left_pct: Optional[float] = None,
    weekly_left_pct: Optional[float] = None,
    note: str = "",
    source: str = "reported",
    clear: bool = False,
    data_dir: Optional[Path] = None,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Record a rate limit or quota update (or clear cooldown) in ``bridge.db``."""
    clean_agent = (agent or "").strip().lower()
    if clean_agent not in SUPPORTED_AGENTS:
        raise ValueError(f"Unsupported agent {agent!r}; expected one of {SUPPORTED_AGENTS}")
    if clear:
        return ledger.clear_agent_quota(clean_agent, data_dir=data_dir)

    ref_now = time.time() if now is None else float(now)
    reset_epoch: Optional[float] = None
    blocked_epoch: Optional[float] = None

    if reset_in_seconds is not None:
        rin = float(reset_in_seconds)
        if not math.isfinite(rin) or rin <= 0.0:
            raise ValueError(f"reset_in_seconds must be finite and > 0, got {reset_in_seconds!r}")
        reset_epoch = ref_now + rin
        blocked_epoch = reset_epoch
    elif resets_at is not None and str(resets_at).strip():
        parsed = _parse_iso_timestamp(str(resets_at))
        if parsed is None:
            raise ValueError(f"Could not parse resets_at timestamp: {resets_at!r}")
        reset_epoch = parsed
        if parsed > ref_now:
            blocked_epoch = parsed
    elif error_text:
        parsed = parse_reset_timestamp(error_text, now=ref_now)
        if parsed is not None:
            reset_epoch = parsed
            if parsed > ref_now:
                blocked_epoch = parsed

    if window_left_pct is None and weekly_left_pct is None and blocked_epoch is None:
        blocked_epoch = ref_now + DEFAULT_COOLDOWN_SECONDS
        if reset_epoch is None:
            reset_epoch = blocked_epoch

    min_left = _compute_min_pct(
        float(window_left_pct) if window_left_pct is not None else None,
        float(weekly_left_pct) if weekly_left_pct is not None else None,
    )
    status = _derive_status(
        min_left_pct=min_left,
        blocked_until=blocked_epoch,
        low_threshold=_get_low_threshold(None),
        now=ref_now,
    )

    eff_note = (note or "").strip()
    if not eff_note and error_text:
        eff_note = " ".join(error_text.split())[:160]

    row = ledger.record_agent_quota(
        clean_agent,
        status=status,
        window_left_pct=window_left_pct,
        weekly_left_pct=weekly_left_pct,
        resets_at=reset_epoch,
        blocked_until=blocked_epoch,
        source=source,
        note=eff_note,
        data_dir=data_dir,
    )
    return {
        "agent": clean_agent,
        "status": str(row["status"]),
        "window_left_pct": row["window_left_pct"],
        "weekly_left_pct": row["weekly_left_pct"],
        "resets_at": _iso_utc(row["resets_at"]),
        "resets_at_epoch": row["resets_at"],
        "blocked_until": _iso_utc(row["blocked_until"]),
        "blocked_until_epoch": row["blocked_until"],
        "source": row["source"],
        "note": row["note"],
    }


def _resolve_priority_order(priority_order: Optional[Sequence[str]]) -> List[str]:
    raw_items: List[str] = []
    if priority_order:
        raw_items = [str(x).strip().lower() for x in priority_order if str(x).strip()]
    else:
        env_val = os.environ.get("SESSION_BRIDGE_AGENT_PRIORITY", "").strip()
        if env_val:
            raw_items = [x.strip().lower() for x in env_val.split(",") if x.strip()]
    out: List[str] = []
    for item in raw_items:
        if item not in SUPPORTED_AGENTS:
            if priority_order:
                raise ValueError(f"Unsupported priority agent {item!r}, expected one of {SUPPORTED_AGENTS}")
            # Old environment settings may still refer to retired agents.
            continue
        if item not in out:
            out.append(item)
    for item in DEFAULT_PRIORITY_ORDER:
        if item not in out:
            out.append(item)
    return out


def select_best_agent(
    *,
    policy: str = "most_headroom",
    exclude: Sequence[str] = (),
    candidates: Optional[Sequence[str]] = None,
    priority_order: Optional[Sequence[str]] = None,
    min_headroom_pct: Optional[float] = None,
    require_installed: bool = True,
    budgets_snapshot: Optional[Dict[str, Any]] = None,
    home: Optional[Path] = None,
    data_dir: Optional[Path] = None,
    include_live_cli: bool = True,
    now: Optional[float] = None,
    **bin_overrides: Any,
) -> Dict[str, Any]:
    """Select and rank eligible coding CLI peers under the requested routing policy."""
    clean_policy = (policy or "most_headroom").strip().lower()
    if clean_policy not in VALID_ROUTING_POLICIES:
        raise ValueError(f"policy must be one of {VALID_ROUTING_POLICIES}, got {policy!r}")

    floor = _get_low_threshold(min_headroom_pct)
    prio = _resolve_priority_order(priority_order)
    prio_rank = {name: idx for idx, name in enumerate(prio)}
    excluded_set = {str(x).strip().lower() for x in (exclude or ()) if str(x).strip()}

    snapshot = budgets_snapshot or get_agent_budgets(
        agents=candidates,
        home=home,
        data_dir=data_dir,
        include_live_cli=include_live_cli,
        low_threshold=floor,
        now=now,
        **bin_overrides,
    )
    agents_map: Dict[str, Dict[str, Any]] = snapshot["agents"]
    cand_list = [str(c).strip().lower() for c in candidates] if candidates else list(agents_map.keys())

    eligible: List[Dict[str, Any]] = []
    skipped: Dict[str, str] = {}
    reset_candidates: List[float] = []

    for name in cand_list:
        info = agents_map.get(name)
        if info is None:
            skipped[name] = "unknown_agent"
            continue
        if name in excluded_set:
            skipped[name] = "excluded"
            continue
        if require_installed and not info.get("installed"):
            skipped[name] = "not_installed"
            continue
        if info.get("status") == "rate_limited":
            skipped[name] = "rate_limited"
            b_epoch = info.get("blocked_until_epoch") or info.get("resets_at_epoch")
            if b_epoch is not None:
                reset_candidates.append(float(b_epoch))
            continue
        eligible.append(info)

    def _sort_key(info: Dict[str, Any]) -> Tuple[Any, ...]:
        name = str(info["agent"])
        pct = info.get("min_left_pct")
        reset_ep = info.get("resets_at_epoch")
        p_idx = prio_rank.get(name, 999)

        if clean_policy == "most_headroom":
            if pct is not None and float(pct) >= floor:
                return (0, -float(pct), p_idx)
            if pct is None:
                return (1, 0.0, p_idx)
            return (2, -float(pct), p_idx)

        if clean_policy == "burn_expiring":
            if pct is not None and float(pct) >= floor and reset_ep is not None:
                return (0, float(reset_ep), -float(pct), p_idx)
            if pct is not None and float(pct) >= floor:
                return (1, 0.0, -float(pct), p_idx)
            if pct is None:
                return (2, 0.0, 0.0, p_idx)
            return (3, float(reset_ep) if reset_ep is not None else float("inf"), -float(pct), p_idx)

        # priority
        if info.get("status") in ("available", "unknown"):
            return (0, p_idx)
        return (1, p_idx)

    eligible.sort(key=_sort_key)
    # Check only until one agent starts, so a healthy first choice costs one probe.
    start_errors: Dict[str, str] = {}
    while include_live_cli and eligible and eligible[0].get("executable"):
        name = str(eligible[0]["agent"])
        start_error = probe_start_error(name, str(eligible[0]["executable"]))
        if not start_error:
            break
        skipped[name] = "cannot_start"
        start_errors[name] = start_error
        eligible.pop(0)

    ranked = [str(item["agent"]) for item in eligible]
    selected = ranked[0] if ranked else None
    earliest_reset = _iso_utc(min(reset_candidates)) if reset_candidates else None

    if selected is None:
        reason = "no eligible agent available"
        if earliest_reset:
            reason = f"all candidate agents unavailable or rate-limited (earliest reset {earliest_reset})"
        elif start_errors:
            reason = "no eligible agent available: " + "; ".join(start_errors.values())
    else:
        top = eligible[0]
        pct = top.get("min_left_pct")
        if clean_policy == "burn_expiring" and top.get("resets_at") and pct is not None:
            reason = f"{selected} has {pct:.0f}% left and resets soonest ({top['resets_at']})"
        elif pct is not None:
            reason = f"{selected} selected via {clean_policy} ({pct:.0f}% left, status={top['status']})"
        else:
            reason = f"{selected} selected via {clean_policy} (status={top['status']})"

    return {
        "selected": selected,
        "policy": clean_policy,
        "ranked": ranked,
        "reason": reason,
        "earliest_reset": earliest_reset,
        "skipped": skipped,
        "start_errors": start_errors,
        "budgets": agents_map,
    }
