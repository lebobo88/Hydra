"""W4.1 s3: consult lifecycle (open / close / list)."""
from __future__ import annotations

import hashlib
import json
import multiprocessing
import threading
import uuid
from pathlib import Path

import pytest

from hydra_core import consult, head_registry, schemas, venom
from hydra_core.head_registry import HeadResolution
from tests import _consult_helpers as h

_CTX = multiprocessing.get_context("spawn")
SQUAD = "legal-compliance"
SECRET = "jane.doe@example.com"


def _res(agent: str = "hydra:papinian") -> HeadResolution:
    return HeadResolution(squad=SQUAD, head="papinian", plugin="hydra",
                          agent_name=agent.split(":")[-1], qualified_name=agent,
                          agent_path=None, rule="slug")


@pytest.fixture
def agent(monkeypatch):
    box = {"v": "hydra:papinian"}
    monkeypatch.setattr(head_registry, "resolve_head",
                        lambda s, hd, **kw: _res(box["v"]))
    return box


@pytest.fixture
def root(tmp_path, agent):
    return tmp_path


def _cd(root: Path) -> Path:
    return root / ".hydra" / "consults"


def _state(root: Path) -> dict:
    return json.loads((_cd(root) / "state.json").read_text(encoding="utf-8"))


def _trace(root: Path, cid: str) -> list[dict]:
    p = _cd(root) / cid / "trace.jsonl"
    if not p.exists():
        return []
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x]


def _events(root: Path, cid: str, prefix: str) -> list[dict]:
    return [r for r in _trace(root, cid) if r["event_id"].startswith(prefix)]


def _open(root, q="what is the rule?", **kw):
    r = consult.open_consult(root, SQUAD, "papinian", q, **kw)
    assert r["ok"], r
    return r


def _spent(root) -> float:
    p = _cd(root) / "state.json"
    return _state(root)["spent_usd"] if p.exists() else 0.0


# ---------- file helpers ----------

def test_write_overwrite_identical(tmp_path):
    p = tmp_path / "a.md"
    consult._write_overwrite_identical(p, b"one")
    m = p.stat().st_mtime_ns
    consult._write_overwrite_identical(p, b"one")
    assert p.stat().st_mtime_ns == m
    with pytest.raises(FileExistsError):
        consult._write_overwrite_identical(p, b"two")
    assert p.read_bytes() == b"one"


def test_write_overwrite_identical_no_link_support_creates_nothing(tmp_path, monkeypatch):
    import errno
    import os

    def _no_link(src, dst, *a, **k):
        raise OSError(errno.EPERM, "no hard links")

    monkeypatch.setattr(os, "link", _no_link)
    p = tmp_path / "d" / "a.md"
    raised = None
    try:
        consult._write_overwrite_identical(p, b"data")
    except OSError as exc:
        raised = exc
    assert not p.exists(), "destination must never be created"
    assert raised is not None, "OSError expected when hard links unsupported"
    assert raised.errno == errno.EPERM
    assert str(p) in str(raised)
    assert list(p.parent.iterdir()) == []


def test_write_overwrite_identical_publish_failure_leaves_nothing(tmp_path, monkeypatch):
    import errno
    import os

    real_link = os.link

    def _boom(src, dst, *a, **k):
        raise OSError(errno.EIO, "io error")

    p = tmp_path / "d" / "a.md"
    monkeypatch.setattr(os, "link", _boom)
    with pytest.raises(OSError):
        consult._write_overwrite_identical(p, b"data")
    assert not p.exists()
    assert list(p.parent.iterdir()) == []
    monkeypatch.setattr(os, "link", real_link)
    consult._write_overwrite_identical(p, b"data")
    assert p.read_bytes() == b"data"


# ---------- open ----------

@pytest.mark.parametrize("squad", ["healthcare", "planning", "nope"])
def test_open_refuses_stub_and_planning(root, squad):
    before = _spent(root)
    r = consult.open_consult(root, squad, "x", "q")
    assert r["ok"] is False and r["error"]
    assert not (_cd(root) / "state.json").exists() or not _state(root)["entries"]
    assert _spent(root) == before


