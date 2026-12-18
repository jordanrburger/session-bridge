"""Exercise the public CLI with isolated configuration and ledger paths."""

import json
from pathlib import Path

import pytest

from session_bridge import cli


@pytest.mark.parametrize("command", ["install", "uninstall"])
def test_dry_run_keeps_home_unchanged(tmp_home, capsys, command):
    home = tmp_home["home"]
    config = home / ".claude.json"
    original = b'{"mcpServers": {"session-bridge": {"command": "example"}}}'
    config.write_bytes(original)

    result = cli.main(
        [command, "--home", str(home), "--clients", "claude", "--dry-run", "--json"]
    )

    assert result == 0
    report = json.loads(capsys.readouterr().out)
    assert report["dry_run"] is True
    assert Path(report["home"]) == home
    assert [entry["client"] for entry in report["clients"]] == ["claude"]
    assert config.read_bytes() == original
    assert list(home.iterdir()) == [config]


def test_doctor_json_reports_isolated_storage(tmp_home, capsys):
    home = tmp_home["home"]
    assert cli.main(["doctor", "--home", str(home), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert Path(report["home"]) == home
    assert Path(report["storage"]["data_dir"]) == tmp_home["data_dir"]


@pytest.mark.parametrize("command", ["watchers", "ledger-list"])
def test_empty_ledger(tmp_home, monkeypatch, capsys, command):
    # These commands use SESSION_BRIDGE_DIR from tmp_home and have no --home flag.
    monkeypatch.setenv("HOME", str(tmp_home["home"]))
    monkeypatch.setenv("USERPROFILE", str(tmp_home["home"]))
    assert cli.main([command]) == 0
    report = json.loads(capsys.readouterr().out)
    if command == "watchers":
        assert report["watchers"] == []
    else:
        assert report["tasks"] == []
        assert report["unread_messages_total"] == 0
        assert Path(report["ledger_markdown"]) == tmp_home["data_dir"] / "LEDGER.md"
