"""Tests for the experimental A2A HTTP/JSON-RPC + SSE gateway and client."""

from __future__ import annotations

import io
import json
import math
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List
from unittest.mock import patch

import pytest

from session_bridge import a2a, cli, ledger, wake


@pytest.mark.parametrize("client", [a2a.send_a2a_message, a2a.delegate_a2a_task])
@pytest.mark.parametrize("option", ["kind", "wake_mode"])
@pytest.mark.parametrize("value", ["bogus", ""])
def test_invalid_send_options_rejected_before_http(client, option, value, tmp_home) -> None:
    with patch.object(a2a, "_http_json") as http:
        with pytest.raises(ValueError, match=f"{option} must be one of"):
            client("http://127.0.0.1:9", "Hello", **{option: value})
        http.assert_not_called()
    assert not tmp_home["data_dir"].exists()


@pytest.mark.parametrize("option", ["--kind", "--wake-mode"])
@pytest.mark.parametrize("mirror", [False, True])
def test_cli_rejects_invalid_send_options_before_http(option, mirror, capsys) -> None:
    args = ["a2a-send", "--url", "http://127.0.0.1:9", "--text", "Hello", option, "bogus"]
    if mirror:
        args.append("--mirror")
    with patch.object(a2a, "_http_json") as http:
        with pytest.raises(SystemExit) as exc:
            cli.main(args)
        http.assert_not_called()
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert option in err and "invalid choice" in err


@pytest.mark.parametrize("kind", ledger.VALID_MESSAGE_KINDS)
@pytest.mark.parametrize("wake_mode", wake.VALID_WAKE_MODES)
def test_valid_send_options_preserved_in_payload(kind, wake_mode) -> None:
    response = {"result": {"id": "test-task"}}
    with patch.object(a2a, "_http_json", return_value=response) as http:
        result = a2a.send_a2a_message(
            "http://127.0.0.1:8765", "Hello", kind=kind, wake_mode=wake_mode,
        )
    assert result == response
    assert http.call_count == 1
    data = http.call_args.kwargs["payload"]["params"]["message"]["parts"][1]["data"]
    assert data["kind"] == kind
    assert data["wake_mode"] == wake_mode


@pytest.mark.parametrize("port", [-1, 65536, 99999, True, 1.5, "8765"])
def test_invalid_port_is_rejected_before_binding(port) -> None:
    with patch.object(a2a, "ThreadingHTTPServer") as server:
        with pytest.raises(ValueError, match="port.*0.*65535"):
            a2a.make_a2a_server(port=port)
        server.assert_not_called()


@pytest.mark.parametrize("port", [0, 65535])
def test_port_boundaries_reach_server(port: int) -> None:
    with patch.object(a2a, "ThreadingHTTPServer") as server:
        a2a.make_a2a_server(port=port)
        assert server.call_args.args[0] == ("127.0.0.1", port)


@pytest.mark.parametrize("value", ["-1", "99999", "abc"])
def test_cli_reports_invalid_port(value: str, capsys) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["a2a-serve", "--port", value])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "--port" in err and "integer" in err


def test_agent_card_and_auth_guards(tmp_home) -> None:
    with pytest.raises(ValueError, match="non-loopback"):
        a2a.validate_bind("0.0.0.0", "")
    a2a.validate_bind("0.0.0.0", "secret-token")
    a2a.validate_bind("127.0.0.1", "")

    svc = a2a.A2AService(
        base_url="http://127.0.0.1:8765",
        data_dir=tmp_home["data_dir"],
        home=tmp_home["home"],
        auth_token="secret-token",
        allow_wake=False,
    )
    assert svc.authorize(None) is False
    assert svc.authorize("Basic abc") is False
    assert svc.authorize("Bearer wrong") is False
    assert svc.authorize("Bearer secret-token") is True

    card_unauth = svc.agent_card()
    assert card_unauth["name"] == "session-bridge"
    assert card_unauth["capabilities"]["streaming"] is True
    assert "bearerAuth" in card_unauth["securitySchemes"]
    assert card_unauth["extensions"]["sessionBridge"]["redacted"] is True
    assert "allowWake" not in card_unauth["extensions"]["sessionBridge"]

    card_auth = svc.agent_card(authenticated=True)
    assert card_auth["extensions"]["sessionBridge"]["allowWake"] is False


