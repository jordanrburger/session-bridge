"""Tests for quota telemetry, rate-limit detection, routing policies, and 4-CLI wake failover."""

from __future__ import annotations

import datetime
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest
from conftest import seed_codex_session, seed_gemini_sessions

from session_bridge import cli, ledger, mcp_server, quota, wake


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="requires time.tzset")
def test_local_reset_clock_across_daylight_saving(monkeypatch: pytest.MonkeyPatch) -> None:
    utc = datetime.timezone.utc
    before_transition = datetime.datetime(2026, 3, 8, 4, tzinfo=utc).timestamp()
    expected = datetime.datetime(2026, 3, 8, 12, tzinfo=utc).timestamp()
    try:
        with monkeypatch.context() as patch:
            patch.setenv("TZ", "EST5EDT,M3.2.0/2,M11.1.0/2")
            time.tzset()
            assert quota.parse_reset_timestamp("Resets at 8am", now=before_transition) == expected
    finally:
        time.tzset()


def test_parse_reset_timestamp_and_detect_rate_limit() -> None:
    base_now = datetime.datetime(2026, 12, 19, 12, 0, 0, tzinfo=datetime.timezone.utc).timestamp()

    # Epoch timestamp
    ep = int(base_now + 3600)
    assert quota.parse_reset_timestamp(f"Error | {ep}", now=base_now) == float(ep)

    # ISO UTC timestamp
    iso_res = quota.parse_reset_timestamp("Try again at 2026-12-19 15:30:00 UTC.", now=base_now)
    assert iso_res == datetime.datetime(2026, 12, 19, 15, 30, 0, tzinfo=datetime.timezone.utc).timestamp()

    # Relative compound span (e.g. Go-style 1h30m)
    rel_res = quota.parse_reset_timestamp("Rate limit exceeded. Try again in 1h30m.", now=base_now)
    assert rel_res == pytest.approx(base_now + 5400.0, abs=0.5)

    # Relative decimal seconds
    rel_s = quota.parse_reset_timestamp("Retry after 1m12.5s please", now=base_now)
    assert rel_s == pytest.approx(base_now + 72.5, abs=0.5)

    # Clock time (UTC)
    clk = quota.parse_reset_timestamp("Usage limit reached. Resets at 3pm UTC", now=base_now)
    assert clk == datetime.datetime(2026, 12, 19, 15, 0, 0, tzinfo=datetime.timezone.utc).timestamp()

    # Failure-only HTTP 429 matches when exit_code != 0, ignored on clean long exit_code == 0
    hit_429 = quota.detect_rate_limit("HTTP 429 Too Many Requests. Try again in 10m.", exit_code=1, now=base_now)
    assert hit_429 is not None
    assert hit_429["blocked_until"] == pytest.approx(base_now + 600.0, abs=0.5)

    long_ok = "Normal summary discussing rate limits. " * 200
    assert quota.detect_rate_limit(long_ok, exit_code=0, now=base_now) is None

    # Always-pattern matches even on short exit_code=0 CLI output
    short_hit = quota.detect_rate_limit("You've hit your 5-hour limit. Resets at 14:00 UTC.", exit_code=0, now=base_now)
    assert short_hit is not None
    assert short_hit["blocked_until"] > base_now


def test_format_budget_bar_is_ascii() -> None:
    assert quota.format_budget_bar(None, width=10) == "[..........]"
    assert quota.format_budget_bar(0.0, width=10) == "[..........]"
    assert quota.format_budget_bar(50.0, width=10) == "[#####.....]"
    assert quota.format_budget_bar(100.0, width=10) == "[##########]"
    bar = quota.format_budget_bar(73.0, width=12)
    assert all(ord(ch) < 128 for ch in bar)


