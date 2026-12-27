"""Hydra#101: the detached (headless ``--live``) authorization policy."""
from __future__ import annotations

import inspect
import itertools
import os
import shutil
from pathlib import Path
from uuid import uuid4

import pytest

from hydra_core import detached_policy as dp
from hydra_core.detached_policy import (
    decide_detached,
    read_checkpoint_values_readonly,
    resolve_fleet_repo_ids,
    verify_skill_continuation,
)
from hydra_core.state import TaskState

HYDRA_ROOT = Path(__file__).resolve().parents[1]
ON = {"HYDRA_ALLOW_DETACHED": "1"}
FLEET = "agentsmith,theeights"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch, tmp_path):
    monkeypatch.delenv("HYDRA_ALLOW_DETACHED", raising=False)
    monkeypatch.setenv("HYDRA_CHECKPOINT_DB", str(tmp_path / "checkpoints.db"))


def test_no_goal_parameter_and_trust_boundary_documented():
    params = inspect.signature(decide_detached).parameters
    assert "goal" not in params and "root_goal" not in params
    doc = " ".join(dp.__doc__.split())
    assert ("the policy prevents accidental and goal-text-driven headless "
            "runs. It is not a defense against a hostile local user") in doc


@pytest.mark.parametrize(
    "surface,env,repos",
    list(itertools.product(["run", "launch", "resume"], [ON, {}], [FLEET, None])))
def test_transport_refused_outside_ingest(surface, env, repos):
    d = decide_detached(surface=surface, env=env, repo_ids=repos,
                        transport="skill-continuation",
                        continuation_verified=True)
    assert (d.allowed, d.reason) == (False, "transport_not_valid_for_surface")


@pytest.mark.parametrize("env,verified,allowed,reason", [
    (ON, False, True, "automation_env"),
    ({}, False, False, "continuation_unverified"),
    ({}, True, True, "skill_continuation"),
])
def test_ingest_transport_order(env, verified, allowed, reason):
    d = decide_detached(surface="ingest", transport="skill-continuation",
                        continuation_verified=verified, env=env)
    assert (d.allowed, d.reason) == (allowed, reason)


def test_env_authorization(monkeypatch):
    d = decide_detached(surface="run", env={})
    assert (d.allowed, d.reason) == (False, "no_authorization")
    d = decide_detached(surface="run", env=ON)
    assert (d.allowed, d.reason) == (True, "automation_env")
    # env=None reads os.environ at call time.
    assert not decide_detached(surface="run").allowed
    monkeypatch.setenv("HYDRA_ALLOW_DETACHED", "1")
    assert decide_detached(surface="run").allowed


@pytest.mark.parametrize("surface", ["run", "launch"])
def test_fleet(surface):
    d = decide_detached(surface=surface, repo_ids=FLEET, env={})
    assert (d.allowed, d.reason) == (True, "fleet")
    assert d.repo_ids == ("agentsmith", "theeights")


@pytest.mark.parametrize("repos,reason", [
    ("agentsmith", "no_authorization"),
    ("agentsmith,AgentSmith", "no_authorization"),
    ("agentsmith,notarepo", "invalid_repos"),
    ("agentsmith,theeights trailing words", "invalid_repos"),
    ("agentsmith,notarepo " + "x" * 200, "invalid_repos"),
])
def test_fleet_refusals(repos, reason):
    d = decide_detached(surface="run", repo_ids=repos, env={})
    assert (d.allowed, d.reason) == (False, reason)


@pytest.mark.parametrize("surface", ["resume", "ingest"])
def test_fleet_does_not_authorize_resume_or_ingest(surface):
    d = decide_detached(surface=surface, repo_ids=FLEET, env={})
    assert (d.allowed, d.reason) == (False, "no_authorization")


def test_resolve_fleet_repo_ids():
    assert resolve_fleet_repo_ids(None) == ()
    assert resolve_fleet_repo_ids("") == ()
    assert resolve_fleet_repo_ids([]) == ()
    assert resolve_fleet_repo_ids(
        ["TheEights", "agentsmith", "theeights"]) == ("theeights", "agentsmith")
    with pytest.raises(ValueError):
        resolve_fleet_repo_ids("notarepo")