def test_open_redacts_and_appends_scope_directive(root):
    r = _open(root, f"mail {SECRET} please")
    assert SECRET not in r["prompt"]
    q = (_cd(root) / r["consult_id"] / "question.md").read_text(encoding="utf-8")
    assert SECRET not in q
    from hydra_core import dispatch_seam
    from hydra_core.squad_loader import discover_squads
    pack = discover_squads(Path(consult.__file__).resolve().parents[1])[SQUAD]
    action, _ = dispatch_seam.prepare_host_action({"prompt": q}, kind="squad", pack=pack)
    assert r["prompt"] == action["prompt"] and len(r["prompt"]) > len(q)


def test_open_success_shape(root):
    r = _open(root)
    assert set(r) == {"ok", "escalate", "consult_id", "agent_type", "prompt", "ticket"}
    assert r["ok"] is True and r["escalate"] is False


@pytest.mark.parametrize("a", ["hydra:engineer", "hydra:judge-spec"])
def test_open_escalation_shape(root, agent, a):
    agent["v"] = a
    r = _open(root)
    assert set(r) == {"ok", "escalate", "consult_id", "escalation"}
    assert r["escalate"] is True
    assert r["escalation"]["trigger"] == "engineer_or_judge_agent"
    e = _state(root)["entries"][r["consult_id"]]
    assert e["status"] == "escalated" and e["cost_usd"] == 0
    assert _state(root)["spent_usd"] == 0
    assert not (_cd(root) / r["consult_id"] / "ticket.json").exists()


def test_open_escalation_shape_judge_agent(root, agent):
    agent["v"] = "hydra:judge-spec"
    r = _open(root)
    assert set(r) == {"ok", "escalate", "consult_id", "escalation"}
    assert r["escalation"]["trigger"] == "engineer_or_judge_agent"


def _record_validate(monkeypatch):
    calls = []
    real = schemas.validate_envelope

    def rec(obj):
        calls.append(obj)
        return real(obj)
    monkeypatch.setattr(consult.schemas, "validate_envelope", rec)
    return calls


def test_note_validated_at_open_and_close(root, monkeypatch):
    calls = _record_validate(monkeypatch)
    r = _open(root)
    assert [c["status"] for c in calls if c["type"] == "CONSULT_NOTE"] == ["open"]
    consult.close_consult(root, r["consult_id"], "ans", 0.1)
    assert [c["status"] for c in calls] == ["open", "closed"]


def test_note_validated_escalated_at_open(root, agent, monkeypatch):
    calls = _record_validate(monkeypatch)
    agent["v"] = "hydra:engineer"
    _open(root)
    assert len(calls) == 1 and calls[0]["status"] == "escalated"
    assert "answer_ref" not in calls[0]


def test_note_validated_escalated_at_close(root, monkeypatch):
    calls = _record_validate(monkeypatch)
    r = _open(root)
    consult.close_consult(root, r["consult_id"], "a", 0.1, tools_used=["Write"])
    assert len(calls) == 2 and calls[1]["status"] == "escalated"
    assert calls[1]["answer_ref"] and calls[1]["escalation_trigger"]


def _boom(*a, **k):
    raise RuntimeError("boom")


def test_close_validation_failure_commits_nothing(root, monkeypatch):
    r = _open(root)
    raw = (_cd(root) / "state.json").read_bytes()
    monkeypatch.setattr(consult.schemas, "validate_envelope", _boom)
    with pytest.raises(RuntimeError):
        consult.close_consult(root, r["consult_id"], "a", 0.1)
    assert (_cd(root) / "state.json").read_bytes() == raw
    assert not _events(root, r["consult_id"], "consult.closed")
    assert not _events(root, r["consult_id"], "consult.escalated")


def test_open_validation_failure_commits_nothing(root, monkeypatch):
    monkeypatch.setattr(consult.schemas, "validate_envelope", _boom)
    with pytest.raises(RuntimeError):
        consult.open_consult(root, SQUAD, "papinian", "q")
    assert not (_cd(root) / "state.json").exists() or not _state(root)["entries"]
    assert not list(_cd(root).glob("*/trace.jsonl"))


# ---------- close ----------

def test_close_answer_content_addressed(root):
    r = _open(root)
    cid = r["consult_id"]
    c = consult.close_consult(root, cid, f"see {SECRET}", 0.1)
    f = _cd(root) / cid / f"answer-{c['answer_ref']['key'].rsplit(':', 1)[1]}.md"
    data = f.read_bytes()
    assert SECRET.encode() not in data
    sha = hashlib.sha256(data).hexdigest()[:16]
    assert f.name == f"answer-{sha}.md"
    assert c["answer_ref"]["key"] == f"consult:{cid}:answer:{sha}"
    assert _state(root)["close_results"][cid]["answer_ref"] == c["answer_ref"]


