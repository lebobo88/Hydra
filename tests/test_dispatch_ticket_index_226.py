"""Hydra#226 step 1: writer side of the live ticket index
(`<project>/.hydra/_tickets/<ticket_id[:32]>.json`). Hermetic: tmp_path only."""
from __future__ import annotations

import json
import os
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from hydra_core import dispatch_seam

WF = "wf-idx"
ACTION = {"call_key": "generate-0", "agent_type": "engineer", "prompt": "p"}


def _write(root: Path, run_id: str = "run-1", wf: str = WF):
    return dispatch_seam.write_dispatch_ticket(
        root, wf, run_id, ACTION, kind="engineer", squad_slug=None,
        budget_usd=None, budget_remaining_usd=None)


def _idx(root: Path) -> Path:
    return root / ".hydra" / "_tickets"


def _entry(d: Path, name: str, expires: datetime) -> Path:
    p = d / name
    p.write_text(json.dumps({"expires_at": expires.isoformat()}), encoding="utf-8")
    return p


def _has_reason(root: Path, reason: str, wf: str = WF) -> bool:
    for tf in (root / ".hydra" / wf).glob("**/trace.jsonl"):
        for line in tf.read_text(encoding="utf-8").splitlines():
            if "ticket_write_failed" in line and f'"{reason}"' in line:
                return True
    return False


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _mk_symlink(link: Path, target: Path) -> None:
    try:
        os.symlink(target, link, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError, AttributeError):
        pytest.skip("symlinks unsupported")


def test_tickets_name_is_not_a_workflow_id():
    assert dispatch_seam.WORKFLOW_ID_RE.match("_tickets") is None


def test_index_entry_identical_to_per_workflow_ticket(tmp_path):
    path = _write(tmp_path)
    assert path is not None
    assert path.parent == tmp_path / ".hydra" / WF / "attended" / "tickets"
    tid = json.loads(path.read_text(encoding="utf-8"))["ticket_id"]
    entry = _idx(tmp_path) / f"{tid[:32]}.json"
    assert entry.is_file()
    assert entry.read_text(encoding="utf-8") == path.read_text(encoding="utf-8")
    assert [p.name for p in _idx(tmp_path).iterdir()] == [entry.name]