def test_refusal_shape():
    refusal = decide_detached(surface="run", env={}).to_refusal()
    assert refusal["ok"] is False
    assert refusal["error"] == "detached_disabled"
    assert set(refusal) == {"ok", "error", "surface", "reason", "detail",
                            "remediation"}


# --- checkpoint reader and continuation verification ----------------------

def _project(tmp_path: Path) -> Path:
    project = tmp_path / "proj"
    for slug in ("garland", "rlm-gaming", "engineering"):
        shutil.copytree(HYDRA_ROOT / "squads" / slug, project / "squads" / slug)
    return project


def _seed(db: Path, wf: str, **values) -> None:
    pytest.importorskip("langgraph")
    import sqlite3

    from langgraph.checkpoint.base import empty_checkpoint
    from langgraph.checkpoint.sqlite import SqliteSaver

    from hydra_core.state import make_checkpoint_serde

    checkpoint = empty_checkpoint()
    checkpoint["channel_values"] = values
    conn = sqlite3.connect(str(db), check_same_thread=False)
    try:
        SqliteSaver(conn, serde=make_checkpoint_serde()).put(
            {"configurable": {"thread_id": wf, "checkpoint_ns": ""}},
            checkpoint, {}, {})
        conn.commit()
    finally:
        conn.close()


def _task(squad: str, status: str = "deferred_to_host") -> TaskState:
    return TaskState(owner_squad=squad, description="d", status=status)


