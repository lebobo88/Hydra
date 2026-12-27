"""Hydra#205: `dispatch_judge` retries an empty/malformed critique response.

Only a ``bad_response`` failure is retried; every other failure is raised after
a single critique call, as before.
"""
from __future__ import annotations

import json
from pathlib import Path
from uuid import uuid4

import pytest

from hydra_core import telemetry
from hydra_core.judge.dispatcher import (
    JudgeDispatchError,
    _bad_response_retries,
    dispatch_judge,
)
from hydra_core.state import BudgetLedger, HydraState


hydra_root = Path(__file__).resolve().parents[1]
retries_var = "HYDRA_JUDGE_BAD_RESPONSE_RETRIES"
rubric = "plan-decomposition-quality@1"
malformed_error = (
    "critique response missing valid outcome/verdict; "
    'got None in parsed keys=["type"]'
)
good_verdict = {
    "outcome": "pass",
    "critique_md": "The plan decomposes the goal into verifiable steps. " * 3,
    "score_json": {"decomposition": 0.9},
}


class _ScriptedClient:
    """Works through a scripted list of exceptions and results, recording calls."""

    def __init__(self, *script):
        self.script = list(script)
        self.received: list[dict] = []

    @property
    def calls(self) -> int:
        return len(self.received)

    def critique(self, *, vendor, artifact_text, rubric_md):
        self.received.append(
            {"vendor": vendor, "artifact_text": artifact_text, "rubric_md": rubric_md}
        )
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


@pytest.fixture(autouse=True)
def _default_retry_setting(monkeypatch):
    monkeypatch.delenv(retries_var, raising=False)


def _dispatch(client, trace_root, workflow_id=None):
    return dispatch_judge(
        envelope={"id": str(uuid4()), "type": "PLAN", "origin_squad": "planning"},
        rubric_id=rubric,
        judge_vendor="codex",
        workflow_id=workflow_id or uuid4(),
        client=client,
        trace_root=trace_root,
    )


def _retry_events(trace_root, workflow_id) -> list[dict]:
    path = Path(trace_root) / ".hydra" / str(workflow_id) / "trace.jsonl"
    if not path.exists():
        return []
    # Blank lines are skipped: the trace writer emits "\r\r\n" on Windows.
    lines = path.read_text(encoding="utf-8").splitlines()
    records = [json.loads(line) for line in lines if line.strip()]
    return [r for r in records if r["kind"] == "judge.bad_response_retry"]


def test_bad_response_then_pass_is_retried_and_traced(tmp_path):
    client = _ScriptedClient(Exception(malformed_error), good_verdict)
    wf = uuid4()

    verdict = _dispatch(client, tmp_path, wf)

    assert verdict.outcome == "pass"
    assert client.calls == 2
    assert client.received[0] == client.received[1]
    events = _retry_events(tmp_path, wf)
    assert len(events) == 1
    assert {"workflow_id", "vendor", "rubric_id", "attempt"} <= set(events[0])
    assert events[0]["workflow_id"] == str(wf)
    assert events[0]["vendor"] == "codex"
    assert events[0]["rubric_id"] == rubric
    assert events[0]["attempt"] == 1


def test_bad_response_twice_raises(tmp_path):
    last = Exception(malformed_error)
    client = _ScriptedClient(Exception(malformed_error), last)

    with pytest.raises(JudgeDispatchError) as info:
        _dispatch(client, tmp_path)

    assert info.value.reason == "bad_response"
    assert info.value.retryable is False
    assert info.value.vendor == "codex"
    assert info.value.rubric_id == rubric
    assert str(info.value) == (
        f"critique call failed (vendor=codex, rubric={rubric}): {malformed_error}"
    )
    assert info.value.__cause__ is last
    assert client.calls == 2
    assert client.received[0] == client.received[1]


def test_zero_retries_disables_the_retry(tmp_path, monkeypatch):
    monkeypatch.setenv(retries_var, "0")
    client = _ScriptedClient(Exception(malformed_error), good_verdict)
    wf = uuid4()

    with pytest.raises(JudgeDispatchError) as info:
        _dispatch(client, tmp_path, wf)

    assert info.value.reason == "bad_response"
    assert client.calls == 1
    assert _retry_events(tmp_path, wf) == []


def test_two_retries_then_pass(tmp_path, monkeypatch):
    monkeypatch.setenv(retries_var, "2")
    client = _ScriptedClient(
        Exception(malformed_error), Exception(malformed_error), good_verdict
    )
    wf = uuid4()

    verdict = _dispatch(client, tmp_path, wf)

    assert verdict.outcome == "pass"
    assert client.calls == 3
    assert all(call == client.received[0] for call in client.received)
    assert [e["attempt"] for e in _retry_events(tmp_path, wf)] == [1, 2]


