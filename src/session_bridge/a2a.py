"""Experimental Agent2Agent (A2A) HTTP/JSON-RPC + SSE gateway and client over bridge.db.

Implements:
  - Agent Card discovery at ``GET /.well-known/agent-card.json`` (and ``/.well-known/agent.json``)
  - JSON-RPC 2.0 endpoints at ``POST /``:
      * ``message/send``
      * ``message/stream`` (Server-Sent Events)
      * ``tasks/get``
      * ``tasks/cancel``
      * ``tasks/list``
  - Stdlib HTTP client helpers (``fetch_agent_card``, ``send_a2a_message``,
    ``get_a2a_task``, ``cancel_a2a_task``)

Zero external dependencies (Python 3.9+ stdlib only).
"""

from __future__ import annotations

import hmac
import json
import os
import re
import signal
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from . import __version__, installer, ledger, wake

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
MAX_BODY_BYTES = 1_048_576  # 1 MiB
MAX_RESPONSE_BYTES = 2_097_152  # 2 MiB
_ENV_VAR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def validate_bind(host: str, auth_token: str) -> None:
    """Require an auth token before binding to any non-loopback address."""
    clean_host = (host or "").strip().lower()
    if clean_host not in LOOPBACK_HOSTS and not (auth_token or "").strip():
        raise ValueError(
            f"Refusing to bind A2A server to non-loopback host {host!r} without --auth-token "
            "(or SESSION_BRIDGE_A2A_TOKEN)."
        )


def validate_port(port: int) -> None:
    """Allow port zero so the OS can choose an available port."""
    if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
        raise ValueError("A2A port must be an integer between 0 and 65535.")


def _bridge_status_to_a2a(status: str, next_step: str = "") -> str:
    if (next_step or "").strip().startswith("[canceled]"):
        return "canceled"
    mapping = {
        "in_progress": "working",
        "needs_review": "submitted",
        "changes_requested": "input-required",
        "blocked": "input-required",
        "approved": "completed",
        "done": "completed",
    }
    return mapping.get((status or "").strip().lower(), "submitted")


