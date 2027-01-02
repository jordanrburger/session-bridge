"""Multi-node TCP end-to-end tests for A2A pairing, streaming, cancel, and doorbell webhooks."""

from __future__ import annotations

import json
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Iterator, List, Tuple

import pytest

from session_bridge import a2a, cli, ledger, wake


@contextmanager
def _live_server(**kwargs: Any) -> Iterator[Tuple[Any, str]]:
    server = a2a.make_a2a_server(host="127.0.0.1", port=0, **kwargs)
    host, port = server.server_address[:2]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, f"http://{host}:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


@contextmanager
def _webhook_receiver() -> Iterator[Tuple[str, List[Dict[str, Any]], threading.Event]]:
    received: List[Dict[str, Any]] = []
    got_event = threading.Event()

    class _HookHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            received.append({
                "path": self.path,
                "headers": {k.lower(): v for k, v in self.headers.items()},
                "raw": raw,
                "json": json.loads(raw.decode("utf-8")),
            })
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")
            got_event.set()

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _HookHandler)
    host, port = server.server_address[:2]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://{host}:{port}/doorbell", received, got_event
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


@pytest.mark.parametrize(
    ("target", "expected_ball"),
    [
        ("codex", "codex"),
        ("codex:sess-1", "codex"),
        ("gemini", "gemini"),
        ("claude", "claude"),
        ("antigravity:conv-1", "antigravity"),
        ("auto", "none"),
    ],
)
def test_a2a_ball_with_inference(target: str, expected_ball: str, tmp_home) -> None:
    svc = a2a.A2AService(
        base_url="http://127.0.0.1:8765",
        data_dir=tmp_home["data_dir"],
        home=tmp_home["home"],
    )
    resp = svc.handle_jsonrpc({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "message/send",
        "params": {
            "taskId": f"ball-{target.replace(':', '-')}",
            "message": {
                "role": "user",
                "parts": [
                    {"kind": "text", "text": "Check ownership"},
                    {"kind": "data", "data": {"target": target}},
                ],
            },
        },
    })
    assert resp["result"]["metadata"]["ball_with"] == expected_ball
    assert resp["result"]["metadata"]["trust_boundary"] == "untrusted_remote_context"


def test_a2a_public_url_and_agent_card_redaction(tmp_home) -> None:
    node_dir = tmp_home["tmp_path"] / "node_redacted"
    with _live_server(
        auth_token="admin-secret",
        public_url="https://agents.example.com/bridge",
        allow_wake=True,
        allow_push=True,
        data_dir=node_dir,
        home=tmp_home["home"],
    ) as (_, url):
        unauth = a2a.discover_a2a_agent(url)
        assert unauth["card"]["url"] == "https://agents.example.com/bridge/"
        assert unauth["requires_auth"] is True
        assert unauth["push_notifications"] is True
        ext_unauth = unauth["card"]["extensions"]["sessionBridge"]
        assert ext_unauth["redacted"] is True
        assert "detectedClients" not in ext_unauth
        assert "activeWatchers" not in ext_unauth
        assert "allowWake" not in ext_unauth

        auth = a2a.discover_a2a_agent(url, auth_token="admin-secret")
        ext_auth = auth["card"]["extensions"]["sessionBridge"]
        assert ext_auth.get("redacted") is not True
        assert "detectedClients" in ext_auth
        assert ext_auth["allowWake"] is True
        assert ext_auth["allowPush"] is True


