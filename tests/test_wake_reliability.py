"""Wake replies reach the asker, broken CLIs are skipped, and Gemini trust is explained."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Dict, List

import pytest

from session_bridge import cli, mcp_server, quota, wake
from session_bridge.adapters import gemini

SESSION_VARS = ("CLAUDE_CODE_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID", "CODEX_THREAD_ID")
NO_BINS = {"agy_bin": "", "claude_bin": "", "codex_bin": "", "gemini_bin": ""}


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for var in (*SESSION_VARS, "SESSION_BRIDGE_WAKE_DEPTH", "GEMINI_CLI_TRUST_WORKSPACE", "GEMINI_CLI_TRUSTED_FOLDERS_PATH"):
        monkeypatch.delenv(var, raising=False)


def _wake(tmp_home, target: str, **kwargs: Any) -> Dict[str, Any]:
    opts = {**NO_BINS, "include_live_cli": False, "home": tmp_home["home"], "data_dir": tmp_home["data_dir"], **kwargs}
    return wake.wake_peer(target=target, **opts)


def _fake_clis(monkeypatch, outcomes: Dict[str, Any]) -> List[List[str]]:
    """Each outcome is ``(wake_exit, version_exit)`` or an OSError."""
    calls: List[List[str]] = []

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        outcome = outcomes[cmd[0]]
        if isinstance(outcome, OSError):
            raise outcome
        code = outcome[1] if cmd[1:] == ["--version"] else outcome[0]
        return subprocess.CompletedProcess(cmd, code, stdout="", stderr="" if code == 0 else "Error: spawn codex ENOENT")

    monkeypatch.setattr(subprocess, "run", fake_run)
    return calls


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, ""),
        ({"CLAUDE_CODE_SESSION_ID": "abc123"}, "claude:abc123"),
        ({"ANTIGRAVITY_CONVERSATION_ID": "conv-1"}, "antigravity:conv-1"),
        ({"CODEX_THREAD_ID": "thread-1"}, "codex:thread-1"),
        ({"CLAUDE_CODE_SESSION_ID": "abc123", "CODEX_THREAD_ID": "thread-1"}, ""),
    ],
)
def test_detect_caller(monkeypatch, env, expected) -> None:
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert wake.detect_caller() == expected
    assert wake.detect_caller(role_only=True) == expected.split(":")[0]


def test_cli_wake_replies_to_calling_session(tmp_home, monkeypatch, capsys) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "abc12345")
    monkeypatch.setattr(quota, "resolve_agent_binary", lambda agent, override=None: f"{agent}-bin")

    assert cli.main(["wake", "--target", "claude", "--dry-run"]) == 0
    res = json.loads(capsys.readouterr().out)
    assert res["reply_to"] == "claude:abc12345"
    assert 'recipient="claude:abc12345"' in res["prompt"]
    assert "reply_to_note" not in res

    assert cli.main(["wake", "--target", "claude", "--dry-run", "--reply-to", "codex:other"]) == 0
    assert json.loads(capsys.readouterr().out)["reply_to"] == "codex:other"


def test_mcp_wake_uses_role_only_because_server_session_id_can_be_stale(tmp_home, monkeypatch) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "abc12345")
    monkeypatch.setattr(quota, "resolve_agent_binary", lambda agent, override=None: f"{agent}-bin")
    res = json.loads(
        mcp_server.dispatch_tool(
            "bridge_wake_peer",
            {"target": "claude", "dry_run": True},
            home=tmp_home["home"],
            data_dir=tmp_home["data_dir"],
        )
    )
    assert res["reply_to"] == "claude"
    assert "reply_to" in res["reply_to_note"]


def test_unknown_caller_keeps_default_and_says_so(tmp_home) -> None:
    res = _wake(tmp_home, "claude", claude_bin="claude-fake", dry_run=True)
    assert res["reply_to"] == "antigravity"
    assert "--reply-to" in res["reply_to_note"]


def test_probe_start_error(monkeypatch) -> None:
    _fake_clis(monkeypatch, {"good": (0, 0), "bad": (1, 1), "gone": FileNotFoundError("missing")})
    assert quota.probe_start_error("codex", "good") is None
    assert "ENOENT" in (quota.probe_start_error("codex", "bad") or "")
    assert "missing" in (quota.probe_start_error("codex", "gone") or "")
    assert quota.probe_start_error("antigravity", "bad") is None

    def slow(cmd, **_kwargs):
        raise subprocess.TimeoutExpired(cmd, 5)

    monkeypatch.setattr(subprocess, "run", slow)
    assert quota.probe_start_error("codex", "good") is None


def test_route_skips_agent_that_cannot_start(tmp_home, monkeypatch) -> None:
    quota.report_agent_limit("codex", window_left_pct=90.0, data_dir=tmp_home["data_dir"])
    bins = {"codex_bin": "codex-fake", "claude_bin": "claude-fake"}
    monkeypatch.setattr(quota, "resolve_agent_binary", lambda agent, override=None: override)
    calls = _fake_clis(monkeypatch, {"codex-fake": (1, 1), "claude-fake": (0, 0)})

    def route(live: bool) -> Dict[str, Any]:
        return quota.select_best_agent(
            home=tmp_home["home"], data_dir=tmp_home["data_dir"], include_live_cli=live, **bins
        )

    res = route(True)
    assert res["selected"] == "claude"
    assert res["skipped"]["codex"] == "cannot_start"
    assert "ENOENT" in res["start_errors"]["codex"]

    calls.clear()
    assert route(False)["selected"] == "codex"
    assert calls == []


@pytest.mark.parametrize("broken", [(1, 1), FileNotFoundError("missing")])
def test_failover_moves_on_when_primary_cannot_start(tmp_home, monkeypatch, broken) -> None:
    monkeypatch.setattr(quota, "resolve_agent_binary", lambda agent, override=None: override)
    calls = _fake_clis(monkeypatch, {"codex-fake": broken, "claude-fake": (0, 0)})
    res = _wake(tmp_home, "codex", failover=True, codex_bin="codex-fake", claude_bin="claude-fake", prompt="Review")
    assert res["status"] == "completed"
    assert res["routing"]["selected"] == "claude"
    assert res["routing"]["attempts"][0]["not_started"] is True
    assert "`codex` could not start" in calls[-1][2]


def test_failover_does_not_rerun_work_that_started(tmp_home, monkeypatch) -> None:
    monkeypatch.setattr(quota, "resolve_agent_binary", lambda agent, override=None: override)
    calls = _fake_clis(monkeypatch, {"codex-fake": (1, 0), "claude-fake": (0, 0)})
    res = _wake(tmp_home, "codex", failover=True, codex_bin="codex-fake", claude_bin="claude-fake")
    assert res["status"] == "failed"
    assert "not_started" not in res
    assert all(call[0] == "codex-fake" for call in calls)


def test_failover_reports_when_nothing_can_start(tmp_home, monkeypatch) -> None:
    monkeypatch.setattr(quota, "resolve_agent_binary", lambda agent, override=None: override)
    _fake_clis(monkeypatch, {"codex-fake": (1, 1), "claude-fake": (1, 1)})
    res = _wake(tmp_home, "codex", failover=True, codex_bin="codex-fake", claude_bin="claude-fake")
    assert res["status"] == "all_unavailable"
    assert res["routing"]["selected"] is None


def _write_trust(home: Path, rules: Dict[str, str], *, enabled: Any = None) -> None:
    base = home / ".gemini"
    base.mkdir(parents=True, exist_ok=True)
    (base / "trustedFolders.json").write_text(json.dumps(rules), encoding="utf-8")
    settings = {} if enabled is None else {"security": {"folderTrust": {"enabled": enabled}}}
    (base / "settings.json").write_text(json.dumps(settings), encoding="utf-8")


def test_gemini_folder_trust_warning(tmp_home, monkeypatch) -> None:
    home = tmp_home["home"]
    project = tmp_home["tmp_path"] / "work" / "project"
    project.mkdir(parents=True)
    sibling = tmp_home["tmp_path"] / "work" / "project-two"
    sibling.mkdir()

    def warns(folder: Path = project) -> bool:
        return gemini.folder_trust_warning(str(folder), home=home) is not None

    assert warns()
    _write_trust(home, {str(project): "TRUST_FOLDER"})
    assert not warns()
    assert warns(sibling)
    _write_trust(home, {str(project): "TRUST_PARENT"})
    assert not warns(sibling)
    _write_trust(home, {str(project.parent): "TRUST_FOLDER", str(project): "DO_NOT_TRUST"})
    assert warns()
    _write_trust(home, {}, enabled=False)
    assert not warns()
    _write_trust(home, {})
    monkeypatch.setenv("GEMINI_CLI_TRUST_WORKSPACE", "true")
    assert not warns()
    monkeypatch.delenv("GEMINI_CLI_TRUST_WORKSPACE")
    (home / ".gemini" / "trustedFolders.json").write_text("not json", encoding="utf-8")
    assert not warns()


def test_gemini_wake_explains_untrusted_folder(tmp_home, monkeypatch) -> None:
    workspace = tmp_home["tmp_path"] / "project"
    workspace.mkdir()
    opts = {"gemini_bin": "gemini-fake", "workspace": str(workspace)}
    assert "may refuse" in _wake(tmp_home, "gemini", dry_run=True, **opts)["warning"]

    monkeypatch.setattr(quota, "resolve_agent_binary", lambda agent, override=None: override)
    _fake_clis(monkeypatch, {"gemini-fake": (gemini.UNTRUSTED_FOLDER_EXIT_CODE, 0), "claude-fake": (0, 0)})
    res = _wake(tmp_home, "gemini", **opts)
    assert res["status"] == "failed"
    assert res["not_started"] is True
    assert str(workspace) in res["error"]
    assert "GEMINI_CLI_TRUST_WORKSPACE" in res["error"]

    moved = _wake(tmp_home, "gemini", failover=True, claude_bin="claude-fake", **opts)
    assert moved["routing"]["selected"] == "claude"
