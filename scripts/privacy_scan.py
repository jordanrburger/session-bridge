#!/usr/bin/env python3
"""Scan working tree and git history for privacy leaks, secrets, and machine paths.

Zero external dependencies (Python 3.9+ stdlib only).
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import List, Pattern, Sequence, Tuple

SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", "build", "dist", ".venv", "venv"}

BUILTIN_PATTERNS: List[Tuple[str, Pattern[str]]] = [
    ("macos-home-path", re.compile(r"/Users/[A-Za-z0-9._-]+")),
    ("linux-home-path", re.compile(r"/home/[A-Za-z0-9._-]+")),
    ("windows-home-path", re.compile(r"[A-Za-z]:\\Users\\[A-Za-z0-9._-]+")),
    ("private-key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("github-token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("openai-key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("aws-access-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("email-address", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
]

ALLOWED_EMAIL_DOMAINS = (
    "@example.com",
    "@example.org",
    "@users.noreply.github.com",
)
ALLOWED_EMAIL_PREFIXES = ("noreply@",)

GIT_TRAILER_RE = re.compile(
    r"^(?:Co-authored-by|Signed-off-by|Reviewed-by|Acked-by):\s+.*<[^>\s]+@[^>\s]+>\s*$",
    re.IGNORECASE,
)


def _is_allowed_match(rule: str, match_text: str) -> bool:
    low = match_text.lower()
    if rule == "email-address":
        return low.startswith(ALLOWED_EMAIL_PREFIXES) or low.endswith(ALLOWED_EMAIL_DOMAINS)
    if rule == "linux-home-path" and low in ("/home/runner", "/home/user"):
        return True
    if rule == "macos-home-path" and low in ("/users/runner", "/users/user"):
        return True
    return False


def _compile_deny_patterns(deny_terms: Sequence[str]) -> List[Tuple[str, Pattern[str]]]:
    extra: List[Tuple[str, Pattern[str]]] = []
    env_terms = [t.strip() for t in os.environ.get("PRIVACY_DENY_PATTERNS", "").split(",") if t.strip()]
    for term in list(deny_terms) + env_terms:
        clean = term.strip()
        if not clean:
            continue
        extra.append((f"deny:{clean}", re.compile(re.escape(clean), re.IGNORECASE)))
    return extra


def _scan_text(
    label: str,
    text: str,
    patterns: Sequence[Tuple[str, Pattern[str]]],
) -> List[str]:
    findings: List[str] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        for rule, regex in patterns:
            for m in regex.finditer(line):
                matched = m.group(0)
                if _is_allowed_match(rule, matched):
                    continue
                findings.append(f"{label}:{lineno}: [{rule}] {matched}")
    return findings


def _iter_repo_files(root: Path) -> List[Path]:
    files: List[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.endswith(".egg-info")]
        for fname in filenames:
            if fname.endswith((".pyc", ".pyo", ".db", ".db-wal", ".db-shm")):
                continue
            files.append(Path(dirpath) / fname)
    return sorted(files)


def scan_working_tree(root: Path, patterns: Sequence[Tuple[str, Pattern[str]]]) -> List[str]:
    findings: List[str] = []
    for fpath in _iter_repo_files(root):
        try:
            raw = fpath.read_bytes()
        except OSError:
            continue
        if b"\x00" in raw[:4096]:
            continue
        rel = fpath.relative_to(root)
        findings.extend(_scan_text(str(rel), raw.decode("utf-8", errors="replace"), patterns))
    return findings


def scan_git_history(root: Path, patterns: Sequence[Tuple[str, Pattern[str]]]) -> List[str]:
    proc = subprocess.run(
        ["git", "-C", str(root), "log", "-p", "--all", "--no-color", "--format=format:commit %H%n%B"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        return [f"git-history: failed to read git log: {proc.stderr.strip()}"]
    filtered_stdout = "\n".join(
        "" if GIT_TRAILER_RE.match(line) else line
        for line in proc.stdout.splitlines()
    )
    return _scan_text("git-history", filtered_stdout, patterns)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scan repository and git history for privacy leaks.")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent)
    parser.add_argument("--git-history", action="store_true", help="Also scan full git commit history.")
    parser.add_argument("--deny", action="append", default=[], help="Additional case-insensitive term to forbid.")
    ns = parser.parse_args(list(argv) if argv is not None else None)

    patterns = BUILTIN_PATTERNS + _compile_deny_patterns(ns.deny)
    findings = scan_working_tree(ns.root, patterns)
    if ns.git_history:
        findings.extend(scan_git_history(ns.root, patterns))

    if findings:
        print(f"Privacy scan FAILED with {len(findings)} finding(s):", file=sys.stderr)
        for item in findings:
            print(f"  - {item}", file=sys.stderr)
        return 1

    scope = "working tree + git history" if ns.git_history else "working tree"
    print(f"Privacy scan PASSED ({scope}, 0 findings).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
