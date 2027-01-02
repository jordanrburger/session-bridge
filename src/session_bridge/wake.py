"""Surface-aware peer wakeup with quota routing and failover for 4 coding CLIs."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from . import ledger, quota
from .adapters import antigravity, claude, codex, gemini

VALID_WAKE_MODES = ("auto", "resume", "spawn", "dispatch")
MAX_WAKE_DEPTH = 1


def _current_wake_depth() -> int:
    try:
        return int(os.environ.get("SESSION_BRIDGE_WAKE_DEPTH", "0").strip() or "0")
    except ValueError:
        return 0


# Session ID variables each CLI sets for the shell commands it runs.
_CALLER_SESSION_ENV = (
    ("claude", "CLAUDE_CODE_SESSION_ID"),
    ("antigravity", "ANTIGRAVITY_CONVERSATION_ID"),
    ("codex", "CODEX_THREAD_ID"),
)


def detect_caller(*, role_only: bool = False) -> str:
    """Return the calling agent as ``<role>:<session-id>``, or ``""`` when unclear.

    Nested CLIs inherit each other's variables, so more than one match is treated
    as unknown instead of guessing. ``role_only`` is for the MCP server, which
    keeps the session ID it was started with even after the session changes.
    """
    found = [
        (role, value)
        for role, value in ((r, os.environ.get(var, "").strip()) for r, var in _CALLER_SESSION_ENV)
        if value
    ]
    if len(found) != 1:
        return ""
    role, session_id = found[0]
    return role if role_only else f"{role}:{session_id}"


def _could_not_start(res: Dict[str, Any]) -> bool:
    return bool(res.get("not_started"))


def _should_fail_over(res: Dict[str, Any]) -> bool:
    """Only move on when the peer did no work: a limit, or it never started."""
    return res.get("status") == "rate_limited" or _could_not_start(res)


def _attempt(peer: str, res: Dict[str, Any]) -> Dict[str, Any]:
    out = {"peer": peer, "status": res.get("status"), "blocked_until": res.get("blocked_until")}
    if _could_not_start(res):
        out["not_started"] = True
        out["error"] = res.get("error")
    return out


def _handoff_note(prev_peer: str, prev_status: str, peer: str) -> str:
    why = "could not start" if prev_status == "not_started" else "hit a rate limit"
    return f"[Failover handoff: `{prev_peer}` {why}; continuing on `{peer}`.]"


def _exhausted_status(attempts: Sequence[Dict[str, Any]]) -> str:
    return "all_unavailable" if any(a.get("not_started") for a in attempts) else "all_rate_limited"


def _resolve_agy_binary(agy_bin: Optional[str] = None) -> Optional[str]:
    return quota.resolve_agent_binary("antigravity", agy_bin)


def _resolve_claude_binary(claude_bin: Optional[str] = None) -> Optional[str]:
    return quota.resolve_agent_binary("claude", claude_bin)


def _resolve_codex_binary(codex_bin: Optional[str] = None) -> Optional[str]:
    return quota.resolve_agent_binary("codex", codex_bin)


def _resolve_gemini_binary(gemini_bin: Optional[str] = None) -> Optional[str]:
    return quota.resolve_agent_binary("gemini", gemini_bin)


def build_claude_spawn_prompt(
    *,
    target_id: str = "",
    reply_to: str = "antigravity",
    blind: bool = False,
    custom_prompt: str = "",
    task_slug: str = "",
    target_name: str = "",
    workspace: str = "",
) -> str:
    """Build a self-contained prompt for a fresh headless Claude Code responder turn."""
    lines: List[str] = [
        "You were woken via session-bridge to handle a cross-agent inbox request.",
        "",
        "Follow these steps:",
    ]
    if target_id:
        lines.append(
            f"1. Call `bridge_check_inbox(target=\"claude\", session_id=\"{target_id}\")` "
            "to read and acknowledge the waiting request(s)."
        )
        if blind:
            lines.append(
                f"2. BLIND MODE ENABLED: Do NOT call `read_claude_session` or inspect prior "
                f"conclusions from `{target_id}`. Analyze independently from source files and data only."
            )
        else:
            name_hint = f" ({target_name})" if target_name else ""
            lines.append(
                f"2. If you need prior context from the original Claude Code session{name_hint}, "
                f"call `read_claude_session(session=\"{target_id}\", mode=\"handoff\")`."
            )
    elif workspace.strip():
        lines.append(
            f"1. Call `bridge_check_inbox(target=\"claude\", workspace=\"{workspace.strip()}\")` "
            "to read waiting requests."
        )
    else:
        lines.append(
            "1. Call `bridge_check_inbox(target=\"claude\", include_broadcasts=True)` to read waiting requests."
        )

    step_num = 3 if target_id else 2
    if custom_prompt.strip():
        lines.append(f"{step_num}. Request focus: {custom_prompt.strip()}")
        step_num += 1
    if task_slug.strip():
        lines.append(
            f"{step_num}. Check `ledger_list_tasks(slug=\"{task_slug.strip()}\")` and update it if needed."
        )
        step_num += 1

    task_arg = f", task_slug=\"{task_slug.strip()}\"" if task_slug.strip() else ""
    lines.append(
        f"{step_num}. Send your complete findings/reply back to `{reply_to}` using "
        f"`bridge_send_message(recipient=\"{reply_to}\", sender=\"claude:wake\"{task_arg}, ...)`."
    )
    if target_id:
        step_num += 1
        lines.append(
            f"{step_num}. Also leave a brief `kind=\"note\"` summary addressed to "
            f"`recipient=\"claude:{target_id}\"` so the original Claude Code session sees what was done on its next turn."
        )
    return "\n".join(lines)


def _build_claude_resume_prompt(
    target_id: str,
    reply_to: str,
    custom_prompt: str,
    task_slug: str,
    workspace: str = "",
) -> str:
    if custom_prompt.strip():
        return custom_prompt.strip()
    ws_arg = f', workspace="{workspace.strip()}"' if workspace.strip() else ""
    task_hint = f" for task `{task_slug.strip()}`" if task_slug.strip() else ""
    return (
        f"Check your session-bridge inbox (`bridge_check_inbox(target=\"claude\", "
        f"session_id=\"{target_id}\"{ws_arg})`){task_hint}, handle the waiting request, and reply to `{reply_to}` "
        f"via `bridge_send_message`."
    )


def build_spawn_prompt(
    *,
    target_id: str = "",
    reply_to: str = "claude",
    blind: bool = False,
    custom_prompt: str = "",
    task_slug: str = "",
    target_title: str = "",
    workspace: str = "",
) -> str:
    """Build a self-contained prompt for a fresh Antigravity responder turn."""
    lines: List[str] = [
        "You were woken via session-bridge to handle a cross-agent inbox request.",
        "",
        "Follow these steps:",
    ]
    if target_id:
        lines.append(
            f"1. Call `bridge_check_inbox(target=\"antigravity\", session_id=\"{target_id}\")` "
            "to read and acknowledge the waiting request(s)."
        )
        if blind:
            lines.append(
                f"2. BLIND MODE ENABLED: Do NOT call `read_antigravity_session` or inspect prior "
                f"conclusions from `{target_id}`. Analyze independently from source files and data only."
            )
        else:
            title_hint = f" ({target_title})" if target_title else ""
            lines.append(
                f"2. If you need prior context from the original Antigravity conversation{title_hint}, "
                f"call `read_antigravity_session(session=\"{target_id}\", mode=\"handoff\")`."
            )
    elif workspace.strip():
        lines.append(
            f"1. Call `bridge_check_inbox(target=\"antigravity\", workspace=\"{workspace.strip()}\")` "
            "to read waiting requests."
        )
    else:
        lines.append(
            "1. Call `bridge_check_inbox(target=\"antigravity\", include_broadcasts=True)` to read waiting requests."
        )

    step_num = 3 if target_id else 2
    if custom_prompt.strip():
        lines.append(f"{step_num}. Request focus: {custom_prompt.strip()}")
        step_num += 1
    if task_slug.strip():
        lines.append(
            f"{step_num}. Check `ledger_list_tasks(slug=\"{task_slug.strip()}\")` and update it if needed."
        )
        step_num += 1

    task_arg = f", task_slug=\"{task_slug.strip()}\"" if task_slug.strip() else ""
    lines.append(
        f"{step_num}. Send your complete findings/reply back to `{reply_to}` using "
        f"`bridge_send_message(recipient=\"{reply_to}\", sender=\"antigravity:wake\"{task_arg}, ...)`."
    )
    if target_id:
        step_num += 1
        lines.append(
            f"{step_num}. Also leave a brief `kind=\"note\"` summary addressed to "
            f"`recipient=\"{target_id}\"` so the original Antigravity App conversation sees what was done on its next turn."
        )
    return "\n".join(lines)


def _build_resume_prompt(target_id: str, reply_to: str, custom_prompt: str, task_slug: str) -> str:
    if custom_prompt.strip():
        return custom_prompt.strip()
    task_hint = f" for task `{task_slug.strip()}`" if task_slug.strip() else ""
    return (
        f"Check your session-bridge inbox (`bridge_check_inbox(target=\"antigravity\", "
        f"session_id=\"{target_id}\")`){task_hint}, handle the waiting request, and reply to `{reply_to}` "
        f"via `bridge_send_message`."
    )


def _build_generic_spawn_prompt(
    peer: str,
    *,
    target_id: str = "",
    reply_to: str = "claude",
    blind: bool = False,
    custom_prompt: str = "",
    task_slug: str = "",
    target_title: str = "",
    workspace: str = "",
) -> str:
    read_tool = f"read_{peer}_session"
    lines: List[str] = [
        "You were woken via session-bridge to handle a cross-agent inbox request.",
        "",
        "Follow these steps:",
    ]
    if target_id:
        lines.append(
            f"1. Call `bridge_check_inbox(target=\"{peer}\", session_id=\"{target_id}\")` "
            "to read and acknowledge the waiting request(s)."
        )
        if blind:
            lines.append(
                f"2. BLIND MODE ENABLED: Do NOT call `{read_tool}` or inspect prior "
                f"conclusions from `{target_id}`. Analyze independently from source files and data only."
            )
        else:
            title_hint = f" ({target_title})" if target_title else ""
            lines.append(
                f"2. If you need prior context from the original {peer} session{title_hint}, "
                f"call `{read_tool}(session=\"{target_id}\", mode=\"handoff\")`."
            )
    elif workspace.strip():
        lines.append(
            f"1. Call `bridge_check_inbox(target=\"{peer}\", workspace=\"{workspace.strip()}\")` "
            "to read waiting requests."
        )
    else:
        lines.append(
            f"1. Call `bridge_check_inbox(target=\"{peer}\", include_broadcasts=True)` to read waiting requests."
        )

    step_num = 3 if target_id else 2
    if custom_prompt.strip():
        lines.append(f"{step_num}. Request focus: {custom_prompt.strip()}")
        step_num += 1
    if task_slug.strip():
        lines.append(
            f"{step_num}. Check `ledger_list_tasks(slug=\"{task_slug.strip()}\")` and update it if needed."
        )
        step_num += 1

    task_arg = f", task_slug=\"{task_slug.strip()}\"" if task_slug.strip() else ""
    lines.append(
        f"{step_num}. Send your complete findings/reply back to `{reply_to}` using "
        f"`bridge_send_message(recipient=\"{reply_to}\", sender=\"{peer}:wake\"{task_arg}, ...)`."
    )
    if target_id:
        step_num += 1
        lines.append(
            f"{step_num}. Also leave a brief `kind=\"note\"` summary addressed to "
            f"`recipient=\"{peer}:{target_id}\"` so the original {peer} session sees what was done on its next turn."
        )
    return "\n".join(lines)


def build_codex_spawn_prompt(
    *,
    target_id: str = "",
    reply_to: str = "claude",
    blind: bool = False,
    custom_prompt: str = "",
    task_slug: str = "",
    target_title: str = "",
    workspace: str = "",
) -> str:
    """Build a self-contained prompt for a fresh headless Codex CLI responder turn."""
    return _build_generic_spawn_prompt(
        "codex",
        target_id=target_id,
        reply_to=reply_to,
        blind=blind,
        custom_prompt=custom_prompt,
        task_slug=task_slug,
        target_title=target_title,
        workspace=workspace,
    )


def _build_codex_resume_prompt(
    target_id: str,
    reply_to: str,
    custom_prompt: str,
    task_slug: str,
    workspace: str = "",
) -> str:
    if custom_prompt.strip():
        return custom_prompt.strip()
    ws_arg = f', workspace="{workspace.strip()}"' if workspace.strip() else ""
    task_hint = f" for task `{task_slug.strip()}`" if task_slug.strip() else ""
    return (
        f"Check your session-bridge inbox (`bridge_check_inbox(target=\"codex\", "
        f"session_id=\"{target_id}\"{ws_arg})`){task_hint}, handle the waiting request, and reply to `{reply_to}` "
        f"via `bridge_send_message`."
    )


def build_gemini_spawn_prompt(
    *,
    target_id: str = "",
    reply_to: str = "claude",
    blind: bool = False,
    custom_prompt: str = "",
    task_slug: str = "",
    target_title: str = "",
    workspace: str = "",
) -> str:
    """Build a self-contained prompt for a fresh headless Gemini CLI responder turn."""
    return _build_generic_spawn_prompt(
        "gemini",
        target_id=target_id,
        reply_to=reply_to,
        blind=blind,
        custom_prompt=custom_prompt,
        task_slug=task_slug,
        target_title=target_title,
        workspace=workspace,
    )


def _build_gemini_resume_prompt(
    target_id: str,
    reply_to: str,
    custom_prompt: str,
    task_slug: str,
    workspace: str = "",
) -> str:
    if custom_prompt.strip():
        return custom_prompt.strip()
    ws_arg = f', workspace="{workspace.strip()}"' if workspace.strip() else ""
    task_hint = f" for task `{task_slug.strip()}`" if task_slug.strip() else ""
    return (
        f"Check your session-bridge inbox (`bridge_check_inbox(target=\"gemini\", "
        f"session_id=\"{target_id}\"{ws_arg})`){task_hint}, handle the waiting request, and reply to `{reply_to}` "
        f"via `bridge_send_message`."
    )


def _execute_wake_process(
    *,
    cmd: List[str],
    prompt_text: str,
    resolved_mode: str,
    target_peer: str,
    clean_target: str,
    target_id: str,
    target_surface: str,
    blind: bool,
    depth: int,
    timeout_seconds: int,
    dry_run: bool,
    background: bool,
    cwd: Optional[str] = None,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    res = _run_wake_process(
        cmd=cmd,
        prompt_text=prompt_text,
        resolved_mode=resolved_mode,
        target_peer=target_peer,
        clean_target=clean_target,
        target_id=target_id,
        target_surface=target_surface,
        blind=blind,
        depth=depth,
        timeout_seconds=timeout_seconds,
        dry_run=dry_run,
        background=background,
        cwd=cwd,
        data_dir=data_dir,
    )
    if res["status"] == "failed" and res.get("returncode") is not None:
        if target_peer == "gemini" and res["returncode"] == gemini.UNTRUSTED_FOLDER_EXIT_CODE:
            start_error: Optional[str] = (
                f"Gemini CLI does not trust `{cwd or os.getcwd()}`, so it did not start. {gemini.TRUST_HELP}"
            )
        else:
            start_error = quota.probe_start_error(target_peer, cmd[0])
        if start_error:
            res["not_started"] = True
            res["error"] = start_error
    return res


def _run_wake_process(
    *,
    cmd: List[str],
    prompt_text: str,
    resolved_mode: str,
    target_peer: str,
    clean_target: str,
    target_id: str,
    target_surface: str,
    blind: bool,
    depth: int,
    timeout_seconds: int,
    dry_run: bool,
    background: bool,
    cwd: Optional[str] = None,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    if dry_run:
        return {
            "status": "dry_run",
            "mode": resolved_mode,
            "target_peer": target_peer,
            "target": clean_target,
            "target_id": target_id,
            "target_surface": target_surface,
            "blind": bool(blind),
            "command": cmd,
            "prompt": prompt_text,
        }

    child_env = os.environ.copy()
    child_env["SESSION_BRIDGE_WAKE_DEPTH"] = str(depth + 1)
    child_env["SESSION_BRIDGE_DISABLE_HOOK"] = "1"
    if data_dir is not None:
        child_env["SESSION_BRIDGE_DIR"] = str(data_dir)

    if background:
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=cwd,
                env=child_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            return {
                "status": "failed",
                "mode": resolved_mode,
                "target_peer": target_peer,
                "target_id": target_id,
                "target_surface": target_surface,
                "blind": bool(blind),
                "not_started": True,
                "error": str(exc),
            }
        return {
            "status": "spawned_background",
            "mode": resolved_mode,
            "target_peer": target_peer,
            "pid": proc.pid,
            "target_id": target_id,
            "target_surface": target_surface,
            "blind": bool(blind),
        }

    run_timeout = max(30, int(timeout_seconds)) if target_peer == "claude" else max(30, int(timeout_seconds) + 30)
    try:
        proc_res = subprocess.run(
            cmd,
            cwd=cwd,
            env=child_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=run_timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {
            "status": "timeout",
            "mode": resolved_mode,
            "target_peer": target_peer,
            "target_id": target_id,
            "target_surface": target_surface,
            "error": f"{target_peer} timed out after {run_timeout}s",
        }
    except OSError as exc:
        return {
            "status": "failed",
            "mode": resolved_mode,
            "target_peer": target_peer,
            "target_id": target_id,
            "target_surface": target_surface,
            "blind": bool(blind),
            "not_started": True,
            "error": str(exc),
        }

    stdout_text = proc_res.stdout or ""
    stderr_text = proc_res.stderr or ""
    combined = f"{stdout_text}\n{stderr_text}"
    limit_hit = quota.detect_rate_limit(combined, exit_code=proc_res.returncode)
    if limit_hit is not None:
        recorded = None
        try:
            recorded = quota.report_agent_limit(
                target_peer,
                resets_at=quota._iso_utc(limit_hit["resets_at"]) if limit_hit.get("resets_at") is not None else None,
                error_text=combined,
                note=str(limit_hit["reason"]),
                source="wake_limit",
                data_dir=data_dir,
            )
        except Exception:
            recorded = None
        blocked_iso = (
            recorded["blocked_until"]
            if recorded and recorded.get("blocked_until")
            else quota._iso_utc(limit_hit["blocked_until"])
        )
        return {
            "status": "rate_limited",
            "mode": resolved_mode,
            "target_peer": target_peer,
            "returncode": proc_res.returncode,
            "target_id": target_id,
            "target_surface": target_surface,
            "blind": bool(blind),
            "rate_limit": limit_hit,
            "blocked_until": blocked_iso,
            "stdout": stdout_text[-4000:] if stdout_text else "",
            "stderr": stderr_text[-2000:] if stderr_text else "",
        }

    return {
        "status": "completed" if proc_res.returncode == 0 else "failed",
        "mode": resolved_mode,
        "target_peer": target_peer,
        "returncode": proc_res.returncode,
        "target_id": target_id,
        "target_surface": target_surface,
        "blind": bool(blind),
        "stdout": stdout_text[-4000:] if stdout_text else "",
        "stderr": stderr_text[-2000:] if stderr_text else "",
    }


def _wake_claude(
    *,
    clean_target: str,
    clean_mode: str,
    target_meta: Optional[Dict[str, Any]],
    reply_to: str,
    prompt: str,
    blind: bool,
    model: str,
    workspace: str,
    task_slug: str,
    timeout_seconds: int,
    dry_run: bool,
    background: bool,
    claude_bin: Optional[str],
    data_dir: Optional[Path],
) -> Dict[str, Any]:
    target_id = str(target_meta["session_id"]) if target_meta else (
        "" if clean_target.lower() in ("claude", "claude:") else clean_target.split(":", 1)[-1].strip()
    )
    target_name = str(target_meta.get("name") or "") if target_meta else ""
    target_cwd = str(target_meta.get("cwd") or "") if target_meta else ""
    is_busy = bool(target_meta and target_meta.get("live") and target_meta.get("status") == "busy")
    target_surface = "claude_busy" if is_busy else "claude"

    if clean_mode == "dispatch":
        return {
            "status": "error",
            "mode": "dispatch",
            "target_peer": "claude",
            "error": "dispatch mode is only for Antigravity in-App agy-dispatcher; use mode='resume' or 'spawn' for Claude Code.",
        }

    if clean_mode == "auto":
        resolved_mode = "resume" if (target_id and not blind and not is_busy) else "spawn"
    else:
        resolved_mode = clean_mode

    if resolved_mode == "resume":
        if not target_id:
            return {
                "status": "error",
                "mode": "resume",
                "target_peer": "claude",
                "error": "resume mode requires a Claude Code session ID, 6+ char prefix, name, or PID.",
            }
        if is_busy:
            return {
                "status": "error",
                "mode": "resume",
                "target_peer": "claude",
                "target_surface": target_surface,
                "error": (
                    f"Claude Code session `{target_id}` is currently busy; "
                    "use mode='spawn' for an isolated headless turn or wait until it is idle."
                ),
            }
        if blind:
            return {
                "status": "error",
                "mode": "resume",
                "target_peer": "claude",
                "target_surface": target_surface,
                "error": "blind=true cannot use mode='resume' because it loads prior session history; use mode='spawn'.",
            }

    depth = _current_wake_depth()
    if depth >= MAX_WAKE_DEPTH and not dry_run:
        return {
            "status": "blocked_by_wake_depth",
            "mode": resolved_mode,
            "target_peer": "claude",
            "wake_depth": depth,
            "max_wake_depth": MAX_WAKE_DEPTH,
            "error": "Refusing recursive headless wake (SESSION_BRIDGE_WAKE_DEPTH limit reached).",
        }

    claude_exe = _resolve_claude_binary(claude_bin)
    if not claude_exe:
        return {
            "status": "error",
            "mode": resolved_mode,
            "target_peer": "claude",
            "not_started": True,
            "error": "Could not find `claude` executable on PATH or ~/.local/bin/claude.",
        }

    eff_workspace = workspace.strip() or target_cwd
    if resolved_mode == "resume":
        prompt_text = _build_claude_resume_prompt(target_id, reply_to, prompt, task_slug, eff_workspace)
        cmd = [claude_exe, "--resume", target_id, "--print", prompt_text]
    else:
        prompt_text = build_claude_spawn_prompt(
            target_id=target_id,
            reply_to=reply_to,
            blind=blind,
            custom_prompt=prompt,
            task_slug=task_slug,
            target_name=target_name,
            workspace=eff_workspace,
        )
        cmd = [claude_exe, "--print", prompt_text]

    if model.strip():
        cmd.extend(["--model", model.strip()])
    if workspace.strip():
        cmd.extend(["--add-dir", workspace.strip()])

    cwd_arg: Optional[str] = None
    if eff_workspace:
        try:
            if Path(eff_workspace).is_dir():
                cwd_arg = eff_workspace
        except OSError:
            cwd_arg = None

    return _execute_wake_process(
        cmd=cmd,
        prompt_text=prompt_text,
        resolved_mode=resolved_mode,
        target_peer="claude",
        clean_target=clean_target,
        target_id=target_id,
        target_surface=target_surface,
        blind=blind,
        depth=depth,
        timeout_seconds=timeout_seconds,
        dry_run=dry_run,
        background=background,
        cwd=cwd_arg,
        data_dir=data_dir,
    )


def _wake_codex(
    *,
    clean_target: str,
    clean_mode: str,
    target_meta: Optional[Dict[str, Any]],
    reply_to: str,
    prompt: str,
    blind: bool,
    model: str,
    workspace: str,
    task_slug: str,
    timeout_seconds: int,
    dry_run: bool,
    background: bool,
    codex_bin: Optional[str],
    data_dir: Optional[Path],
) -> Dict[str, Any]:
    target_id = str(target_meta["session_id"]) if target_meta else (
        "" if clean_target.lower() in ("codex", "codex:") else clean_target.split(":", 1)[-1].strip()
    )
    target_title = str(target_meta.get("title") or "") if target_meta else ""
    target_cwd = str(target_meta.get("cwd") or "") if target_meta else ""

    if clean_mode == "dispatch":
        return {
            "status": "error",
            "mode": "dispatch",
            "target_peer": "codex",
            "error": "dispatch mode is only for Antigravity in-App agy-dispatcher; use mode='resume' or 'spawn' for Codex CLI.",
        }

    resolved_mode = ("resume" if (target_id and not blind) else "spawn") if clean_mode == "auto" else clean_mode

    if resolved_mode == "resume":
        if not target_id:
            return {
                "status": "error",
                "mode": "resume",
                "target_peer": "codex",
                "error": "resume mode requires a Codex session ID or 6+ char prefix.",
            }
        if blind:
            return {
                "status": "error",
                "mode": "resume",
                "target_peer": "codex",
                "target_surface": "codex",
                "error": "blind=true cannot use mode='resume' because it loads prior session history; use mode='spawn'.",
            }

    depth = _current_wake_depth()
    if depth >= MAX_WAKE_DEPTH and not dry_run:
        return {
            "status": "blocked_by_wake_depth",
            "mode": resolved_mode,
            "target_peer": "codex",
            "wake_depth": depth,
            "max_wake_depth": MAX_WAKE_DEPTH,
            "error": "Refusing recursive headless wake (SESSION_BRIDGE_WAKE_DEPTH limit reached).",
        }

    codex_exe = _resolve_codex_binary(codex_bin)
    if not codex_exe:
        return {
            "status": "error",
            "mode": resolved_mode,
            "target_peer": "codex",
            "not_started": True,
            "error": "Could not find `codex` executable on PATH or standard install locations.",
        }

    eff_workspace = workspace.strip() or target_cwd
    if resolved_mode == "resume":
        prompt_text = _build_codex_resume_prompt(target_id, reply_to, prompt, task_slug, eff_workspace)
        cmd = [codex_exe, "exec", "resume", target_id, prompt_text]
    else:
        prompt_text = build_codex_spawn_prompt(
            target_id=target_id,
            reply_to=reply_to,
            blind=blind,
            custom_prompt=prompt,
            task_slug=task_slug,
            target_title=target_title,
            workspace=eff_workspace,
        )
        cmd = [codex_exe, "exec", "--sandbox", "workspace-write", prompt_text]

    if model.strip():
        cmd.extend(["-m", model.strip()])
    cwd_arg: Optional[str] = None
    if eff_workspace:
        try:
            if Path(eff_workspace).is_dir():
                cwd_arg = eff_workspace
                if resolved_mode == "spawn":
                    cmd.extend(["-C", eff_workspace])
        except OSError:
            cwd_arg = None

    return _execute_wake_process(
        cmd=cmd,
        prompt_text=prompt_text,
        resolved_mode=resolved_mode,
        target_peer="codex",
        clean_target=clean_target,
        target_id=target_id,
        target_surface="codex",
        blind=blind,
        depth=depth,
        timeout_seconds=timeout_seconds,
        dry_run=dry_run,
        background=background,
        cwd=cwd_arg,
        data_dir=data_dir,
    )


def _wake_gemini(
    *,
    clean_target: str,
    clean_mode: str,
    target_meta: Optional[Dict[str, Any]],
    reply_to: str,
    prompt: str,
    blind: bool,
    model: str,
    workspace: str,
    task_slug: str,
    timeout_seconds: int,
    dry_run: bool,
    background: bool,
    gemini_bin: Optional[str],
    home: Optional[Path],
    data_dir: Optional[Path],
) -> Dict[str, Any]:
    target_id = str(target_meta["session_id"]) if target_meta else (
        "" if clean_target.lower() in ("gemini", "gemini:") else clean_target.split(":", 1)[-1].strip()
    )
    target_title = str(target_meta.get("title") or "") if target_meta else ""
    target_cwd = str(target_meta.get("cwd") or "") if target_meta else ""

    if clean_mode == "dispatch":
        return {
            "status": "error",
            "mode": "dispatch",
            "target_peer": "gemini",
            "error": "dispatch mode is only for Antigravity in-App agy-dispatcher; use mode='resume' or 'spawn' for Gemini CLI.",
        }

    resolved_mode = ("resume" if (target_id and not blind) else "spawn") if clean_mode == "auto" else clean_mode

    if resolved_mode == "resume":
        if not target_id:
            return {
                "status": "error",
                "mode": "resume",
                "target_peer": "gemini",
                "error": "resume mode requires a Gemini CLI session ID or 6+ char prefix.",
            }
        if blind:
            return {
                "status": "error",
                "mode": "resume",
                "target_peer": "gemini",
                "target_surface": "gemini",
                "error": "blind=true cannot use mode='resume' because it loads prior session history; use mode='spawn'.",
            }

    depth = _current_wake_depth()
    if depth >= MAX_WAKE_DEPTH and not dry_run:
        return {
            "status": "blocked_by_wake_depth",
            "mode": resolved_mode,
            "target_peer": "gemini",
            "wake_depth": depth,
            "max_wake_depth": MAX_WAKE_DEPTH,
            "error": "Refusing recursive headless wake (SESSION_BRIDGE_WAKE_DEPTH limit reached).",
        }

    gemini_exe = _resolve_gemini_binary(gemini_bin)
    if not gemini_exe:
        return {
            "status": "error",
            "mode": resolved_mode,
            "target_peer": "gemini",
            "not_started": True,
            "error": "Could not find `gemini` executable on PATH or standard install locations.",
        }

    eff_workspace = workspace.strip() or target_cwd
    if resolved_mode == "resume":
        prompt_text = _build_gemini_resume_prompt(target_id, reply_to, prompt, task_slug, eff_workspace)
        cmd = [gemini_exe, "--resume", target_id, "--prompt", prompt_text]
    else:
        prompt_text = build_gemini_spawn_prompt(
            target_id=target_id,
            reply_to=reply_to,
            blind=blind,
            custom_prompt=prompt,
            task_slug=task_slug,
            target_title=target_title,
            workspace=eff_workspace,
        )
        cmd = [gemini_exe, "--prompt", prompt_text]

    if model.strip():
        cmd.extend(["--model", model.strip()])
    cwd_arg: Optional[str] = None
    if eff_workspace:
        try:
            if Path(eff_workspace).is_dir():
                cwd_arg = eff_workspace
                cmd.extend(["--include-directories", eff_workspace])
        except OSError:
            cwd_arg = None

    trust_warning = gemini.folder_trust_warning(cwd_arg or os.getcwd(), home=home)
    res = _execute_wake_process(
        cmd=cmd,
        prompt_text=prompt_text,
        resolved_mode=resolved_mode,
        target_peer="gemini",
        clean_target=clean_target,
        target_id=target_id,
        target_surface="gemini",
        blind=blind,
        depth=depth,
        timeout_seconds=timeout_seconds,
        dry_run=dry_run,
        background=background,
        cwd=cwd_arg,
        data_dir=data_dir,
    )
    if trust_warning and res["status"] in ("dry_run", "spawned_background"):
        res["warning"] = trust_warning
    return res


def _default_reply_to(peer_kind: str) -> str:
    return "antigravity" if peer_kind == "claude" else "claude"


def _wake_single_peer(clean_target: str, *, reply_to: str, caller: str, **kwargs: Any) -> Dict[str, Any]:
    """Wake one peer and report where its reply will go."""
    requested = reply_to.strip() or caller.strip()
    res = _wake_resolved_peer(clean_target, reply_to=requested, **kwargs)
    if res.get("status") in ("error", "already_live_watcher", "blocked_by_wake_depth"):
        return res
    eff_reply_to = requested or _default_reply_to(str(res.get("target_peer") or ""))
    res["reply_to"] = eff_reply_to
    if not reply_to.strip() and ":" not in eff_reply_to:
        res["reply_to_note"] = (
            f"Could not tell which session is asking, so the reply goes to any `{eff_reply_to}` session. "
            "Pass reply_to / --reply-to as <role>:<session-id> to get it back in yours."
        )
    return res


def _wake_resolved_peer(
    clean_target: str,
    *,
    clean_mode: str,
    reply_to: str,
    prompt: str,
    blind: bool,
    model: str,
    workspace: str,
    task_slug: str,
    title: str,
    timeout_seconds: int,
    dry_run: bool,
    background: bool,
    agy_bin: Optional[str],
    claude_bin: Optional[str],
    codex_bin: Optional[str],
    gemini_bin: Optional[str],
    home: Optional[Path],
    data_dir: Optional[Path],
) -> Dict[str, Any]:
    rec_role, rec_sid = ledger._split_recipient(clean_target)
    peer_kind = "antigravity"
    target_meta: Optional[Dict[str, Any]] = None

    if rec_role == "claude":
        peer_kind = "claude"
        if rec_sid:
            target_meta = claude.resolve_claude_target(rec_sid, home=home)
    elif rec_role == "codex":
        peer_kind = "codex"
        if rec_sid:
            target_meta = codex.resolve_codex_target(rec_sid, home=home)
    elif rec_role == "gemini":
        peer_kind = "gemini"
        if rec_sid:
            target_meta = gemini.resolve_gemini_target(rec_sid, home=home)
    elif rec_role == "antigravity" or clean_target.lower() == "agy":
        peer_kind = "antigravity"
        if rec_sid and len(rec_sid) >= 6:
            target_meta = antigravity.resolve_antigravity_target(rec_sid, home=home)
    elif len(clean_target) >= 6:
        target_meta = antigravity.resolve_antigravity_target(clean_target, home=home)
        if target_meta is not None:
            peer_kind = "antigravity"
        else:
            claude_meta = claude.resolve_claude_target(clean_target, home=home)
            if claude_meta is not None:
                peer_kind = "claude"
                target_meta = claude_meta
            else:
                codex_meta = codex.resolve_codex_target(clean_target, home=home)
                if codex_meta is not None:
                    peer_kind = "codex"
                    target_meta = codex_meta
                else:
                    gemini_meta = gemini.resolve_gemini_target(clean_target, home=home)
                    if gemini_meta is not None:
                        peer_kind = "gemini"
                        target_meta = gemini_meta

    eff_reply_to = reply_to.strip() or _default_reply_to(peer_kind)

    live_inbox = [
        w for w in ledger.list_watchers(data_dir=data_dir, kind="inbox")
        if ledger._recipient_matches(clean_target, w["target"], w["session_prefix"])
    ]
    if clean_mode == "auto" and live_inbox:
        if peer_kind == "claude":
            surface_hint = (
                "claude_busy" if (target_meta and target_meta.get("live") and target_meta.get("status") == "busy") else "claude"
            )
        elif peer_kind in ("codex", "gemini"):
            surface_hint = peer_kind
        else:
            surface_hint = str(target_meta["surface"]) if target_meta else ""
        return {
            "status": "already_live_watcher",
            "target": clean_target,
            "target_peer": peer_kind,
            "target_surface": surface_hint,
            "watcher_pids": [int(w["pid"]) for w in live_inbox],
            "note": "An active wait-inbox watcher is already running for this target; bridge_send_message will wake it directly.",
        }

    if peer_kind == "claude":
        return _wake_claude(
            clean_target=clean_target,
            clean_mode=clean_mode,
            target_meta=target_meta,
            reply_to=eff_reply_to,
            prompt=prompt,
            blind=blind,
            model=model,
            workspace=workspace,
            task_slug=task_slug,
            timeout_seconds=timeout_seconds,
            dry_run=dry_run,
            background=background,
            claude_bin=claude_bin,
            data_dir=data_dir,
        )
    if peer_kind == "codex":
        return _wake_codex(
            clean_target=clean_target,
            clean_mode=clean_mode,
            target_meta=target_meta,
            reply_to=eff_reply_to,
            prompt=prompt,
            blind=blind,
            model=model,
            workspace=workspace,
            task_slug=task_slug,
            timeout_seconds=timeout_seconds,
            dry_run=dry_run,
            background=background,
            codex_bin=codex_bin,
            data_dir=data_dir,
        )
    if peer_kind == "gemini":
        return _wake_gemini(
            clean_target=clean_target,
            clean_mode=clean_mode,
            target_meta=target_meta,
            reply_to=eff_reply_to,
            prompt=prompt,
            blind=blind,
            model=model,
            workspace=workspace,
            task_slug=task_slug,
            timeout_seconds=timeout_seconds,
            dry_run=dry_run,
            background=background,
            gemini_bin=gemini_bin,
            home=home,
            data_dir=data_dir,
        )

    target_id = str(target_meta["conversation_id"]) if target_meta else (
        "" if clean_target.lower() in ("antigravity", "agy") else (rec_sid or clean_target)
    )
    target_surface = str(target_meta["surface"]) if target_meta else ""
    target_title = str(target_meta["title"]) if target_meta else ""

    live_dispatchers = ledger.list_dispatchers(data_dir=data_dir)

    if clean_mode == "auto":
        if target_surface == "cli":
            resolved_mode = "resume"
        elif live_dispatchers:
            resolved_mode = "dispatch"
        else:
            resolved_mode = "spawn"
    else:
        resolved_mode = clean_mode

    if resolved_mode == "dispatch":
        if not live_dispatchers:
            return {
                "status": "error",
                "mode": "dispatch",
                "error": (
                    "No active in-App `agy-dispatcher` is running. Start `session-bridge agy-dispatcher` "
                    "inside an Antigravity App session, or use `mode='spawn'` for a headless `agy --print` turn."
                ),
            }
        payload = {
            "target_session": target_id,
            "target_title": target_title,
            "reply_to": eff_reply_to,
            "blind": bool(blind),
            "model": model,
            "workspace": workspace,
            "task_slug": task_slug,
            "title": title,
            "prompt": prompt,
        }
        if dry_run:
            return {
                "status": "dry_run",
                "mode": "dispatch",
                "target_peer": "antigravity",
                "target_surface": target_surface,
                "dispatcher_pids": [int(w["pid"]) for w in live_dispatchers],
                "payload": payload,
            }
        sent = ledger.send_message(
            recipient="antigravity-dispatcher",
            sender=eff_reply_to,
            kind="wake_request",
            task_slug=task_slug,
            subject=f"Wake request for {target_id[:8] if target_id else 'antigravity'}",
            body=json.dumps(payload, ensure_ascii=False),
            data_dir=data_dir,
            home=home,
        )
        return {
            "status": "dispatched",
            "mode": "dispatch",
            "target_peer": "antigravity",
            "target_surface": target_surface,
            **sent,
        }

    if resolved_mode == "resume":
        if target_surface in ("app", "ide"):
            return {
                "status": "error",
                "mode": "resume",
                "target_surface": target_surface,
                "error": (
                    f"Target conversation `{target_id}` lives on surface `{target_surface}` "
                    "(not `cli`). `agy --conversation` only sees ~/.gemini/antigravity-cli and fails with "
                    "'trajectory not found' on App/IDE threads. Use `mode='spawn'` or `mode='dispatch'`."
                ),
            }
        if not target_id:
            return {
                "status": "error",
                "mode": "resume",
                "error": "resume mode requires a CLI conversation ID or 6+ char prefix.",
            }

    depth = _current_wake_depth()
    if depth >= MAX_WAKE_DEPTH and not dry_run:
        return {
            "status": "blocked_by_wake_depth",
            "mode": resolved_mode,
            "wake_depth": depth,
            "max_wake_depth": MAX_WAKE_DEPTH,
            "error": "Refusing recursive headless wake (SESSION_BRIDGE_WAKE_DEPTH limit reached).",
        }

    agy_exe = _resolve_agy_binary(agy_bin)
    if not agy_exe:
        return {
            "status": "error",
            "mode": resolved_mode,
            "not_started": True,
            "error": "Could not find `agy` executable on PATH or ~/.local/bin/agy.",
        }

    if resolved_mode == "resume":
        prompt_text = _build_resume_prompt(target_id, eff_reply_to, prompt, task_slug)
        cmd = [agy_exe, "--conversation", target_id, "--print", prompt_text]
    else:
        prompt_text = build_spawn_prompt(
            target_id=target_id,
            reply_to=eff_reply_to,
            blind=blind,
            custom_prompt=prompt,
            task_slug=task_slug,
            target_title=target_title,
            workspace=workspace,
        )
        cmd = [agy_exe, "--print", prompt_text]

    if model.strip():
        cmd.extend(["--model", model.strip()])
    cmd.extend(["--print-timeout", f"{int(timeout_seconds)}s"])

    dirs_to_add: List[str] = []
    if workspace.strip():
        dirs_to_add.append(workspace.strip())
    elif target_meta and target_meta.get("workspaces"):
        dirs_to_add.extend(str(w) for w in target_meta["workspaces"][:3] if w)
    for d in dirs_to_add:
        cmd.extend(["--add-dir", d])

    return _execute_wake_process(
        cmd=cmd,
        prompt_text=prompt_text,
        resolved_mode=resolved_mode,
        target_peer="antigravity",
        clean_target=clean_target,
        target_id=target_id,
        target_surface=target_surface,
        blind=blind,
        depth=depth,
        timeout_seconds=timeout_seconds,
        dry_run=dry_run,
        background=background,
        data_dir=data_dir,
    )


def _infer_peer_role(clean_target: str, home: Optional[Path]) -> str:
    rec_role, rec_sid = ledger._split_recipient(clean_target)
    if rec_role in quota.SUPPORTED_AGENTS:
        return rec_role
    if clean_target.lower() == "agy":
        return "antigravity"
    if rec_sid and len(rec_sid) >= 6:
        if antigravity.resolve_antigravity_target(rec_sid, home=home) is not None:
            return "antigravity"
        if claude.resolve_claude_target(rec_sid, home=home) is not None:
            return "claude"
        if codex.resolve_codex_target(rec_sid, home=home) is not None:
            return "codex"
        if gemini.resolve_gemini_target(rec_sid, home=home) is not None:
            return "gemini"
    return "antigravity"


def _update_task_ball_for_failover(
    task_slug: str,
    new_peer: str,
    prev_peer: str,
    data_dir: Optional[Path],
) -> None:
    if not task_slug.strip() or new_peer not in ledger.KNOWN_ROLES:
        return
    try:
        tasks = ledger.list_tasks(slug=task_slug.strip(), include_done=True, data_dir=data_dir).get("tasks") or []
        if tasks:
            ledger.upsert_task(
                slug=task_slug.strip(),
                ball_with=new_peer,
                updated_by=f"router:failover({prev_peer}->{new_peer})",
                data_dir=data_dir,
            )
    except Exception:
        pass


def wake_peer(
    target: str = "antigravity",
    *,
    mode: str = "auto",
    reply_to: str = "",
    prompt: str = "",
    blind: bool = False,
    model: str = "",
    workspace: str = "",
    task_slug: str = "",
    title: str = "",
    timeout_seconds: int = 300,
    dry_run: bool = False,
    background: bool = False,
    routing_policy: str = "most_headroom",
    failover: bool = False,
    exclude: Sequence[str] = (),
    agy_bin: Optional[str] = None,
    claude_bin: Optional[str] = None,
    codex_bin: Optional[str] = None,
    gemini_bin: Optional[str] = None,
    include_live_cli: bool = True,
    caller: str = "",
    home: Optional[Path] = None,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Wake a coding CLI peer (or ``target='auto'``) with optional failover.

    The peer replies to ``reply_to``, or else to ``caller`` (see ``detect_caller``).
    """
    if timeout_seconds < 1:
        raise ValueError("timeout_seconds must be >= 1")

    clean_mode = (mode or "auto").strip().lower()
    if clean_mode not in VALID_WAKE_MODES:
        raise ValueError(f"mode must be one of {VALID_WAKE_MODES}, got {mode!r}")

    clean_policy = (routing_policy or "most_headroom").strip().lower()
    if clean_policy not in quota.VALID_ROUTING_POLICIES:
        raise ValueError(f"routing_policy must be one of {quota.VALID_ROUTING_POLICIES}, got {routing_policy!r}")

    clean_target = (target or "antigravity").strip()
    bin_overrides = {
        "agy_bin": agy_bin,
        "claude_bin": claude_bin,
        "codex_bin": codex_bin,
        "gemini_bin": gemini_bin,
    }

    if clean_target.lower() == "auto":
        route = quota.select_best_agent(
            policy=clean_policy,
            exclude=exclude,
            home=home,
            data_dir=data_dir,
            include_live_cli=include_live_cli,
            **bin_overrides,
        )
        ranked = list(route.get("ranked") or [])
        if not ranked:
            return {
                "status": "no_eligible_agent",
                "policy": clean_policy,
                "earliest_reset": route.get("earliest_reset"),
                "skipped": route.get("skipped") or {},
                "error": route.get("reason") or "No eligible agent available.",
            }

        eff_failover = not dry_run and not background
        attempts: List[Dict[str, Any]] = []
        last_res: Dict[str, Any] = {}
        eff_prompt = prompt
        prev_peer = ""
        prev_status = ""

        for idx, peer in enumerate(ranked):
            if idx > 0 and prev_peer:
                handoff_note = _handoff_note(prev_peer, prev_status, peer)
                eff_prompt = f"{prompt.strip()}\n\n{handoff_note}".strip() if prompt.strip() else handoff_note
                _update_task_ball_for_failover(task_slug, peer, prev_peer, data_dir)

            res = _wake_single_peer(
                peer,
                clean_mode="spawn" if clean_mode == "auto" else clean_mode,
                reply_to=reply_to,
                caller=caller,
                prompt=eff_prompt,
                blind=blind,
                model=model if idx == 0 else "",
                workspace=workspace,
                task_slug=task_slug,
                title=title,
                timeout_seconds=timeout_seconds,
                dry_run=dry_run,
                background=background,
                home=home,
                data_dir=data_dir,
                **bin_overrides,
            )
            attempts.append(_attempt(peer, res))
            last_res = res
            if not _should_fail_over(res) or not eff_failover:
                res["routing"] = {
                    "policy": clean_policy,
                    "initial_target": "auto",
                    "selected": peer,
                    "ranked": ranked,
                    "reason": route.get("reason"),
                    "failover_used": idx > 0,
                    "attempts": attempts,
                }
                return res
            prev_peer = peer
            prev_status = "not_started" if _could_not_start(res) else "rate_limited"

        return {
            "status": _exhausted_status(attempts),
            "error": f"All ranked peers ({', '.join(ranked)}) hit rate limits or could not start.",
            "earliest_reset": route.get("earliest_reset"),
            "last_result": last_res,
            "routing": {
                "policy": clean_policy,
                "initial_target": "auto",
                "selected": None,
                "ranked": ranked,
                "reason": route.get("reason"),
                "failover_used": len(attempts) > 1,
                "attempts": attempts,
            },
        }

    # Explicit target path (with optional failover).
    if not failover or dry_run or background:
        return _wake_single_peer(
            clean_target,
            clean_mode=clean_mode,
            reply_to=reply_to,
            caller=caller,
            prompt=prompt,
            blind=blind,
            model=model,
            workspace=workspace,
            task_slug=task_slug,
            title=title,
            timeout_seconds=timeout_seconds,
            dry_run=dry_run,
            background=background,
            home=home,
            data_dir=data_dir,
            **bin_overrides,
        )

    primary_peer = _infer_peer_role(clean_target, home)
    attempts = []
    pre_budgets = quota.get_agent_budgets(
        home=home,
        data_dir=data_dir,
        include_live_cli=include_live_cli,
        **bin_overrides,
    )
    primary_info = pre_budgets["agents"].get(primary_peer) or {}
    primary_blocked = primary_info.get("status") == "rate_limited"

    if primary_blocked:
        attempts.append({
            "peer": primary_peer,
            "status": "skipped_rate_limited",
            "blocked_until": primary_info.get("blocked_until"),
        })
    else:
        res = _wake_single_peer(
            clean_target,
            clean_mode=clean_mode,
            reply_to=reply_to,
            caller=caller,
            prompt=prompt,
            blind=blind,
            model=model,
            workspace=workspace,
            task_slug=task_slug,
            title=title,
            timeout_seconds=timeout_seconds,
            dry_run=False,
            background=False,
            home=home,
            data_dir=data_dir,
            **bin_overrides,
        )
        attempts.append(_attempt(primary_peer, res))
        if not _should_fail_over(res):
            res["routing"] = {
                "policy": clean_policy,
                "initial_target": clean_target,
                "selected": primary_peer,
                "ranked": [primary_peer],
                "failover_used": False,
                "attempts": attempts,
            }
            return res

    prev_status = "not_started" if attempts[-1].get("not_started") else "rate_limited"
    primary_why = "could not start" if prev_status == "not_started" else "is rate-limited"
    fallback_excl = list(exclude or ()) + [primary_peer]
    fb_route = quota.select_best_agent(
        policy=clean_policy,
        exclude=fallback_excl,
        home=home,
        data_dir=data_dir,
        include_live_cli=include_live_cli,
        **bin_overrides,
    )
    fb_ranked = list(fb_route.get("ranked") or [])
    if not fb_ranked:
        return {
            "status": _exhausted_status(attempts),
            "error": f"Primary peer `{primary_peer}` {primary_why} and no fallback agent is eligible.",
            "earliest_reset": fb_route.get("earliest_reset") or primary_info.get("blocked_until"),
            "routing": {
                "policy": clean_policy,
                "initial_target": clean_target,
                "selected": None,
                "ranked": [primary_peer],
                "failover_used": False,
                "attempts": attempts,
            },
        }

    prev_peer = primary_peer
    last_fb: Dict[str, Any] = {}
    for peer in fb_ranked:
        handoff_note = _handoff_note(prev_peer, prev_status, peer)
        fb_prompt = f"{prompt.strip()}\n\n{handoff_note}".strip() if prompt.strip() else handoff_note
        _update_task_ball_for_failover(task_slug, peer, prev_peer, data_dir)
        fb_res = _wake_single_peer(
            peer,
            clean_mode="spawn",
            reply_to=reply_to,
            caller=caller,
            prompt=fb_prompt,
            blind=blind,
            model="",
            workspace=workspace,
            task_slug=task_slug,
            title=title,
            timeout_seconds=timeout_seconds,
            dry_run=False,
            background=False,
            home=home,
            data_dir=data_dir,
            **bin_overrides,
        )
        attempts.append(_attempt(peer, fb_res))
        last_fb = fb_res
        if not _should_fail_over(fb_res):
            fb_res["routing"] = {
                "policy": clean_policy,
                "initial_target": clean_target,
                "selected": peer,
                "ranked": [primary_peer] + fb_ranked,
                "failover_used": True,
                "attempts": attempts,
            }
            return fb_res
        prev_peer = peer
        prev_status = "not_started" if _could_not_start(fb_res) else "rate_limited"

    return {
        "status": _exhausted_status(attempts),
        "error": f"Primary peer `{primary_peer}` and all fallbacks ({', '.join(fb_ranked)}) hit rate limits or could not start.",
        "earliest_reset": fb_route.get("earliest_reset"),
        "last_result": last_fb,
        "routing": {
            "policy": clean_policy,
            "initial_target": clean_target,
            "selected": None,
            "ranked": [primary_peer] + fb_ranked,
            "failover_used": True,
            "attempts": attempts,
        },
    }
