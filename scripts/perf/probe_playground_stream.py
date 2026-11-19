"""Time Playground NDJSON events over a real localhost TCP connection.

Run with the Playground extra installed: python scripts/perf/probe_playground_stream.py
Use --embedded for the bundled ten-row hospital fixture without a dataset download.

HTTPX's ASGI transport buffers the response, so this starts Uvicorn on an
ephemeral port. Five warm measurements report arrival times. A separate request
holds repair until the client receives the completed constraint-review event.
"""

from __future__ import annotations

import argparse
import json
import math
import socket
import statistics
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, NamedTuple
from unittest.mock import patch

import httpx
import uvicorn

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import playground.api.app as playground_app  # noqa: E402
from dataforge.datasets.real_world import load_real_world_dataset  # noqa: E402

RUNS = 5


class Arrival(NamedTuple):
    sequence: int
    stage_id: str
    status: str
    elapsed_ms: float


@contextmanager
def _serve() -> Iterator[str]:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        config = uvicorn.Config(playground_app.app, log_level="warning", access_log=False)
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10.0
            while not server.started:
                if not thread.is_alive() or time.monotonic() >= deadline:
                    raise RuntimeError("Uvicorn did not start")
                time.sleep(0.01)
            yield f"http://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            thread.join(timeout=10.0)
            if thread.is_alive():
                raise RuntimeError("Uvicorn did not shut down")


def _read_stream(
    client: httpx.Client,
    csv_bytes: bytes,
    on_arrival: Callable[[Arrival], None] | None = None,
) -> list[Arrival]:
    arrivals: list[Arrival] = []
    started = time.perf_counter()
    with client.stream(
        "POST", "/api/analyze/stream", files={"file": ("hospital.csv", csv_bytes, "text/csv")}
    ) as response:
        response.raise_for_status()
        if not response.headers.get("content-type", "").startswith("application/x-ndjson"):
            raise RuntimeError("Playground did not return an NDJSON stream")
        for line in response.iter_lines():
            if not line:
                continue
            elapsed_ms = (time.perf_counter() - started) * 1_000
            event = playground_app.WorkflowEvent.model_validate_json(line)
            if event.sequence != len(arrivals):
                raise RuntimeError(f"Unexpected event sequence {event.sequence}: {event.problem}")
            arrival = Arrival(event.sequence, event.stage_id, event.status, elapsed_ms)
            arrivals.append(arrival)
            if on_arrival is not None:
                on_arrival(arrival)
    if not arrivals or arrivals[-1][1:3] != ("receipt", "completed"):
        raise RuntimeError("Stream ended without a completed receipt")
    return arrivals


def _verify_progressive_delivery(client: httpx.Client, csv_bytes: bytes) -> dict[str, float]:
    entered = threading.Event()
    release = threading.Event()
    complete_analysis = playground_app._complete_analysis_from_constraints
    review_ms: float | None = None

    def hold_repair(**kwargs: Any) -> playground_app.AnalyzeResponse:
        entered.set()
        if not release.wait(timeout=5.0):
            raise RuntimeError("Client did not receive constraint review while repair was held")
        return complete_analysis(**kwargs)

    def release_repair(arrival: Arrival) -> None:
        nonlocal review_ms
        if (arrival.stage_id, arrival.status) == ("constraint_review", "completed"):
            if not entered.wait(timeout=5.0):
                raise RuntimeError("Repair stage did not start")
            review_ms = arrival.elapsed_ms
            release.set()

    with patch.object(playground_app, "_complete_analysis_from_constraints", hold_repair):
        try:
            arrivals = _read_stream(client, csv_bytes, release_repair)
        finally:
            release.set()

    if review_ms is None:
        raise RuntimeError("Stream did not deliver a completed constraint-review event")
    return {
        "constraint_review_ms": round(review_ms, 2),
        "receipt_ms": round(arrivals[-1].elapsed_ms, 2),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--embedded", action="store_true", help="Upload the bundled ten-row hospital fixture."
    )
    args = parser.parse_args()
    if args.embedded:
        dataset = "hospital_embedded"
        fixture = PROJECT_ROOT / "dataforge" / "datasets" / "embedded" / "hospital" / "dirty.csv"
        csv_bytes = fixture.read_bytes()
    else:
        dataset = "hospital"
        hospital = load_real_world_dataset(dataset)
        csv_bytes = hospital.dirty_df.to_csv(index=False, lineterminator="\n").encode("utf-8")
    with (
        _serve() as base_url,
        httpx.Client(base_url=base_url, trust_env=False, timeout=30) as client,
    ):
        _read_stream(client, csv_bytes)
        samples = [_read_stream(client, csv_bytes) for _ in range(RUNS)]
        control = _verify_progressive_delivery(client, csv_bytes)

    stats = []
    for arrivals in zip(*samples, strict=True):
        sequence, stage_id, status, _ = arrivals[0]
        if any(arrival[:3] != (sequence, stage_id, status) for arrival in arrivals):
            raise RuntimeError(f"Event {sequence} differed across runs")
        elapsed = sorted(arrival.elapsed_ms for arrival in arrivals)
        stats.append(
            {
                "sequence": sequence,
                "stage_id": stage_id,
                "status": status,
                "samples_ms": [round(arrival.elapsed_ms, 2) for arrival in arrivals],
                "p50_ms": round(statistics.median(elapsed), 2),
                "p95_ms": round(elapsed[math.ceil(0.95 * len(elapsed)) - 1], 2),
                "spread_ms": round(elapsed[-1] - elapsed[0], 2),
            }
        )
    report = {"dataset": dataset, "events": stats, "repair_held_until_review": control}
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
