"""Exercise the installed OpenEnv application through a real loopback socket."""

from __future__ import annotations

import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx


def check_installed_episode_lifecycle(workspace: Path) -> None:
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    server = subprocess.Popen(
        [
            sys.executable,
            "-I",
            "-m",
            "uvicorn",
            "dataforge.env.server:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        cwd=workspace,
    )
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=10) as client:
            for _ in range(100):
                assert server.poll() is None, "Installed OpenEnv server exited"
                try:
                    client.get("/health").raise_for_status()
                except httpx.ConnectError:
                    time.sleep(0.1)
                else:
                    break
            else:
                raise RuntimeError("Installed OpenEnv server did not become ready")

            first = client.post("/reset", params={"seed": 42}).raise_for_status().json()
            second = client.post("/reset", params={"seed": 44}).raise_for_status().json()
            first_id = first["info"]["episode_id"]
            second_id = second["info"]["episode_id"]
            assert first_id != second_id
            action = {"action_type": "INSPECT_ROWS", "row_indices": [0]}
            result = client.post("/step", json={"episode_id": first_id, **action})
            assert result.raise_for_status().json()["observation"]["latest_result"]["success"]
            current_first = client.get("/state", params={"episode_id": first_id}).json()
            current_second = client.get("/state", params={"episode_id": second_id}).json()
            assert current_first["step_count"] == 1 and current_second["step_count"] == 0

            closed = client.post("/close", json={"episode_id": first_id}).raise_for_status().json()
            assert closed == {"status": "closed", "episode_id": first_id}
            assert client.get("/state", params={"episode_id": first_id}).status_code == 404
            assert client.post("/step", json={"episode_id": first_id, **action}).status_code == 404
            assert client.get("/state", params={"episode_id": second_id}).json() == current_second
    finally:
        server.terminate()
        try:
            server.wait(timeout=15)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        check_installed_episode_lifecycle(Path(directory))
    print("OpenEnv receiver: one episode stepped, one stayed unchanged, one closed")