def test_a2a_send_get_reply_and_cancel(tmp_home) -> None:
    svc = a2a.A2AService(
        base_url="http://127.0.0.1:8765",
        data_dir=tmp_home["data_dir"],
        home=tmp_home["home"],
    )

    send_resp = svc.handle_jsonrpc({
        "jsonrpc": "2.0",
        "id": "req-1",
        "method": "message/send",
        "params": {
            "taskId": "a2a-demo-1",
            "message": {
                "role": "user",
                "parts": [
                    {"kind": "text", "text": "Please review module X."},
                    {"kind": "data", "data": {"target": "claude", "subject": "Review module X"}},
                ],
            },
        },
    })
    task = send_resp["result"]
    assert task["id"] == "a2a-demo-1"
    assert task["status"]["state"] == "working"
    assert task["artifacts"] == []

    # Peer replies to a2a:<task_id> in mailbox
    ledger.send_message(
        recipient="a2a:a2a-demo-1",
        sender="claude:sess1",
        kind="review_verdict",
        task_slug="a2a-demo-1",
        subject="Approved with 0 issues",
        body="All tests pass.",
        update_task_status="approved",
        update_ball_with="none",
        data_dir=tmp_home["data_dir"],
        home=tmp_home["home"],
    )

    get_resp = svc.handle_jsonrpc({
        "jsonrpc": "2.0",
        "id": "req-2",
        "method": "tasks/get",
        "params": {"id": "a2a-demo-1"},
    })
    completed_task = get_resp["result"]
    assert completed_task["status"]["state"] == "completed"
    assert len(completed_task["artifacts"]) == 1
    assert "Approved with 0 issues" in completed_task["artifacts"][0]["parts"][0]["text"]

    cancel_resp = svc.handle_jsonrpc({
        "jsonrpc": "2.0",
        "id": "req-3",
        "method": "tasks/cancel",
        "params": {"id": "a2a-demo-1"},
    })
    assert cancel_resp["result"]["status"]["state"] == "canceled"

    list_resp = svc.handle_jsonrpc({
        "jsonrpc": "2.0",
        "id": "req-4",
        "method": "tasks/list",
        "params": {"includeDone": True},
    })
    assert len(list_resp["result"]["tasks"]) == 1


def test_a2a_wake_opt_in_guard(tmp_home, monkeypatch) -> None:
    calls: List[Dict[str, Any]] = []

    def _fake_wake(**kwargs: Any) -> Dict[str, Any]:
        calls.append(kwargs)
        return {"status": "spawned_background", "pid": 4242}

    monkeypatch.setattr(wake, "wake_peer", _fake_wake)

    svc_no_wake = a2a.A2AService(
        base_url="http://127.0.0.1:8765",
        data_dir=tmp_home["data_dir"],
        home=tmp_home["home"],
        allow_wake=False,
    )
    res_blocked = svc_no_wake.handle_jsonrpc({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "message/send",
        "params": {
            "taskId": "wake-blocked",
            "message": {
                "role": "user",
                "parts": [
                    {"kind": "text", "text": "Run check"},
                    {"kind": "data", "data": {"wake": True, "target": "antigravity"}},
                ],
            },
        },
    })
    assert calls == []
    assert "allow-wake" in res_blocked["result"]["metadata"]["wake_skipped_reason"]

    svc_wake = a2a.A2AService(
        base_url="http://127.0.0.1:8765",
        data_dir=tmp_home["data_dir"],
        home=tmp_home["home"],
        allow_wake=True,
    )
    res_ok = svc_wake.handle_jsonrpc({
        "jsonrpc": "2.0",
        "id": 2,
        "method": "message/send",
        "params": {
            "taskId": "wake-ok",
            "message": {
                "role": "user",
                "parts": [
                    {"kind": "text", "text": "Run blind check"},
                    {"kind": "data", "data": {"wake": True, "blind": True, "target": "antigravity"}},
                ],
            },
        },
    })
    assert len(calls) == 1
    assert calls[0]["reply_to"] == "a2a:wake-ok"
    assert calls[0]["blind"] is True
    assert calls[0]["background"] is True
    assert res_ok["result"]["metadata"]["wake"]["pid"] == 4242


def test_a2a_sse_message_stream(tmp_home) -> None:
    svc = a2a.A2AService(
        base_url="http://127.0.0.1:8765",
        data_dir=tmp_home["data_dir"],
        home=tmp_home["home"],
        stream_timeout=5.0,
        poll_interval=0.05,
    )

    def _reply_soon() -> None:
        time.sleep(0.15)
        ledger.send_message(
            recipient="a2a:stream-1",
            sender="antigravity:wake",
            kind="note",
            task_slug="stream-1",
            subject="Stream reply ready",
            body="Result payload",
            update_task_status="done",
            update_ball_with="none",
            data_dir=tmp_home["data_dir"],
            home=tmp_home["home"],
        )

    t = threading.Thread(target=_reply_soon, daemon=True)
    t.start()

    events = list(
        svc.iter_stream_events({
            "jsonrpc": "2.0",
            "id": "s1",
            "method": "message/stream",
            "params": {
                "taskId": "stream-1",
                "message": {"role": "user", "parts": [{"kind": "text", "text": "Stream test"}]},
            },
        })
    )
    t.join(timeout=2.0)

    kinds = [ev["result"]["kind"] for ev in events]
    assert kinds == ["status-update", "artifact-update", "status-update"]
    assert events[0]["result"]["final"] is False
    assert "Stream reply ready" in events[1]["result"]["artifact"]["name"]
    assert events[2]["result"]["final"] is True
    assert events[2]["result"]["status"]["state"] == "completed"


