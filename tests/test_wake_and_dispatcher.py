"""Tests for surface-aware wakeup, ConversationService dispatcher, and EPERM resilience."""

from __future__ import annotations

import io
import json
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List

import pytest
from conftest import seed_antigravity_session, seed_claude_session

from session_bridge import cli, dispatcher, installer, ledger, paths, wake


def _seed_agy_cli_session(home: Path, conv_id: str = "cli11111-2222-3333-4444-555555555555") -> None:
    logs = home / ".gemini" / "antigravity-cli" / "brain" / conv_id / ".system_generated" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    (logs / "transcript.jsonl").write_text(
        json.dumps({"type": "USER_INPUT", "content": "CLI session task"}) + "\n",
        encoding="utf-8",
    )


def test_send_message_reports_surface_and_wake_options(tmp_home) -> None:
    home = tmp_home["home"]
    data_dir = tmp_home["data_dir"]
    seed_antigravity_session(home, conv_id="app11111-2222-3333-4444-555555555555")
    _seed_agy_cli_session(home, conv_id="cli11111-2222-3333-4444-555555555555")

    res_app = ledger.send_message(
        recipient="app11111",
        sender="claude:111",
        subject="Review",
        body="Check this",
        data_dir=data_dir,
        home=home,
    )
    assert res_app["delivery"] == "queued_for_next_turn"
    assert res_app["target_surface"] == "app"
    assert any("--mode spawn" in opt for opt in res_app["wake_options"])
    assert not any("--conversation" in opt for opt in res_app["wake_options"])

    res_cli = ledger.send_message(
        recipient="cli11111",
        sender="claude:111",
        subject="Resume",
        body="Check CLI",
        data_dir=data_dir,
        home=home,
    )
    assert res_cli["delivery"] == "queued_for_next_turn"
    assert res_cli["target_surface"] == "cli"
    assert any("--mode resume" in opt for opt in res_cli["wake_options"])


@pytest.mark.parametrize("timeout", [-5, 0])
def test_wake_rejects_nonpositive_timeout_before_ledger_access(tmp_home, timeout) -> None:
    with pytest.raises(ValueError, match="timeout_seconds must be >= 1"):
        wake.wake_peer(
            target="antigravity",
            mode="spawn",
            timeout_seconds=timeout,
            dry_run=True,
            home=tmp_home["home"],
            data_dir=tmp_home["data_dir"],
        )
    assert not tmp_home["data_dir"].exists()


def test_wake_peer_modes_and_loop_guard(tmp_home, monkeypatch) -> None:
    home = tmp_home["home"]
    data_dir = tmp_home["data_dir"]
    seed_antigravity_session(home, conv_id="app11111-2222-3333-4444-555555555555")
    _seed_agy_cli_session(home, conv_id="cli11111-2222-3333-4444-555555555555")

    fake_agy = tmp_home["tmp_path"] / "agy"
    fake_agy.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    fake_agy.chmod(0o755)

    # 1. Refuses --mode resume on an App conversation
    err_res = wake.wake_peer(
        target="app11111",
        mode="resume",
        agy_bin=str(fake_agy),
        home=home,
        data_dir=data_dir,
    )
    assert err_res["status"] == "error"
    assert "trajectory not found" in err_res["error"]

    # 2. Auto on App without dispatcher chooses spawn (never --conversation)
    dry_spawn = wake.wake_peer(
        timeout_seconds=1,
        target="app11111",
        mode="auto",
        blind=True,
        task_slug="blind-task",
        agy_bin=str(fake_agy),
        home=home,
        data_dir=data_dir,
        dry_run=True,
    )
    assert dry_spawn["status"] == "dry_run"
    assert dry_spawn["mode"] == "spawn"
    cmd = dry_spawn["command"]
    assert cmd[cmd.index("--print-timeout") + 1] == "1s"
    assert "--conversation" not in dry_spawn["command"]
    assert "--print" in dry_spawn["command"]
    assert "BLIND MODE ENABLED" in dry_spawn["prompt"]

    # 3. Auto on CLI chooses resume with full conversation ID
    dry_resume = wake.wake_peer(
        target="cli11111",
        mode="auto",
        agy_bin=str(fake_agy),
        home=home,
        data_dir=data_dir,
        dry_run=True,
    )
    assert dry_resume["mode"] == "resume"
    assert "--conversation" in dry_resume["command"]
    assert "cli11111-2222-3333-4444-555555555555" in dry_resume["command"]

    # 4. Loop guard blocks recursive wake when SESSION_BRIDGE_WAKE_DEPTH >= 1
    monkeypatch.setenv("SESSION_BRIDGE_WAKE_DEPTH", "1")
    blocked = wake.wake_peer(
        target="app11111",
        mode="spawn",
        agy_bin=str(fake_agy),
        home=home,
        data_dir=data_dir,
    )
    assert blocked["status"] == "blocked_by_wake_depth"


