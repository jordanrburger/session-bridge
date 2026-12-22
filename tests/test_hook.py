"""Tests for the prompt-turn inbox notification hooks."""

from __future__ import annotations

import io
import json
import sqlite3
import sys
from unittest.mock import patch

import pytest

from session_bridge import hook, ledger


def test_hook_claude_scoped_repo_per_session_and_quiet_broadcasts(tmp_home) -> None:
    data_dir = tmp_home["data_dir"]
    repo_a = tmp_home["tmp_path"] / "repo-a"
    (repo_a / ".git").mkdir(parents=True)
    wt_a = repo_a / ".claude" / "worktrees" / "wt1"
    wt_a.mkdir(parents=True)
    repo_b = tmp_home["tmp_path"] / "repo-b"
    (repo_b / ".git").mkdir(parents=True)

    # Unscoped bare broadcast must NEVER wake prompt-turn hooks.
    bcast = ledger.send_message(
        recipient="claude",
        sender="antigravity:12345678",
        subject="Unscoped broadcast",
        body="Should stay quiet",
        data_dir=data_dir,
    )
    assert "routing_warning" in bcast

    # Direct message to a different session must NEVER match another session.
    ledger.send_message(
        recipient="claude:other-session-id",
        sender="antigravity:12345678",
        subject="Private direct msg",
        body="For other session only",
        data_dir=data_dir,
    )

    # Repo-A scoped message must surface once per session in Repo A (including worktrees),
    # and stay completely silent in Repo B.
    ledger.send_message(
        recipient="claude",
        sender="antigravity:12345678",
        subject="Check PR",
        body="Full details",
        workspace=str(repo_a),
        data_dir=data_dir,
    )

    code_b, out_b = hook.run_hook(
        "claude",
        stdin_text=json.dumps({"session_id": "sess-b", "cwd": str(repo_b), "hook_event_name": "UserPromptSubmit"}),
        data_dir=data_dir,
    )
    assert code_b == 0
    assert out_b == ""

    code_a1, out_a1 = hook.run_hook(
        "claude",
        stdin_text=json.dumps({"session_id": "sess-a1", "cwd": str(wt_a), "hook_event_name": "UserPromptSubmit"}),
        data_dir=data_dir,
    )
    assert code_a1 == 0
    parsed = json.loads(out_a1)
    assert parsed["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    ctx = parsed["hookSpecificOutput"]["additionalContext"]
    assert "Check PR" in ctx
    assert "Unscoped broadcast" not in ctx
    assert "Private direct msg" not in ctx

    # Second call for same session emits nothing, while message remains unacknowledged.
    code_a1_dup, out_a1_dup = hook.run_hook(
        "claude",
        stdin_text=json.dumps({"session_id": "sess-a1", "cwd": str(wt_a), "hook_event_name": "UserPromptSubmit"}),
        data_dir=data_dir,
    )
    assert code_a1_dup == 0
    assert out_a1_dup == ""

    # A second distinct Claude session in the same repo STILL gets its own one-time notification!
    code_a2, out_a2 = hook.run_hook(
        "claude",
        stdin_text=json.dumps({"session_id": "sess-a2", "cwd": str(repo_a), "hook_event_name": "UserPromptSubmit"}),
        data_dir=data_dir,
    )
    assert code_a2 == 0
    assert "Check PR" in json.loads(out_a2)["hookSpecificOutput"]["additionalContext"]

    assert len(ledger.check_inbox("claude", workspace=str(repo_a), ack=False, data_dir=data_dir)["messages"]) == 1


def test_hook_antigravity_and_gemini_formats(tmp_home) -> None:
    data_dir = tmp_home["data_dir"]
    repo = tmp_home["tmp_path"] / "repo-shared"
    (repo / ".git").mkdir(parents=True)

    ledger.send_message(
        recipient="antigravity:conv1234",
        sender="claude:111",
        subject="Agy direct",
        body="b",
        data_dir=data_dir,
    )
    ledger.send_message(
        recipient="antigravity",
        sender="claude:111",
        subject="Agy scoped",
        body="b",
        workspace=str(repo),
        data_dir=data_dir,
    )
    ledger.send_message(
        recipient="gemini",
        sender="claude:111",
        subject="Gem msg",
        body="b",
        workspace=str(repo),
        data_dir=data_dir,
    )

    # Workspace-less Antigravity tab receives direct message, NOT repo-scoped role message.
    code_a, out_a = hook.run_hook(
        "antigravity",
        stdin_text=json.dumps({"conversationId": "conv1234"}),
        data_dir=data_dir,
    )
    assert code_a == 0
    agy_txt = json.loads(out_a)["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "Agy direct" in agy_txt
    assert "Agy scoped" not in agy_txt

    # Unrelated Antigravity tab without workspace stays silent for conv1234's direct msg.
    code_a_other, out_a_other = hook.run_hook(
        "antigravity",
        stdin_text=json.dumps({"conversationId": "conv9999"}),
        data_dir=data_dir,
    )
    assert code_a_other == 0
    assert out_a_other == "{}\n"

    code_g, out_g = hook.run_hook(
        "gemini",
        stdin_text=json.dumps({"session_id": "gem12345", "cwd": str(repo)}),
        data_dir=data_dir,
    )
    assert code_g == 0
    parsed_g = json.loads(out_g)
    assert parsed_g["hookSpecificOutput"]["hookEventName"] == "BeforeAgent"
    assert "Gem msg" in parsed_g["hookSpecificOutput"]["additionalContext"]


def test_hook_disable_env_and_malformed_stdin(tmp_home, monkeypatch) -> None:
    data_dir = tmp_home["data_dir"]
    ledger.send_message(recipient="gemini", sender="claude:1", subject="Hidden", body="b", data_dir=data_dir)

    monkeypatch.setenv("SESSION_BRIDGE_DISABLE_HOOK", "1")
    code, out = hook.run_hook("gemini", stdin_text="{}", data_dir=data_dir)
    assert code == 0
    assert out == "{}\n"

    monkeypatch.delenv("SESSION_BRIDGE_DISABLE_HOOK")
    code_bad, out_bad = hook.run_hook("antigravity", stdin_text="{not-valid-json", data_dir=data_dir)
    assert code_bad == 0
    assert out_bad == "{}\n"


@pytest.mark.parametrize("mode", ["claude", "antigravity", "gemini"])
@pytest.mark.parametrize("error", [pytest.param(None, id="corrupt-db"), OSError, sqlite3.DatabaseError])
def test_hook_main_fails_open_on_ledger_error(tmp_home, monkeypatch, capsys, mode, error) -> None:
    monkeypatch.delenv("SESSION_BRIDGE_DISABLE_HOOK", raising=False)
    id_key = "conversationId" if mode == "antigravity" else "session_id"
    payload = {id_key: "test-session", "cwd": str(tmp_home["tmp_path"])}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))

    if error is None:
        data_dir = tmp_home["data_dir"]
        data_dir.mkdir(parents=True)
        (data_dir / "bridge.db").write_bytes(b"not a SQLite database")

    # With no injected error, pass through to the real ledger and read the corrupt file.
    with patch.object(ledger, "hook_peek_unnotified", wraps=ledger.hook_peek_unnotified, side_effect=error) as peek:
        assert hook.main([mode]) == 0
        peek.assert_called_once()

    captured = capsys.readouterr()
    assert "Traceback" not in captured.err
    assert captured.out == ("" if mode == "claude" else "{}\n")