def test_a2a_paired_peer_permissions_routing_and_revocation(tmp_home, monkeypatch) -> None:
    node_dir = tmp_home["tmp_path"] / "node_pair"
    wake_calls: List[Dict[str, Any]] = []

    def _fake_wake(**kwargs: Any) -> Dict[str, Any]:
        wake_calls.append(kwargs)
        return {"status": "spawned_background", "pid": 9001}

    monkeypatch.setattr(wake, "wake_peer", _fake_wake)

    peer_restricted = ledger.create_a2a_peer(
        "ci-bot",
        allow_wake=False,
        allowed_targets=["codex"],
        data_dir=node_dir,
    )
    peer_trusted = ledger.create_a2a_peer(
        "reviewer-bot",
        allow_wake=True,
        allowed_targets=["auto", "codex"],
        data_dir=node_dir,
    )

    # list_a2a_peers must never leak token_hash or doorbell secrets
    listed = ledger.list_a2a_peers(data_dir=node_dir)["peers"]
    assert len(listed) == 2
    for row in listed:
        assert "token_hash" not in row
        assert "doorbell_secret" not in row

    with _live_server(
        allow_wake=True,
        data_dir=node_dir,
        home=tmp_home["home"],
    ) as (_, url):
        # Allowed target succeeds, forces sender to a2a-peer:<name>, skips wake
        ok_resp = a2a.send_a2a_message(
            url,
            "Run lint",
            task_id="pair-ok",
            target="codex",
            sender="spoofed-admin",
            wake_peer=True,
            auth_token=peer_restricted["token"],
        )
        res_ok = ok_resp["result"]
        assert res_ok["metadata"]["authenticated_peer"] == "ci-bot"
        assert res_ok["metadata"]["ball_with"] == "codex"
        assert res_ok["history"][0]["parts"][1]["data"]["sender"] == "a2a-peer:ci-bot"
        assert "allow_wake permission" in res_ok["metadata"]["wake_skipped_reason"]
        assert wake_calls == []

        # Disallowed target returns JSON-RPC -32003
        denied_resp = a2a.send_a2a_message(
            url,
            "Should be denied",
            task_id="pair-denied",
            target="claude",
            auth_token=peer_restricted["token"],
        )
        assert denied_resp["error"]["code"] == -32003

        # Trusted peer with allow_wake=True forwards routing_policy & failover and wraps untrusted context
        wake_resp = a2a.send_a2a_message(
            url,
            "Please inspect the diff",
            task_id="pair-wake",
            target="auto",
            wake_peer=True,
            routing_policy="burn_expiring",
            failover=True,
            auth_token=peer_trusted["token"],
        )
        assert wake_resp["result"]["metadata"]["wake"]["pid"] == 9001
        assert wake_resp["result"]["metadata"]["ball_with"] == "none"
        assert len(wake_calls) == 1
        assert wake_calls[0]["routing_policy"] == "burn_expiring"
        assert wake_calls[0]["failover"] is True
        assert "untrusted external input" in wake_calls[0]["prompt"]
        assert "a2a-peer:reviewer-bot" in wake_calls[0]["prompt"]

        # Revoke restricted peer -> immediate HTTP 401
        ledger.revoke_a2a_peer(peer_restricted["peer_id"], data_dir=node_dir)
        with pytest.raises(RuntimeError, match="HTTP 401"):
            a2a.send_a2a_message(
                url,
                "After revoke",
                task_id="pair-after-revoke",
                target="codex",
                auth_token=peer_restricted["token"],
            )


def test_a2a_multinode_stream_and_cancel(tmp_home) -> None:
    node_a_dir = tmp_home["tmp_path"] / "node_a"
    node_b_dir = tmp_home["tmp_path"] / "node_b"

    with _live_server(
        stream_timeout=5.0,
        poll_interval=0.05,
        data_dir=node_b_dir,
        home=tmp_home["home"],
    ) as (_, url_b):
        def _reply_on_b() -> None:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if ledger.check_inbox("codex", ack=False, data_dir=node_b_dir)["messages"]:
                    break
                time.sleep(0.05)
            ledger.send_message(
                recipient="a2a:stream-e2e-1",
                sender="codex:sess-b",
                kind="review_verdict",
                task_slug="stream-e2e-1",
                subject="Looks solid",
                body="Zero blockers.",
                update_task_status="approved",
                update_ball_with="none",
                data_dir=node_b_dir,
                home=tmp_home["home"],
            )

        replier = threading.Thread(target=_reply_on_b, daemon=True)
        replier.start()

        events = list(
            a2a.stream_a2a_message(
                url_b,
                "Stream this review",
                task_id="stream-e2e-1",
                target="codex",
                timeout=5.0,
            )
        )
        replier.join(timeout=2.0)

        kinds = [ev["result"]["kind"] for ev in events]
        assert kinds == ["status-update", "artifact-update", "status-update"]
        assert events[0]["result"]["final"] is False
        assert "Looks solid" in events[1]["result"]["artifact"]["name"]
        assert events[2]["result"]["final"] is True
        assert events[2]["result"]["status"]["state"] == "completed"

        # Delegate a second task from Node A to Node B, then cancel & mirror
        delegated = a2a.delegate_a2a_task(
            url_b,
            "Cancelable work",
            task_slug="cancel-e2e-1",
            target="gemini",
            data_dir=node_a_dir,
        )
        assert delegated["mirrored_task"]["status"] == "in_progress"

        canceled = a2a.cancel_remote_a2a_task(
            url_b,
            "cancel-e2e-1",
            data_dir=node_a_dir,
        )
        assert canceled["state"] == "canceled"
        assert canceled["mirrored_task"]["status"] == "done"

        remote_state = a2a.get_a2a_task(url_b, "cancel-e2e-1")["result"]["status"]["state"]
        assert remote_state == "canceled"


