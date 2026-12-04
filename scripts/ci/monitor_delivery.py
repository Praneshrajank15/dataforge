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
    healthy = False

    class Endpoint(BaseHTTPRequestHandler):
        def respond(self, status, body, headers=None):
            self.send_response(status)
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body.encode("utf-8"))

        def do_GET(self):
            if not healthy:
                self.respond(503, "")
            elif self.path == "/api/health":
                origin = self.headers.get("Origin")
                if origin and origin != self.server_origin:
                    self.respond(403, '{"error":"origin_not_allowed"}')
                else:
                    self.respond(
                        200,
                        '{"status":"ok","advanced_available":false,"max_upload_bytes":1024}',
                        {"Access-Control-Allow-Origin": self.server_origin},
                    )
            elif self.path == "/config.js":
                self.respond(
                    200,
                    'window.__DATAFORGE_CONFIG__ = { BACKEND_URL: "" };',
                    {"Cache-Control": "no-store"},
                )
            else:
                self.respond(
                    200,
                    '<!doctype html><div id="root"></div>'
                    '<script src="config.js"></script>'
                    '<script src="/playground/assets/app.js"></script>',
                )

        @property
        def server_origin(self):
            return f"http://127.0.0.1:{self.server.server_port}"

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

            healthy = True
            rejecting = False
            recovered = subprocess.run(
                command, capture_output=True, text=True, timeout=20, check=False
            )
            assert recovered.returncode == 0 and not recovered.stderr, recovered
            assert json.loads(recovered.stdout)["ok"] is True
            assert len(accepted) == 1
        finally:
            server.shutdown()
            thread.join(timeout=5)


if __name__ == "__main__":
    check_monitor_delivery()
    print("Monitor observed delivery, rejection and site recovery without a duplicate alert")
