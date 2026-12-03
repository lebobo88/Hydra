"""Hydra#220: build_supervisor's checkpoint sqlite connection must be closable."""
from __future__ import annotations

import gc
import sqlite3
import warnings
from pathlib import Path

import pytest

from hydra_core.supervisor import (
    build_supervisor,
    close_supervisor,
    close_supervisors_opened_since,
    open_checkpoint_savers,
)


class _Stub:
    def dispatch(self, *a, **k):  # never invoked
        raise AssertionError("not dispatched")


_ROOT = Path(__file__).resolve().parents[1]


def _build(tmp_path):
    return build_supervisor(project_root=_ROOT, dispatcher=_Stub(),
                            checkpoint_path=tmp_path / "cp.db")


def test_close_supervisor_closes_connection_and_is_idempotent(tmp_path):
    sup = _build(tmp_path)
    conn = sup.checkpointer.conn
    conn.execute("select 1")
    close_supervisor(sup)
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("select 1")
    close_supervisor(sup)  # idempotent


def test_closed_supervisor_emits_no_resource_warning(tmp_path):
    with warnings.catch_warnings(record=True) as seen:
        warnings.simplefilter("always", ResourceWarning)
        sup = _build(tmp_path)
        close_supervisor(sup)
        del sup
        gc.collect()
    assert not [w for w in seen if issubclass(w.category, ResourceWarning)]


def test_close_opened_since_only_closes_new(tmp_path):
    old = _build(tmp_path)
    before = open_checkpoint_savers()
    new = _build(tmp_path)
    close_supervisors_opened_since(before)
    with pytest.raises(sqlite3.ProgrammingError):
        new.checkpointer.conn.execute("select 1")
    old.checkpointer.conn.execute("select 1")
    close_supervisor(old)


def test_dropped_supervisor_releases_connection_without_warning(tmp_path):
    with warnings.catch_warnings(record=True) as seen:
        warnings.simplefilter("always", ResourceWarning)
        sup = _build(tmp_path)
        del sup
        gc.collect()
    assert not [w for w in seen if issubclass(w.category, ResourceWarning)]


def test_episodic_connection_closed_after_with_block(tmp_path):
    from hydra_core.memory import _ensure_episodic

    with _ensure_episodic(tmp_path / "ep.db") as conn:
        conn.execute("select 1")
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("select 1")
