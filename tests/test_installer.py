"""Tests for idempotent install, doctor, and uninstall across all 4 CLIs."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from session_bridge import cli, installer


def test_install_doctor_uninstall_all_clients(tmp_home) -> None:
    home = tmp_home["home"]

    # Pre-seed existing unrelated settings/configs to ensure preservation
    (home / ".claude").mkdir(parents=True, exist_ok=True)
    (home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"other-mcp": {"command": "echo"}}}),
        encoding="utf-8",
    )
    (home / ".claude" / "settings.json").write_text(
        json.dumps({"effortLevel": "high", "hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "echo hi"}]}]}}),
        encoding="utf-8",
    )

    (home / ".gemini" / "config").mkdir(parents=True, exist_ok=True)
    (home / ".gemini" / "settings.json").write_text(
        json.dumps({"general": {"previewFeatures": True}}),
        encoding="utf-8",
    )

    (home / ".codex").mkdir(parents=True, exist_ok=True)
    (home / ".codex" / "config.toml").write_text(
        '# Existing comment\nmodel = "gpt-5.3-codex"\n\n[mcp_servers.other]\ncommand = "npx"\nargs = ["-y", "foo"]\n',
        encoding="utf-8",
    )

    # Install across all detected clients
    res = installer.install(home=home, python_path="/usr/bin/python3", binary_path="")
    installed_names = {c["client"] for c in res["clients"]}
    assert installed_names == {"claude", "antigravity", "codex", "gemini"}

    # Re-install must remain idempotent
    installer.install(home=home, python_path="/usr/bin/python3", binary_path="")

    claude_settings = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
    assert claude_settings["effortLevel"] == "high"
    # Existing hook preserved + exactly one session-bridge hook added per event (fail-open)
    assert len(claude_settings["hooks"]["SessionStart"]) == 2
    assert len(claude_settings["hooks"]["UserPromptSubmit"]) == 1
    sb_hook_cmd = claude_settings["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
    assert sb_hook_cmd.endswith("|| true")

    codex_toml = (home / ".codex" / "config.toml").read_text(encoding="utf-8")
    assert "# Existing comment" in codex_toml
    assert "[mcp_servers.other]" in codex_toml
    assert codex_toml.count("[mcp_servers.session-bridge]") == 1

    doc = installer.doctor(home=home)
    if os.name == "posix":
        assert doc["storage"]["permissions_ok"] is True
    for cname in ("claude", "antigravity", "codex", "gemini"):
        assert doc["clients"][cname]["mcp"] is True
        assert doc["clients"][cname]["skill"] is True
    assert set(doc["clients"]["claude"]["hooks"]) == {"SessionStart", "UserPromptSubmit"}
    assert set(doc["clients"]["antigravity"]["hooks"]) == {"PreInvocation", "SessionStart"}
    assert set(doc["clients"]["gemini"]["hooks"]) == {"BeforeAgent", "SessionStart"}
    assert doc["clients"]["codex"]["hooks"] is None

    # Uninstall without purge preserves data_dir and unrelated configs
    un = installer.uninstall(home=home)
    assert un["data_purged"] is False
    assert (home / ".local" / "share" / "session-bridge" / "bridge.db").is_file()

    claude_mcp = json.loads((home / ".claude.json").read_text(encoding="utf-8"))
    assert "other-mcp" in claude_mcp["mcpServers"]
    assert "session-bridge" not in claude_mcp["mcpServers"]

    codex_after = (home / ".codex" / "config.toml").read_text(encoding="utf-8")
    assert "[mcp_servers.other]" in codex_after
    assert "[mcp_servers.session-bridge]" not in codex_after

    doc_after = installer.doctor(home=home)
    for cname in ("claude", "antigravity", "codex", "gemini"):
        assert doc_after["clients"][cname]["mcp"] is False
        assert doc_after["clients"][cname]["skill"] is False


def test_uninstall_all_expands_to_supported_clients(tmp_home) -> None:
    home = tmp_home["home"]
    result = installer.uninstall(home=home, clients=["all"], dry_run=True)

    assert [entry["client"] for entry in result["clients"]] == list(installer.SUPPORTED_CLIENTS)
    assert result == installer.uninstall(home=home, dry_run=True)


@pytest.mark.parametrize("command", ["install", "uninstall"])
def test_unknown_client_is_a_usage_error_not_a_traceback(command, capsys) -> None:
    with pytest.raises(SystemExit) as excinfo:
        cli.main([command, "--clients", "bogus", "--dry-run"])
    assert excinfo.value.code == 2
    err = capsys.readouterr().err
    assert "Unsupported client 'bogus'" in err
    assert "Traceback" not in err
def test_doctor_rejects_home_that_is_a_file(tmp_path: Path) -> None:
    home_file = tmp_path / "home-file"
    home_file.write_text("not a directory", encoding="utf-8")
    with pytest.raises(ValueError, match="must be a directory"):
        installer.doctor(home=home_file)


def test_doctor_reports_verdict_and_missing(tmp_home, monkeypatch, capsys) -> None:
    home = tmp_home["home"]

    # Nothing present in isolated home -> all clients not_detected
    doc_empty = installer.doctor(home=home)
    for cname in installer.SUPPORTED_CLIENTS:
        assert doc_empty["clients"][cname]["verdict"] == "not_detected"
        assert doc_empty["clients"][cname]["missing"] == []

    # Install all clients -> every client is ready (including codex with hooks=None)
    installer.install(home=home, clients=["all"], python_path="/usr/bin/python3", binary_path="")
    doc_ready = installer.doctor(home=home)
    for cname in installer.SUPPORTED_CLIENTS:
        assert doc_ready["clients"][cname]["verdict"] == "ready"
        assert doc_ready["clients"][cname]["missing"] == []

    # Remove Claude skill file -> incomplete with "skill" in missing and install hint printed
    claude_skill = installer.paths.claude_roots(home)["skill_file"]
    claude_skill.unlink()
    doc_inc = installer.doctor(home=home)
    assert doc_inc["clients"]["claude"]["verdict"] == "incomplete"
    assert doc_inc["clients"]["claude"]["missing"] == ["skill"]
    assert doc_inc["clients"]["codex"]["verdict"] == "ready"

    assert cli.main(["doctor", "--home", str(home)]) == (0 if doc_inc["storage"]["permissions_ok"] else 1)
    out = capsys.readouterr().out
    assert "verdict=incomplete" in out
    assert "session-bridge install --clients claude" in out

    # Permission denied -> verdict is unknown
    mcp_cfg = home / ".claude.json"
    orig_exists = Path.exists

    def _deny_claude_json(self: Path) -> bool:
        if self == mcp_cfg:
            raise PermissionError(1, "Operation not permitted", str(self))
        return orig_exists(self)

    monkeypatch.setattr(Path, "exists", _deny_claude_json)
    doc_perm = installer.doctor(home=home)
    assert doc_perm["clients"]["claude"]["mcp"] == "permission_denied"
    assert doc_perm["clients"]["claude"]["verdict"] == "unknown"
    assert doc_perm["clients"]["claude"]["missing"] == ["skill"]