def test_close_conflicting_answer_retry_keeps_original(root):
    cid = _open(root)["consult_id"]
    a = consult.close_consult(root, cid, "A", 0.1)
    f = next((_cd(root) / cid).glob("answer-*.md"))
    b, m = f.read_bytes(), f.stat().st_mtime_ns
    assert consult.close_consult(root, cid, "B", 0.1) == a
    assert f.read_bytes() == b and f.stat().st_mtime_ns == m
    assert len(list((_cd(root) / cid).glob("answer-*.md"))) == 1
    assert _state(root)["spent_usd"] == pytest.approx(0.1)


def _two_threads(fn_a, fn_b):
    bar = threading.Barrier(2)
    out = [None, None]

    def run(i, fn):
        bar.wait()
        out[i] = fn()
    ts = [threading.Thread(target=run, args=(0, fn_a)),
          threading.Thread(target=run, args=(1, fn_b))]
    [t.start() for t in ts]
    [t.join() for t in ts]
    return out


def test_concurrent_close_different_answers_one_committed(root):
    cid = _open(root)["consult_id"]
    a, b = _two_threads(lambda: consult.close_consult(root, cid, "A", 0.1),
                        lambda: consult.close_consult(root, cid, "B", 0.1))
    assert a == b
    ref = _state(root)["close_results"][cid]["answer_ref"]
    sha = ref["key"].rsplit(":", 1)[1]
    f = _cd(root) / cid / f"answer-{sha}.md"
    assert hashlib.sha256(f.read_bytes()).hexdigest()[:16] == sha
    raw = (_cd(root) / "state.json").read_text(encoding="utf-8")
    for other in (_cd(root) / cid).glob("answer-*.md"):
        if other != f:
            assert other.name[len("answer-"):-3] not in raw
    assert _state(root)["spent_usd"] == pytest.approx(0.1)


def test_double_close_charges_once(root):
    cid = _open(root)["consult_id"]
    a = consult.close_consult(root, cid, "A", 0.2)
    b = consult.close_consult(root, cid, "A", 0.2)
    assert a == b
    s = _state(root)
    assert s["spent_usd"] == pytest.approx(0.2)
    assert s["charged_keys"].count(f"consult-charge:{cid}") == 1


def test_concurrent_close_charges_once(root):
    cid = _open(root)["consult_id"]
    a, b = _two_threads(lambda: consult.close_consult(root, cid, "A", 0.2),
                        lambda: consult.close_consult(root, cid, "A", 0.2))
    assert a == b and _state(root)["spent_usd"] == pytest.approx(0.2)


def test_close_escalated_at_open_charges_nothing(root, agent):
    agent["v"] = "hydra:engineer"
    cid = _open(root)["consult_id"]
    r = consult.close_consult(root, cid, "A", 0.2)
    assert r["ok"] is False and r["error"] == "escalated_at_open" and r["escalation"]
    s = _state(root)
    assert s["spent_usd"] == 0 and s["charged_keys"] == []
    assert not list((_cd(root) / cid).glob("answer-*.md"))


def test_close_escalated_at_open_converges_opened_trace(root, agent, monkeypatch):
    agent["v"] = "hydra:engineer"
    real = consult._append_trace_once
    n = {"c": 0}

    def flaky(*a, **k):
        n["c"] += 1
        if n["c"] == 1:
            raise OSError("trace")
        return real(*a, **k)
    monkeypatch.setattr(consult, "_append_trace_once", flaky)
    with pytest.raises(OSError):
        consult.open_consult(root, SQUAD, "papinian", "q")
    (cid,) = _state(root)["entries"]
    assert not _events(root, cid, "consult.opened")
    r = consult.close_consult(root, cid, "A", 0.2)
    assert r["error"] == "escalated_at_open"
    assert len(_events(root, cid, "consult.opened")) == 1
    s = _state(root)
    assert s["spent_usd"] == 0 and s["charged_keys"] == []
    assert not list((_cd(root) / cid).glob("answer-*.md"))


