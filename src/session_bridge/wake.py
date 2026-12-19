"""Surface-aware peer wakeup for Antigravity and Claude Code sessions."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import ledger
from .adapters import antigravity, claude

VALID_WAKE_MODES = ("auto", "resume", "spawn", "dispatch")
MAX_WAKE_DEPTH = 1


def _current_wake_depth() -> int:
    try:
        return int(os.environ.get("SESSION_BRIDGE_WAKE_DEPTH", "0").strip() or "0")
    except ValueError:
        return 0


def _resolve_agy_binary(agy_bin: Optional[str] = None) -> Optional[str]:
    if agy_bin:
        return agy_bin
    found = shutil.which("agy")
    if found:
        return found
    for cand in (
        Path.home() / ".local" / "bin" / "agy",
        Path.home() / ".gemini" / "antigravity" / "bin" / "agy",
    ):
        try:
            if cand.is_file():
                return str(cand)
        except OSError:
            continue
    return None


def _resolve_claude_binary(claude_bin: Optional[str] = None) -> Optional[str]:
    if claude_bin:
        return claude_bin
    found = shutil.which("claude")
    if found:
        return found
    for cand in (
        Path.home() / ".local" / "bin" / "claude",
        Path("/usr/local/bin/claude"),
    ):
        try:
            if cand.is_file():
                return str(cand)
        except OSError:
            continue
    return None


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
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            env=child_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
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
    return {
        "status": "completed" if proc_res.returncode == 0 else "failed",
        "mode": resolved_mode,
        "target_peer": target_peer,
        "returncode": proc_res.returncode,
        "target_id": target_id,
        "target_surface": target_surface,
        "blind": bool(blind),
        "stdout": proc_res.stdout[-4000:] if proc_res.stdout else "",
        "stderr": proc_res.stderr[-2000:] if proc_res.stderr else "",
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
    agy_bin: Optional[str] = None,
    claude_bin: Optional[str] = None,
    home: Optional[Path] = None,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Wake an Antigravity or Claude Code peer using the safest mechanism for its surface."""
    if timeout_seconds < 1:
        raise ValueError("timeout_seconds must be >= 1")

    clean_mode = (mode or "auto").strip().lower()
    if clean_mode not in VALID_WAKE_MODES:
        raise ValueError(f"mode must be one of {VALID_WAKE_MODES}, got {mode!r}")

    clean_target = (target or "antigravity").strip()
    rec_role, rec_sid = ledger._split_recipient(clean_target)
    peer_kind = "antigravity"
    target_meta: Optional[Dict[str, Any]] = None

    if rec_role == "claude":
        peer_kind = "claude"
        if rec_sid:
            target_meta = claude.resolve_claude_target(rec_sid, home=home)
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

    eff_reply_to = reply_to.strip() or ("antigravity" if peer_kind == "claude" else "claude")

    live_inbox = [
        w for w in ledger.list_watchers(data_dir=data_dir, kind="inbox")
        if ledger._recipient_matches(clean_target, w["target"], w["session_prefix"])
    ]
    if clean_mode == "auto" and live_inbox:
        surface_hint = (
            ("claude_busy" if (target_meta and target_meta.get("live") and target_meta.get("status") == "busy") else "claude")
            if peer_kind == "claude"
            else (str(target_meta["surface"]) if target_meta else "")
        )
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
