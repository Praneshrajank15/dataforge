"""Exercise the monitor through HTTP with a disposable site and alert recipient."""

from __future__ import annotations

import json
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "playground" / "monitor_playground.py"


def check_monitor_delivery():
    accepted = []
    rejecting = False

    class Endpoint(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(503)
            self.end_headers()

        def do_OPTIONS(self):
            self.do_GET()

        def do_POST(self):
            received = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if rejecting:
                self.send_response(503)
            else:
                accepted.append(received)
                self.send_response(204)
            self.end_headers()

    with ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            origin = f"http://127.0.0.1:{server.server_port}"
            command = [
                sys.executable,
                "-I",
                str(SCRIPT),
                "--json",
                "--frontend-url",
                origin,
                "--backend-url",
                origin,
                "--webhook-url",
                f"{origin}/alert?private-token=canary",
            ]
            delivered = subprocess.run(
                command, capture_output=True, text=True, timeout=20, check=False
            )
            assert delivered.returncode == 1 and not delivered.stderr, delivered
            assert json.loads(delivered.stdout)["ok"] is False
            (event,) = accepted
            assert event["ok"] is False and "backend_deployed" in event["failed_checks"]
            assert "private-token" not in str(event)

            rejecting = True
            rejected = subprocess.run(
                command, capture_output=True, text=True, timeout=20, check=False
            )
            assert rejected.returncode == 1, rejected
            assert json.loads(rejected.stdout)["ok"] is False
            assert len(accepted) == 1
            assert "Alert delivery failed (HTTP 503)" in rejected.stderr, rejected.stderr
            assert "private-token" not in rejected.stderr
        finally:
            server.shutdown()
            thread.join(timeout=5)


if __name__ == "__main__":
    check_monitor_delivery()
    print("Alert receiver accepted one report and the monitor surfaced the rejected delivery")
