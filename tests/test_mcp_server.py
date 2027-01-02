"""End-to-end tests for the MCP stdio JSON-RPC server (newline & Content-Length framing)."""

from __future__ import annotations

import io
import json
from typing import Any, Dict, List

from conftest import seed_codex_session, seed_gemini_sessions

from session_bridge import mcp_server


def _run_stdio(requests: List[Dict[str, Any]], *, content_length: bool = False, home=None, data_dir=None) -> List[Dict[str, Any]]:
    chunks: List[bytes] = []
    for req in requests:
        payload = json.dumps(req).encode("utf-8")
        if content_length:
            chunks.append(f"Content-Length: {len(payload)}\r\n\r\n".encode("ascii") + payload)
        else:
            chunks.append(payload + b"\n")

    stdin = io.BytesIO(b"".join(chunks))
    stdout = io.BytesIO()
    mcp_server.run_mcp_server(stdin=stdin, stdout=stdout, home=home, data_dir=data_dir)
    raw_out = stdout.getvalue()

    responses: List[Dict[str, Any]] = []
    if content_length:
        buf = io.BytesIO(raw_out)
        while True:
            header = buf.readline()
            if not header:
                break
            if header.lower().startswith(b"content-length:"):
                length = int(header.split(b":", 1)[1].strip())
                buf.readline()  # \r\n
                responses.append(json.loads(buf.read(length).decode("utf-8")))
    else:
        for line in raw_out.decode("utf-8").splitlines():
            if line.strip():
                responses.append(json.loads(line))
    return responses


def test_mcp_initialize_list_and_tools_newline(tmp_home) -> None:
    home = tmp_home["home"]
    data_dir = tmp_home["data_dir"]
    seed_codex_session(home)
    seed_gemini_sessions(home)

    resps = _run_stdio(
        [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "list_codex_sessions", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "list_gemini_sessions", "arguments": {}}},
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "name": "bridge_send_message",
                    "arguments": {
                        "recipient": "codex",
                        "sender": "claude:abc",
                        "subject": "Hi",
                        "body": "Test body",
                    },
                },
            },
        ],
        home=home,
        data_dir=data_dir,
    )
    assert len(resps) == 6
    assert resps[0]["result"]["serverInfo"]["name"] == "session-bridge"
    tool_names = {t["name"] for t in resps[2]["result"]["tools"]}
    assert len(tool_names) == 25
    assert {
        "list_codex_sessions",
        "read_gemini_session",
        "bridge_send_message",
        "bridge_wake_peer",
        "bridge_get_budgets",
        "bridge_report_limit",
        "bridge_route_task",
        "a2a_discover",
        "a2a_send_task",
        "a2a_get_task",
        "a2a_cancel_task",
    } <= tool_names

    codex_out = json.loads(resps[3]["result"]["content"][0]["text"])
    assert codex_out["total_matched"] == 1

    gem_out = json.loads(resps[4]["result"]["content"][0]["text"])
    assert gem_out["total_matched"] == 2

    sent = json.loads(resps[5]["result"]["content"][0]["text"])
    assert sent["delivery"] == "queued_for_next_turn"
    assert "routing_warning" in sent


def test_mcp_check_inbox_scoping_and_safe_auto_ack(tmp_home) -> None:
    home = tmp_home["home"]
    data_dir = tmp_home["data_dir"]
    resps = _run_stdio(
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "bridge_send_message",
                    "arguments": {
                        "recipient": "claude",
                        "sender": "antigravity:conv1",
                        "subject": "Unscoped note",
                        "body": "Body 1",
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "bridge_send_message",
                    "arguments": {
                        "recipient": "claude:sess-alpha",
                        "sender": "antigravity:conv1",
                        "subject": "Direct note",
                        "body": "Body 2",
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "bridge_check_inbox",
                    "arguments": {"target": "claude"},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "bridge_check_inbox",
                    "arguments": {"target": "claude", "session_id": "sess-alpha"},
                },
            },
        ],
        home=home,
        data_dir=data_dir,
    )
    unscoped_read = json.loads(resps[2]["result"]["content"][0]["text"])
    assert [m["subject"] for m in unscoped_read["messages"]] == ["Unscoped note"]
    assert unscoped_read["acknowledged_ids"] == []
    assert "ack_skipped_reason" in unscoped_read

    direct_read = json.loads(resps[3]["result"]["content"][0]["text"])
    assert [m["subject"] for m in direct_read["messages"]] == ["Direct note"]
    assert len(direct_read["acknowledged_ids"]) == 1
    assert direct_read["unscoped_broadcasts_available"] == 1


def test_mcp_content_length_framing(tmp_home) -> None:
    resps = _run_stdio(
        [
            {"jsonrpc": "2.0", "id": 10, "method": "ping"},
            {"jsonrpc": "2.0", "id": 11, "method": "unknown/method"},
        ],
        content_length=True,
        home=tmp_home["home"],
        data_dir=tmp_home["data_dir"],
    )
    assert resps[0]["result"] == {}
    assert resps[1]["error"]["code"] == -32601