def test_a2a_client_helpers(tmp_home, monkeypatch) -> None:
    svc = a2a.A2AService(
        base_url="http://127.0.0.1:8765",
        data_dir=tmp_home["data_dir"],
        home=tmp_home["home"],
        auth_token="tok-123",
    )

    class _FakeResp:
        def __init__(self, obj: Dict[str, Any]) -> None:
            self._bio = io.BytesIO(json.dumps(obj).encode("utf-8"))

        def read(self, n: int = -1) -> bytes:
            return self._bio.read(n)

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

    class _FakeOpener:
        def open(self, req: urllib.request.Request, timeout: float = 10.0) -> _FakeResp:
            path = urllib.parse.urlparse(req.full_url).path
            if req.get_method() == "GET" and path == "/.well-known/agent-card.json":
                return _FakeResp(svc.agent_card())
            assert svc.authorize(req.get_header("Authorization")) is True
            body = json.loads((req.data or b"{}").decode("utf-8"))
            return _FakeResp(svc.handle_jsonrpc(body))

    monkeypatch.setattr(a2a, "_build_http_opener", lambda _url: _FakeOpener())

    card = a2a.fetch_agent_card("http://127.0.0.1:8765")
    assert card["name"] == "session-bridge"

    sent = a2a.send_a2a_message(
        "http://127.0.0.1:8765",
        "Check build",
        task_id="cli-a2a-1",
        auth_token="tok-123",
    )
    assert sent["result"]["id"] == "cli-a2a-1"

    got = a2a.get_a2a_task("http://127.0.0.1:8765", "cli-a2a-1", auth_token="tok-123")
    assert got["result"]["status"]["state"] == "working"

    canceled = a2a.cancel_a2a_task("http://127.0.0.1:8765", "cli-a2a-1", auth_token="tok-123")
    assert canceled["result"]["status"]["state"] == "canceled"


def test_a2a_url_scheme_and_env_var_security(monkeypatch) -> None:
    with pytest.raises(ValueError, match="http:// or https://"):
        a2a.discover_a2a_agent("file:///etc/passwd")

    with pytest.raises(ValueError, match="Invalid env var name"):
        a2a._resolve_auth_token(auth_env_var="BAD-NAME!")

    monkeypatch.delenv("MISSING_A2A_TOKEN", raising=False)
    with pytest.raises(ValueError, match="not set or empty"):
        a2a._resolve_auth_token(auth_env_var="MISSING_A2A_TOKEN")

    class _FakeResp:
        def __init__(self, obj: Dict[str, Any]) -> None:
            self._bio = io.BytesIO(json.dumps(obj).encode("utf-8"))

        def read(self, n: int = -1) -> bytes:
            return self._bio.read(n)

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

    class _FallbackOpener:
        def open(self, req: urllib.request.Request, timeout: float = 10.0) -> _FakeResp:
            path = urllib.parse.urlparse(req.full_url).path
            if path == "/.well-known/agent-card.json":
                raise urllib.error.HTTPError(
                    req.full_url, 404, "Not Found", {}, io.BytesIO(b"not found")
                )
            assert path == "/.well-known/agent.json"
            return _FakeResp({"name": "legacy-agent", "protocolVersion": "0.2.0", "skills": []})

    monkeypatch.setattr(a2a, "_build_http_opener", lambda _url: _FallbackOpener())
    discovered = a2a.discover_a2a_agent("https://agent.example.com")
    assert discovered["name"] == "legacy-agent"


