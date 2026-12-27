"""Hydra#88 -- the supervisor takes an explicit ``execution_mode``.

``attended`` (the default) leaves the engineering pp stage loop to the host,
even on a live dispatcher. ``detached`` drives it in-graph.
"""
from __future__ import annotations

import ast
import inspect
import json
import subprocess
from argparse import Namespace
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

import hydra_core.judge as judge_pkg
from hydra_core.state import HydraState
from hydra_core.telemetry import trace_path

HYDRA_ROOT = Path(__file__).resolve().parents[1]

_RESPONSES: dict[tuple[str, str], dict] = {
    ("pp_harness", "start_run"): {"status": "done", "result": {"run_id": "run_88"}},
    ("pp_harness", "start_stage"): {"status": "done", "result": {"stage_id": "st_88"}},
    ("pp_codex", "generate"): {"status": "done", "result": {
        "text": "edited foo.py", "model": "codex-1",
        "tokens_in": 5, "tokens_out": 7, "cost_usd": 0.01, "wall_ms": 50}},
    ("pp_harness", "record_attempt"): {"status": "done", "result": {"attempt_id": "att_88"}},
    ("pp_agy", "critique"): {"status": "done", "result": {"parsed": {
        "outcome": "pass", "critique_md": "c" * 90, "score": {"correctness": 9}}}},
    ("pp_harness", "finalize_run"): {"status": "done", "result": {"status": "complete"}},
}


class _LiveDispatcher:
    live_execution = True

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def call_mcp(self, server, tool, args, *, squad_id=None):
        self.calls.append((server, tool))
        return _RESPONSES.get((server, tool), {"status": "done", "result": {}})

    def spawn_subprocess(self, *_a, **_k):
        return {"status": "done", "returncode": 0}

    def emit_claude_prompt(self, prompt, agent=None):
        return {"status": "host_pickup_required"}

    def invoke_claude_skill(self, skill, args):
        return {"status": "host_pickup_required"}

    def set_squad_packs(self, packs):
        pass


@pytest.fixture(autouse=True)
def _no_real_engineer(monkeypatch):
    """Never reach a real CLI or harvest git from a scripted run."""
    monkeypatch.setattr(
        "hydra_core.squad_node._run_claude_cli",
        lambda _prompt, **_k: {
            "text": "edited foo.py", "model": "claude-fake", "status": "done",
            "cost_usd": 0.0, "cost_source": "unmeasured",
            "tokens_in": 0, "tokens_out": 0})
    monkeypatch.setattr("hydra_core.squad_node.harvest_pp_run_artifacts",
                        lambda **_k: None)


@pytest.fixture
def critique_clients(monkeypatch) -> list:
    """Record every MCPCritiqueClient the supervisor constructs."""
    built: list = []

    class _Recording(judge_pkg.MCPCritiqueClient):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            built.append(self)

    monkeypatch.setattr(judge_pkg, "MCPCritiqueClient", _Recording)
    return built


def _build(disp, **kwargs):
    from hydra_core.supervisor import build_supervisor

    return build_supervisor(
        project_root=HYDRA_ROOT, dispatcher=disp, force_pure_python=True,
        # One-shot run with no host: never seed a planning task.
        force_trivial_plan_rigor=True, **kwargs)


def _engineering_state() -> HydraState:
    return HydraState(root_goal="build the feature",
                      selected_squads=["engineering"], target_repo_id="hydra")


def _deferrals(workflow_id) -> list[dict]:
    lines = trace_path(HYDRA_ROOT, workflow_id).read_text(encoding="utf-8").splitlines()
    events = [json.loads(line) for line in lines if line.strip()]
    return [e for e in events if e.get("kind") == "dispatch.deferred_to_host"]


def _assert_attended_defer(disp, final) -> None:
    assert [(t.owner_squad, t.status) for t in final.tasks] == [
        ("engineering", "deferred_to_host")]
    assert ("pp_harness", "start_run") not in disp.calls
    assert not [c for c in disp.calls if c[1] == "generate"]
    assert getattr(disp, "drive_pp_loop", False) is False
    events = _deferrals(final.workflow_id)
    assert len(events) == 1
    assert '"execution_mode": "attended"' in json.dumps(events[0])


def test_attended_live_supervisor_defers_engineering_without_start_run():
    disp = _LiveDispatcher()
    final = _build(disp, execution_mode="attended").invoke(_engineering_state())
    _assert_attended_defer(disp, final)


