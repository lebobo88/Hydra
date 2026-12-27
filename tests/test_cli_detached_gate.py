"""Hydra#101: the CLI engine enforces the detached policy before side effects."""
from __future__ import annotations

import json
import shutil
from pathlib import Path
from uuid import uuid4

import pytest

from hydra_core import cli
from hydra_core.state import TaskState

HYDRA_ROOT = Path(__file__).resolve().parents[1]


class _Reached(Exception):
    pass


@pytest.fixture
def project(tmp_path, monkeypatch) -> Path:
    monkeypatch.delenv("HYDRA_ALLOW_DETACHED", raising=False)
    monkeypatch.setenv("HYDRA_CHECKPOINT_DB", str(tmp_path / "checkpoints.db"))
    root = tmp_path / "proj"
    for slug in ("garland", "rlm-gaming", "engineering"):
        shutil.copytree(HYDRA_ROOT / "squads" / slug, root / "squads" / slug)
    shutil.copy(HYDRA_ROOT / "CONSTITUTION.md", root / "CONSTITUTION.md")
    return root


@pytest.fixture
def forbidden(monkeypatch) -> list[str]:
    """Fail loudly if a refused command reaches any side effect."""
    touched: list[str] = []

    def _trap(name):
        def _raise(*_a, **_k):
            touched.append(name)
            raise _Reached(name)
        return _raise

    monkeypatch.setattr("hydra_core.dispatcher.MCPStdioDispatcher", _trap("dispatcher"))
    monkeypatch.setattr("hydra_core.supervisor.build_supervisor", _trap("supervisor"))
    monkeypatch.setattr(cli, "_acquire_resume_lock", _trap("lock"))
    monkeypatch.setattr(cli, "emit", _trap("emit"))
    return touched


def _refusal(capsys, argv, project: Path) -> dict:
    rc = cli.main(["--project", str(project), *argv])
    assert rc != 0
    err = capsys.readouterr().err
    body = json.loads(err[err.index("{"):])
    assert body["error"] == "detached_disabled"
    return body


def _assert_untouched(project: Path, forbidden: list[str]) -> None:
    assert forbidden == []
    assert not (project / ".hydra").exists()
    assert not (project.parent / "checkpoints.db").exists()


def test_run_goal_text_repos_is_not_a_fleet(project, forbidden, capsys):
    body = _refusal(capsys, ["run", "fix bug --repos agentsmith,theeights", "--live"],
                    project)
    assert body["reason"] == "no_authorization"
    _assert_untouched(project, forbidden)


def test_run_single_repo_is_not_a_fleet(project, forbidden, capsys):
    body = _refusal(capsys, ["run", "fix", "--repo", "agentsmith", "--live"], project)
    assert body["reason"] == "no_authorization"
    _assert_untouched(project, forbidden)


@pytest.mark.parametrize("env,extra", [
    (None, ["--repos", "agentsmith,theeights"]),
    ("1", []),
])
def test_run_passes_gate(project, monkeypatch, env, extra):
    if env:
        monkeypatch.setenv("HYDRA_ALLOW_DETACHED", env)

    class _Fake:
        def __init__(self, *_a, **_k):
            pass

    def _reached(**_k):
        raise _Reached

    monkeypatch.setattr("hydra_core.dispatcher.MCPStdioDispatcher", _Fake)
    monkeypatch.setattr("hydra_core.supervisor.build_supervisor", _reached)
    with pytest.raises(_Reached):
        cli.main(["--project", str(project), "run", "fix", "--live", *extra])


@pytest.mark.parametrize("argv", [
    ["--live", "--action", "approve"],
    ["--action", "recover-stalled-stage", "--option", "run_x"],
])
def test_resume_refused_before_lock(project, forbidden, capsys, argv):
    wf = str(uuid4())
    body = _refusal(capsys, ["resume", wf, *argv], project)
    assert (body["reason"], body["workflow_id"]) == ("no_authorization", wf)
    _assert_untouched(project, forbidden)


def test_gate_only_recovery_refusal_unchanged(project, forbidden, capsys):
    rc = cli.main(["--project", str(project), "resume", str(uuid4()), "--gate-only",
                   "--action", "recover-stalled-stage", "--option", "run_x"])
    assert rc == 1
    assert json.loads(capsys.readouterr().err)["error"] == "recovery_is_live_operation"
    _assert_untouched(project, forbidden)


# --- ingest ----------------------------------------------------------------

def _envelope(wf: str, origin: str = "garland") -> dict:
    return {
        "id": str(uuid4()), "type": "DEV_TASK", "origin_squad": origin,
        "workflow_id": wf, "owner": "backend", "repo": "hydra",
        "target_repo_id": "hydra", "branch": "wf",
        "instructions": "Implement fog-of-war reveal", "pp_team": "game-feature-team",
    }