def test_write_overwrite_identical_race_one_winner(tmp_path, monkeypatch):
    p = tmp_path / "d" / "a.md"
    bar = threading.Barrier(2)
    gate = threading.Barrier(2, timeout=5)
    real_fsync = consult.os.fsync

    def gated(fd):
        real_fsync(fd)
        try:
            gate.wait()  # both writers hold a finished tmp file before publishing
        except threading.BrokenBarrierError:
            pass
    monkeypatch.setattr(consult.os, "fsync", gated)
    out: list = [None, None]

    def run(i, data):
        bar.wait()
        try:
            consult._write_overwrite_identical(p, data)
            out[i] = "ok"
        except FileExistsError:
            out[i] = "exists"
        except Exception as exc:  # a non-create-only publish surfaces here
            out[i] = type(exc).__name__
    ts = [threading.Thread(target=run, args=(0, b"AAAA" * 1000)),
          threading.Thread(target=run, args=(1, b"BBBB" * 1000))]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sorted(out) == ["exists", "ok"]
    winner = b"AAAA" * 1000 if out[0] == "ok" else b"BBBB" * 1000
    assert p.read_bytes() == winner
    assert [x.name for x in p.parent.iterdir()] == ["a.md"]


def test_close_crash_before_commit_then_retry_charges_once(root, monkeypatch):
    cid = _open(root)["consult_id"]
    real = consult._commit_state
    n = {"c": 0}

    def flaky(d, s):
        n["c"] += 1
        if n["c"] == 1:
            raise OSError("crash")
        real(d, s)
    monkeypatch.setattr(consult, "_commit_state", flaky)
    with pytest.raises(OSError):
        consult.close_consult(root, cid, "A", 0.2)
    assert _state(root)["spent_usd"] == 0
    assert not _events(root, cid, "consult.closed")
    f = next((_cd(root) / cid).glob("answer-*.md"))
    b = f.read_bytes()
    consult.close_consult(root, cid, "A", 0.2)
    assert _state(root)["spent_usd"] == pytest.approx(0.2)
    assert f.read_bytes() == b
    assert len(_events(root, cid, "consult.closed")) == 1


def test_trace_failure_after_commit_retry_appends_once(root, monkeypatch):
    cid = _open(root)["consult_id"]
    real = consult._append_trace_once
    n = {"c": 0}

    def flaky(*a, **k):
        n["c"] += 1
        if n["c"] == 2:  # opened (1) converges first, closed (2) fails
            raise OSError("trace")
        return real(*a, **k)
    monkeypatch.setattr(consult, "_append_trace_once", flaky)
    with pytest.raises(OSError):
        consult.close_consult(root, cid, "A", 0.2)
    assert _state(root)["spent_usd"] == pytest.approx(0.2)
    r = consult.close_consult(root, cid, "A", 0.2)
    assert r["ok"] and _state(root)["spent_usd"] == pytest.approx(0.2)
    assert len(_events(root, cid, "consult.closed")) == 1


def test_trace_append_under_lock_two_processes(tmp_path):
    cd = tmp_path / "consults"
    cd.mkdir()
    cid = str(uuid.uuid4())
    bar = _CTX.Barrier(2, timeout=1.5)
    start = _CTX.Barrier(2, timeout=120)
    q = _CTX.Queue()
    ps = [_CTX.Process(target=h.trace_child, args=(str(cd), cid, "ev:1", bar, start, q))
          for _ in range(2)]
    [p.start() for p in ps]
    [p.join(60) for p in ps]
    assert all(p.exitcode == 0 for p in ps)
    appended = [q.get(timeout=30) for _ in ps]
    assert sorted(appended) == [False, True]
    lines = (cd / cid / "trace.jsonl").read_text(encoding="utf-8").splitlines()
    assert len([x for x in lines if json.loads(x)["event_id"] == "ev:1"]) == 1