def _payload(project: Path, wf: str, name: str | None = None) -> Path:
    path = project / ".hydra" / wf / (name or f"ingest_envelopes_{uuid4().hex}.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("[]", encoding="utf-8")
    return path


def test_reader_never_creates_db(tmp_path):
    db = tmp_path / "absent.db"
    assert read_checkpoint_values_readonly(db, "wf") is None
    assert not db.exists()


def test_reader_leaves_empty_db_without_tables(tmp_path):
    db = tmp_path / "empty.db"
    db.write_bytes(b"")
    assert read_checkpoint_values_readonly(db, "wf") is None
    assert db.stat().st_size == 0


def test_reader_returns_latest_values_for_thread(tmp_path):
    db = tmp_path / "checkpoints.db"
    _seed(db, "wf", tasks=[_task("garland")])
    _seed(db, "wf", tasks=[_task("rlm-gaming")])
    values = read_checkpoint_values_readonly(db, "wf")
    assert [t.owner_squad for t in values["tasks"]] == ["rlm-gaming"]
    assert read_checkpoint_values_readonly(db, "other") is None


@pytest.mark.parametrize("squad", ["garland", "rlm-gaming"])
def test_verify_accepts_handed_out_host_work(tmp_path, squad):
    project, wf = _project(tmp_path), str(uuid4())
    _seed(dp.checkpoint_db_path(), wf, tasks=[_task(squad)])
    ok, why = verify_skill_continuation(
        project, wf, _payload(project, wf),
        [{"origin_squad": squad, "workflow_id": wf}])
    assert ok, why


def test_verify_accepts_attended_done_task(tmp_path):
    project, wf = _project(tmp_path), str(uuid4())
    task = _task("garland", status="pending")
    _seed(dp.checkpoint_db_path(), wf, tasks=[task],
          attended_done_task_ids=[str(task.task_id)])
    ok, why = verify_skill_continuation(
        project, wf, _payload(project, wf), [{"origin_squad": "garland"}])
    assert ok, why


@pytest.mark.parametrize("case,code", [
    ("outside", "payload_location"),
    ("traversal", "payload_location"),
    ("misnamed", "payload_location"),
    ("empty", "workflow_mismatch"),
    ("other_wf", "workflow_mismatch"),
    ("mcp_origin", "origin_not_host_executed"),
    ("unknown_origin", "origin_not_host_executed"),
    ("no_origin", "origin_not_host_executed"),
    ("no_checkpoint", "no_checkpoint"),
    ("other_squad", "origin_not_pending_in_workflow"),
    ("pending_task", "origin_not_pending_in_workflow"),
    ("one_of_two", "origin_not_pending_in_workflow"),
])
def test_verify_refusals(tmp_path, case, code):
    project, wf = _project(tmp_path), str(uuid4())
    if case != "no_checkpoint":
        status = "pending" if case == "pending_task" else "deferred_to_host"
        _seed(dp.checkpoint_db_path(), wf, tasks=[_task("garland", status)])
    path = _payload(project, wf)
    envelopes = [{"origin_squad": "garland", "workflow_id": wf}]
    if case == "outside":
        path = tmp_path / path.name
    elif case == "traversal":
        path = path.parent / ".." / path.name
    elif case == "misnamed":
        path = _payload(project, wf, "envelopes.json")
    elif case == "empty":
        envelopes = []
    elif case == "other_wf":
        envelopes[0]["workflow_id"] = str(uuid4())
    elif case == "mcp_origin":
        envelopes[0]["origin_squad"] = "engineering"
    elif case == "unknown_origin":
        envelopes[0]["origin_squad"] = "nope"
    elif case == "no_origin":
        del envelopes[0]["origin_squad"]
    elif case == "other_squad":
        envelopes[0]["origin_squad"] = "rlm-gaming"
    elif case == "one_of_two":
        envelopes.append({"origin_squad": "rlm-gaming"})
    ok, why = verify_skill_continuation(project, wf, path, envelopes)
    assert not ok
    assert why.startswith(code + ":"), why


@pytest.mark.parametrize("name", [
    "a#b", "100%41done", "q?mode=rwc",
])
def test_reader_treats_reserved_characters_as_path(tmp_path, name):
    folder = tmp_path / "reserved"
    folder.mkdir()
    db = folder / f"{name}.db"
    if "?" in name and os.name == "nt":
        # "?" cannot occur in a Windows file name: only the missing case exists.
        assert read_checkpoint_values_readonly(db, "wf") is None
        assert list(folder.iterdir()) == []
        return
    assert read_checkpoint_values_readonly(db, "wf") is None
    assert list(folder.iterdir()) == []
    seed = tmp_path / "seed.db"
    _seed(seed, "wf", tasks=[_task("garland")])
    seed.replace(db)
    values = read_checkpoint_values_readonly(db, "wf")
    assert [t.owner_squad for t in values["tasks"]] == ["garland"]
    # Only the database and its own WAL sidecars.
    names = {p.name for p in folder.iterdir()}
    assert db.name in names
    assert names <= {db.name, f"{db.name}-wal", f"{db.name}-shm"}


def test_readonly_uri_escapes_reserved_characters(tmp_path):
    uri = dp._readonly_uri(tmp_path / "a#b?c%41.db")
    assert uri.endswith("/a%23b%3Fc%2541.db?mode=ro")
    assert (uri.count("?"), uri.count("#")) == (1, 0)


@pytest.mark.parametrize("wf", ["", ".", "..", "a/b", "a\\b"])
def test_verify_rejects_unsafe_workflow_id(tmp_path, wf):
    project = _project(tmp_path)
    # Place the payload where the unchecked join would have accepted it.
    folder = project / ".hydra" / wf
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "ingest_envelopes_00.json"
    path.write_text("[]", encoding="utf-8")
    ok, why = verify_skill_continuation(
        project, wf, path, [{"origin_squad": "garland"}])
    assert not ok
    assert why.startswith("payload_location: invalid workflow_id"), why


@pytest.mark.parametrize("bad", ["text", 7, None, ["x"]])
def test_verify_rejects_non_object_envelope(tmp_path, bad):
    project, wf = _project(tmp_path), str(uuid4())
    ok, why = verify_skill_continuation(
        project, wf, _payload(project, wf), [{"origin_squad": "garland"}, bad])
    assert not ok
    assert why == "malformed_envelope: envelope 1 is not an object"