def test_execution_mode_defaults_to_attended():
    disp = _LiveDispatcher()
    final = _build(disp).invoke(_engineering_state())
    _assert_attended_defer(disp, final)


def test_attended_live_supervisor_wires_critique_client(critique_clients):
    disp = _LiveDispatcher()
    _build(disp, execution_mode="attended")
    assert len(critique_clients) == 1
    assert isinstance(critique_clients[0], judge_pkg.MCPCritiqueClient)
    assert getattr(disp, "drive_pp_loop", False) is False


def test_detached_live_supervisor_drives_pp_loop(critique_clients):
    disp = _LiveDispatcher()
    runner = _build(disp, execution_mode="detached")
    assert disp.drive_pp_loop is True
    assert len(critique_clients) == 1
    assert isinstance(critique_clients[0], judge_pkg.MCPCritiqueClient)

    final = runner.invoke(_engineering_state())
    assert ("pp_harness", "start_run") in disp.calls
    assert all(t.status != "deferred_to_host" for t in final.tasks)


def test_attended_live_skips_fleet_path(monkeypatch, tmp_path):
    repos = {}
    for repo_id in ("fleet-a", "fleet-b"):
        path = tmp_path / repo_id
        subprocess.run(["git", "init", "-q", str(path)], check=True)
        repos[repo_id] = str(path)
    monkeypatch.setenv("HYDRA_EXTRA_REPOS", json.dumps(repos))

    def _no_fleet(*_a, **_k):
        raise AssertionError("attended live run must not take the fleet path")

    monkeypatch.setattr("hydra_core.supervisor.dispatch_fleet", _no_fleet)

    disp = _LiveDispatcher()
    state = HydraState(root_goal="build the feature", target_repo_ids=list(repos))
    final = _build(disp).invoke(state)

    assert final.fleet_parallel is True
    assert final.fleet_dispatched is False
    assert sorted((t.target_repo_id, t.status) for t in final.tasks) == [
        ("fleet-a", "deferred_to_host"), ("fleet-b", "deferred_to_host")]
    assert ("pp_harness", "start_run") not in disp.calls


def test_invalid_execution_mode_raises():
    with pytest.raises(ValueError, match="execution_mode"):
        _build(_LiveDispatcher(), execution_mode="bogus")


def test_execution_mode_is_keyword_only():
    from hydra_core.supervisor import build_supervisor

    param = inspect.signature(build_supervisor).parameters["execution_mode"]
    assert param.kind is inspect.Parameter.KEYWORD_ONLY
    assert param.default == "attended"


@pytest.mark.parametrize("mode", ["attended", "detached"])
def test_explicit_critique_client_is_not_replaced(critique_clients, mode):
    _build(_LiveDispatcher(), execution_mode=mode, critique_client=object())
    assert critique_clients == []


@pytest.mark.parametrize("mode", ["attended", "detached"])
def test_non_live_dispatcher_unchanged_by_mode(critique_clients, mode):
    class _NonLive(_LiveDispatcher):
        live_execution = False

    disp = _NonLive()
    final = _build(disp, execution_mode=mode).invoke(_engineering_state())

    assert not hasattr(disp, "drive_pp_loop")
    assert critique_clients == []
    # E2-22: a non-live pass still defers the mcp pack.
    assert [(t.owner_squad, t.status) for t in final.tasks] == [
        ("engineering", "deferred_to_host")]
    assert ("pp_harness", "start_run") not in disp.calls


# Mode each cli.py function must pass. "from_live" means
# ``"detached" if <args.live> else "attended"``. Keyed by function because
# line numbers drift.
_CLI_MODES = {
    "_cmd_run": "from_live",
    "_cmd_resume_locked": "from_live",
    "_cmd_ingest_locked": "detached",
    "_cmd_replay": "detached",
    "_cmd_plan": "attended",
    "_make_phase_lookup": "attended",
    "_cmd_attended_step": "attended",
    "_cmd_recover_stalled_stage": "attended",
    "_reconcile_attended_terminal_checkpoint": "attended",
    "_cmd_attended_submit": "attended",
    "_cmd_finalize": "attended",
    "_cmd_budget": "attended",
    "_cmd_reap": "attended",
    "_cmd_status": "attended",
}


