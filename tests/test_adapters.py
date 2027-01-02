"""Tests for Claude, Antigravity, Codex, and Gemini read-only session adapters."""

from __future__ import annotations

import pytest
from conftest import (
    seed_antigravity_session,
    seed_claude_session,
    seed_codex_session,
    seed_gemini_sessions,
)

from session_bridge.adapters import antigravity, claude, codex, format_turns, gemini, truncate


def test_claude_adapter(tmp_home) -> None:
    home = tmp_home["home"]
    seed_claude_session(home)

    listed_active = claude.list_claude_sessions(active_only=True, home=home)
    assert listed_active["total_matched"] == 0  # dead PID 999999

    listed_all = claude.list_claude_sessions(active_only=False, home=home)
    assert listed_all["total_matched"] == 1
    assert listed_all["sessions"][0]["name"] == "Fix parser bug"

    handoff = claude.read_claude_session("11111111", mode="handoff", home=home)
    assert "Fix parser bug" in handoff
    assert "parser.py" in handoff
    assert "ignore" not in handoff  # <system-reminder> stripped

    hits = claude.search_claude_sessions("CSV parser", scope="history", home=home)["hits"]
    assert len(hits) == 1


def test_list_claude_sessions_rejects_non_positive_limit() -> None:
    for limit in (0, -1, -5):
        with pytest.raises(ValueError, match="limit must be >= 1"):
            claude.list_claude_sessions(limit=limit)


def test_search_claude_sessions_rejects_non_positive_limit() -> None:
    for limit in (0, -1):
        with pytest.raises(ValueError, match="limit must be >= 1"):
            claude.search_claude_sessions("parser", limit=limit)


def test_antigravity_adapter(tmp_home) -> None:
    home = tmp_home["home"]
    seed_antigravity_session(home)

    listed = antigravity.list_antigravity_sessions(home=home)
    assert listed["total_matched"] == 1
    assert listed["sessions"][0]["title"] == "Build auth middleware"

    handoff = antigravity.read_antigravity_session("aaaaaaaa", mode="handoff", home=home)
    assert "JWT verification" in handoff
    assert "auth.py" in handoff

    hits = antigravity.search_antigravity_sessions("JWT checks", home=home)["hits"]
    assert len(hits) == 1


def test_list_antigravity_sessions_skips_unreadable_brain_dir(tmp_home, monkeypatch) -> None:
    home = tmp_home["home"]
    seed_antigravity_session(home)

    real_iterdir = antigravity.Path.iterdir

    def unreadable_iterdir(self):
        if self.name == "brain":
            raise PermissionError("brain directory is unreadable")
        return real_iterdir(self)

    monkeypatch.setattr(antigravity.Path, "iterdir", unreadable_iterdir)

    listed = antigravity.list_antigravity_sessions(home=home)
    assert listed == {"total_matched": 0, "sessions": []}


def test_codex_adapter(tmp_home) -> None:
    home = tmp_home["home"]
    seed_codex_session(home)

    listed = codex.list_codex_sessions(home=home)
    assert listed["total_matched"] == 1
    sess = listed["sessions"][0]
    assert sess["title"] == "Optimize query planner"
    assert sess["cwd"] == "/tmp/codex-repo"
    assert sess["model"] == "gpt-5.3-codex"
    assert sess["git_branch"] == "feat/codex"

    full = codex.read_codex_session("019ab1ab", mode="full", home=home)
    assert "environment_context" not in full
    assert "planner.py" in full
    # Deduplicated agent_message + response_item assistant message
    assert full.count("Updated planner index selection.") == 1

    hits_t = codex.search_codex_sessions("index selection", scope="transcripts", home=home)["hits"]
    assert len(hits_t) == 1
    hits_h = codex.search_codex_sessions("Optimize", scope="history", home=home)["hits"]
    assert len(hits_h) == 1