def test_mcp_outbound_a2a_tools(tmp_home, monkeypatch) -> None:
    from session_bridge import a2a

    remote_dir = tmp_home["tmp_path"] / "remote_mcp_a2a"
    remote_svc = a2a.A2AService(
        base_url="http://127.0.0.1:8765",
        data_dir=remote_dir,
        home=tmp_home["home"],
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

    class _Opener:
        def open(self, req: urllib.request.Request, timeout: float = 10.0) -> _FakeResp:
            import urllib.parse

            path = urllib.parse.urlparse(req.full_url).path
            if req.get_method() == "GET" and path == "/.well-known/agent-card.json":
                return _FakeResp(remote_svc.agent_card())
            body = json.loads((req.data or b"{}").decode("utf-8"))
            return _FakeResp(remote_svc.handle_jsonrpc(body))

    monkeypatch.setattr(a2a, "_build_http_opener", lambda _url: _Opener())

    resps = _run_stdio(
        [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "a2a_discover", "arguments": {"url": "http://127.0.0.1:8765"}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "a2a_send_task", "arguments": {"url": "http://127.0.0.1:8765", "text": "Inspect logs", "task_slug": "mcp-a2a-1"}}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "a2a_get_task", "arguments": {"url": "http://127.0.0.1:8765", "task_id": "mcp-a2a-1"}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "a2a_cancel_task", "arguments": {"url": "http://127.0.0.1:8765", "task_id": "mcp-a2a-1"}}},
        ],
        home=tmp_home["home"],
        data_dir=tmp_home["data_dir"],
    )
    disc = json.loads(resps[0]["result"]["content"][0]["text"])
    sent = json.loads(resps[1]["result"]["content"][0]["text"])
    got = json.loads(resps[2]["result"]["content"][0]["text"])
    canceled = json.loads(resps[3]["result"]["content"][0]["text"])
    assert disc["name"] == "session-bridge"
    assert sent["mirrored_task"]["slug"] == "mcp-a2a-1"
    assert got["state"] == "working"
    assert canceled["state"] == "canceled"
    assert canceled["mirrored_task"]["status"] == "done"


def test_mcp_tools_list_reflects_extra_ball_with(tmp_home, monkeypatch) -> None:
    monkeypatch.setenv("SESSION_BRIDGE_EXTRA_BALL_WITH", "maintainer")
    resps = _run_stdio(
        [{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}],
        home=tmp_home["home"],
        data_dir=tmp_home["data_dir"],
    )
    by_name = {t["name"]: t for t in resps[0]["result"]["tools"]}
    assert "maintainer" in by_name["ledger_upsert_task"]["inputSchema"]["properties"]["ball_with"]["enum"]
    assert "maintainer" in by_name["bridge_send_message"]["inputSchema"]["properties"]["update_ball_with"]["enum"]
    assert "reply_to_id" in by_name["bridge_send_message"]["inputSchema"]["properties"]


def test_mcp_bridge_send_message_reply_to_id(tmp_home) -> None:
    repo = tmp_home["tmp_path"] / "repo-mcp"
    (repo / ".git").mkdir(parents=True)
    resps = _run_stdio(
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "bridge_send_message",
                    "arguments": {
                        "recipient": "claude:sess-x",
                        "sender": "antigravity:conv-x",
                        "subject": "Thread root",
                        "body": "Root body",
                        "workspace": str(repo),
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "bridge_send_message",
                    "arguments": {
                        "reply_to_id": 1,
                        "sender": "claude:sess-x",
                        "body": "Reply body",
                        "kind": "review_verdict",
                    },
                },
            },
        ],
        home=tmp_home["home"],
        data_dir=tmp_home["data_dir"],
    )
    reply = json.loads(resps[1]["result"]["content"][0]["text"])
    assert reply["recipient"] == "antigravity:conv-x"
    assert reply["subject"] == "Re: Thread root"
    assert reply["reply_to_id"] == 1
    assert reply["workspace"] == json.loads(resps[0]["result"]["content"][0]["text"])["workspace"]


def test_mcp_quota_routing_and_auto_wake_stdio(tmp_home, monkeypatch) -> None:
    from session_bridge import quota

    monkeypatch.setattr(quota, "resolve_agent_binary", lambda agent, override=None: f"{agent}-fake")
    monkeypatch.setattr(quota, "probe_start_error", lambda agent, executable: None)
    resps = _run_stdio(
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "bridge_report_limit",
                    "arguments": {"agent": "codex", "window_left_pct": 92.0, "note": "plenty of room"},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "bridge_get_budgets",
                    "arguments": {"include_live_cli": False},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "bridge_route_task",
                    "arguments": {"policy": "most_headroom", "include_live_cli": False},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "bridge_wake_peer",
                    "arguments": {
                        "target": "auto",
                        "routing_policy": "most_headroom",
                        "dry_run": True,
                        "prompt": "Check PR",
                    },
                },
            },
        ],
        home=tmp_home["home"],
        data_dir=tmp_home["data_dir"],
    )
    assert all(not r["result"]["isError"] for r in resps)
    rep = json.loads(resps[0]["result"]["content"][0]["text"])
    assert rep["agent"] == "codex"
    assert rep["status"] == "available"

    budgets = json.loads(resps[1]["result"]["content"][0]["text"])
    assert budgets["agents"]["codex"]["min_left_pct"] == 92.0

    route = json.loads(resps[2]["result"]["content"][0]["text"])
    assert route["selected"] == "codex"

    woken = json.loads(resps[3]["result"]["content"][0]["text"])
    assert woken["status"] == "dry_run"
    assert woken["target_peer"] == "codex"
    assert woken["routing"]["selected"] == "codex"
