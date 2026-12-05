"""W4.1 s1: ConsultNote schema, its allow-lists and the kernel-lock state store."""
from __future__ import annotations

import json
import multiprocessing
import threading
import uuid
from pathlib import Path

import pytest
from pydantic import ValidationError

from hydra_core import consult, telemetry
from hydra_core.schemas import (
    PlanStep,
    SCHEMA_REGISTRY,
    validate_envelope,
)
from tests import _consult_store_helpers as h

_CTX = multiprocessing.get_context("spawn")


def _ref(key: str = "k") -> dict:
    return {"tier": "episodic", "key": key}


def _note(status: str = "open", **over) -> dict:
    cid = str(uuid.uuid4())
    base = {
        "type": "CONSULT_NOTE",
        "origin_squad": "hydra",
        "workflow_id": cid,
        "consult_id": cid,
        "squad": "legal-compliance",
        "head": "papinian",
        "agent_type": "hydra:papinian",
        "status": status,
        "question_sha256": "a" * 64,
    }
    base.update(over)
    return base


# ---------- A: schema + allow-lists ----------

_ESC = {"escalation_trigger": "write_attempt", "escalation_reason": "tried to write"}


@pytest.mark.parametrize(
    "note,ok",
    [
        (_note("open"), True),
        (_note("closed", answer_ref=_ref()), True),
        (_note("escalated", **_ESC), True),
        (_note("escalated", answer_ref=_ref(), **_ESC), True),
        (_note("open", answer_ref=_ref()), False),
        (_note("open", escalation_trigger="write_attempt"), False),
        (_note("closed"), False),
        (_note("closed", answer_ref=_ref(), escalation_trigger="write_attempt"), False),
        (_note("closed", answer_ref=_ref(), escalation_reason="why"), False),
        (_note("escalated", escalation_reason="why"), False),
        (_note("escalated", escalation_trigger="venom_tool"), False),
        (_note("escalated"), False),
    ],
    ids=[
        "open-ok", "closed-ok", "escalated-ok", "escalated-with-answer-ok",
        "open-with-answer", "open-with-trigger", "closed-no-answer",
        "closed-with-trigger", "closed-with-reason", "escalated-no-trigger",
        "escalated-no-reason", "escalated-bare",
    ],
)
def test_consult_note_shapes(note: dict, ok: bool) -> None:
    if ok:
        assert validate_envelope(note).type == "CONSULT_NOTE"
    else:
        with pytest.raises(ValidationError):
            validate_envelope(note)


def test_consult_note_dump_omits_absent_optionals() -> None:
    dumped = validate_envelope(_note("open")).model_dump(mode="json", exclude_none=True)
    for key in ("answer_ref", "escalation_trigger", "escalation_reason"):
        assert key not in dumped
    assert dumped["status"] == "open"


def test_planstep_rejects_consult_note() -> None:
    with pytest.raises(ValidationError):
        PlanStep(
            step_id="consult-step", target_squad="engineering",
            envelope_type="CONSULT_NOTE", description="nope",
        )


def test_consult_note_allow_lists() -> None:
    from hydra_core.eights.classifier import _TYPE_DEFAULTS
    from hydra_core.judge.router import _BASE_TIER_BY_TYPE
    from hydra_core.schemas import ConsultNote, HydraEnvelope
    from hydra_core.squad_node import _DELEGATION_EMIT_TYPES, _ENVELOPE_TYPE_TO_KIND
    from hydra_core.supervisor import _FORWARD_TARGET_BY_TYPE
    from mcp_servers.hydra_control.server import (
        _ENVELOPE_EXTRA_FIELDS,
        _RESERVED_ENVELOPE_KEYS,
    )

    assert SCHEMA_REGISTRY["CONSULT_NOTE"] is ConsultNote
    non_base = (
        set(ConsultNote.model_fields) - set(HydraEnvelope.model_fields)
    ) - _RESERVED_ENVELOPE_KEYS
    assert _ENVELOPE_EXTRA_FIELDS["CONSULT_NOTE"] == frozenset(non_base)
    assert _TYPE_DEFAULTS["CONSULT_NOTE"] == ("li",)
    assert _BASE_TIER_BY_TYPE["CONSULT_NOTE"] == "same_vendor"
    assert "CONSULT_NOTE" not in _FORWARD_TARGET_BY_TYPE
    assert "CONSULT_NOTE" not in _DELEGATION_EMIT_TYPES
    assert "CONSULT_NOTE" not in _ENVELOPE_TYPE_TO_KIND