def test_gemini_adapter_json_and_jsonl(tmp_home) -> None:
    home = tmp_home["home"]
    seed_gemini_sessions(home)

    listed = gemini.list_gemini_sessions(home=home)
    assert listed["total_matched"] == 2
    cwds = {s["session_id"][:8]: s["cwd"] for s in listed["sessions"]}
    assert cwds["aaaa1111"] == "/tmp/gem-json-proj"
    assert cwds["bbbb2222"] == "/tmp/gem-jsonl-proj"

    read_json = gemini.read_gemini_session("aaaa1111", mode="handoff", home=home)
    assert "Audit SQL migrations" in read_json
    assert "004.sql" in read_json

    read_jsonl = gemini.read_gemini_session("bbbb2222", mode="handoff", home=home)
    assert "Refactor cache TTL" in read_jsonl
    assert "session_context" not in read_jsonl
    assert "Updated cache TTL to 300s." in read_jsonl

    hits = gemini.search_gemini_sessions("cache TTL", home=home)["hits"]
    assert len(hits) == 1


@pytest.mark.parametrize("limit", [0, -1])
def test_search_gemini_sessions_checks_limit_before_discovery(tmp_home, monkeypatch, limit) -> None:
    def unexpected_discovery(home):
        pytest.fail("invalid limits should not trigger session discovery")

    monkeypatch.setattr(gemini.paths, "gemini_roots", unexpected_discovery)
    with pytest.raises(ValueError, match="limit must be >= 1"):
        gemini.search_gemini_sessions("cache TTL", limit=limit, home=tmp_home["home"])


def test_list_gemini_sessions_rejects_non_positive_limit(tmp_home) -> None:
    home = tmp_home["home"]
    seed_gemini_sessions(home)

    for limit in (0, -1, -2):
        with pytest.raises(ValueError, match="limit must be >= 1"):
            gemini.list_gemini_sessions(limit=limit, home=home)


def test_truncate_non_positive_limit() -> None:
    assert truncate("hello", 0) == ""
    assert truncate("hello", -1) == ""
    assert truncate("hello", -5) == ""
    assert truncate("", 0) == ""
    assert truncate("", -1) == ""


def test_truncate_small_positive_and_boundary_limits() -> None:
    assert truncate("hello", 1) == "\n... [truncated 4 chars]"
    assert truncate("hello", 4) == "\n... [truncated 1 chars]"
    assert truncate("hello", 5) == "hello"
    assert truncate("hello", 10) == "hello"
    assert truncate("a" * 50, 30) == "a" * 5 + "\n... [truncated 20 chars]"


def test_format_turns_non_positive_max_chars() -> None:
    turns = [{"role": "user", "text": "hello world", "timestamp": "2026-01-01T12:00:00Z"}]
    assert format_turns(turns, max_chars=0) == ""
    assert format_turns(turns, max_chars=-1) == ""
    assert format_turns(turns, max_chars=-5) == ""
    assert format_turns([], max_chars=0) == ""


def test_format_turns_small_positive_max_chars() -> None:
    turns = [{"role": "user", "text": "hello world", "timestamp": "2026-01-01T12:00:00Z"}]
    expected = "--- [0] USER (12:00:00) ---\nhello world"
    assert format_turns(turns, max_chars=1) == (
        f"[... omitted earlier {len(expected) - 1} chars to fit max_chars=1 ...]\n\nd"
    )
    assert format_turns(turns, max_chars=5) == (
        f"[... omitted earlier {len(expected) - 5} chars to fit max_chars=5 ...]\n\nworld"
    )
    assert format_turns(turns, max_chars=len(expected)) == expected
    assert format_turns(turns, max_chars=100) == expected


def test_format_turns_non_positive_per_turn_cap() -> None:
    turns = [{"role": "user", "text": "hello world", "timestamp": "2026-01-01T12:00:00Z"}]
    result = format_turns(turns, max_chars=100, per_turn_cap=-5)
    assert "hello world" not in result
    assert "truncated" not in result


