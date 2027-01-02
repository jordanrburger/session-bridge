"""The published walkthroughs run only inside disposable homes and data dirs."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).parents[1]
EXAMPLES = ROOT / "docs" / "examples"


@pytest.mark.parametrize(
    ("script", "command", "expected"),
    [
        pytest.param(
            "handoff_demo.sh",
            ["bash"],
            ("ledger-upsert", "reply_to_id", "acknowledged_ids"),
            marks=pytest.mark.skipif(os.name == "nt", reason="POSIX shell demo requires sh/bash"),
        ),
        (
            "failover_demo.py",
            [sys.executable],
            ("report-limit", "burn_expiring", '"status": "dry_run"'),
        ),
        (
            "a2a_demo.py",
            [sys.executable],
            ("a2a-pair create", "artifact-update", "X-Session-Bridge-Signature", "a2a-pair revoke"),
        ),
    ],
)
def test_demo_runs_with_isolated_home_and_data_dir(tmp_path, script, command, expected):
    disposable_home = tmp_path / "outer-home"
    disposable_data = tmp_path / "outer-data"
    disposable_home.mkdir()
    env = os.environ.copy()
    env["HOME"] = str(disposable_home)
    env["USERPROFILE"] = str(disposable_home)
    env["SESSION_BRIDGE_DIR"] = str(disposable_data)

    result = subprocess.run(
        [*command, str(EXAMPLES / script)],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    combined = result.stdout + result.stderr
    for marker in expected:
        assert marker in combined
    assert not disposable_data.exists()