def test_codex_rate_limits_parser_and_confinement(tmp_home) -> None:
    home = tmp_home["home"]
    now = 1_800_000_000.0
    sessions_dir = home / ".codex" / "sessions" / "2026" / "12" / "19"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    session_file = sessions_dir / "rollout-2026-12-19-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee.jsonl"
    record = {
        "type": "event_msg",
        "payload": {
            "type": "token_count",
            "rate_limits": {
                "primary": {"used_percent": 35.0, "resets_at": int(now + 1800)},
                "secondary": {"used_percent": 20.0, "resets_at": int(now + 86400)},
            },
        },
    }
    session_file.write_text(json.dumps(record) + "\n", encoding="utf-8")

    parsed = quota.parse_codex_rate_limits_file(session_file, now=now)
    assert parsed is not None
    assert parsed["window_left_pct"] == pytest.approx(65.0)
    assert parsed["weekly_left_pct"] == pytest.approx(80.0)
    assert parsed["resets_at"] == float(int(now + 1800))
    assert parsed["blocked_until"] is None

    # Expired primary window resets back to 100% left
    expired_file = sessions_dir / "rollout-expired.jsonl"
    expired_rec = {
        "type": "event_msg",
        "payload": {
            "rate_limits": {
                "primary": {"used_percent": 100.0, "resets_at": int(now - 60)},
                "secondary": {"used_percent": 10.0, "resets_at": int(now + 3600)},
            }
        },
    }
    expired_file.write_text(json.dumps(expired_rec) + "\n", encoding="utf-8")
    parsed_exp = quota.parse_codex_rate_limits_file(expired_file, now=now)
    assert parsed_exp is not None
    assert parsed_exp["window_left_pct"] == pytest.approx(100.0)
    assert parsed_exp["blocked_until"] is None

    # Symlink escaping ~/.codex/sessions must be ignored
    outside = tmp_home["tmp_path"] / "outside.jsonl"
    outside.write_text(json.dumps(record) + "\n", encoding="utf-8")
    link_path = sessions_dir / "escape.jsonl"
    try:
        link_path.symlink_to(outside)
    except (OSError, NotImplementedError):
        return
    os.utime(link_path, (time.time() + 10, time.time() + 10))
    # Only the legitimate session_file should be read (note contains session_file.name)
    codex_q = quota._read_codex_quota(home, now)
    assert codex_q["note"] != f"from {link_path.name}"