def test_list_codex_sessions_rejects_non_positive_limit() -> None:
    for limit in (0, -1, -5):
        try:
            codex.list_codex_sessions(limit=limit)
        except ValueError as exc:
            assert str(exc) == "limit must be >= 1"
        else:
            raise AssertionError(f"limit={limit} should have raised ValueError")

def test_search_codex_sessions_rejects_non_positive_limit() -> None:
    for limit in (0, -1):
        with pytest.raises(ValueError, match="limit must be >= 1"):
            codex.search_codex_sessions("parser", limit=limit)


def test_list_antigravity_sessions_rejects_non_positive_limit() -> None:
    for limit in (0, -1, -3):
        try:
            antigravity.list_antigravity_sessions(limit=limit)
        except ValueError as exc:
            assert str(exc) == "limit must be >= 1"
        else:
            raise AssertionError(f"limit={limit} should have raised ValueError")


def test_list_session_filters_normalize_separators(tmp_home) -> None:
    import json
    import sqlite3

    home = tmp_home["home"]

    # Claude (closed transcript with custom title)
    c_proj = home / ".claude" / "projects" / "-tmp-sb"
    c_proj.mkdir(parents=True, exist_ok=True)
    c_sid = "12345678-1111-2222-3333-444444444444"
    (c_proj / f"{c_sid}.jsonl").write_text(
        json.dumps({"type": "custom-title", "customTitle": "Session Bridge prototype"}) + "\n",
        encoding="utf-8",
    )

    # Antigravity
    app_dir = home / ".gemini" / "antigravity"
    a_cid = "87654321-1111-2222-3333-444444444444"
    (app_dir / "brain" / a_cid).mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(app_dir / "conversation_summaries.db"))
    conn.execute(
        """
        CREATE TABLE conversation_summaries (
            conversation_id TEXT PRIMARY KEY,
            title TEXT,
            preview TEXT,
            step_count INTEGER,
            last_modified_time TEXT,
            workspace_uris TEXT,
            status TEXT,
            parent_conversation_id TEXT,
            app_data_dir TEXT
        )
        """
    )
    conn.execute(
        "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (a_cid, "Session Bridge prototype", "", 1, "2026-11-20T11:00:00Z", "[]", "active", "", str(app_dir)),
    )
    conn.commit()
    conn.close()

    # Codex
    x_dir = home / ".codex" / "sessions" / "2026" / "11" / "20"
    x_dir.mkdir(parents=True, exist_ok=True)
    x_sid = "019ab1ab-1111-2222-3333-444444444444"
    (x_dir / f"rollout-2026-11-20-{x_sid}.jsonl").write_text(
        json.dumps({"type": "session_meta", "payload": {"id": x_sid, "cwd": "/tmp/sb"}}) + "\n"
        + json.dumps({"type": "event_msg", "payload": {"type": "user_message", "message": "Session Bridge prototype"}}) + "\n",
        encoding="utf-8",
    )

    # Gemini
    g_chats = home / ".gemini" / "tmp" / "sb" / "chats"
    g_chats.mkdir(parents=True, exist_ok=True)
    g_sid = "bbbb2222-1111-2222-3333-444444444444"
    (g_chats / "session-sb.json").write_text(
        json.dumps({
            "sessionId": g_sid,
            "messages": [{"id": "m1", "timestamp": "2026-11-20T10:00:00Z", "type": "user", "content": "Session Bridge prototype"}],
        }),
        encoding="utf-8",
    )

    list_fns = [
        (lambda q: claude.list_claude_sessions(query=q, active_only=False, home=home), c_sid),
        (lambda q: antigravity.list_antigravity_sessions(query=q, home=home), a_cid),
        (lambda q: codex.list_codex_sessions(query=q, home=home), x_sid),
        (lambda q: gemini.list_gemini_sessions(query=q, home=home), g_sid),
    ]
    for fn, full_id in list_fns:
        for query in ("session-bridge", "session_bridge", "Session Bridge", full_id):
            assert fn(query)["total_matched"] == 1
        assert fn("completely unrelated")["total_matched"] == 0