def test_timeout_is_not_retried(tmp_path):
    client = _ScriptedClient(Exception("critique timed out after 900s"), good_verdict)

    with pytest.raises(JudgeDispatchError) as info:
        _dispatch(client, tmp_path)

    assert info.value.reason == "timeout"
    assert info.value.retryable is True
    assert client.calls == 1


@pytest.mark.parametrize(
    ("message", "reason", "retryable"),
    [
        ("429 usage limit reached", "quota", True),
        ("request timed out", "timeout", True),
        ("IneligibleTierError: tier unsupported", "ineligible_tier", False),
        ("MCP server pp_codex not found", "tool_failed", False),
        ("something odd happened", "unknown", False),
    ],
)
def test_other_reasons_raise_after_one_call(
    tmp_path, monkeypatch, message, reason, retryable
):
    monkeypatch.setenv(retries_var, "2")
    client = _ScriptedClient(Exception(message), good_verdict)
    wf = uuid4()

    with pytest.raises(JudgeDispatchError) as info:
        _dispatch(client, tmp_path, wf)

    assert info.value.reason == reason
    assert info.value.retryable is retryable
    assert str(info.value) == (
        f"critique call failed (vendor=codex, rubric={rubric}): {message}"
    )
    assert client.calls == 1
    assert _retry_events(tmp_path, wf) == []


def test_telemetry_failure_does_not_change_the_result(tmp_path, monkeypatch):
    def _boom(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(telemetry, "emit", _boom)
    client = _ScriptedClient(Exception(malformed_error), good_verdict)

    assert _dispatch(client, tmp_path).outcome == "pass"
    assert client.calls == 2


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(None, 1), ("", 1), ("abc", 1), ("-3", 1), ("0", 0), ("2", 2)],
)
def test_env_parser(monkeypatch, raw, expected):
    if raw is not None:
        monkeypatch.setenv(retries_var, raw)
    assert _bad_response_retries() == expected


# --------------------------------------------------------------------------- #
# Plan-gate path                                                              #
# --------------------------------------------------------------------------- #

class _StubDispatcher:
    allow_offline_mcp_dispatch = True

    def __init__(self, project_root: Path):
        self.project_root = project_root

    def call_mcp(self, server, tool, args, **_kw):
        return {"status": "done", "tool": tool, "result": {"ok": True}}

    def spawn_subprocess(self, cmd, env=None):
        return {"status": "done", "stdout": "", "stderr": ""}

    def emit_claude_prompt(self, prompt, agent=None):
        return {"status": "done", "agent": agent, "summary": "stub"}

    def invoke_claude_skill(self, skill, args):
        return {"status": "done", "skill": skill, "summary": "stub"}


def test_plan_gate_records_a_real_verdict_after_retry(tmp_path, monkeypatch):
    from hydra_core.supervisor import _PurePythonRunner, build_supervisor

    client = _ScriptedClient(Exception(malformed_error), good_verdict)
    sup = build_supervisor(
        project_root=hydra_root,
        dispatcher=_StubDispatcher(tmp_path),
        critique_client=client,
        force_pure_python=True,
    )
    assert isinstance(sup, _PurePythonRunner)
    plan_judge = dict(sup.steps)["plan_judge"]

    # Record which root the dispatcher traced to, then write under tmp_path.
    real_emit = telemetry.emit
    roots: list[Path] = []

    def _spy(project_root, workflow_id, kind, payload):
        roots.append(Path(project_root))
        real_emit(tmp_path, workflow_id, kind, payload)

    monkeypatch.setattr(telemetry, "emit", _spy)
    monkeypatch.chdir(tmp_path)  # so the cwd fallback differs from the passed root

    state = HydraState(root_goal="ship the widget", budget=BudgetLedger(budget_usd=100.0))
    state.plan_status = "drafted"
    state.plan_revision = 1
    state.plan_ref = {
        "id": str(uuid4()),
        "type": "PLAN",
        "workflow_id": str(state.workflow_id),
        "origin_squad": "planning",
        "target_squad": "hydra",
        "rigor": "standard",
        "goal_restatement": "ship the widget",
        "summary": "ship the widget",
        "steps": [
            {"step_id": "s1", "description": "build the widget",
             "target_squad": "engineering", "envelope_type": "DEV_TASK",
             "priority": "P2"},
        ],
    }

    patch = plan_judge(state)

    assert patch["pending_hitl"]["plan_detail"]["verdict_outcome"] == "pass"
    assert [v["outcome"] for v in patch["verdicts"]] == ["pass"]
    assert client.calls == 2
    assert client.received[0] == client.received[1]
    assert roots == [hydra_root]
