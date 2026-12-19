"""In-App ConversationService dispatcher for Antigravity Desktop App.

Runs inside an Antigravity App shell (where ``ANTIGRAVITY_LS_ADDRESS`` and
``ANTIGRAVITY_CSRF_TOKEN`` exist in process memory) and listens for
``wake_request`` messages on ``antigravity-dispatcher``. Credentials are never
persisted to SQLite, LEDGER.md, or any file on disk.
"""

from __future__ import annotations

import json
import math
import os
import signal
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import ledger, wake

LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


def _validate_ls_address(ls_address: str) -> str:
    raw = (ls_address or "").strip()
    if not raw:
        raise ValueError("ANTIGRAVITY_LS_ADDRESS is required (run inside an Antigravity App terminal/shell).")
    if "://" in raw:
        parsed = urllib.parse.urlparse(raw)
        host = (parsed.hostname or "").lower()
        port = parsed.port
        host_port = f"{host}:{port}" if port else host
    else:
        parsed = urllib.parse.urlparse(f"http://{raw}")
        host = (parsed.hostname or "").lower()
        host_port = raw
    if host not in LOOPBACK_HOSTS:
        raise ValueError(f"Refusing non-loopback ANTIGRAVITY_LS_ADDRESS host {host!r}")
    return host_port


def create_app_conversation(
    ls_address: str,
    csrf_token: str,
    prompt_text: str,
    *,
    title: str = "",
    model: str = "flash",
    project_id: str = "",
    tags: Optional[List[str]] = None,
    timeout: float = 15.0,
) -> Dict[str, Any]:
    """Call documented ``product.v1.ConversationService/CreateConversation`` over loopback HTTP+JSON."""
    host_port = _validate_ls_address(ls_address)
    token = (csrf_token or "").strip()
    if not token:
        raise ValueError("ANTIGRAVITY_CSRF_TOKEN is required.")

    body: Dict[str, Any] = {
        "model": (model or "flash").strip() or "flash",
        "tags": list(tags) if tags is not None else ["session-bridge", "wake"],
        "prompt": [{"text": prompt_text}],
    }
    if title.strip():
        body["title"] = title.strip()
    clean_proj = (project_id or "").strip()
    if clean_proj and clean_proj != "outside-of-project":
        body["projectId"] = clean_proj

    url = f"http://{host_port}/product.v1.ConversationService/CreateConversation"
    req = urllib.request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": token,
        },
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"ConversationService HTTP {exc.code}: {err_body[:400]}") from exc


def _parse_wake_payload(body: str) -> Dict[str, Any]:
    try:
        parsed = json.loads(body)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass
    return {"prompt": body}