@pytest.mark.parametrize(
    "option, value",
    [
        ("max_dispatches_per_hour", 0),
        ("max_dispatches_per_hour", -1),
        ("poll_interval", 0),
        ("poll_interval", -0.5),
        ("poll_interval", float("nan")),
        ("poll_interval", float("inf")),
        ("min_interval_seconds", -0.5),
        ("min_interval_seconds", float("nan")),
        ("min_interval_seconds", float("inf")),
        ("timeout_seconds", 0),
        ("timeout_seconds", -1),
    ],
)
def test_dispatcher_rejects_invalid_bounds_before_setup(tmp_home, monkeypatch, option, value) -> None:
    monkeypatch.delenv("ANTIGRAVITY_LS_ADDRESS", raising=False)
    with pytest.raises(ValueError, match=option):
        dispatcher.run_dispatcher(data_dir=tmp_home["data_dir"], **{option: value})
    assert not tmp_home["data_dir"].exists()


def test_dispatcher_accepts_boundary_values(monkeypatch) -> None:
    monkeypatch.delenv("ANTIGRAVITY_LS_ADDRESS", raising=False)
    with pytest.raises(ValueError, match="ANTIGRAVITY_LS_ADDRESS"):
        dispatcher.run_dispatcher(
            max_dispatches_per_hour=1, poll_interval=0.1, min_interval_seconds=0, timeout_seconds=1
        )


def test_dispatcher_conversation_service_and_secret_hygiene(tmp_home, monkeypatch) -> None:
    home = tmp_home["home"]
    data_dir = tmp_home["data_dir"]
    seed_antigravity_session(home, conv_id="app11111-2222-3333-4444-555555555555")

    with pytest.raises(ValueError, match="non-loopback"):
        dispatcher._validate_ls_address("example.com:49489")

    captured: List[Dict[str, Any]] = []
    secret_csrf = "test-csrf-do-not-persist"

    class _FakeResp:
        def __init__(self, payload: bytes) -> None:
            self._bio = io.BytesIO(payload)

        def read(self) -> bytes:
            return self._bio.read()

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

    class _FakeOpener:
        def open(self, req: urllib.request.Request, timeout: float = 15.0) -> _FakeResp:
            captured.append({
                "url": req.full_url,
                "method": req.get_method(),
                "csrf": req.get_header("X-antigravity-csrf-token"),
                "proto": req.get_header("Connect-protocol-version"),
                "body": json.loads((req.data or b"{}").decode("utf-8")),
                "timeout": timeout,
            })
            return _FakeResp(json.dumps({"conversation": {"id": "new-app-conv-999"}}).encode("utf-8"))

    monkeypatch.setattr(urllib.request, "build_opener", lambda *args, **kwargs: _FakeOpener())
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", "localhost:49489")
    monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", secret_csrf)
    monkeypatch.setenv("ANTIGRAVITY_PROJECT_ID", "proj-123")

    out_holder: Dict[str, Any] = {}

    def _run_disp() -> None:
        out_holder["res"] = dispatcher.run_dispatcher(
            timeout_seconds=5,
            poll_interval=0.1,
            min_interval_seconds=0.0,
            once=True,
            data_dir=data_dir,
            home=home,
        )

    disp_thread = threading.Thread(target=_run_disp, daemon=True)
    disp_thread.start()

    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and not ledger.list_dispatchers(data_dir=data_dir):
        time.sleep(0.05)

    woke = wake.wake_peer(
        target="app11111",
        mode="auto",
        reply_to="claude:abc",
        blind=True,
        task_slug="blind-check",
        prompt="Run blind verification.",
        home=home,
        data_dir=data_dir,
    )
    assert woke["status"] == "dispatched"
    assert woke["mode"] == "dispatch"
    assert woke["delivery"] == "live_wakeup"

    disp_thread.join(timeout=4.0)

    assert out_holder["res"]["status"] == "dispatched"
    assert len(captured) == 1
    assert captured[0]["url"] == "http://localhost:49489/product.v1.ConversationService/CreateConversation"
    assert captured[0]["method"] == "POST"
    assert captured[0]["csrf"] == secret_csrf
    assert captured[0]["proto"] == "1"
    assert captured[0]["body"]["projectId"] == "proj-123"
    assert "BLIND MODE ENABLED" in captured[0]["body"]["prompt"][0]["text"]
    assert ledger.list_dispatchers(data_dir=data_dir) == []

    # Secret CSRF token must NEVER be persisted in SQLite or LEDGER.md
    ledger_txt = (data_dir / "LEDGER.md").read_text(encoding="utf-8")
    assert secret_csrf not in ledger_txt
    db_bytes = (data_dir / "bridge.db").read_bytes()
    assert secret_csrf.encode("utf-8") not in db_bytes