def test_consult_note_in_judge_policy_yaml() -> None:
    import yaml
    p = Path(__file__).resolve().parent.parent / "hydra_core" / "judge" / "policy.yaml"
    data = yaml.safe_load(p.read_text(encoding="utf-8"))
    assert data["default_tier_by_envelope"]["CONSULT_NOTE"] == "same_vendor"


# ---------- B: lock ----------

def test_lock_cross_process_timeout_then_acquire(tmp_path: Path) -> None:
    held, release = _CTX.Event(), _CTX.Event()
    p = _CTX.Process(target=h.hold_lock, args=(str(tmp_path), held, release))
    p.start()
    try:
        assert held.wait(30)
        with pytest.raises(TimeoutError):
            with consult._state_lock(tmp_path, timeout_s=0.3):
                pass
        release.set()
        p.join(30)
        with consult._state_lock(tmp_path, timeout_s=5.0):
            pass
    finally:
        release.set()
        if p.is_alive():
            p.terminate()
        p.join(10)


def test_lock_killed_holder_released(tmp_path: Path) -> None:
    held = _CTX.Event()
    p = _CTX.Process(target=h.hold_lock_until_killed, args=(str(tmp_path), held))
    p.start()
    try:
        assert held.wait(30)
        p.terminate()
        p.join(30)
        with consult._state_lock(tmp_path, timeout_s=1.0):
            pass
    finally:
        if p.is_alive():
            p.terminate()
        p.join(10)


def test_lock_non_contention_oserror_propagates_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno
    import time

    def _bad_fd(fd):
        raise OSError(errno.EBADF, "bad file descriptor")

    monkeypatch.setattr(consult, "_os_lock", _bad_fd)
    t0 = time.monotonic()
    with pytest.raises(OSError) as ei:
        with consult._state_lock(tmp_path, timeout_s=10.0):
            pass
    assert ei.value.errno == errno.EBADF
    assert not isinstance(ei.value, TimeoutError)
    assert time.monotonic() - t0 < 2.0


def test_lock_file_never_deleted(tmp_path: Path) -> None:
    lock = tmp_path / "state.lock"
    with consult._state_lock(tmp_path):
        pass
    assert lock.exists()
    consult._transact(tmp_path, h.charge_mutate("k", 1.0), timeout_s=2.0)
    assert lock.exists()


def test_transact_failure_commits_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    consult._transact(tmp_path, h.charge_mutate("seed", 1.0), timeout_s=2.0)
    state_file = tmp_path / "state.json"
    before = state_file.read_bytes()

    def _boom(state):
        raise RuntimeError("mutate failed")

    with pytest.raises(RuntimeError):
        consult._transact(tmp_path, _boom, timeout_s=2.0)
    assert state_file.read_bytes() == before

    def _commit_boom(d, new_state):
        raise OSError("commit failed")

    monkeypatch.setattr(consult, "_commit_state", _commit_boom)
    with pytest.raises(OSError):
        consult._transact(tmp_path, h.charge_mutate("other", 2.0), timeout_s=2.0)
    monkeypatch.undo()
    assert state_file.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["state.json", "state.lock"]
    with consult._state_lock(tmp_path, timeout_s=0.3):
        pass


def test_commit_failure_unlinks_temp_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def _bad_replace(src, dst):
        raise OSError("replace failed")

    monkeypatch.setattr(consult.os, "replace", _bad_replace)
    with pytest.raises(OSError):
        consult._transact(tmp_path, h.charge_mutate("k", 1.0), timeout_s=2.0)
    monkeypatch.undo()
    assert not (tmp_path / "state.json").exists()
    assert [p.name for p in tmp_path.iterdir()] == ["state.lock"]


