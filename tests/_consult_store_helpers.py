"""Spawn-child entry points for tests/test_consult_store.py.

Module-level so ``multiprocessing.get_context('spawn')`` can import them; the
leading underscore keeps this file out of pytest collection.
"""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Optional

from hydra_core import consult


def charge_mutate(key: str, amount: float):
    """Pure charge: add ``amount`` and record ``key`` unless already charged."""
    def _mutate(state: dict[str, Any]):
        if key in state["charged_keys"]:
            return None, False
        new = dict(state)
        new["spent_usd"] = float(state["spent_usd"]) + amount
        new["charged_keys"] = list(state["charged_keys"]) + [key]
        return new, True
    return _mutate


def hold_lock(consults_dir: str, held, release) -> None:
    """Hold the lock, signal ``held``, release once ``release`` is set."""
    with consult._state_lock(Path(consults_dir)):
        held.set()
        release.wait(timeout=30)


def hold_lock_until_killed(consults_dir: str, held) -> None:
    with consult._state_lock(Path(consults_dir)):
        held.set()
        threading.Event().wait(60)


def charge(consults_dir: str, key: str, amount: float, barrier: Optional[Any] = None) -> None:
    """Charge ``key``; with ``barrier``, force a read-read interleaving attempt."""
    if barrier is not None:
        orig = consult._read_state

        def _wrapped(d):
            state = orig(d)
            try:
                barrier.wait()
            except threading.BrokenBarrierError:
                pass
            return state

        consult._read_state = _wrapped
    consult._transact(Path(consults_dir), charge_mutate(key, amount), timeout_s=15.0)
