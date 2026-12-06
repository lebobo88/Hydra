"""Spawn-child entry points for tests/test_consult.py (module-level for 'spawn')."""
from __future__ import annotations

import threading
from multiprocessing.synchronize import Barrier as _Barrier  # noqa: F401
from pathlib import Path
from threading import BrokenBarrierError
from typing import Any

from hydra_core import consult, telemetry


def trace_child(cdir: str, cid: str, event_id: str, barrier: Any, start: Any,
                queue: Any) -> None:
    real = telemetry._trace_has_event

    def waiting(path: Path, ev: str) -> bool:
        found = real(path, ev)
        try:
            barrier.wait()
        except (BrokenBarrierError, threading.BrokenBarrierError):
            pass
        return found

    telemetry._trace_has_event = waiting
    from hydra_core import strict_json
    strict_json.dumps_tool_response_safe({"w": 1}, label="warm")  # warm lazy imports
    (Path(cdir) / cid).mkdir(parents=True, exist_ok=True)
    start.wait()  # both children finished importing before either appends
    queue.put(consult._append_trace_once(Path(cdir), cid, event_id, {"event": "x"}))


def close_child(root: str, cid: str, answer: str, cost: float, queue: Any) -> None:
    first = consult.close_consult(Path(root), cid, answer, cost)
    again = consult.close_consult(Path(root), cid, answer, cost)
    queue.put((first, again))