def _cli_build_supervisor_calls() -> list[tuple[str, ast.Call]]:
    """(innermost enclosing function, call) for every call in cli.py."""
    tree = ast.parse((HYDRA_ROOT / "hydra_core" / "cli.py").read_text(encoding="utf-8"))
    names = {"build_supervisor"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "supervisor":
            names.update(a.asname or a.name for a in node.names
                         if a.name == "build_supervisor")

    calls: list[tuple[str, ast.Call]] = []

    def _visit(node: ast.AST, enclosing: str) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            enclosing = node.name
        if isinstance(node, ast.Call):
            func = node.func
            if (getattr(func, "id", None) or getattr(func, "attr", None)) in names:
                calls.append((enclosing, node))
        for child in ast.iter_child_nodes(node):
            _visit(child, enclosing)

    _visit(tree, "<module>")
    return calls


def _mode_of(value: ast.expr) -> str:
    if isinstance(value, ast.Constant):
        return value.value
    if (isinstance(value, ast.IfExp)
            and isinstance(value.body, ast.Constant) and value.body.value == "detached"
            and isinstance(value.orelse, ast.Constant) and value.orelse.value == "attended"
            and "live" in ast.unparse(value.test)
            and not isinstance(value.test, ast.UnaryOp)):
        return "from_live"
    return ast.unparse(value)


def test_every_cli_build_supervisor_call_passes_execution_mode():
    calls = _cli_build_supervisor_calls()
    # The import-fallback shim only forwards **kwargs to the real function.
    shim = [c for c in calls if [k.arg for k in c[1].keywords] == [None]]
    assert [name for name, _ in shim] == ["build_supervisor"]

    direct = [c for c in calls if c not in shim]
    for name, call in direct:
        where = f"{name} (cli.py:{call.lineno})"
        assert name in _CLI_MODES, f"unclassified build_supervisor call in {where}"
        passed = {k.arg: k.value for k in call.keywords}
        assert "execution_mode" in passed, f"no execution_mode in {where}"
        assert _mode_of(passed["execution_mode"]) == _CLI_MODES[name], where
    assert {name for name, _ in direct} == set(_CLI_MODES)
    assert len(direct) == 16


class _Built(Exception):
    """Stops a CLI verb right after it builds the supervisor."""


@pytest.fixture
def recorded_build(monkeypatch) -> dict:
    seen: dict = {}

    def _record(**kwargs: Any):
        seen.update(kwargs)
        raise _Built

    class _FakeStdio:
        live_execution = True

        def __init__(self, *_a: Any, **_k: Any) -> None:
            pass

    monkeypatch.setattr("hydra_core.supervisor.build_supervisor", _record)
    monkeypatch.setattr("hydra_core.dispatcher.MCPStdioDispatcher", _FakeStdio)
    monkeypatch.setattr(
        "hydra_core.eights.attestation.EightsAttestor.replay_pending_async",
        lambda self: None)
    return seen


@pytest.mark.parametrize("live,expected", [(True, "detached"), (False, "attended")])
def test_cmd_run_picks_execution_mode_from_live(recorded_build, tmp_path, live, expected,
                                                monkeypatch):
    from hydra_core import cli

    monkeypatch.setenv('HYDRA_ALLOW_DETACHED', '1')
    args = Namespace(goal="build the feature", live=live, project=str(tmp_path),
                     squad=None, verbose=False)
    with pytest.raises(_Built):
        cli._cmd_run(args)
    assert recorded_build["execution_mode"] == expected


@pytest.mark.parametrize("live,expected", [(True, "detached"), (False, "attended")])
def test_cmd_resume_picks_execution_mode_from_live(recorded_build, tmp_path, live, expected):
    from hydra_core import cli

    args = Namespace(live=live, gate_only=False, verbose=False)
    with pytest.raises(_Built):
        cli._cmd_resume_locked(args, tmp_path, str(uuid4()), "approve", None)
    assert recorded_build["execution_mode"] == expected


@pytest.mark.parametrize("live", [True, False])
def test_cmd_ingest_locked_builds_detached(recorded_build, tmp_path, live):
    from hydra_core import cli

    args = Namespace(live=live, verbose=False)
    with pytest.raises(_Built):
        cli._cmd_ingest_locked(args, tmp_path, str(uuid4()), [])
    assert recorded_build["execution_mode"] == "detached"