def run_dispatcher(
    *,
    default_model: str = "flash",
    project_id: str = "",
    timeout_seconds: int = 14400,
    poll_interval: float = 1.0,
    max_dispatches_per_hour: int = 20,
    min_interval_seconds: float = 5.0,
    once: bool = False,
    data_dir: Optional[Path] = None,
    home: Optional[Path] = None,
) -> Dict[str, Any]:
    """Poll ``antigravity-dispatcher`` and create visible Antigravity App conversations."""
    if max_dispatches_per_hour <= 0:
        raise ValueError("max_dispatches_per_hour must be > 0")
    if not math.isfinite(poll_interval) or poll_interval <= 0:
        raise ValueError("poll_interval must be finite and > 0")
    if not math.isfinite(min_interval_seconds) or min_interval_seconds < 0:
        raise ValueError("min_interval_seconds must be finite and >= 0")
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be > 0")

    ls_address = _validate_ls_address(os.environ.get("ANTIGRAVITY_LS_ADDRESS", ""))
    csrf_token = (os.environ.get("ANTIGRAVITY_CSRF_TOKEN") or "").strip()
    if not csrf_token:
        raise ValueError("ANTIGRAVITY_CSRF_TOKEN is required.")
    effective_project = (project_id or os.environ.get("ANTIGRAVITY_PROJECT_ID", "")).strip()

    watcher_id = ledger._register_watcher(
        target="antigravity-dispatcher",
        session_id="",
        task_slug="",
        timeout_seconds=timeout_seconds,
        data_dir=data_dir,
        kind="dispatcher",
    )

    prev_term = None
    try:
        def _on_term(signum, frame):
            raise SystemExit(128 + signum)

        prev_term = signal.signal(signal.SIGTERM, _on_term)
    except (ValueError, OSError):
        prev_term = None

    dispatched: List[Dict[str, Any]] = []
    dispatch_times: List[float] = []
    last_dispatch_ts = 0.0
    last_touch_ts = time.monotonic()

    try:
        deadline = time.monotonic() + max(1, timeout_seconds)
        while True:
            now_mono = time.monotonic()
            if now_mono - last_touch_ts >= 30.0:
                ledger._touch_watcher(watcher_id, timeout_seconds, data_dir=data_dir)
                last_touch_ts = now_mono

            inbox = ledger.check_inbox(
                target="antigravity-dispatcher",
                unread_only=True,
                ack=False,
                limit=10,
                data_dir=data_dir,
            )
            for msg in inbox["messages"]:
                if msg.get("kind") != "wake_request":
                    continue

                now_wall = time.time()
                dispatch_times = [t for t in dispatch_times if now_wall - t < 3600.0]
                if len(dispatch_times) >= max_dispatches_per_hour:
                    return {
                        "status": "rate_limited",
                        "dispatched": dispatched,
                        "error": f"Exceeded max_dispatches_per_hour={max_dispatches_per_hour}",
                    }
                if last_dispatch_ts and (now_mono - last_dispatch_ts) < min_interval_seconds:
                    time.sleep(max(0.2, min_interval_seconds - (now_mono - last_dispatch_ts)))

                payload = _parse_wake_payload(msg.get("body") or "")
                target_session = str(payload.get("target_session") or "")
                target_title = str(payload.get("target_title") or "")
                reply_to = str(payload.get("reply_to") or msg.get("sender") or "claude")
                blind = bool(payload.get("blind", False))
                task_slug = str(payload.get("task_slug") or msg.get("task_slug") or "")
                model = str(payload.get("model") or default_model or "flash")
                custom_prompt = str(payload.get("prompt") or "")
                conv_title = str(payload.get("title") or "").strip() or (
                    f"Bridge wake: {task_slug or target_session[:8] or msg.get('subject', 'task')}"
                )

                prompt_text = wake.build_spawn_prompt(
                    target_id=target_session,
                    reply_to=reply_to,
                    blind=blind,
                    custom_prompt=custom_prompt,
                    task_slug=task_slug,
                    target_title=target_title,
                    workspace=str(payload.get("workspace") or ""),
                )

                created = create_app_conversation(
                    ls_address,
                    csrf_token,
                    prompt_text,
                    title=conv_title,
                    model=model,
                    project_id=effective_project,
                )
                ledger.ack_messages([int(msg["id"])], acked_by="antigravity-dispatcher", data_dir=data_dir)
                last_dispatch_ts = time.monotonic()
                dispatch_times.append(time.time())
                conv_obj = created.get("conversation") or {}
                dispatched.append({
                    "message_id": msg["id"],
                    "created_conversation_id": conv_obj.get("id", ""),
                    "title": conv_title,
                    "model": model,
                    "blind": blind,
                })
                if once:
                    return {"status": "dispatched", "dispatched": dispatched}

            if time.monotonic() >= deadline:
                return {"status": "timeout", "dispatched": dispatched}
            time.sleep(max(0.2, poll_interval))
    finally:
        ledger._unregister_watcher(watcher_id, data_dir=data_dir)
        if prev_term is not None:
            try:
                signal.signal(signal.SIGTERM, prev_term)
            except (ValueError, OSError):
                pass