def _payload(project: Path, wf: str, envelopes: list[dict]) -> Path:
    path = project / ".hydra" / wf / f"ingest_envelopes_{uuid4().hex}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(envelopes), encoding="utf-8")
    return path


def _argv(wf: str, path: Path, *extra: str) -> list[str]:
    return ["ingest", wf, "--envelopes", str(path), "--live", *extra]


TRANSPORT = ("--transport", "skill-continuation")


def _seed_workflow(project: Path, wf: str, squad: str) -> None:
    pytest.importorskip("langgraph")
    from hydra_core.supervisor import build_supervisor, close_supervisor

    sup = build_supervisor(project_root=project, dispatcher=cli._NullDispatcher(),
                           execution_mode="detached")
    try:
        sup.update_state({"configurable": {"thread_id": wf}}, {
            "workflow_id": wf, "root_goal": "g",
            "tasks": [TaskState(owner_squad=squad, description="d",
                                status="deferred_to_host")],
        }, as_node="intake")
    finally:
        close_supervisor(sup)


def test_ingest_without_transport_refused_before_lock(project, forbidden, capsys):
    wf = str(uuid4())
    path = _payload(project, wf, [_envelope(wf)])
    body = _refusal(capsys, _argv(wf, path), project)
    assert body["reason"] == "no_authorization"
    assert forbidden == []
    assert not (path.parent / "resume.lock").exists()


def test_forged_payload_without_db_is_refused(project, forbidden, capsys):
    wf = str(uuid4())
    path = _payload(project, wf, [_envelope(wf)])
    body = _refusal(capsys, _argv(wf, path, *TRANSPORT), project)
    assert body["reason"] == "continuation_unverified"
    assert "no_checkpoint" in body["detail"]
    assert forbidden == []
    assert not (project.parent / "checkpoints.db").exists()


def test_forged_payload_with_existing_db_leaves_it_unchanged(project, capsys):
    _seed_workflow(project, str(uuid4()), "garland")
    db = project.parent / "checkpoints.db"
    before = (db.stat().st_size, db.stat().st_mtime_ns)
    wf = str(uuid4())
    path = _payload(project, wf, [_envelope(wf)])
    body = _refusal(capsys, _argv(wf, path, *TRANSPORT), project)
    assert body["reason"] == "continuation_unverified"
    assert "no_checkpoint" in body["detail"]
    assert (db.stat().st_size, db.stat().st_mtime_ns) == before


def test_unrelated_origin_is_refused(project, capsys):
    wf = str(uuid4())
    _seed_workflow(project, wf, "garland")
    path = _payload(project, wf, [_envelope(wf, "rlm-gaming")])
    body = _refusal(capsys, _argv(wf, path, *TRANSPORT), project)
    assert "origin_not_pending_in_workflow" in body["detail"]
    assert not (path.parent / "resume.lock").exists()


def test_replayed_payload_dispatches_once(project, monkeypatch, capsys):
    from hydra_core import ingest
    from tests.test_hybrid_dispatch_e2e import _ScriptedDispatcher, _happy_responses

    calls: list[tuple[str, str]] = []

    class _Recording(_ScriptedDispatcher):
        def __init__(self, *_a, **_k):
            super().__init__(_happy_responses())

        def call_mcp(self, server, tool, args, *, squad_id=None):
            calls.append((server, tool))
            return super().call_mcp(server, tool, args, squad_id=squad_id)

    executed: list[int] = []
    real_execute = ingest.execute_squad

    def _counting(*a, **k):
        executed.append(1)
        return real_execute(*a, **k)

    monkeypatch.setattr("hydra_core.dispatcher.MCPStdioDispatcher", _Recording)
    monkeypatch.setattr("hydra_core.judge.MCPCritiqueClient", lambda **_k: None)
    monkeypatch.setattr(ingest, "execute_squad", _counting)
    monkeypatch.setattr("hydra_core.squad_node.harvest_pp_run_artifacts",
                        lambda **_k: None)
    monkeypatch.setattr("hydra_core.squad_node._run_smoke",
                        lambda *_a, **_k: ("pass", "stub smoke pass"))
    monkeypatch.setattr(
        "hydra_core.eights.attestation.EightsAttestor.replay_pending_async",
        lambda self: None)

    wf = str(uuid4())
    _seed_workflow(project, wf, "garland")
    envelope = _envelope(wf)
    path = _payload(project, wf, [envelope])

    def _ingest() -> dict:
        assert cli.main(["--project", str(project), *_argv(wf, path, *TRANSPORT)]) == 0
        out = capsys.readouterr().out
        return json.loads(out[out.index("{"):])

    first = _ingest()
    assert first["dispatched"] == [envelope["id"]], first
    assert calls.count(("pp_harness", "start_run")) == 1
    assert len(executed) == 1

    calls.clear()
    executed.clear()
    second = _ingest()
    assert second["skipped_duplicate"] == [envelope["id"]], second
    assert calls.count(("pp_harness", "start_run")) == 0
    assert executed == []
