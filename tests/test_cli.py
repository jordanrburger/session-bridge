"""Exercise the public CLI with isolated configuration and ledger paths."""

import json
import os
from pathlib import Path

import pytest

from session_bridge import cli


def test_search_gemini_rejects_zero_limit(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["search-gemini", "cache TTL", "--limit", "0"])
    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "limit must be >= 1" in captured.err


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


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits required")
@pytest.mark.parametrize("as_json", [False, True], ids=["text", "json"])
@pytest.mark.parametrize("mode, permissions_ok", [(0o755, False), (0o700, True)])
def test_doctor_exit_status_reports_storage_permissions(tmp_home, capsys, mode, permissions_ok, as_json):
    storage = tmp_home["data_dir"]
    storage.mkdir(parents=True)
    storage.chmod(mode)

    args = ["doctor", "--home", str(tmp_home["home"])]
    if as_json:
        args.append("--json")
    status = cli.main(args)
    output = capsys.readouterr().out

    assert status == (0 if permissions_ok else 1)
    if as_json:
        assert json.loads(output)["storage"]["permissions_ok"] is permissions_ok
    else:
        assert f"perms_ok={permissions_ok}" in output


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


def test_ledger_list_rejects_invalid_status(tmp_home, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_home["home"]))
    monkeypatch.setenv("USERPROFILE", str(tmp_home["home"]))

    with pytest.raises(SystemExit) as exc:
        cli.main(["ledger-list", "--status", "bogus"])
    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert not captured.out
    assert "status must be one of" in captured.err
    assert "Traceback" not in captured.err


@pytest.mark.parametrize("args, expected", [
    (["list-claude", "--limit", "0"], "limit must be >= 1"),
    (["ledger-list", "--status", "bogus"], "status must be one of"),
    (["send", "--from", "claude", "--reply-to", "999", "--body", "hi"], "999 not found"),
    (["report-limit", "claude", "--resets-at", "garbage"], "Could not parse resets_at"),
    (["a2a-pair", "revoke", "nope"], "nope"),
])
def test_invalid_cli_values_exit_2_without_traceback(tmp_home, monkeypatch, capsys, args, expected):
    monkeypatch.setenv("HOME", str(tmp_home["home"]))
    monkeypatch.setenv("USERPROFILE", str(tmp_home["home"]))

    with pytest.raises(SystemExit) as exc:
        cli.main(args)
    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert not captured.out
    assert expected in captured.err
    assert "Traceback" not in captured.err


def test_cli_status_text_and_json(tmp_home, capsys):
    assert cli.main(["status", "--json"]) == 0
    empty_json = json.loads(capsys.readouterr().out)
    assert empty_json["active_tasks"] == []
    assert empty_json["unread_messages"]["total"] == 0

    assert cli.main(["status"]) == 0
    text_out = capsys.readouterr().out
    assert "Active tasks (0):" in text_out
    assert "Unread messages (0):" in text_out


def test_cli_ack_messages(tmp_home, capsys):
    from session_bridge import ledger

    data_dir = tmp_home["data_dir"]
    m1 = ledger.send_message(
        recipient="claude",
        sender="antigravity:a1",
        subject="First",
        body="Body 1",
        data_dir=data_dir,
    )
    m2 = ledger.send_message(
        recipient="claude",
        sender="antigravity:a1",
        subject="Second",
        body="Body 2",
        data_dir=data_dir,
    )

    assert cli.main(["ack", str(m1["message_id"]), "--by", "cli:test"]) == 0
    acked = json.loads(capsys.readouterr().out)
    assert acked["acknowledged_ids"] == [m1["message_id"]]

    # Verify m1 is acknowledged with acked_by="cli:test" and m2 remains unread.
    all_msgs = ledger.check_inbox("claude", unread_only=False, ack=False, data_dir=data_dir)["messages"]
    by_id = {m["id"]: m for m in all_msgs}
    assert by_id[m1["message_id"]]["acked_by"] == "cli:test"
    assert by_id[m1["message_id"]]["acked_at"] is not None
    assert by_id[m2["message_id"]]["acked_at"] is None


@pytest.mark.parametrize("args, flag", [
    (["budget", "--agent", "claude", "bogus"], "--agent"),
    (["report-limit", "claude", "--reset-in", "0"], "--reset-in"),
    (["report-limit", "claude", "--reset-in", "inf"], "--reset-in"),
    (["report-limit", "claude", "--window-left", "101"], "--window-left"),
    (["report-limit", "claude", "--weekly-left", "nan"], "--weekly-left"),
    (["route", "--min-headroom", "-5"], "--min-headroom"),
    (["route", "--min-headroom", "nan"], "--min-headroom"),
])
def test_invalid_quota_arguments(tmp_home, capsys, args, flag):
    with pytest.raises(SystemExit) as exc:
        cli.main(args)
    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert not captured.out
    assert f"error: argument {flag}" in captured.err
    assert "Traceback" not in captured.err


def test_quota_parser_accepts_boundaries_and_normalizes_agents():
    parser = cli.build_parser()
    assert parser.parse_args(["budget", "--agent", " Claude ", "CODEX"]).agent == ["claude", "codex"]
    ns = parser.parse_args(["report-limit", "claude", "--reset-in", "0.1", "--window-left", "0", "--weekly-left", "100"])
    assert (ns.reset_in, ns.window_left, ns.weekly_left) == (0.1, 0, 100)
    assert parser.parse_args(["route", "--min-headroom", "0"]).min_headroom == 0