def test_a2a_delegate_and_poll_mirror_to_ledger(tmp_home, monkeypatch) -> None:
    remote_dir = tmp_home["tmp_path"] / "remote_bridge"
    local_dir = tmp_home["data_dir"]
    secret = "super-secret-bearer"
    monkeypatch.setenv("TEST_A2A_SECRET", secret)

    remote_svc = a2a.A2AService(
        base_url="http://127.0.0.1:9999",
        data_dir=remote_dir,
        home=tmp_home["home"],
        auth_token=secret,
    )

    class _FakeResp:
        def __init__(self, obj: Dict[str, Any]) -> None:
            self._bio = io.BytesIO(json.dumps(obj).encode("utf-8"))

        def read(self, n: int = -1) -> bytes:
            return self._bio.read(n)

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

    class _BridgeOpener:
        def open(self, req: urllib.request.Request, timeout: float = 10.0) -> _FakeResp:
            assert remote_svc.authorize(req.get_header("Authorization")) is True
            body = json.loads((req.data or b"{}").decode("utf-8"))
            return _FakeResp(remote_svc.handle_jsonrpc(body))

    monkeypatch.setattr(a2a, "_build_http_opener", lambda _url: _BridgeOpener())

    delegated = a2a.delegate_a2a_task(
        "http://127.0.0.1:9999",
        "Run remote regression suite",
        task_slug="remote-reg-1",
        target="claude",
        sender="antigravity:local",
        subject="Remote regression",
        auth_env_var="TEST_A2A_SECRET",
        mirror_to_ledger=True,
        data_dir=local_dir,
    )
    assert delegated["status"] == "ok"
    assert delegated["state"] == "working"
    assert delegated["mirrored_task"]["status"] == "in_progress"

    # Remote peer finishes and replies to a2a:remote-reg-1
    ledger.send_message(
        recipient="a2a:remote-reg-1",
        sender="claude:remote",
        kind="review_verdict",
        task_slug="remote-reg-1",
        subject="Remote suite green",
        body="42/42 tests passed on remote host.",
        update_task_status="done",
        update_ball_with="none",
        data_dir=remote_dir,
        home=tmp_home["home"],
    )

    polled = a2a.poll_a2a_task(
        "http://127.0.0.1:9999",
        "remote-reg-1",
        auth_env_var="TEST_A2A_SECRET",
        mirror_to_ledger=True,
        data_dir=local_dir,
    )
    assert polled["state"] == "completed"
    assert polled["mirrored_task"]["status"] == "done"
    assert "42/42 tests passed" in polled["artifact_texts"][0]

    # Secret token must never appear in local ledger or SQLite
    ledger_md = (local_dir / "LEDGER.md").read_text(encoding="utf-8")
    assert secret not in ledger_md
    assert secret.encode("utf-8") not in (local_dir / "bridge.db").read_bytes()
    assert secret not in json.dumps(delegated)
    assert secret not in json.dumps(polled)



@pytest.mark.parametrize("timeout", [0, -1, math.nan, math.inf, -math.inf, True])
def test_discover_rejects_invalid_timeout_before_http(timeout) -> None:
    with patch.object(a2a.urllib.request, "build_opener") as build_opener:
        with pytest.raises(ValueError, match="timeout must be a positive, finite"):
            a2a.discover_a2a_agent("http://127.0.0.1:9", timeout=timeout)
    build_opener.assert_not_called()


@pytest.mark.parametrize("timeout", [0, -1, math.nan, math.inf, -math.inf, True])
def test_stream_rejects_invalid_timeout_before_http(timeout) -> None:
    with patch.object(a2a.urllib.request, "build_opener") as build_opener:
        with pytest.raises(ValueError, match="timeout must be a positive, finite"):
            list(a2a.stream_a2a_message("http://127.0.0.1:9", "Hello", timeout=timeout))
    build_opener.assert_not_called()


def test_doorbell_monitor_survives_transient_sqlite_lock(tmp_home, monkeypatch) -> None:
    import sqlite3

    svc = a2a.A2AService(
        base_url="http://127.0.0.1:8765",
        data_dir=tmp_home["data_dir"],
        home=tmp_home["home"],
        allow_push=True,
        stream_timeout=5.0,
        poll_interval=0.05,
    )
    attempts = {"count": 0}
    fired = threading.Event()
    calls: List[Dict[str, Any]] = []

    def _flaky_list_tasks(**kwargs: Any) -> Dict[str, Any]:
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise sqlite3.OperationalError("database is locked")
        return {"tasks": [{"slug": "lock-task", "status": "done", "next_step": "", "updated_at": ""}]}

    def _fake_doorbell(url: str, payload: Dict[str, Any], **kwargs: Any) -> Dict[str, Any]:
        calls.append({"url": url, "payload": payload})
        fired.set()
        return {"status": "delivered", "url": url, "http_status": 200}

    monkeypatch.setattr(ledger, "list_tasks", _flaky_list_tasks)
    monkeypatch.setattr(a2a, "_load_task_messages", lambda *a, **kw: [])
    monkeypatch.setattr(a2a, "fire_doorbell", _fake_doorbell)

    try:
        svc._spawn_doorbell_monitor(
            task_id="lock-task",
            last_seen_id=0,
            url="http://127.0.0.1:9999/hook",
        )
        assert fired.wait(timeout=3.0), "Doorbell monitor should retry past transient SQLite lock"
        assert attempts["count"] >= 2
        assert len(calls) == 1
        assert calls[0]["payload"]["taskId"] == "lock-task"
    finally:
        svc.close()