def _extract_text_and_data(message: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    text_parts: List[str] = []
    merged_data: Dict[str, Any] = {}
    for part in message.get("parts") or []:
        if not isinstance(part, dict):
            continue
        kind = str(part.get("kind") or part.get("type") or "").lower()
        if kind == "text" and part.get("text") is not None:
            text_parts.append(str(part["text"]))
        elif kind == "data" and isinstance(part.get("data"), dict):
            merged_data.update(part["data"])
    return "\n".join(text_parts).strip(), merged_data


def _load_task_messages(task_slug: str, data_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    _, db_path, _ = ledger._resolve_storage(data_dir)
    if not db_path.is_file():
        return []
    conn, _, _, _ = ledger._connect(data_dir)
    try:
        rows = conn.execute(
            "SELECT * FROM messages WHERE task_slug = ? ORDER BY id ASC",
            (task_slug,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _messages_to_history_and_artifacts(
    task_slug: str,
    messages: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    history: List[Dict[str, Any]] = []
    artifacts: List[Dict[str, Any]] = []
    a2a_recipient = f"a2a:{task_slug}".lower()

    for m in messages:
        sender = str(m.get("sender") or "")
        recipient = str(m.get("recipient") or "").lower()
        kind = str(m.get("kind") or "note")
        is_incoming_client = sender.startswith("a2a")
        role = "user" if is_incoming_client else "agent"
        parts: List[Dict[str, Any]] = [
            {
                "kind": "text",
                "text": f"{m.get('subject', '')}\n\n{m.get('body', '')}".strip(),
            },
            {
                "kind": "data",
                "data": {
                    "message_id": m.get("id"),
                    "sender": sender,
                    "recipient": recipient,
                    "kind": kind,
                    "subject": m.get("subject", ""),
                    "created_at": m.get("created_at", ""),
                },
            },
        ]
        history.append({
            "role": role,
            "messageId": f"msg-{m.get('id')}",
            "parts": parts,
        })

        if (not is_incoming_client and recipient in (a2a_recipient, "a2a")) or kind == "review_verdict":
            artifacts.append({
                "artifactId": f"artifact-{m.get('id')}",
                "name": str(m.get("subject") or f"reply-{m.get('id')}"),
                "parts": parts,
            })

    return history, artifacts


def _task_to_a2a(
    task: Dict[str, Any],
    messages: List[Dict[str, Any]],
    extra_meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    slug = str(task["slug"])
    history, artifacts = _messages_to_history_and_artifacts(slug, messages)
    state = _bridge_status_to_a2a(str(task.get("status") or ""), str(task.get("next_step") or ""))
    meta: Dict[str, Any] = {
        "bridge_status": task.get("status", ""),
        "ball_with": task.get("ball_with", ""),
        "worktree": task.get("worktree", ""),
        "branch": task.get("branch", ""),
        "commit_sha": task.get("commit_sha", ""),
        "pr_url": task.get("pr_url", ""),
        "summary": task.get("summary", ""),
        "next_step": task.get("next_step", ""),
    }
    if extra_meta:
        meta.update(extra_meta)
    return {
        "id": slug,
        "contextId": slug,
        "kind": "task",
        "status": {
            "state": state,
            "timestamp": task.get("updated_at") or task.get("created_at") or "",
        },
        "history": history,
        "artifacts": artifacts,
        "metadata": meta,
    }


class A2AService:
    """Protocol-level A2A JSON-RPC + SSE service backed by session-bridge."""

    def __init__(
        self,
        *,
        base_url: str,
        data_dir: Optional[Path] = None,
        home: Optional[Path] = None,
        auth_token: str = "",
        allow_wake: bool = False,
        stream_timeout: float = 300.0,
        poll_interval: float = 0.5,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.data_dir = data_dir
        self.home = home
        self.auth_token = (auth_token or "").strip()
        self.allow_wake = bool(allow_wake)
        self.stream_timeout = max(0.5, float(stream_timeout))
        self.poll_interval = max(0.05, float(poll_interval))

    def authorize(self, auth_header: Optional[str]) -> bool:
        if not self.auth_token:
            return True
        if not auth_header:
            return False
        prefix = "Bearer "
        if not auth_header.startswith(prefix):
            return False
        presented = auth_header[len(prefix):].strip()
        return hmac.compare_digest(presented, self.auth_token)

    def agent_card(self) -> Dict[str, Any]:
        detected = installer.detect_clients(self.home)
        active_clients = [name for name, ok in detected.items() if ok]
        watchers = ledger.list_watchers(data_dir=self.data_dir)
        dispatchers = ledger.list_dispatchers(data_dir=self.data_dir)

        card: Dict[str, Any] = {
            "protocolVersion": "0.3.0",
            "name": "session-bridge",
            "description": (
                "Cross-agent task ledger, mailbox, and read-only session bridge across "
                "Claude Code, Antigravity, Codex CLI, and Gemini CLI."
            ),
            "url": self.base_url + "/",
            "version": __version__,
            "defaultInputModes": ["text", "data"],
            "defaultOutputModes": ["text", "data"],
            "capabilities": {
                "streaming": True,
                "pushNotifications": False,
                "stateTransitionHistory": False,
            },
            "skills": [
                {
                    "id": "session-handoff",
                    "name": "Cross-Agent Session Handoff & Review",
                    "description": "Route structured handoffs, review requests, and verdicts via bridge.db.",
                    "tags": ["handoff", "code-review", "claude-code", "antigravity", "codex", "gemini"],
                    "examples": [
                        "Review the latest changes on branch feat/auth and reply to a2a:<task_id>."
                    ],
                },
                {
                    "id": "blind-analysis",
                    "name": "Independent Blind Analysis",
                    "description": "Dispatch an isolated responder that evaluates evidence without prior conclusions.",
                    "tags": ["blind-analysis", "verification", "review"],
                },
                {
                    "id": "ledger-query",
                    "name": "Shared Task Ledger Query",
                    "description": "Inspect active task statuses, worktree ownership, and unread message counts.",
                    "tags": ["ledger", "tasks", "worktree"],
                },
            ],
            "extensions": {
                "sessionBridge": {
                    "experimental": True,
                    "detectedClients": active_clients,
                    "activeWatchers": len(watchers),
                    "activeDispatchers": len(dispatchers),
                    "allowWake": self.allow_wake,
                }
            },
        }
        if self.auth_token:
            card["securitySchemes"] = {
                "bearerAuth": {
                    "type": "http",
                    "scheme": "bearer",
                }
            }
            card["security"] = [{"bearerAuth": []}]
        return card

    def _error_resp(self, req_id: Any, code: int, message: str) -> Dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

    def _handle_message_send(self, params: Dict[str, Any]) -> Tuple[Dict[str, Any], int]:
        msg = params.get("message") or {}
        if not isinstance(msg, dict):
            raise ValueError("params.message must be an object")

        text, data = _extract_text_and_data(msg)
        task_slug = str(
            params.get("taskId")
            or msg.get("taskId")
            or data.get("task_slug")
            or f"a2a-{uuid.uuid4().hex[:8]}"
        ).strip()
        target = str(data.get("target") or params.get("target") or "antigravity").strip()
        sender = str(data.get("sender") or "a2a-client").strip()
        kind = str(data.get("kind") or "handoff").strip()
        if kind not in ledger.VALID_MESSAGE_KINDS:
            kind = "handoff"
        subject = str(data.get("subject") or (text.splitlines()[0][:100] if text else f"A2A task {task_slug}")).strip()
        title = str(data.get("title") or subject).strip()
        body = text or json.dumps(data, ensure_ascii=False)
        ball_with = str(data.get("ball_with") or ("antigravity" if target.startswith("antigravity") else "claude"))
        if ball_with not in ledger.valid_ball_with():
            ball_with = "antigravity"

        prior_messages = _load_task_messages(task_slug, data_dir=self.data_dir)
        last_seen_id = max((int(m["id"]) for m in prior_messages), default=0)

        ledger.upsert_task(
            slug=task_slug,
            title=title,
            status="in_progress",
            ball_with=ball_with,
            worktree=data.get("worktree"),
            branch=data.get("branch"),
            commit_sha=data.get("commit_sha"),
            summary=subject,
            next_step=f"Reply to recipient='a2a:{task_slug}' with task_slug='{task_slug}'",
            updated_by=sender,
            data_dir=self.data_dir,
        )

        sent = ledger.send_message(
            recipient=target,
            sender=sender,
            subject=subject,
            body=body,
            kind=kind,
            task_slug=task_slug,
            data_dir=self.data_dir,
            home=self.home,
        )

        extra_meta: Dict[str, Any] = {
            "delivery": sent.get("delivery"),
            "watcher_pids": sent.get("watcher_pids", []),
            "target_surface": sent.get("target_surface", ""),
            "wake_options": sent.get("wake_options", []),
        }

        want_wake = bool(data.get("wake") or params.get("wake"))
        if want_wake:
            if not self.allow_wake:
                extra_meta["wake_skipped_reason"] = "Server started without --allow-wake"
            else:
                wake_res = wake.wake_peer(
                    target=target,
                    mode=str(data.get("wake_mode") or "auto"),
                    reply_to=f"a2a:{task_slug}",
                    prompt=text,
                    blind=bool(data.get("blind", False)),
                    model=str(data.get("model") or ""),
                    workspace=str(data.get("workspace") or ""),
                    task_slug=task_slug,
                    title=title,
                    background=True,
                    home=self.home,
                    data_dir=self.data_dir,
                )
                extra_meta["wake"] = wake_res

        task_row = ledger.list_tasks(slug=task_slug, include_done=True, data_dir=self.data_dir)["tasks"][0]
        messages = _load_task_messages(task_slug, data_dir=self.data_dir)
        return _task_to_a2a(task_row, messages, extra_meta=extra_meta), last_seen_id

    def handle_jsonrpc(self, req: Dict[str, Any]) -> Dict[str, Any]:
        req_id = req.get("id")
        method = str(req.get("method") or "")
        params = req.get("params") or {}
        if not isinstance(params, dict):
            return self._error_resp(req_id, -32602, "params must be an object")

        try:
            if method == "message/send":
                task_obj, _ = self._handle_message_send(params)
                return {"jsonrpc": "2.0", "id": req_id, "result": task_obj}

            if method == "tasks/get":
                task_id = str(params.get("id") or params.get("taskId") or "").strip()
                if not task_id:
                    return self._error_resp(req_id, -32602, "params.id is required")
                tasks = ledger.list_tasks(slug=task_id, include_done=True, data_dir=self.data_dir)["tasks"]
                if not tasks:
                    return self._error_resp(req_id, -32001, f"Task not found: {task_id}")
                messages = _load_task_messages(task_id, data_dir=self.data_dir)
                return {"jsonrpc": "2.0", "id": req_id, "result": _task_to_a2a(tasks[0], messages)}

            if method == "tasks/cancel":
                task_id = str(params.get("id") or params.get("taskId") or "").strip()
                if not task_id:
                    return self._error_resp(req_id, -32602, "params.id is required")
                tasks = ledger.list_tasks(slug=task_id, include_done=True, data_dir=self.data_dir)["tasks"]
                if not tasks:
                    return self._error_resp(req_id, -32001, f"Task not found: {task_id}")
                ledger.upsert_task(
                    slug=task_id,
                    status="done",
                    ball_with="none",
                    next_step="[canceled] Canceled via A2A tasks/cancel",
                    updated_by="a2a-server",
                    data_dir=self.data_dir,
                )
                updated = ledger.list_tasks(slug=task_id, include_done=True, data_dir=self.data_dir)["tasks"][0]
                messages = _load_task_messages(task_id, data_dir=self.data_dir)
                return {"jsonrpc": "2.0", "id": req_id, "result": _task_to_a2a(updated, messages)}

            if method == "tasks/list":
                include_done = bool(params.get("includeDone", False))
                rows = ledger.list_tasks(include_done=include_done, data_dir=self.data_dir)["tasks"]
                out = [_task_to_a2a(r, _load_task_messages(str(r["slug"]), data_dir=self.data_dir)) for r in rows]
                return {"jsonrpc": "2.0", "id": req_id, "result": {"tasks": out}}

            return self._error_resp(req_id, -32601, f"Method not found: {method}")
        except ValueError as exc:
            return self._error_resp(req_id, -32602, str(exc))
        except Exception as exc:
            return self._error_resp(req_id, -32603, str(exc))

    def iter_stream_events(self, req: Dict[str, Any]) -> Iterator[Dict[str, Any]]:
        """Yield JSON-RPC 2.0 SSE payloads for ``message/stream``."""
        req_id = req.get("id")
        params = req.get("params") or {}
        if not isinstance(params, dict):
            yield self._error_resp(req_id, -32602, "params must be an object")
            return

        task_obj, last_seen_id = self._handle_message_send(params)
        task_id = str(task_obj["id"])
        yield {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "kind": "status-update",
                "taskId": task_id,
                "contextId": task_id,
                "status": task_obj["status"],
                "metadata": task_obj["metadata"],
                "final": False,
            },
        }

        deadline = time.monotonic() + self.stream_timeout
        a2a_recipient = f"a2a:{task_id}".lower()
        sent_artifacts = set()

        while True:
            rows = ledger.list_tasks(slug=task_id, include_done=True, data_dir=self.data_dir)["tasks"]
            task_row = rows[0] if rows else {"slug": task_id, "status": "done", "next_step": ""}
            messages = _load_task_messages(task_id, data_dir=self.data_dir)
            _, artifacts = _messages_to_history_and_artifacts(task_id, messages)

            new_reply = False
            for art in artifacts:
                aid = str(art["artifactId"])
                if aid not in sent_artifacts:
                    sent_artifacts.add(aid)
                    yield {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "kind": "artifact-update",
                            "taskId": task_id,
                            "contextId": task_id,
                            "artifact": art,
                        },
                    }
                    new_reply = True

            for m in messages:
                if int(m["id"]) > last_seen_id and str(m.get("recipient") or "").lower() == a2a_recipient:
                    new_reply = True

            state = _bridge_status_to_a2a(str(task_row.get("status") or ""), str(task_row.get("next_step") or ""))
            if new_reply or state in ("completed", "canceled"):
                final_state = "completed" if new_reply and state == "working" else state
                yield {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "kind": "status-update",
                        "taskId": task_id,
                        "contextId": task_id,
                        "status": {"state": final_state, "timestamp": task_row.get("updated_at", "")},
                        "final": True,
                    },
                }
                return

            if time.monotonic() >= deadline:
                yield {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "kind": "status-update",
                        "taskId": task_id,
                        "contextId": task_id,
                        "status": {"state": state, "timestamp": task_row.get("updated_at", "")},
                        "metadata": {"timed_out": True},
                        "final": True,
                    },
                }
                return

            time.sleep(self.poll_interval)


def make_a2a_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    *,
    auth_token: str = "",
    allow_wake: bool = False,
    stream_timeout: float = 300.0,
    poll_interval: float = 0.5,
    data_dir: Optional[Path] = None,
    home: Optional[Path] = None,
) -> ThreadingHTTPServer:
    validate_bind(host, auth_token)
    validate_port(port)
    display_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    service = A2AService(
        base_url=f"http://{display_host}:{port}",
        data_dir=data_dir,
        home=home,
        auth_token=auth_token,
        allow_wake=allow_wake,
        stream_timeout=stream_timeout,
        poll_interval=poll_interval,
    )

    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _send_json(self, code: int, payload: Dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            path = urllib.parse.urlparse(self.path).path
            if path in ("/.well-known/agent-card.json", "/.well-known/agent.json"):
                self._send_json(200, service.agent_card())
                return
            if path == "/health":
                self._send_json(200, {"status": "ok", "version": __version__})
                return
            self._send_json(404, {"error": f"Not found: {path}"})

        def do_POST(self) -> None:
            if not service.authorize(self.headers.get("Authorization")):
                self._send_json(401, {"error": "Unauthorized"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send_json(400, {"error": "Invalid Content-Length"})
                return
            if length <= 0 or length > MAX_BODY_BYTES:
                self._send_json(413, {"error": f"Body size must be between 1 and {MAX_BODY_BYTES} bytes"})
                return
            raw_body = self.rfile.read(length)
            try:
                req = json.loads(raw_body.decode("utf-8"))
            except Exception:
                self._send_json(400, service._error_resp(None, -32700, "Parse error"))
                return
            if not isinstance(req, dict):
                self._send_json(400, service._error_resp(None, -32600, "Invalid Request"))
                return

            if req.get("method") == "message/stream":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    for event in service.iter_stream_events(req):
                        chunk = f"data: {json.dumps(event, ensure_ascii=False)}\n\n".encode("utf-8")
                        self.wfile.write(chunk)
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    return
                return

            self._send_json(200, service.handle_jsonrpc(req))

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = ThreadingHTTPServer((host, port), _Handler)
    actual_port = server.server_address[1]
    service.base_url = f"http://{display_host}:{actual_port}"
    return server


def serve_a2a(
    host: str = "127.0.0.1",
    port: int = 8765,
    *,
    auth_token: str = "",
    allow_wake: bool = False,
    stream_timeout: float = 300.0,
    data_dir: Optional[Path] = None,
    home: Optional[Path] = None,
) -> None:
    effective_token = (auth_token or os.environ.get("SESSION_BRIDGE_A2A_TOKEN", "")).strip()
    server = make_a2a_server(
        host=host,
        port=port,
        auth_token=effective_token,
        allow_wake=allow_wake,
        stream_timeout=stream_timeout,
        data_dir=data_dir,
        home=home,
    )
    bound_host, bound_port = server.server_address[:2]
    print(
        f"session-bridge A2A server listening on http://{bound_host}:{bound_port} "
        f"(Agent Card: http://{bound_host}:{bound_port}/.well-known/agent-card.json, "
        f"allow_wake={allow_wake})",
        file=sys.stderr,
    )

    prev_term = None
    try:
        def _on_term(signum, frame):
            raise KeyboardInterrupt()

        prev_term = signal.signal(signal.SIGTERM, _on_term)
    except (ValueError, OSError):
        prev_term = None

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()
        if prev_term is not None:
            try:
                signal.signal(signal.SIGTERM, prev_term)
            except (ValueError, OSError):
                pass


def _validate_a2a_url(base_url: str) -> str:
    clean = (base_url or "").strip().rstrip("/")
    parsed = urllib.parse.urlparse(clean)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"A2A URL must use http:// or https:// with a valid host, got {base_url!r}")
    return clean


def _resolve_auth_token(auth_token: str = "", auth_env_var: str = "") -> str:
    tok = (auth_token or "").strip()
    if tok:
        return tok
    env_name = (auth_env_var or "").strip()
    if not env_name:
        return ""
    if not _ENV_VAR_RE.match(env_name):
        raise ValueError(f"Invalid env var name for auth_env_var: {auth_env_var!r}")
    val = os.environ.get(env_name, "").strip()
    if not val:
        raise ValueError(f"Environment variable {env_name!r} is not set or empty.")
    return val


def _build_http_opener(url: str) -> urllib.request.OpenerDirector:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if host in LOOPBACK_HOSTS:
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener()


def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload: Optional[Dict[str, Any]] = None,
    auth_token: str = "",
    timeout: float = 15.0,
) -> Dict[str, Any]:
    _validate_a2a_url(url)
    headers = {"Accept": "application/json"}
    if auth_token.strip():
        headers["Authorization"] = f"Bearer {auth_token.strip()}"
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    opener = _build_http_opener(url)
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw_bytes = resp.read(MAX_RESPONSE_BYTES + 1)
            if len(raw_bytes) > MAX_RESPONSE_BYTES:
                raise RuntimeError(f"A2A response exceeded {MAX_RESPONSE_BYTES} bytes limit")
            raw = raw_bytes.decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        err_body = exc.read(4096).decode("utf-8", errors="replace")
        raise RuntimeError(f"A2A HTTP {exc.code}: {err_body[:400]}") from exc


def fetch_agent_card(base_url: str, timeout: float = 10.0) -> Dict[str, Any]:
    clean = _validate_a2a_url(base_url)
    try:
        return _http_json(f"{clean}/.well-known/agent-card.json", method="GET", timeout=timeout)
    except RuntimeError as exc:
        if "A2A HTTP 404:" in str(exc):
            return _http_json(f"{clean}/.well-known/agent.json", method="GET", timeout=timeout)
        raise


def discover_a2a_agent(base_url: str, *, timeout: float = 10.0) -> Dict[str, Any]:
    """Fetch and summarize a remote A2A Agent Card."""
    clean = _validate_a2a_url(base_url)
    card = fetch_agent_card(clean, timeout=timeout)
    caps = card.get("capabilities") or {}
    skills = [
        {
            "id": s.get("id", ""),
            "name": s.get("name", ""),
            "description": s.get("description", ""),
            "tags": s.get("tags") or [],
        }
        for s in (card.get("skills") or [])
        if isinstance(s, dict)
    ]
    return {
        "url": clean,
        "name": card.get("name", ""),
        "description": card.get("description", ""),
        "protocol_version": card.get("protocolVersion", ""),
        "version": card.get("version", ""),
        "streaming": bool(caps.get("streaming", False)),
        "requires_auth": bool(card.get("securitySchemes") or card.get("security")),
        "skills": skills,
        "card": card,
    }


def send_a2a_message(
    base_url: str,
    text: str,
    *,
    task_id: str = "",
    target: str = "antigravity",
    sender: str = "a2a-client",
    kind: str = "handoff",
    subject: str = "",
    extra_data: Optional[Dict[str, Any]] = None,
    wake_peer: bool = False,
    wake_mode: str = "auto",
    blind: bool = False,
    auth_token: str = "",
    timeout: float = 30.0,
) -> Dict[str, Any]:
    if kind not in ledger.VALID_MESSAGE_KINDS:
        raise ValueError(f"kind must be one of {ledger.VALID_MESSAGE_KINDS}, got {kind!r}")
    if wake_mode not in wake.VALID_WAKE_MODES:
        raise ValueError(f"wake_mode must be one of {wake.VALID_WAKE_MODES}, got {wake_mode!r}")
    clean = _validate_a2a_url(base_url)
    data_payload: Dict[str, Any] = {}
    if isinstance(extra_data, dict):
        data_payload.update(extra_data)
    data_payload.update({
        "target": target,
        "sender": sender,
        "kind": kind,
        "wake": bool(wake_peer),
        "wake_mode": wake_mode,
        "blind": bool(blind),
    })
    if subject.strip():
        data_payload["subject"] = subject.strip()
    if task_id.strip():
        data_payload["task_slug"] = task_id.strip()

    params: Dict[str, Any] = {
        "message": {
            "role": "user",
            "messageId": f"msg-{uuid.uuid4().hex[:8]}",
            "parts": [
                {"kind": "text", "text": text},
                {"kind": "data", "data": data_payload},
            ],
        }
    }
    if task_id.strip():
        params["taskId"] = task_id.strip()

    rpc = {"jsonrpc": "2.0", "id": uuid.uuid4().hex[:8], "method": "message/send", "params": params}
    return _http_json(f"{clean}/", method="POST", payload=rpc, auth_token=auth_token, timeout=timeout)


def get_a2a_task(
    base_url: str,
    task_id: str,
    *,
    auth_token: str = "",
    timeout: float = 10.0,
) -> Dict[str, Any]:
    clean = _validate_a2a_url(base_url)
    rpc = {"jsonrpc": "2.0", "id": uuid.uuid4().hex[:8], "method": "tasks/get", "params": {"id": task_id}}
    return _http_json(f"{clean}/", method="POST", payload=rpc, auth_token=auth_token, timeout=timeout)


def cancel_a2a_task(
    base_url: str,
    task_id: str,
    *,
    auth_token: str = "",
    timeout: float = 10.0,
) -> Dict[str, Any]:
    clean = _validate_a2a_url(base_url)
    rpc = {"jsonrpc": "2.0", "id": uuid.uuid4().hex[:8], "method": "tasks/cancel", "params": {"id": task_id}}
    return _http_json(f"{clean}/", method="POST", payload=rpc, auth_token=auth_token, timeout=timeout)


def _a2a_state_to_bridge_status(state: str) -> str:
    clean = (state or "").strip().lower()
    if clean in ("completed", "canceled"):
        return "done"
    if clean in ("failed", "rejected", "input-required"):
        return "blocked"
    return "in_progress"


def _extract_artifact_texts(task_obj: Dict[str, Any]) -> List[str]:
    texts: List[str] = []
    for art in task_obj.get("artifacts") or []:
        if not isinstance(art, dict):
            continue
        for part in art.get("parts") or []:
            if not isinstance(part, dict):
                continue
            kind = str(part.get("kind") or part.get("type") or "").lower()
            if kind == "text" and part.get("text"):
                texts.append(str(part["text"]))
    return texts


def _mirror_remote_task(
    *,
    clean_url: str,
    slug: str,
    title: str,
    state: str,
    remote_task_id: str,
    artifact_texts: List[str],
    sender: str,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    bridge_status = _a2a_state_to_bridge_status(state)
    ball_with = "user" if bridge_status == "blocked" else "none"
    if artifact_texts:
        summary = f"[A2A {state}] {artifact_texts[-1][:380]}"
    else:
        summary = f"Remote A2A task `{remote_task_id}` on {clean_url} (state={state})"
    next_step = (
        ""
        if bridge_status == "done"
        else f"Poll via a2a_get_task(url='{clean_url}', task_id='{remote_task_id}')"
    )
    return ledger.upsert_task(
        slug=slug,
        title=title,
        status=bridge_status,
        ball_with=ball_with,
        summary=summary,
        next_step=next_step,
        updated_by=sender or "a2a-client",
        data_dir=data_dir,
    )


def delegate_a2a_task(
    base_url: str,
    text: str,
    *,
    task_slug: str = "",
    target: str = "antigravity",
    sender: str = "a2a-client",
    kind: str = "handoff",
    subject: str = "",
    extra_data: Optional[Dict[str, Any]] = None,
    wake_peer: bool = False,
    wake_mode: str = "auto",
    blind: bool = False,
    auth_token: str = "",
    auth_env_var: str = "",
    mirror_to_ledger: bool = True,
    timeout: float = 30.0,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Send a task to an A2A endpoint and optionally mirror status into bridge.db."""
    clean_url = _validate_a2a_url(base_url)
    token = _resolve_auth_token(auth_token=auth_token, auth_env_var=auth_env_var)
    rpc_resp = send_a2a_message(
        clean_url,
        text,
        task_id=task_slug,
        target=target,
        sender=sender,
        kind=kind,
        subject=subject,
        extra_data=extra_data,
        wake_peer=wake_peer,
        wake_mode=wake_mode,
        blind=blind,
        auth_token=token,
        timeout=timeout,
    )
    if "error" in rpc_resp:
        return {"status": "rpc_error", "url": clean_url, "error": rpc_resp["error"]}

    task_obj = rpc_resp.get("result") or {}
    remote_task_id = str(task_obj.get("id") or task_slug or "")
    state = str((task_obj.get("status") or {}).get("state") or "submitted")
    artifact_texts = _extract_artifact_texts(task_obj)

    out: Dict[str, Any] = {
        "status": "ok",
        "url": clean_url,
        "remote_task_id": remote_task_id,
        "state": state,
        "artifacts": task_obj.get("artifacts") or [],
        "artifact_texts": artifact_texts,
        "task": task_obj,
    }
    if mirror_to_ledger and remote_task_id:
        local_slug = task_slug.strip() or remote_task_id
        title = subject.strip() or (text.splitlines()[0][:80] if text.strip() else f"A2A: {remote_task_id}")
        mirrored = _mirror_remote_task(
            clean_url=clean_url,
            slug=local_slug,
            title=title,
            state=state,
            remote_task_id=remote_task_id,
            artifact_texts=artifact_texts,
            sender=sender,
            data_dir=data_dir,
        )
        out["mirrored_task"] = mirrored["task"]
    return out


def poll_a2a_task(
    base_url: str,
    task_id: str,
    *,
    task_slug: str = "",
    sender: str = "a2a-client",
    auth_token: str = "",
    auth_env_var: str = "",
    mirror_to_ledger: bool = True,
    timeout: float = 10.0,
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Fetch remote A2A task status/artifacts and optionally update local bridge.db."""
    clean_url = _validate_a2a_url(base_url)
    token = _resolve_auth_token(auth_token=auth_token, auth_env_var=auth_env_var)
    rpc_resp = get_a2a_task(clean_url, task_id, auth_token=token, timeout=timeout)
    if "error" in rpc_resp:
        return {"status": "rpc_error", "url": clean_url, "error": rpc_resp["error"]}

    task_obj = rpc_resp.get("result") or {}
    remote_task_id = str(task_obj.get("id") or task_id)
    state = str((task_obj.get("status") or {}).get("state") or "unknown")
    artifact_texts = _extract_artifact_texts(task_obj)

    out: Dict[str, Any] = {
        "status": "ok",
        "url": clean_url,
        "remote_task_id": remote_task_id,
        "state": state,
        "artifacts": task_obj.get("artifacts") or [],
        "artifact_texts": artifact_texts,
        "task": task_obj,
    }
    if mirror_to_ledger and remote_task_id:
        local_slug = task_slug.strip() or remote_task_id
        mirrored = _mirror_remote_task(
            clean_url=clean_url,
            slug=local_slug,
            title=f"A2A: {local_slug}",
            state=state,
            remote_task_id=remote_task_id,
            artifact_texts=artifact_texts,
            sender=sender,
            data_dir=data_dir,
        )
        out["mirrored_task"] = mirrored["task"]
    return out
