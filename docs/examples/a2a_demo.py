"""Show offline A2A peer pairing, SSE streaming, and signed doorbell webhooks."""

from __future__ import annotations

import hmac
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from session_bridge import a2a, ledger  # noqa: E402


def _make_webhook_receiver() -> Tuple[
    ThreadingHTTPServer,
    str,
    List[Dict[str, Any]],
    threading.Event,
]:
    received: List[Dict[str, Any]] = []
    got_event = threading.Event()

    class _HookHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b""
            received.append(
                {
                    "path": self.path,
                    "event": self.headers.get("X-Session-Bridge-Event", ""),
                    "signature": self.headers.get("X-Session-Bridge-Signature", ""),
                    "raw_body": raw,
                    "payload": json.loads(raw.decode("utf-8")) if raw else {},
                }
            )
            body = b'{"ok": true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            got_event.set()

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _HookHandler)
    port = server.server_address[1]
    return server, f"http://127.0.0.1:{port}/doorbell", received, got_event


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="session-bridge-a2a-") as temporary:
        root = Path(temporary)
        home = root / "home"
        data_dir = root / "data"
        home.mkdir()
        data_dir.mkdir()

        env = os.environ.copy()
        env.update(
            {
                "HOME": str(home),
                "USERPROFILE": str(home),
                "SESSION_BRIDGE_DIR": str(data_dir),
                "PYTHONPATH": os.pathsep.join(
                    (str(SRC_DIR), env.get("PYTHONPATH", ""))
                ),
            }
        )

        def run_cli(*args: str, quiet: bool = False) -> str:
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
            if not quiet and result.stdout:
                print(result.stdout, end="" if result.stdout.endswith("\n") else "\n")
            if result.returncode != 0:
                if result.stderr:
                    print(result.stderr, file=sys.stderr, end="")
                raise subprocess.CalledProcessError(result.returncode, command)
            return result.stdout

        hook_server, hook_url, received, got_doorbell = _make_webhook_receiver()
        hook_thread = threading.Thread(
            target=hook_server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        hook_thread.start()

        a2a_server = a2a.make_a2a_server(
            host="127.0.0.1",
            port=0,
            allow_push=True,
            stream_timeout=10.0,
            poll_interval=0.05,
            data_dir=data_dir,
            home=home,
        )
        a2a_port = a2a_server.server_address[1]
        a2a_url = f"http://127.0.0.1:{a2a_port}"
        a2a_thread = threading.Thread(
            target=a2a_server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        a2a_thread.start()

        replier: Optional[threading.Thread] = None
        try:
            print(f"Started loopback A2A server on {a2a_url}")
            print(f"Started loopback doorbell receiver on {hook_url}")

            peer = json.loads(
                run_cli(
                    "a2a-pair",
                    "create",
                    "demo-peer",
                    "--targets",
                    "codex",
                    "--doorbell-url",
                    hook_url,
                    "--json",
                    quiet=True,
                )
            )
            peer_summary = {
                "peer_id": peer["peer_id"],
                "name": peer["name"],
                "token_prefix": peer["token_prefix"],
                "allowed_targets": peer["allowed_targets"],
                "doorbell_url": peer["doorbell_url"],
                "doorbell_secret_configured": bool(peer.get("doorbell_secret")),
            }
            print(json.dumps(peer_summary, indent=2))

            task_id = "a2a-demo-1"

            def _post_synthetic_reply() -> None:
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if ledger.check_inbox("codex", ack=False, data_dir=data_dir)["messages"]:
                        break
                    time.sleep(0.05)
                ledger.send_message(
                    recipient=f"a2a:{task_id}",
                    sender="codex:demo-worker",
                    kind="review_verdict",
                    task_slug=task_id,
                    subject="Demo review complete",
                    body="Synthetic approval from offline loopback demo.",
                    update_task_status="approved",
                    update_ball_with="none",
                    data_dir=data_dir,
                    home=home,
                )

            replier = threading.Thread(target=_post_synthetic_reply, daemon=True)
            replier.start()

            print("\nStreaming A2A task updates via message/stream:")
            events = list(
                a2a.stream_a2a_message(
                    a2a_url,
                    "Review synthetic offline handoff",
                    task_id=task_id,
                    target="codex",
                    auth_token=peer["token"],
                    timeout=10.0,
                )
            )
            replier.join(timeout=5.0)

            kinds = [ev.get("result", {}).get("kind") for ev in events]
            for ev in events:
                res = ev.get("result") or {}
                print(
                    json.dumps(
                        {
                            "kind": res.get("kind"),
                            "taskId": res.get("taskId"),
                            "state": (res.get("status") or {}).get("state"),
                            "artifact": (res.get("artifact") or {}).get("name"),
                            "final": res.get("final"),
                        }
                    )
                )

            if kinds != ["status-update", "artifact-update", "status-update"]:
                raise RuntimeError(f"Unexpected SSE event sequence: {kinds}")
            if events[-1].get("result", {}).get("final") is not True:
                raise RuntimeError(f"Final SSE event missing final=True: {events[-1]}")

            if not got_doorbell.wait(timeout=5.0) or not received:
                raise RuntimeError("Timed out waiting for signed doorbell webhook delivery")

            hook = received[0]
            expected_sig = a2a.sign_doorbell_payload(
                hook["raw_body"],
                peer["doorbell_secret"],
            )
            if not hmac.compare_digest(hook["signature"], expected_sig):
                raise RuntimeError("Doorbell X-Session-Bridge-Signature verification failed")
            if hook["event"] != "a2a.task.update":
                raise RuntimeError(f"Unexpected doorbell event header: {hook['event']!r}")
            if hook["payload"].get("taskId") != task_id:
                raise RuntimeError(f"Unexpected doorbell payload taskId: {hook['payload']}")

            print(
                "\nVerified doorbell webhook: "
                f"event={hook['event']} taskId={hook['payload']['taskId']} "
                "X-Session-Bridge-Signature=valid"
            )

            revoked = json.loads(run_cli("a2a-pair", "revoke", "demo-peer", "--json"))
            if not revoked.get("revoked_at"):
                raise RuntimeError(f"Expected peer revocation timestamp: {revoked}")
        finally:
            if replier is not None and replier.is_alive():
                replier.join(timeout=5.0)
            a2a_server.shutdown()
            a2a_server.server_close()
            a2a_thread.join(timeout=5.0)
            hook_server.shutdown()
            hook_server.server_close()
            hook_thread.join(timeout=5.0)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