def test_parse_agy_usage_json_groups() -> None:
    now_dt = datetime.datetime(2026, 12, 19, 12, 0, 0, tzinfo=datetime.timezone.utc)
    now_ep = now_dt.timestamp()
    reset_5h = (now_dt + datetime.timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    reset_wk = (now_dt + datetime.timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = json.dumps({
        "status": "SUCCESS",
        "command": {
            "data": {
                "groups": [
                    {
                        "name": "Gemini Flash",
                        "description": "Fast Gemini models",
                        "buckets": [
                            {"window": "5h", "remaining_fraction": 0.80, "reset_time": reset_5h},
                            {"window": "weekly", "remaining_fraction": 0.90, "reset_time": reset_wk},
                        ],
                    },
                    {
                        "name": "Claude / GPT",
                        "description": "Partner models",
                        "buckets": [
                            {"window": "5h", "remaining_fraction": 0.25, "reset_time": reset_5h},
                            {"window": "weekly", "remaining_fraction": 0.50, "reset_time": reset_wk},
                        ],
                    },
                ]
            }
        },
    })

    # Without model filter -> chooses group with lowest remaining bucket
    low_group = quota.parse_agy_usage_json(payload, now=now_ep)
    assert low_group is not None
    assert low_group["window_left_pct"] == pytest.approx(25.0)
    assert low_group["weekly_left_pct"] == pytest.approx(50.0)
    assert "Claude" in low_group["note"]

    # With model filter -> selects matching family
    gem_group = quota.parse_agy_usage_json(payload, model="gemini-flash", now=now_ep)
    assert gem_group is not None
    assert gem_group["window_left_pct"] == pytest.approx(80.0)
    assert "Gemini" in gem_group["note"]


def test_claude_quota_active_and_cleared_by_assistant(tmp_home) -> None:
    home = tmp_home["home"]
    now_dt = datetime.datetime.now(datetime.timezone.utc)
    now_ep = now_dt.timestamp()
    proj_dir = home / ".claude" / "projects" / "demo"
    proj_dir.mkdir(parents=True, exist_ok=True)
    log_file = proj_dir / "session-1.jsonl"

    err_line = json.dumps({
        "type": "assistant",
        "isApiErrorMessage": True,
        "timestamp": now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "message": {"content": [{"type": "text", "text": "You hit your session limit. Try again in 2 hours."}]},
    })
    log_file.write_text(err_line + "\n", encoding="utf-8")
    hit = quota._read_claude_quota(home, now_ep)
    assert hit.get("blocked_until") is not None
    assert float(hit["blocked_until"]) > now_ep

    # A subsequent non-error assistant reply means the limit cleared.
    ok_line = json.dumps({
        "type": "assistant",
        "timestamp": (now_dt + datetime.timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "message": {"content": [{"type": "text", "text": "Back online and continuing."}]},
    })
    log_file.write_text(err_line + "\n" + ok_line + "\n", encoding="utf-8")
    cleared = quota._read_claude_quota(home, now_ep)
    assert cleared.get("blocked_until") is None


def test_gemini_quota_counts_json_and_jsonl_and_guards_unreadable(tmp_home) -> None:
    home = tmp_home["home"]
    now_dt = datetime.datetime.now(datetime.timezone.utc)
    now_ep = now_dt.timestamp()
    ts_recent = (now_dt - datetime.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    ts_old = (now_dt - datetime.timedelta(hours=30)).strftime("%Y-%m-%dT%H:%M:%SZ")

    chats = home / ".gemini" / "tmp" / "proj1" / "chats"
    chats.mkdir(parents=True, exist_ok=True)

    # Legacy JSON format (1 recent gemini reply, 1 old, 1 user)
    (chats / "session-a.json").write_text(
        json.dumps({
            "sessionId": "a",
            "messages": [
                {"id": "u1", "timestamp": ts_recent, "type": "user", "content": "hi"},
                {"id": "g1", "timestamp": ts_recent, "type": "gemini", "content": "ok"},
                {"id": "g0", "timestamp": ts_old, "type": "gemini", "content": "old"},
            ],
        }),
        encoding="utf-8",
    )
    # JSONL format with duplicate id (counts 2 unique replies: g2 and g3)
    jsonl_lines = [
        json.dumps({"sessionId": "b"}),
        json.dumps({"id": "g2", "timestamp": ts_recent, "type": "gemini", "content": "one"}),
        json.dumps({"id": "g2", "timestamp": ts_recent, "type": "gemini", "content": "one retry"}),
        json.dumps({"id": "g3", "timestamp": ts_recent, "type": "model", "content": "two"}),
    ]
    (chats / "session-b.jsonl").write_text("\n".join(jsonl_lines) + "\n", encoding="utf-8")

    est = quota._read_gemini_quota(home, now_ep, daily_requests=10)
    assert est["window_left_pct"] == pytest.approx(70.0)
    assert "3 of 10" in est["note"]

    # Corrupt JSON file must omit percentage estimate rather than overstating quota
    (chats / "session-bad.json").write_text("{truncated", encoding="utf-8")
    guarded = quota._read_gemini_quota(home, now_ep, daily_requests=10)
    assert "window_left_pct" not in guarded
    assert "could not read" in guarded["note"]


@pytest.mark.parametrize("file_format", ["json", "jsonl"])
@pytest.mark.parametrize("timestamp", [None, "invalid", "nan", "inf", "2026-12-19T12:00:00Z"])
def test_gemini_cooldown_does_not_renew_on_rescan(tmp_home, file_format, timestamp) -> None:
    home = tmp_home["home"]
    chats = home / ".gemini" / "tmp" / "proj1" / "chats"
    chats.mkdir(parents=True)
    session = chats / f"session-a.{file_format}"
    event_time = datetime.datetime(2026, 12, 19, 12, tzinfo=datetime.timezone.utc).timestamp()
    modified_at = event_time + 60
    error = {"type": "error", "content": "Rate limit exceeded"}
    if timestamp is not None:
        error["timestamp"] = timestamp
    payload = {"messages": [error]} if file_format == "json" else error
    session.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    os.utime(session, (modified_at, modified_at))

    reference_time = event_time if timestamp == "2026-12-19T12:00:00Z" else modified_at
    expires_at = reference_time + 900
    for scanned_at in (modified_at, modified_at + 30, expires_at - 1):
        result = quota._read_gemini_quota(home, scanned_at, daily_requests=10)
        assert result["blocked_until"] == expires_at

    expired = quota._read_gemini_quota(home, expires_at, daily_requests=10)
    assert "blocked_until" not in expired


def test_agent_quotas_persistence_validation_and_clear(tmp_home) -> None:
    data_dir = tmp_home["data_dir"]
    assert ledger.get_stored_agent_quotas(data_dir=data_dir) == {}
    assert not data_dir.exists()

    with pytest.raises(ValueError, match="agent must be one of"):
        ledger.record_agent_quota("bogus", status="available", data_dir=data_dir)
    with pytest.raises(ValueError, match="window_left_pct"):
        ledger.record_agent_quota("claude", status="available", window_left_pct=150.0, data_dir=data_dir)
    with pytest.raises(ValueError, match="status must be one of"):
        ledger.record_agent_quota("claude", status="bogus", data_dir=data_dir)

    rep = quota.report_agent_limit("claude", reset_in_seconds=600, note="5h hit", data_dir=data_dir)
    assert rep["status"] == "rate_limited"
    assert rep["blocked_until"] is not None

    st = ledger.bridge_status(data_dir=data_dir)
    assert "claude" in st["agent_quotas"]

    cleared = quota.report_agent_limit("claude", clear=True, data_dir=data_dir)
    assert cleared == {"agent": "claude", "cleared": True}
    assert ledger.get_stored_agent_quotas(data_dir=data_dir) == {}


def test_report_agent_limit_resets_at_past_vs_future(tmp_home) -> None:
    data_dir = tmp_home["data_dir"]
    now_ep = datetime.datetime(2026, 12, 19, 12, 0, 0, tzinfo=datetime.timezone.utc).timestamp()

    for past in ("2026-12-19T11:59:00Z", "2026-12-19T12:00:00Z"):
        with pytest.raises(ValueError, match="--clear"):
            quota.report_agent_limit("codex", resets_at=past, data_dir=data_dir, now=now_ep)
    assert ledger.get_stored_agent_quotas(data_dir=data_dir) == {}

    fallback = quota.report_agent_limit(
        "codex",
        resets_at="2026-12-19T11:00:00Z",
        error_text="Rate limit exceeded",
        data_dir=data_dir,
        now=now_ep,
    )
    assert fallback["status"] == "rate_limited"
    assert fallback["blocked_until_epoch"] == now_ep + quota.DEFAULT_COOLDOWN_SECONDS

    future_iso = "2026-12-19T14:30:00Z"
    future_ep = datetime.datetime(2026, 12, 19, 14, 30, 0, tzinfo=datetime.timezone.utc).timestamp()
    future = quota.report_agent_limit("claude", resets_at=future_iso, data_dir=data_dir, now=now_ep)
    assert future["status"] == "rate_limited"
    assert future["blocked_until_epoch"] == future_ep


@pytest.mark.parametrize("priority", [["bogus"], ["codex", "bogus"]])
def test_explicit_priority_rejects_unknown_agents(priority) -> None:
    with pytest.raises(ValueError, match="bogus") as exc:
        quota.select_best_agent(priority_order=priority, budgets_snapshot={"agents": {}})
    assert all(agent in str(exc.value) for agent in quota.SUPPORTED_AGENTS)


def test_route_rejects_unknown_priority_before_reading_budgets(monkeypatch, capsys) -> None:
    monkeypatch.setattr(quota, "get_agent_budgets", lambda **kw: pytest.fail("unexpected budget probe"))
    with pytest.raises(SystemExit) as exc:
        cli.main(["route", "--priority", "codex,bogus", "--no-live-cli"])
    assert exc.value.code == 2
    output = capsys.readouterr()
    assert "bogus" in output.err and "priority" in output.err
    assert not output.out


def test_priority_keeps_env_tolerant_and_normalizes_explicit_names(monkeypatch) -> None:
    monkeypatch.setenv("SESSION_BRIDGE_AGENT_PRIORITY", "retired, Gemini ,codex")
    agents = {
        name: {"agent": name, "installed": True, "status": "available", "min_left_pct": 80}
        for name in ("claude", "codex", "gemini")
    }
    snapshot = {"agents": agents}
    env = quota.select_best_agent(policy="priority", budgets_snapshot=snapshot)
    assert env["ranked"] == ["gemini", "codex", "claude"]
    explicit = quota.select_best_agent(
        policy="priority", priority_order=[" Codex ", "codex"], budgets_snapshot=snapshot
    )
    assert explicit["ranked"] == ["codex", "claude", "gemini"]


def test_select_best_agent_policies_and_all_limited() -> None:
    now_ep = 1_800_000_000.0
    agents_map: Dict[str, Dict[str, Any]] = {
        "claude": {
            "agent": "claude",
            "installed": True,
            "status": "available",
            "min_left_pct": 80.0,
            "resets_at": quota._iso_utc(now_ep + 10800),
            "resets_at_epoch": now_ep + 10800,
            "blocked_until": None,
            "blocked_until_epoch": None,
        },
        "codex": {
            "agent": "codex",
            "installed": True,
            "status": "available",
            "min_left_pct": 40.0,
            "resets_at": quota._iso_utc(now_ep + 1800),
            "resets_at_epoch": now_ep + 1800,
            "blocked_until": None,
            "blocked_until_epoch": None,
        },
        "antigravity": {
            "agent": "antigravity",
            "installed": True,
            "status": "low",
            "min_left_pct": 10.0,
            "resets_at": quota._iso_utc(now_ep + 900),
            "resets_at_epoch": now_ep + 900,
            "blocked_until": None,
            "blocked_until_epoch": None,
        },
        "gemini": {
            "agent": "gemini",
            "installed": True,
            "status": "rate_limited",
            "min_left_pct": 0.0,
            "resets_at": quota._iso_utc(now_ep + 600),
            "resets_at_epoch": now_ep + 600,
            "blocked_until": quota._iso_utc(now_ep + 600),
            "blocked_until_epoch": now_ep + 600,
        },
    }
    snap = {"agents": agents_map}

    # most_headroom picks claude (80%)
    mh = quota.select_best_agent(policy="most_headroom", budgets_snapshot=snap, now=now_ep)
    assert mh["selected"] == "claude"
    assert mh["ranked"] == ["claude", "codex", "antigravity"]
    assert mh["skipped"]["gemini"] == "rate_limited"

    # burn_expiring picks codex (40% >= floor, resets in 30m < claude's 3h)
    be = quota.select_best_agent(policy="burn_expiring", budgets_snapshot=snap, now=now_ep)
    assert be["selected"] == "codex"
    assert be["ranked"][:2] == ["codex", "claude"]

    # priority honors explicit order
    pr = quota.select_best_agent(
        policy="priority",
        priority_order=["antigravity", "codex", "claude"],
        budgets_snapshot=snap,
        now=now_ep,
    )
    # antigravity is low, so codex (available) comes first
    assert pr["selected"] == "codex"
    assert pr["ranked"] == ["codex", "claude", "antigravity"]

    # exclude all eligible -> earliest_reset populated
    none_res = quota.select_best_agent(
        policy="most_headroom",
        exclude=["claude", "codex", "antigravity"],
        budgets_snapshot=snap,
        now=now_ep,
    )
    assert none_res["selected"] is None
    assert none_res["earliest_reset"] == quota._iso_utc(now_ep + 600)


def test_wake_codex_and_gemini_dry_runs_and_guards(tmp_home) -> None:
    home = tmp_home["home"]
    data_dir = tmp_home["data_dir"]
    seed_codex_session(home)
    seed_gemini_sessions(home)

    # Codex spawn dry-run
    c_spawn = wake.wake_peer(
        target="codex",
        mode="spawn",
        codex_bin="codex-fake",
        home=home,
        data_dir=data_dir,
        dry_run=True,
    )
    assert c_spawn["status"] == "dry_run"
    assert c_spawn["target_peer"] == "codex"
    assert c_spawn["command"][:4] == ["codex-fake", "exec", "--sandbox", "workspace-write"]

    # Codex resume dry-run by prefix
    c_res = wake.wake_peer(
        target="codex:123456",
        mode="auto",
        codex_bin="codex-fake",
        home=home,
        data_dir=data_dir,
        dry_run=True,
    )
    assert c_res["status"] == "dry_run"
    assert c_res["mode"] == "resume"
    assert c_res["command"][:3] == ["codex-fake", "exec", "resume"]

    # Codex rejects dispatch and blind resume
    assert wake.wake_peer(target="codex", mode="dispatch", codex_bin="codex-fake", home=home, data_dir=data_dir)["status"] == "error"
    assert wake.wake_peer(target="codex:123456", mode="resume", blind=True, codex_bin="codex-fake", home=home, data_dir=data_dir)["status"] == "error"

    # Gemini spawn & resume dry-runs
    g_spawn = wake.wake_peer(
        target="gemini",
        mode="spawn",
        gemini_bin="gemini-fake",
        home=home,
        data_dir=data_dir,
        dry_run=True,
    )
    assert g_spawn["status"] == "dry_run"
    assert g_spawn["target_peer"] == "gemini"
    assert g_spawn["command"][:2] == ["gemini-fake", "--prompt"]

    g_res = wake.wake_peer(
        target="gemini:gem-sess",
        mode="auto",
        gemini_bin="gemini-fake",
        home=home,
        data_dir=data_dir,
        dry_run=True,
    )
    assert g_res["status"] == "dry_run"
    assert g_res["mode"] == "resume"
    assert "--resume" in g_res["command"]
    assert wake.wake_peer(target="gemini", mode="dispatch", gemini_bin="gemini-fake", home=home, data_dir=data_dir)["status"] == "error"
    assert wake.wake_peer(target="gemini:gem-sess", mode="resume", blind=True, gemini_bin="gemini-fake", home=home, data_dir=data_dir)["status"] == "error"

    # send_message reports wake_options for codex and gemini
    sent_codex = ledger.send_message(recipient="codex", sender="claude:a1", subject="S", body="B", data_dir=data_dir, home=home)
    assert sent_codex["target_surface"] == "codex"
    assert any("--target codex" in opt for opt in sent_codex["wake_options"])
    sent_gem = ledger.send_message(recipient="gemini", sender="claude:a1", subject="S", body="B", data_dir=data_dir, home=home)
    assert sent_gem["target_surface"] == "gemini"
    assert any("--target gemini" in opt for opt in sent_gem["wake_options"])


def test_wake_auto_midflight_rate_limit_failover(tmp_home, monkeypatch) -> None:
    """Cross-platform failover test using monkeypatched subprocess.run (no shell scripts)."""
    home = tmp_home["home"]
    data_dir = tmp_home["data_dir"]
    ledger.upsert_task(slug="routed-task", title="Routed Task", status="in_progress", ball_with="claude", data_dir=data_dir)

    # Give codex 90% headroom so it runs first, claude 60% so it is fallback #1
    quota.report_agent_limit("codex", window_left_pct=90.0, data_dir=data_dir)
    quota.report_agent_limit("claude", window_left_pct=60.0, data_dir=data_dir)

    calls: List[List[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        exe = cmd[0]
        if exe == "codex-fake":
            return subprocess.CompletedProcess(
                cmd,
                1,
                stdout="",
                stderr="Error: rate limit exceeded. Try again in 20m.",
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="fallback ok", stderr="")

    monkeypatch.setattr(wake.subprocess, "run", fake_run)
    monkeypatch.setenv("SESSION_BRIDGE_WAKE_DEPTH", "0")

    res = wake.wake_peer(
        target="auto",
        routing_policy="most_headroom",
        task_slug="routed-task",
        prompt="Run review",
        codex_bin="codex-fake",
        claude_bin="claude-fake",
        agy_bin="",
        gemini_bin="",
        include_live_cli=False,
        home=home,
        data_dir=data_dir,
    )
    assert res["status"] == "completed"
    assert res["target_peer"] == "claude"
    assert res["routing"]["failover_used"] is True
    assert res["routing"]["selected"] == "claude"
    assert [a["peer"] for a in res["routing"]["attempts"]] == ["codex", "claude"]
    assert res["routing"]["attempts"][0]["status"] == "rate_limited"
    assert calls[0][0] == "codex-fake"
    assert calls[1][0] == "claude-fake"
    assert "Failover handoff" in calls[1][2]

    # Codex cooldown persisted in bridge.db and task ball_with moved to claude
    stored = ledger.get_stored_agent_quotas(data_dir=data_dir)
    assert stored["codex"]["status"] == "rate_limited"
    assert float(stored["codex"]["blocked_until"]) > time.time()
    tasks = ledger.list_tasks(slug="routed-task", data_dir=data_dir)["tasks"]
    assert tasks[0]["ball_with"] == "claude"


@pytest.mark.parametrize("as_json", [False, True])
@pytest.mark.parametrize("fail_if_none", [False, True])
@pytest.mark.parametrize("eligible", [False, True])
def test_route_exit_status(tmp_home, capsys, monkeypatch, as_json, fail_if_none, eligible) -> None:
    monkeypatch.setattr(quota, "resolve_agent_binary", lambda agent, override=None: f"{agent}-bin")
    excluded = [agent for agent in quota.SUPPORTED_AGENTS if not eligible or agent != "codex"]
    args = ["route", "--home", str(tmp_home["home"]), "--no-live-cli", "--exclude", *excluded]
    if as_json:
        args.append("--json")
    if fail_if_none:
        args.append("--fail-if-none")

    assert cli.main(args) == (1 if fail_if_none and not eligible else 0)
    out = capsys.readouterr().out
    if as_json:
        assert json.loads(out)["selected"] == ("codex" if eligible else None)
    else:
        assert ("selected=codex" if eligible else "selected=(none)") in out


def test_cli_budget_report_limit_route_and_mcp_tools(tmp_home, capsys, monkeypatch) -> None:
    home = tmp_home["home"]
    data_dir = tmp_home["data_dir"]
    monkeypatch.setattr(quota, "resolve_agent_binary", lambda agent, override=None: f"{agent}-bin")

    assert cli.main(["report-limit", "codex", "--window-left", "85", "--json"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["agent"] == "codex"
    assert rep["status"] == "available"

    assert cli.main(["budget", "--home", str(home), "--no-live-cli"]) == 0
    budget_text = capsys.readouterr().out
    assert "codex" in budget_text
    assert "[" in budget_text and "]" in budget_text

    assert cli.main(["route", "--home", str(home), "--no-live-cli", "--policy", "most_headroom", "--json"]) == 0
    route_json = json.loads(capsys.readouterr().out)
    assert route_json["selected"] == "codex"

    assert cli.main(["wake", "--target", "auto", "--dry-run", "--policy", "most_headroom"]) == 0
    wake_json = json.loads(capsys.readouterr().out)
    assert wake_json["status"] == "dry_run"
    assert wake_json["target_peer"] == "codex"
    assert wake_json["routing"]["selected"] == "codex"

    # Verify new MCP tools dispatch cleanly
    b_out = json.loads(mcp_server.dispatch_tool("bridge_get_budgets", {"include_live_cli": False}, home=home, data_dir=data_dir))
    assert b_out["agents"]["codex"]["min_left_pct"] == pytest.approx(85.0)
    l_out = json.loads(mcp_server.dispatch_tool("bridge_report_limit", {"agent": "codex", "reset_in_seconds": 300}, home=home, data_dir=data_dir))
    assert l_out["status"] == "rate_limited"
    r_out = json.loads(mcp_server.dispatch_tool("bridge_route_task", {"include_live_cli": False, "policy": "most_headroom"}, home=home, data_dir=data_dir))
    assert r_out["selected"] != "codex"
