"""Show quota routing and a dry-run wake using temporary state and CLI stubs."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]
CLI_STUB = """#!/bin/sh
if [ \"$1\" = \"usage\" ] && [ \"$2\" = \"--json\" ]; then
    printf '%s\\n' '{\"groups\": []}'
    exit 0
fi
if [ \"$1\" = \"--version\" ]; then
    printf '%s\\n' 'demo-stub 0'
    exit 0
fi
printf '%s\\n' 'demo safety stub blocked an unexpected CLI command' >&2
exit 97
"""
CLI_STUB_WINDOWS = """@echo off
if "%1"=="usage" if "%2"=="--json" (
    echo {"groups": []}
    exit /b 0
)
if "%1"=="--version" (
    echo demo-stub 0
    exit /b 0
)
echo demo safety stub blocked an unexpected CLI command 1>&2
exit /b 97
"""


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="session-bridge-failover-") as temporary:
        root = Path(temporary)
        home = root / "home"
        data_dir = root / "data"
        stub_dir = root / "cli-stubs"
        home.mkdir()
        data_dir.mkdir()
        stub_dir.mkdir()

        # Shadow every supported CLI name. Only the canned agy usage and --version probes are allowed.
        for name in ("claude", "agy", "codex", "gemini"):
            if os.name == "nt":
                stub = stub_dir / f"{name}.cmd"
                stub.write_text(CLI_STUB_WINDOWS, encoding="utf-8")
            else:
                stub = stub_dir / name
                stub.write_text(CLI_STUB, encoding="utf-8")
                stub.chmod(0o700)

        env = os.environ.copy()
        env.update(
            {
                "HOME": str(home),
                "USERPROFILE": str(home),
                "SESSION_BRIDGE_DIR": str(data_dir),
                "PATH": os.pathsep.join((str(stub_dir), env.get("PATH", ""))),
                "PYTHONPATH": os.pathsep.join(
                    (str(REPO_ROOT / "src"), env.get("PYTHONPATH", ""))
                ),
            }
        )

        def run_cli(*args: str) -> str:
            command = [sys.executable, "-m", "session_bridge", *args]
            print("\n$ session-bridge " + " ".join(args))
            result = subprocess.run(
                command,
                cwd=REPO_ROOT,
                env=env,
                check=False,
                capture_output=True,
                text=True,
            )
            if result.stdout:
                print(result.stdout, end="" if result.stdout.endswith("\n") else "\n")
            if result.returncode != 0:
                if result.stderr:
                    print(result.stderr, file=sys.stderr, end="")
                return_code = result.returncode
                raise subprocess.CalledProcessError(return_code, command)
            return result.stdout

        run_cli(
            "report-limit", "claude", "--reset-in", "7200",
            "--window-left", "70", "--weekly-left", "65", "--note", "synthetic demo",
        )
        run_cli(
            "report-limit", "codex",
            "--window-left", "55", "--weekly-left", "55", "--note", "synthetic demo",
        )
        run_cli("budget", "--no-live-cli", "--json")
        route = json.loads(run_cli("route", "--policy", "burn_expiring", "--no-live-cli", "--json"))
        if route.get("selected") != "codex":
            raise RuntimeError(f"Expected available synthetic quota to select codex: {route}")

        wake = json.loads(
            run_cli(
                "wake", "--target", "auto", "--policy", "burn_expiring",
                "--prompt", "Review the synthetic handoff", "--dry-run",
            )
        )
        if wake.get("status") != "dry_run" or wake.get("routing", {}).get("selected") != "codex":
            raise RuntimeError(f"Expected a codex dry-run plan: {wake}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