def test_a2a_signed_doorbell_webhook(tmp_home) -> None:
    node_dir = tmp_home["tmp_path"] / "node_doorbell"
    with _webhook_receiver() as (hook_url, received, got_event):
        peer = ledger.create_a2a_peer(
            "bell-peer",
            doorbell_url=hook_url,
            data_dir=node_dir,
        )
        assert peer["doorbell_secret"].startswith("sbd_")

        with _live_server(
            allow_push=True,
            stream_timeout=5.0,
            poll_interval=0.05,
            data_dir=node_dir,
            home=tmp_home["home"],
        ) as (_, url):
            sent = a2a.send_a2a_message(
                url,
                "Ring doorbell when done",
                task_id="doorbell-e2e-1",
                target="codex",
                auth_token=peer["token"],
            )
            assert sent["result"]["metadata"]["doorbell_registered"] is True

            ledger.send_message(
                recipient="a2a:doorbell-e2e-1",
                sender="codex:worker",
                kind="note",
                task_slug="doorbell-e2e-1",
                subject="Done!",
                body="Finished task.",
                update_task_status="done",
                update_ball_with="none",
                data_dir=node_dir,
                home=tmp_home["home"],
            )

            assert got_event.wait(timeout=3.0), "Expected signed doorbell webhook callback"
            assert len(received) == 1
            hit = received[0]
            expected_sig = a2a.sign_doorbell_payload(hit["raw"], peer["doorbell_secret"])
            assert hit["headers"]["x-session-bridge-event"] == "a2a.task.update"
            assert hit["headers"]["x-session-bridge-signature"] == expected_sig
            assert hit["json"]["taskId"] == "doorbell-e2e-1"
            assert hit["json"]["task"]["status"]["state"] == "completed"


def test_a2a_pair_cli_commands(tmp_home, monkeypatch, capsys) -> None:
    monkeypatch.setenv("SESSION_BRIDGE_DIR", str(tmp_home["data_dir"]))

    assert cli.main(["a2a-pair", "create", "laptop", "--targets", "codex", "gemini", "--json"]) == 0
    created = json.loads(capsys.readouterr().out)
    assert created["name"] == "laptop"
    assert created["token"].startswith("sbp_")
    assert created["allowed_targets"] == ["codex", "gemini"]

    assert cli.main(["a2a-pair", "list"]) == 0
    list_out = capsys.readouterr().out
    assert "laptop" in list_out
    assert created["token"] not in list_out

    assert cli.main(["a2a-pair", "revoke", "laptop", "--json"]) == 0
    revoked = json.loads(capsys.readouterr().out)
    assert revoked["revoked_at"] is not None
    assert cli.main(["a2a-pair", "list"]) == 0
    assert "No paired A2A peers." in capsys.readouterr().out


def test_a2a_doorbell_url_rejects_non_loopback_http() -> None:
    with pytest.raises(ValueError, match="https://"):
        a2a._validate_doorbell_url("http://external.example.com/hook")
    assert a2a._validate_doorbell_url("https://external.example.com/hook") == "https://external.example.com/hook"
    assert a2a._validate_doorbell_url("http://127.0.0.1:9999/hook") == "http://127.0.0.1:9999/hook"


def test_create_a2a_peer_rejects_duplicate_active_name(tmp_home) -> None:
    data_dir = tmp_home["data_dir"]
    ledger.create_a2a_peer("ci-bot", data_dir=data_dir)
    with pytest.raises(ValueError, match="already exists"):
        ledger.create_a2a_peer("ci-bot", data_dir=data_dir)
    ledger.revoke_a2a_peer("ci-bot", data_dir=data_dir)
    recreated = ledger.create_a2a_peer("ci-bot", data_dir=data_dir)
    assert recreated["name"] == "ci-bot"
