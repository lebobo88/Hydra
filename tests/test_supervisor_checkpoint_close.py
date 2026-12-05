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


# --- review follow-ups: thread ownership, registry lock, CLI-level cleanup ---

import threading  # noqa: E402

from hydra_core import cli  # noqa: E402


def _is_closed(sup) -> bool:
    try:
        sup.checkpointer.conn.execute("select 1")
    except sqlite3.ProgrammingError:
        return True
    return False


def test_cli_main_closes_saver_opened_during_verb(tmp_path, monkeypatch):
    opened = []

    def _verb(args):
        opened.append(_build(tmp_path))
        return 7

    monkeypatch.setattr(cli, "_cmd_squads", _verb)
    assert cli.main(["squads"]) == 7
    assert _is_closed(opened[0])
    assert opened[0].checkpointer not in open_checkpoint_savers()


def test_cli_main_closes_saver_and_preserves_exception_when_verb_raises(tmp_path, monkeypatch):
    opened = []

    def _verb(args):
        opened.append(_build(tmp_path))
        raise ValueError("verb boom")

    monkeypatch.setattr(cli, "_cmd_squads", _verb)
    with pytest.raises(ValueError, match="verb boom"):
        cli.main(["squads"])
    assert _is_closed(opened[0])
    assert opened[0].checkpointer not in open_checkpoint_savers()


def test_cli_main_leaves_saver_opened_before_main_open(tmp_path, monkeypatch):
    pre = _build(tmp_path)
    monkeypatch.setattr(cli, "_cmd_squads", lambda a: 0)
    assert cli.main(["squads"]) == 0
    assert not _is_closed(pre)
    assert pre.checkpointer in open_checkpoint_savers()
    close_supervisor(pre)


def test_cli_main_close_failure_does_not_replace_return(tmp_path, monkeypatch):
    import hydra_core.supervisor as sup_mod

    def _boom(before):
        raise RuntimeError("close failed")

    monkeypatch.setattr(cli, "_cmd_squads", lambda a: 5)
    monkeypatch.setattr(sup_mod, "close_supervisors_opened_since", _boom)
    with pytest.warns(RuntimeWarning, match="checkpoint close failed"):
        assert cli.main(["squads"]) == 5


def _patch_close_to_raise(monkeypatch):
    import hydra_core.supervisor as sup_mod

    def _boom(before):
        raise RuntimeError("cleanup boom")

    # main() does `from .supervisor import close_supervisors_opened_since` at call time.
    monkeypatch.setattr(sup_mod, "close_supervisors_opened_since", _boom)


def test_cli_main_warning_as_error_does_not_replace_return(monkeypatch):
    _patch_close_to_raise(monkeypatch)
    monkeypatch.setattr(cli, "_cmd_squads", lambda a: 5)
    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        assert cli.main(["squads"]) == 5


def test_cli_main_warning_as_error_does_not_replace_exception(monkeypatch):
    class _Sentinel(Exception):
        pass

    def _verb(args):
        raise _Sentinel("sentinel verb failure")

    _patch_close_to_raise(monkeypatch)
    monkeypatch.setattr(cli, "_cmd_squads", _verb)
    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        with pytest.raises(_Sentinel, match="sentinel verb failure"):
            cli.main(["squads"])


def test_close_opened_since_skips_saver_built_on_other_thread(tmp_path):
    before = open_checkpoint_savers()
    box = []
    t = threading.Thread(target=lambda: box.append(_build(tmp_path)))
    t.start()
    t.join()
    mine = _build(tmp_path)
    close_supervisors_opened_since(before)
    assert _is_closed(mine)
    assert not _is_closed(box[0])
    close_supervisor(box[0])  # explicit close is unconditional
    assert _is_closed(box[0])


def test_concurrent_register_and_snapshot_no_runtime_error(tmp_path):
    errors = []
    built = []
    stop = threading.Event()

    def _builder(i):
        try:
            for j in range(3):
                s = build_supervisor(project_root=_ROOT, dispatcher=_Stub(),
                                     checkpoint_path=tmp_path / f"cp{i}_{j}.db")
                built.append(s)
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    def _snapshotter():
        try:
            while not stop.is_set():
                before = open_checkpoint_savers()
                close_supervisors_opened_since(before)
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    snap = threading.Thread(target=_snapshotter)
    snap.start()
    workers = [threading.Thread(target=_builder, args=(i,)) for i in range(6)]
    for w in workers:
        w.start()
    for w in workers:
        w.join()
    stop.set()
    snap.join()
    for s in built:
        close_supervisor(s)
    assert not errors
