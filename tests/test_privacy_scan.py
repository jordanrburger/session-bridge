"""Exercise the privacy scanner on isolated, synthetic working trees."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

SCANNER = Path(__file__).resolve().parents[1] / "scripts" / "privacy_scan.py"


def _scan(root: Path, text: str, *args: str) -> subprocess.CompletedProcess[str]:
    (root / "note.txt").write_text(text, encoding="utf-8")
    return subprocess.run(
        [sys.executable, str(SCANNER), "--root", str(root), *args],
        env={**os.environ, "PRIVACY_DENY_PATTERNS": ""},
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    "text",
    [
        "Ordinary project notes",
        "author@" + "example.com",
        "author@" + "example.org",
        "author@" + "users.noreply.github.com",
        "noreply@" + "mail.invalid",
    ],
)
def test_clean_tree_and_allowed_emails_pass(tmp_path: Path, text: str) -> None:
    result = _scan(tmp_path, text)
    assert result.returncode == 0, result.stderr


# Assemble matches at runtime so the scanner can scan this file too.
@pytest.mark.parametrize(
    ("text", "rule"),
    [
        ("/Users/" + "alice", "macos-home-path"),
        ("/home/" + "alice", "linux-home-path"),
        ("C:\\Users\\" + "alice", "windows-home-path"),
        ("-----BEGIN " + "PRIVATE KEY-----", "private-key"),
        ("author@" + "mail.invalid", "email-address"),
    ],
)
def test_leak_reports_location_and_rule(tmp_path: Path, text: str, rule: str) -> None:
    result = _scan(tmp_path, f"Project notes\n{text}\n")
    assert result.returncode == 1, result.stdout
    assert f"note.txt:2: [{rule}]" in result.stderr


def test_deny_matches_case_insensitively(tmp_path: Path) -> None:
    result = _scan(tmp_path, "BlueBird", "--deny", "bluebird")
    assert result.returncode == 1, result.stdout
    assert "note.txt:1: [deny:bluebird]" in result.stderr


def test_git_history_ignores_author_header_but_scans_message_and_diff(tmp_path: Path) -> None:
    author_email = "contrib@" + "mail.invalid"
    coauthor_email = "coauthor@" + "mail.invalid"
    leak_email = "leaked@" + "mail.invalid"
    repo = tmp_path / "repo"
    repo.mkdir()
    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Contributor",
        "GIT_AUTHOR_EMAIL": author_email,
        "GIT_COMMITTER_NAME": "Contributor",
        "GIT_COMMITTER_EMAIL": author_email,
        "PRIVACY_DENY_PATTERNS": "",
    }
    subprocess.run(["git", "-C", str(repo), "init"], env=git_env, check=True, capture_output=True)
    (repo / "notes.txt").write_text("Clean commit content\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "notes.txt"], env=git_env, check=True, capture_output=True)
    commit_msg = f"Clean commit\n\nCo-authored-by: Coauthor <{coauthor_email}>"
    subprocess.run(["git", "-C", str(repo), "commit", "-m", commit_msg], env=git_env, check=True, capture_output=True)

    # Author/committer header email and standard attribution trailers must NOT fail --git-history.
    clean_res = subprocess.run(
        [sys.executable, str(SCANNER), "--root", str(repo), "--git-history"],
        env=git_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert clean_res.returncode == 0, clean_res.stderr

    # Email inside a commit message or diff MUST still be caught.
    (repo / "notes.txt").write_text(f"Contact: {leak_email}\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "notes.txt"], env=git_env, check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "Add contact"], env=git_env, check=True, capture_output=True)
    dirty_res = subprocess.run(
        [sys.executable, str(SCANNER), "--root", str(repo), "--git-history"],
        env=git_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert dirty_res.returncode == 1, dirty_res.stdout
    assert "[email-address]" in dirty_res.stderr