@pytest.mark.parametrize("raw,expected", [
    (None, 86400), ("7200", 7200), ("3600", 3600), ("2592000", 2592000),
    ("abc", 86400), ("1.5", 86400), ("", 86400), ("0", 86400), ("-5", 86400),
    ("3599", 86400), ("2592001", 86400),
])
def test_grace_setting(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv(dispatch_seam.TICKET_INDEX_GRACE_ENV, raising=False)
    else:
        monkeypatch.setenv(dispatch_seam.TICKET_INDEX_GRACE_ENV, raw)
    assert dispatch_seam.ticket_index_grace_seconds() == expected


def test_prune_deletes_only_past_grace(tmp_path, monkeypatch):
    monkeypatch.delenv(dispatch_seam.TICKET_INDEX_GRACE_ENV, raising=False)
    d = _idx(tmp_path)
    d.mkdir(parents=True)
    old = _entry(d, "old.json", _now() - timedelta(days=3))
    within = _entry(d, "within.json", _now() - timedelta(hours=2))
    live = _entry(d, "live.json", _now() + timedelta(hours=1))
    notes = d / "notes.txt"
    notes.write_text("keep", encoding="utf-8")
    outside = _entry(tmp_path, "outside.json", _now() - timedelta(days=3))
    path = _write(tmp_path)
    assert path is not None and path.exists()
    assert not old.exists()
    assert within.exists() and live.exists() and notes.exists()
    assert outside.exists()
    assert len(list(d.glob("*.json"))) == 3  # within, live, new entry


def test_prune_malformed_by_mtime(tmp_path):
    d = _idx(tmp_path)
    d.mkdir(parents=True)
    stale = d / "stale.json"
    stale.write_text("{not json", encoding="utf-8")
    t = (_now() - timedelta(days=3)).timestamp()
    os.utime(stale, (t, t))
    fresh = d / "fresh.json"
    fresh.write_text("{not json", encoding="utf-8")
    assert _write(tmp_path) is not None
    assert not stale.exists()
    assert fresh.exists()


def test_prune_does_not_follow_symlink_entry(tmp_path):
    d = _idx(tmp_path)
    d.mkdir(parents=True)
    target = _entry(tmp_path, "target.json", _now() - timedelta(days=3))
    link = d / "link.json"
    _mk_symlink(link, target)
    assert _write(tmp_path) is not None
    assert target.exists()
    assert os.path.lexists(link)


def test_prune_unlink_failure_is_fail_soft(tmp_path, monkeypatch):
    d = _idx(tmp_path)
    d.mkdir(parents=True)
    old = _entry(d, "old.json", _now() - timedelta(days=3))

    def boom(p):
        raise OSError("unlink denied")

    monkeypatch.setattr(dispatch_seam, "_index_unlink", boom)
    path = _write(tmp_path)
    assert path is not None and path.exists()
    tid = json.loads(path.read_text(encoding="utf-8"))["ticket_id"]
    assert (d / f"{tid[:32]}.json").exists()
    assert old.exists()
    assert _has_reason(tmp_path, "index_prune_failed")


def test_prune_stat_failure_is_fail_soft(tmp_path, monkeypatch):
    d = _idx(tmp_path)
    d.mkdir(parents=True)
    _entry(d, "old.json", _now() - timedelta(days=3))
    real = dispatch_seam._index_lstat
    calls = {"n": 0}

    def flaky(p):
        calls["n"] += 1
        if calls["n"] >= 2:
            raise OSError("lstat denied")
        return real(p)

    monkeypatch.setattr(dispatch_seam, "_index_lstat", flaky)
    path = _write(tmp_path)
    assert path is not None and path.exists()
    tid = json.loads(path.read_text(encoding="utf-8"))["ticket_id"]
    assert (d / f"{tid[:32]}.json").exists()
    assert _has_reason(tmp_path, "index_prune_failed")


def test_prune_scandir_failure_is_fail_soft(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise OSError("scandir denied")

    monkeypatch.setattr(dispatch_seam.os, "scandir", boom)
    path = _write(tmp_path)
    assert path is not None and path.exists()
    assert _has_reason(tmp_path, "index_prune_failed")


def test_index_write_failure_is_fail_soft(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("index write exploded")

    monkeypatch.setattr(dispatch_seam, "_publish_index_entry", boom)
    path = _write(tmp_path)
    assert path is not None and path.exists()
    assert _has_reason(tmp_path, "index_write_failed")


def test_symlinked_index_dir_is_not_followed(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = _entry(outside, "victim.json", _now() - timedelta(days=3))
    (tmp_path / ".hydra").mkdir()
    _mk_symlink(_idx(tmp_path), outside)
    path = _write(tmp_path)
    assert path is not None and path.exists()
    assert victim.exists()
    assert [p.name for p in outside.iterdir()] == ["victim.json"]
    assert _has_reason(tmp_path, "index_dir_not_regular")


@pytest.mark.skipif(os.name != "nt", reason="junctions are Windows only")
def test_junction_index_dir_is_not_followed(tmp_path):
    import _winapi

    outside = tmp_path / "outside"
    outside.mkdir()
    victim = _entry(outside, "victim.json", _now() - timedelta(days=3))
    (tmp_path / ".hydra").mkdir()
    _winapi.CreateJunction(str(outside), str(_idx(tmp_path)))
    path = _write(tmp_path)
    assert path is not None and path.exists()
    assert victim.exists()
    assert [p.name for p in outside.iterdir()] == ["victim.json"]
    assert _has_reason(tmp_path, "index_dir_not_regular")


def test_regular_file_at_index_dir_skips_index(tmp_path):
    (tmp_path / ".hydra").mkdir()
    _idx(tmp_path).write_text("x", encoding="utf-8")
    path = _write(tmp_path)
    assert path is not None and path.exists()
    assert _idx(tmp_path).read_text(encoding="utf-8") == "x"
    assert _has_reason(tmp_path, "index_dir_not_regular")


def test_parent_identity_change_stops_prune(tmp_path, monkeypatch):
    d = _idx(tmp_path)
    d.mkdir(parents=True)
    olds = [_entry(d, f"old{i}.json", _now() - timedelta(days=3)) for i in range(3)]
    real = dispatch_seam._index_lstat
    calls = {"n": 0}

    def swapped(p):
        st = real(p)
        calls["n"] += 1
        if calls["n"] >= 2:
            return types.SimpleNamespace(
                st_mode=st.st_mode, st_dev=st.st_dev, st_ino=st.st_ino + 12345,
                st_file_attributes=getattr(st, "st_file_attributes", 0))
        return st

    monkeypatch.setattr(dispatch_seam, "_index_lstat", swapped)
    path = _write(tmp_path)
    assert path is not None and path.exists()
    assert all(p.exists() for p in olds)
    assert _has_reason(tmp_path, "index_prune_failed")


# ---- check-then-use swap hardening (deterministic, via seams) ---------------

def test_entry_swapped_after_validation_is_not_read_or_deleted(tmp_path, monkeypatch):
    d = _idx(tmp_path)
    d.mkdir(parents=True)
    listed = _entry(d, "listed.json", _now() + timedelta(hours=1))  # live
    outside = _entry(tmp_path, "outside.json", _now() - timedelta(days=3))
    real_open = dispatch_seam._index_open

    def swapped(p, flags):
        if Path(p).name == "listed.json":
            return real_open(outside, flags)  # different inode, expired
        return real_open(p, flags)

    monkeypatch.setattr(dispatch_seam, "_index_open", swapped)
    path = _write(tmp_path)
    assert path is not None and path.exists()
    assert outside.exists()
    assert listed.exists()
    assert not _has_reason(tmp_path, "index_prune_failed")


def test_entry_identity_change_before_unlink_skips_only_that_entry(tmp_path, monkeypatch):
    d = _idx(tmp_path)
    d.mkdir(parents=True)
    olds = {n: _entry(d, n, _now() - timedelta(days=3))
            for n in ("old0.json", "old1.json", "old2.json")}
    target = olds["old1.json"]
    real = dispatch_seam._index_lstat

    def changed(p):
        st = real(p)
        if Path(p) == target:
            return types.SimpleNamespace(
                st_mode=st.st_mode, st_dev=st.st_dev, st_ino=st.st_ino + 777,
                st_file_attributes=getattr(st, "st_file_attributes", 0))
        return st

    monkeypatch.setattr(dispatch_seam, "_index_lstat", changed)
    path = _write(tmp_path)
    assert path is not None and path.exists()
    assert target.exists()
    assert not olds["old0.json"].exists()
    assert not olds["old2.json"].exists()


def test_parent_identity_change_before_scan_skips_scandir(tmp_path, monkeypatch):
    d = _idx(tmp_path)
    d.mkdir(parents=True)
    olds = [_entry(d, f"old{i}.json", _now() - timedelta(days=3)) for i in range(2)]
    real = dispatch_seam._index_lstat
    calls = {"n": 0}

    def swapped(p):
        st = real(p)
        calls["n"] += 1
        if calls["n"] >= 2:  # the pre-scan parent check
            return types.SimpleNamespace(
                st_mode=st.st_mode, st_dev=st.st_dev, st_ino=st.st_ino + 999,
                st_file_attributes=getattr(st, "st_file_attributes", 0))
        return st

    scans = []
    real_scandir = os.scandir

    def spy(*a, **k):
        scans.append(a)
        return real_scandir(*a, **k)

    monkeypatch.setattr(dispatch_seam, "_index_lstat", swapped)
    monkeypatch.setattr(dispatch_seam.os, "scandir", spy)
    path = _write(tmp_path)
    assert path is not None and path.exists()
    assert scans == []
    assert all(p.exists() for p in olds)
    assert _has_reason(tmp_path, "index_prune_failed")


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="no O_NOFOLLOW (Windows)")
def test_prune_opens_with_o_nofollow(tmp_path, monkeypatch):
    d = _idx(tmp_path)
    d.mkdir(parents=True)
    _entry(d, "old.json", _now() - timedelta(days=3))
    seen = []
    real_open = dispatch_seam._index_open

    def spy(p, flags):
        seen.append(flags)
        return real_open(p, flags)

    monkeypatch.setattr(dispatch_seam, "_index_open", spy)
    assert _write(tmp_path) is not None
    assert seen and all(f & os.O_NOFOLLOW for f in seen)


# --- open/read OSError means skip, never delete (mtime fallback is parse-only)


def _skip_setup(tmp_path, monkeypatch):
    d = _idx(tmp_path)
    d.mkdir(parents=True)
    grace = dispatch_seam.ticket_index_grace_seconds()
    x = _entry(d, "x.json", _now() + timedelta(hours=1))
    t = (_now() - timedelta(seconds=grace + 3600)).timestamp()
    os.utime(x, (t, t))
    y = _entry(d, "y.json", _now() - timedelta(seconds=grace + 3600))
    events: list[str] = []
    real = dispatch_seam._emit_write_failed

    def spy(project_root, workflow_id, call_key, agent_type, kind, reason):
        events.append(reason)
        real(project_root, workflow_id, call_key, agent_type, kind, reason)

    monkeypatch.setattr(dispatch_seam, "_emit_write_failed", spy)
    return x, y, events


def _assert_skipped_not_deleted(tmp_path, x, y, events):
    path = _write(tmp_path)
    assert x.exists()
    assert path is not None and path.exists()
    assert path.parent == tmp_path / ".hydra" / WF / "attended" / "tickets"
    assert not y.exists()
    assert "index_prune_failed" in events


def test_prune_open_oserror_skips_entry_and_continues(tmp_path, monkeypatch):
    x, y, events = _skip_setup(tmp_path, monkeypatch)
    orig = dispatch_seam._index_open

    def flaky(p, flags):
        if Path(p).name == "x.json":
            raise OSError("open denied")
        return orig(p, flags)

    monkeypatch.setattr(dispatch_seam, "_index_open", flaky)
    _assert_skipped_not_deleted(tmp_path, x, y, events)


def test_prune_read_oserror_skips_entry_and_continues(tmp_path, monkeypatch):
    x, y, events = _skip_setup(tmp_path, monkeypatch)
    orig_open = dispatch_seam._index_open
    orig_read = dispatch_seam._index_read
    cur: dict[str, Any] = {"fd": None, "is_x": False}

    def track(p, flags):
        fd = orig_open(p, flags)
        # fd numbers are reused after close: remember only the latest open.
        cur["fd"] = fd
        cur["is_x"] = Path(p).name == "x.json"
        return fd

    def flaky_read(fd):
        if cur["is_x"] and fd == cur["fd"]:
            raise OSError("read denied")
        return orig_read(fd)

    monkeypatch.setattr(dispatch_seam, "_index_open", track)
    monkeypatch.setattr(dispatch_seam, "_index_read", flaky_read)
    _assert_skipped_not_deleted(tmp_path, x, y, events)