def test_read_state_default_when_absent(tmp_path: Path) -> None:
    s = consult._read_state(tmp_path)
    assert s == {
        "version": 1, "entries": {}, "spent_usd": 0.0,
        "charged_keys": [], "close_results": {},
    }


# ---------- B: concurrency ----------

def test_concurrent_charge_two_threads_once(tmp_path: Path) -> None:
    errors: list[BaseException] = []
    start = threading.Barrier(2)

    def _go() -> None:
        try:
            start.wait()
            consult._transact(tmp_path, h.charge_mutate("same", 2.5), timeout_s=10.0)
        except BaseException as e:  # pragma: no cover - surfaced below
            errors.append(e)

    ts = [threading.Thread(target=_go) for _ in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(30)
    assert not errors
    state = consult._read_state(tmp_path)
    assert state["spent_usd"] == 2.5
    assert state["charged_keys"] == ["same"]


def test_concurrent_charge_two_processes_once(tmp_path: Path) -> None:
    ps = [_CTX.Process(target=h.charge, args=(str(tmp_path), "same", 2.5)) for _ in range(2)]
    for p in ps:
        p.start()
    for p in ps:
        p.join(60)
    assert [p.exitcode for p in ps] == [0, 0]
    state = consult._read_state(tmp_path)
    assert state["spent_usd"] == 2.5
    assert state["charged_keys"] == ["same"]


def test_concurrent_distinct_charges_two_processes_no_lost_update(tmp_path: Path) -> None:
    barrier = _CTX.Barrier(2, timeout=1.5)
    ps = [
        _CTX.Process(target=h.charge, args=(str(tmp_path), "a", 1.0, barrier)),
        _CTX.Process(target=h.charge, args=(str(tmp_path), "b", 2.0, barrier)),
    ]
    for p in ps:
        p.start()
    for p in ps:
        p.join(60)
    assert [p.exitcode for p in ps] == [0, 0]
    state = consult._read_state(tmp_path)
    assert state["spent_usd"] == 3.0
    assert sorted(state["charged_keys"]) == ["a", "b"]


# ---------- B5 / B6 ----------

def test_trace_helper_path_and_dedup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "deep" / "dir" / "trace.jsonl"
    calls: list[tuple] = []
    real = telemetry._trace_has_event

    def _spy(p, event_id):
        calls.append((p, event_id))
        return real(p, event_id)

    monkeypatch.setattr(telemetry, "_trace_has_event", _spy)
    assert telemetry.append_trace_line_once(path, "evt-1", {"kind": "consult_close"}) is True
    assert telemetry.append_trace_line_once(path, "evt-1", {"kind": "consult_close"}) is False
    assert calls and all(c[1] == "evt-1" for c in calls)
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec["event_id"] == "evt-1" and rec["kind"] == "consult_close"
    assert telemetry.append_trace_line_once(path, "evt-2", {"kind": "x"}) is True
    assert len(path.read_text(encoding="utf-8").splitlines()) == 2


def test_with_lock_excludes_transact(tmp_path: Path) -> None:
    consult._transact(tmp_path, h.charge_mutate("seed", 1.0), timeout_s=2.0)
    state_file = tmp_path / "state.json"
    before = state_file.read_bytes()
    held, release = threading.Event(), threading.Event()

    def _holder() -> None:
        with consult._with_lock(tmp_path):
            held.set()
            release.wait(30)

    t = threading.Thread(target=_holder)
    t.start()
    try:
        assert held.wait(10)
        with pytest.raises(TimeoutError):
            consult._transact(tmp_path, h.charge_mutate("x", 5.0), timeout_s=0.3)
        assert state_file.read_bytes() == before
    finally:
        release.set()
        t.join(10)
    consult._transact(tmp_path, h.charge_mutate("x", 5.0), timeout_s=2.0)
    assert consult._read_state(tmp_path)["spent_usd"] == 6.0


def test_with_lock_not_reentrant(tmp_path: Path) -> None:
    with consult._with_lock(tmp_path):
        with pytest.raises(TimeoutError):
            with consult._with_lock(tmp_path, timeout_s=0.3):
                pass