def test_close_replay_threads_and_processes_one_closed_line(root):
    cid = _open(root)["consult_id"]
    q = _CTX.Queue()
    ps = [_CTX.Process(target=h.close_child, args=(str(root), cid, "A", 0.1, q))
          for _ in range(2)]
    [p.start() for p in ps]
    res: list = []

    def th():
        a = consult.close_consult(root, cid, "A", 0.1)
        res.extend([a, consult.close_consult(root, cid, "A", 0.1)])
    ts = [threading.Thread(target=th) for _ in range(2)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    for _ in ps:
        res.extend(q.get(timeout=120))
    [p.join(60) for p in ps]
    assert all(p.exitcode == 0 for p in ps)
    assert all(r == res[0] for r in res) and len(res) == 8
    assert len(_events(root, cid, "consult.closed")) == 1
    assert len(_events(root, cid, "consult.opened")) == 1
    assert _state(root)["spent_usd"] == pytest.approx(0.1)


def test_trace_lock_and_single_append_site():
    src = Path(consult.__file__).read_text(encoding="utf-8")
    assert src.count("append_trace_line_once") == 1
    fn = src.split("def _append_trace_once", 1)[1].split("\ndef ", 1)[0]
    assert "_with_lock" in fn and "append_trace_line_once" in fn


# ---------- open recovery ----------

def test_open_crash_before_commit_no_entry_no_charge(root, monkeypatch):
    real = consult._commit_state
    n = {"c": 0}

    def flaky(d, s):
        n["c"] += 1
        if n["c"] == 1:
            raise OSError("crash")
        real(d, s)
    monkeypatch.setattr(consult, "_commit_state", flaky)
    with pytest.raises(OSError):
        consult.open_consult(root, SQUAD, "papinian", "q")
    assert not list(_cd(root).glob("*/trace.jsonl"))
    assert not (_cd(root) / "state.json").exists()
    r = _open(root)
    assert len(_state(root)["entries"]) == 1 and r["consult_id"] in _state(root)["entries"]
    assert _state(root)["spent_usd"] == 0


def _crash_open_after_commit(root, monkeypatch):
    real = consult._append_trace_once
    n = {"c": 0}

    def flaky(*a, **k):
        n["c"] += 1
        if n["c"] == 1:
            raise OSError("trace")
        return real(*a, **k)
    monkeypatch.setattr(consult, "_append_trace_once", flaky)
    with pytest.raises(OSError):
        consult.open_consult(root, SQUAD, "papinian", "q")
    monkeypatch.setattr(consult, "_append_trace_once", real)
    (cid, e), = _state(root)["entries"].items()
    return cid, e


def test_open_crash_after_commit_converges_on_list(root, monkeypatch):
    cid, e = _crash_open_after_commit(root, monkeypatch)
    assert e["status"] == "open"
    q = _cd(root) / cid / "question.md"
    assert e["question_ref"]["key"] == f"consult:{cid}:question"
    assert hashlib.sha256(q.read_bytes()).hexdigest() == e["question_sha256"]
    t = json.loads((_cd(root) / cid / "ticket.json").read_text(encoding="utf-8"))
    assert t["ticket_id"] == e["ticket_id"]
    assert not _events(root, cid, "consult.opened")
    consult.list_consults(root)
    assert len(_events(root, cid, "consult.opened")) == 1
    consult.list_consults(root)
    assert len(_events(root, cid, "consult.opened")) == 1


def test_open_crash_after_commit_converges_on_close(root, monkeypatch):
    cid, _ = _crash_open_after_commit(root, monkeypatch)
    assert consult.close_consult(root, cid, "A", 0.1)["ok"]
    assert len(_events(root, cid, "consult.opened")) == 1
    assert len(_events(root, cid, "consult.closed")) == 1


def test_open_derived_files_written_before_commit(root, monkeypatch):
    seen = []
    real = consult._commit_state

    def spy(d, s):
        (cid,) = s["entries"]
        seen.append(((d / cid / "question.md").exists(), (d / cid / "ticket.json").exists()))
        real(d, s)
    monkeypatch.setattr(consult, "_commit_state", spy)
    _open(root)
    assert seen == [(True, True)]


# ---------- budget ----------

def test_open_budget_checked_in_transaction(root, monkeypatch):
    def resolver(s, hd, **kw):
        consult._transact(consult.consults_dir(root), lambda st: ({**st, "spent_usd": 0.5}, None))
        return _res()
    monkeypatch.setattr(head_registry, "resolve_head", resolver)
    r = consult.open_consult(root, SQUAD, "papinian", "q", budget_usd=0.5)
    assert r == {"ok": False, "error": "budget_exhausted"}
    assert _state(root)["entries"] == {}


def _set_spent(root, v):
    consult._transact(consult.consults_dir(root), lambda st: ({**st, "spent_usd": v}, None))


def test_concurrent_opens_near_limit(root):
    _set_spent(root, 0.49)
    a, b = _two_threads(lambda: consult.open_consult(root, SQUAD, "papinian", "q", budget_usd=0.5),
                        lambda: consult.open_consult(root, SQUAD, "papinian", "q", budget_usd=0.5))
    assert a["ok"] and b["ok"] and len(_state(root)["entries"]) == 2
    _set_spent(root, 0.5)
    a, b = _two_threads(lambda: consult.open_consult(root, SQUAD, "papinian", "q", budget_usd=0.5),
                        lambda: consult.open_consult(root, SQUAD, "papinian", "q", budget_usd=0.5))
    assert not a["ok"] and not b["ok"] and len(_state(root)["entries"]) == 2


def test_concurrent_open_and_close(root):
    cid = _open(root, budget_usd=0.5)["consult_id"]
    a, b = _two_threads(lambda: consult.close_consult(root, cid, "A", 0.3),
                        lambda: consult.open_consult(root, SQUAD, "papinian", "q", budget_usd=0.3))
    s = _state(root)
    assert s["spent_usd"] == pytest.approx(0.3) and cid in s["close_results"]
    if b["ok"]:
        assert s["entries"][b["consult_id"]]["spent_usd_at_open"] < 0.3 + 1e-9
    else:
        assert b["error"] == "budget_exhausted"


def test_close_over_entry_budget_escalates_charged_once(root):
    c1, c2 = (_open(root, budget_usd=0.5)["consult_id"] for _ in range(2))
    r1 = consult.close_consult(root, c1, "A", 0.3)
    r2 = consult.close_consult(root, c2, "A", 0.3)
    assert [r1["escalate"], r2["escalate"]] == [False, True]
    assert r2["escalation"]["trigger"] == "spend_over_threshold"
    assert _state(root)["spent_usd"] == pytest.approx(0.6)


def test_close_over_entry_budget_threads_one_escalation(root):
    c1, c2 = (_open(root, budget_usd=0.5)["consult_id"] for _ in range(2))
    rs = _two_threads(lambda: consult.close_consult(root, c1, "A", 0.3),
                      lambda: consult.close_consult(root, c2, "A", 0.3))
    assert sum(r["escalate"] for r in rs) == 1
    assert _state(root)["spent_usd"] == pytest.approx(0.6)


# ---------- triggers ----------

_KEYS = {"consult_id", "trigger", "triggers", "reason", "squad", "head",
         "question_ref", "goal", "command", "suggested"}


def _check_esc(root, r, code):
    esc = r["escalation"]
    assert esc["trigger"] == code and r["escalate"] is True
    assert set(esc) == _KEYS
    assert esc["command"][:5] == ["python", "-m", "hydra_core.cli", "plan", "--squad"]
    assert esc["command"][-1] == esc["goal"]
    assert esc["suggested"].startswith("/hydra:run")
    assert _state(root)["entries"][r["consult_id"]]["status"] == "escalated"


def test_escalate_engineer_or_judge_agent(root, agent):
    agent["v"] = "hydra:engineer"
    r = _open(root)
    r["consult_id"]
    _check_esc(root, {**r, "escalate": True}, "engineer_or_judge_agent")


def test_escalate_write_attempt(root):
    cid = _open(root)["consult_id"]
    _check_esc(root, consult.close_consult(root, cid, "a", 0.0, tools_used=["Write"]),
               "write_attempt")


def test_escalate_venom_tool(root, request):
    venom.register_venom("consult.testcap", owner_squad="legal-compliance")
    request.addfinalizer(lambda: venom._REGISTRY.pop("consult.testcap", None))
    cid = _open(root)["consult_id"]
    r = consult.close_consult(root, cid, "a", 0.0, tools_used=["consult.testcap"])
    _check_esc(root, r, "venom_tool")


def test_escalate_second_squad_other_squad_tool(root, monkeypatch):
    monkeypatch.setattr(head_registry, "resolve_head", lambda s, hd, **kw: HeadResolution(
        squad="executive", head="x", plugin="hydra", agent_name="x",
        qualified_name="hydra:x", agent_path=None, rule="slug"))
    cid = consult.open_consult(root, "executive", "x", "q")["consult_id"]
    r = consult.close_consult(root, cid, "a", 0.0,
                              tools_used=["mcp__pp_harness__start_run"])
    _check_esc(root, r, "second_squad_or_unscoped_tool")


def test_escalate_emitted_envelopes(root):
    cid = _open(root)["consult_id"]
    r = consult.close_consult(root, cid, "a", 0.0, emitted_envelopes=[{"type": "X"}])
    _check_esc(root, r, "emitted_envelopes")


def test_escalate_spend_over_threshold(root, monkeypatch):
    monkeypatch.setenv("HYDRA_CONSULT_MAX_USD", "0.05")
    cid = _open(root)["consult_id"]
    _check_esc(root, consult.close_consult(root, cid, "a", 0.1), "spend_over_threshold")


def test_escalated_consult_still_charges_once(root):
    cid = _open(root)["consult_id"]
    consult.close_consult(root, cid, "a", 0.1, tools_used=["Write"])
    consult.close_consult(root, cid, "a", 0.1, tools_used=["Write"])
    assert _state(root)["spent_usd"] == pytest.approx(0.1)
    assert len(_events(root, cid, "consult.escalated")) == 1


def test_escalate_second_squad_unknown_namespaced_tool(root):
    cid = _open(root)["consult_id"]
    r = consult.close_consult(root, cid, "a", 0.0, tools_used=["mcp__nosuch__tool.x"])
    assert "second_squad_or_unscoped_tool" in r["escalation"]["triggers"]


def test_escalate_second_squad_emitted_envelope(root):
    cid = _open(root)["consult_id"]
    r = consult.close_consult(root, cid, "a", 0.0,
                              emitted_envelopes=[{"target_squad": "executive"}])
    assert "second_squad_or_unscoped_tool" in r["escalation"]["triggers"]


def test_close_rlm_gaming_write_tool_escalates(root, monkeypatch):
    monkeypatch.setattr(head_registry, "resolve_head", lambda s, hd, **kw: HeadResolution(
        squad="rlm-gaming", head="x", plugin="hydra", agent_name="x",
        qualified_name="hydra:x", agent_path=None, rule="slug"))
    cid = consult.open_consult(root, "rlm-gaming", "x", "q")["consult_id"]
    r = consult.close_consult(root, cid, "a", 0.0,
                              tools_used=["mcp__rlm_gaming__rlmgaming.output.write"])
    assert r["escalation"]["trigger"] == "write_attempt"


def test_allowed_tool_does_not_escalate(root, monkeypatch):
    monkeypatch.setattr(head_registry, "resolve_head", lambda s, hd, **kw: HeadResolution(
        squad="rlm-gaming", head="x", plugin="hydra", agent_name="x",
        qualified_name="hydra:x", agent_path=None, rule="slug"))
    cid = consult.open_consult(root, "rlm-gaming", "x", "q")["consult_id"]
    r = consult.close_consult(root, cid, "a", 0.0, tools_used=[
        "Read", "mcp__hydra_memory__hydra-mem.semantic_search",
        "mcp__eights__eights.memory.search"])
    assert r["escalate"] is False and r["status"] == "closed"


# ---------- misc ----------

def test_close_invalid_consult_id(tmp_path):
    r = consult.close_consult(tmp_path, "../x", "a", 0.1)
    assert r == {"ok": False, "error": "invalid_consult_id"}
    assert not (tmp_path / ".hydra").exists()
    assert list(tmp_path.parent.glob("x*")) == []


@pytest.mark.parametrize("cost", [-0.1, float("nan"), float("inf")])
def test_close_rejects_bad_cost(root, cost):
    cid = _open(root)["consult_id"]
    assert consult.close_consult(root, cid, "a", cost)["ok"] is False
    assert consult.close_consult(root, cid, "a", 0.1, tokens_in=-1)["ok"] is False
    assert _state(root)["spent_usd"] == 0


def test_list_consults(root, agent):
    o = _open(root)["consult_id"]
    c = _open(root)["consult_id"]
    consult.close_consult(root, c, "a", 0.1)
    agent["v"] = "hydra:engineer"
    e = _open(root)["consult_id"]
    got = {x["consult_id"]: x for x in consult.list_consults(root)}
    assert got[o]["status"] == "open" and got[c]["status"] == "closed"
    assert got[e]["status"] == "escalated" and got[c]["cost_usd"] == pytest.approx(0.1)


def test_state_single_file(root):
    cid = _open(root)["consult_id"]
    consult.close_consult(root, cid, "a", 0.1)
    consult.list_consults(root)
    assert [p.name for p in _cd(root).glob("*.json")] == ["state.json"]
    assert not list(_cd(root).rglob("*.tmp"))