def test_eperm_resilience_in_paths_and_doctor(tmp_home, monkeypatch) -> None:
    home = tmp_home["home"]
    claude_dir = home / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    mcp_cfg = home / ".claude.json"
    mcp_cfg.write_text("{}", encoding="utf-8")

    orig_exists = Path.exists
    orig_is_file = Path.is_file

    def _deny_claude_json_exists(self: Path) -> bool:
        if self == mcp_cfg:
            raise PermissionError(1, "Operation not permitted", str(self))
        return orig_exists(self)

    def _deny_claude_json_is_file(self: Path) -> bool:
        if self == mcp_cfg:
            raise PermissionError(1, "Operation not permitted", str(self))
        return orig_is_file(self)

    monkeypatch.setattr(Path, "exists", _deny_claude_json_exists)
    monkeypatch.setattr(Path, "is_file", _deny_claude_json_is_file)

    assert paths.resolve_confined_path(mcp_cfg, [home], must_be_file=True) is None
    doc = installer.doctor(home=home)
    assert doc["clients"]["claude"]["mcp"] == "permission_denied"


def test_symmetric_claude_wake_and_send_options(tmp_home, monkeypatch, capsys) -> None:
    import os

    home = tmp_home["home"]
    data_dir = tmp_home["data_dir"]
    cid = "11111111-2222-3333-4444-555555555555"
    seed_claude_session(home, session_id=cid, pid=999999)

    fake_claude = tmp_home["tmp_path"] / "claude"
    fake_claude.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    fake_claude.chmod(0o755)

    # 1. send_message reports claude target_surface and wake_options
    sent = ledger.send_message(
        recipient=f"claude:{cid[:8]}",
        sender="antigravity:app11111",
        subject="Review needed",
        body="Check PR",
        home=home,
        data_dir=data_dir,
    )
    assert sent["target_surface"] == "claude"
    assert any("--mode resume" in opt and cid in opt for opt in sent["wake_options"])
    assert any("--mode spawn" in opt for opt in sent["wake_options"])

    # CLI send --reply-to works end-to-end
    assert cli.main([
        "send",
        "--reply-to",
        str(sent["message_id"]),
        "--from",
        f"claude:{cid[:8]}",
        "--body",
        "CLI threaded reply",
    ]) == 0
    cli_reply = json.loads(capsys.readouterr().out)
    assert cli_reply["recipient"] == "antigravity:app11111"
    assert cli_reply["subject"] == "Re: Review needed"

    # 2. Auto on idle/closed Claude session resolves to resume with default reply_to='antigravity'
    dry_resume = wake.wake_peer(
        target=f"claude:{cid[:8]}",
        mode="auto",
        claude_bin=str(fake_claude),
        home=home,
        data_dir=data_dir,
        dry_run=True,
    )
    assert dry_resume["status"] == "dry_run"
    assert dry_resume["target_peer"] == "claude"
    assert dry_resume["mode"] == "resume"
    assert "--resume" in dry_resume["command"]
    assert cid in dry_resume["command"]
    assert "--dangerously-skip-permissions" not in dry_resume["command"]
    assert "--print-timeout" not in dry_resume["command"]
    assert "antigravity" in dry_resume["prompt"]

    # 3. Blind wake picks spawn and instructs not to call read_claude_session
    dry_blind = wake.wake_peer(
        target=cid[:8],
        mode="auto",
        blind=True,
        task_slug="blind-c",
        claude_bin=str(fake_claude),
        home=home,
        data_dir=data_dir,
        dry_run=True,
    )
    assert dry_blind["target_peer"] == "claude"
    assert dry_blind["mode"] == "spawn"
    assert "--resume" not in dry_blind["command"]
    assert "BLIND MODE ENABLED" in dry_blind["prompt"]

    # 4. Dispatch mode is rejected cleanly for Claude targets
    err_disp = wake.wake_peer(
        target="claude",
        mode="dispatch",
        claude_bin=str(fake_claude),
        home=home,
        data_dir=data_dir,
    )
    assert err_disp["status"] == "error"
    assert "dispatch mode is only for Antigravity" in err_disp["error"]

    # 5. Busy live Claude session refuses resume and auto-falls back to spawn
    sess_file = home / ".claude" / "sessions" / "999999.json"
    sess_data = json.loads(sess_file.read_text(encoding="utf-8"))
    sess_data["pid"] = os.getpid()
    sess_data["status"] = "busy"
    sess_file.write_text(json.dumps(sess_data), encoding="utf-8")

    err_busy = wake.wake_peer(
        target=f"claude:{cid[:8]}",
        mode="resume",
        claude_bin=str(fake_claude),
        home=home,
        data_dir=data_dir,
    )
    assert err_busy["status"] == "error"
    assert "currently busy" in err_busy["error"]

    auto_busy = wake.wake_peer(
        target=f"claude:{cid[:8]}",
        mode="auto",
        claude_bin=str(fake_claude),
        home=home,
        data_dir=data_dir,
        dry_run=True,
    )
    assert auto_busy["mode"] == "spawn"
    assert auto_busy["target_surface"] == "claude_busy"

    # 6. Loop guard blocks recursive Claude wake
    monkeypatch.setenv("SESSION_BRIDGE_WAKE_DEPTH", "1")
    blocked = wake.wake_peer(
        target="claude",
        mode="spawn",
        claude_bin=str(fake_claude),
        home=home,
        data_dir=data_dir,
    )
    assert blocked["status"] == "blocked_by_wake_depth"


@pytest.mark.parametrize(
    ("status", "expected_code"),
    [
        ("completed", 0),
        ("spawned_background", 0),
        ("dispatched", 0),
        ("already_live_watcher", 0),
        ("dry_run", 0),
        ("error", 1),
        ("failed", 1),
        ("timeout", 1),
        ("rate_limited", 1),
        ("all_rate_limited", 1),
        ("no_eligible_agent", 1),
        ("blocked_by_wake_depth", 1),
    ],
)
def test_cli_wake_exit_code_reflects_status(monkeypatch, capsys, status: str, expected_code: int) -> None:
    monkeypatch.setattr(wake, "wake_peer", lambda **_kwargs: {"status": status})
    code = cli.main(["wake", "--target", "antigravity", "--mode", "spawn"])
    out = json.loads(capsys.readouterr().out)
    assert out == {"status": status}
    assert code == expected_code
