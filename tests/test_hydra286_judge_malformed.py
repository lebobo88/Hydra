"""Hydra#286: a judge result with no usable outcome is refused, not a revise.

Hermetic: the fake dispatcher; no daemons, no network.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from hydra_core import host_bridge
from hydra_core.telemetry import trace_path
from mcp_servers.hydra_control import server

from tests.test_dispatch_seam_w1_2 import (
    _eng_env, _eng_state, _install, _run_step, _run_submit,
)
from tests.test_host_bridge import FakeDispatcher, _begin


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("HYDRA_ATTENDED_SMOKE_MODE", "sync")
    monkeypatch.setattr(host_bridge, "_run_smoke",
                        lambda *a, **k: ("pass", "fake smoke pass"))


def _judge_call():
    return "judge-run-1-stage-1-att-1-0"


def _to_judge(tmp_path, disp=None, **disp_kw):
    disp = disp or FakeDispatcher(**disp_kw)
    res = _begin(disp, tmp_path)
    cfile = res["cursor_path"]
    res = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key="generate-0",
        result={"text": "edited foo.py"})
    assert res["state"] == "await_judge", res
    return disp, cfile


def _submit(disp, cfile, result):
    return host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key=_judge_call(), result=result)


def _verdicts(disp):
    return [a for _s, t, a, _q in disp.calls if t == "record_verdict"]


def _events(root, kind):
    p = trace_path(root, "wf-1")
    rows = [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines()
            if ln.strip()]
    return [r for r in rows if r.get("kind") == kind]


@pytest.mark.parametrize("bad", [
    {"text": "the judge says pass", "cost_usd": 0.02},
    {"outcome": "approved", "judge_producer": "codex"},
    {"outcome": "", "verdict": None},
    {"outcome": ["pass"]},
])
def test_malformed_result_is_refused_and_cursor_unchanged(tmp_path, bad):
    disp, cfile = _to_judge(tmp_path)
    before = Path(cfile).read_bytes()

    res = _submit(disp, cfile, bad)

    assert res["ok"] is False
    assert res["error"] == "judge_result_missing_outcome"
    assert res["state"] == "await_judge"
    assert res["host_action"]["call_key"] == _judge_call()
    assert Path(cfile).read_bytes() == before
    assert _verdicts(disp) == []
    assert len(_events(tmp_path, "attended.judge_result_malformed")) == 1

    # The SAME call_key is then accepted.
    res = _submit(disp, cfile, {"outcome": "pass", "judge_producer": "codex"})
    assert res["status"] == "complete", res
    assert [v["outcome"] for v in _verdicts(disp)] == ["pass"]


@pytest.mark.parametrize("field", ["outcome", "verdict"])
def test_valid_pass_behaves_as_before(tmp_path, field):
    disp, cfile = _to_judge(tmp_path)
    res = _submit(disp, cfile, {field: "pass", "judge_producer": "codex"})
    assert res["status"] == "complete", res
    assert _verdicts(disp)[0]["judge_producer"] == "codex"


def test_valid_revise_behaves_as_before(tmp_path):
    disp, cfile = _to_judge(tmp_path)
    res = _submit(disp, cfile, {"outcome": "revise", "critique_md": "fix it",
                                "judge_producer": "codex"})
    assert res["state"] == "await_generate"
    assert res["host_action"]["call_key"] == "generate-1"
    assert _verdicts(disp)[0]["outcome"] == "revise"


@pytest.mark.parametrize("cross", [True, False])
def test_missing_producer_is_recorded_unknown(tmp_path, cross):
    disp, cfile = _to_judge(tmp_path, required_cross_vendor=cross)
    res = _submit(disp, cfile, {"outcome": "pass"})

    verdict = _verdicts(disp)[0]
    assert verdict["judge_producer"] == "unknown"
    assert verdict["score_json"]["_cross_vendor"] is False
    assert verdict["score_json"].get("_judge_degraded", False) is cross
    if cross:
        # Unknown is not proven cross-vendor.
        assert res["status"] == "surfaced", res
        assert "not reported" in res["error"]
    else:
        assert res["status"] == "complete", res


class _RejectsUnknown(FakeDispatcher):
    """pp's ProducerSchema refuses a non-vendor judge_producer."""

    def call_mcp(self, server_name, tool, args, *a, **kw):
        if tool == "record_verdict" and args.get("judge_producer") == "unknown":
            self.calls.append((server_name, tool, dict(args), None))
            return {"status": "failed", "error": (
                'producer "unknown" is not a vendor id. Expected one of ...')}
        return super().call_mcp(server_name, tool, args, *a, **kw)


@pytest.mark.parametrize("cross", [True, False])
def test_pp_rejecting_unknown_producer_is_host_correctable(tmp_path, cross):
    disp, cfile = _to_judge(
        tmp_path, disp=_RejectsUnknown(required_cross_vendor=cross))

    res = _submit(disp, cfile, {"outcome": "pass"})
    assert res["retryable"] is True, res
    assert res["state"] == "await_judge"
    assert host_bridge.load_cursor(cfile)["error"] is None

    res = _submit(disp, cfile, {"outcome": "pass", "judge_producer": "codex"})
    assert res["status"] == "complete", res


def test_cli_submit_passes_the_error_through(tmp_path, monkeypatch, capsys):
    state, _task = _eng_state()
    wf = str(state.workflow_id)
    _install(monkeypatch, state, {})
    root, _target = _eng_env(monkeypatch, tmp_path)
    step = _run_step(root, wf, capsys)
    judged = _run_submit(root, wf, step["run_id"], "generate-0",
                         {"text": "x", "cost_usd": 0.0, "model": "m"}, capsys)
    cfile = Path(step["cursor_path"])
    before = cfile.read_bytes()

    out = _run_submit(root, wf, step["run_id"], judged["host_action"]["call_key"],
                      {"text": "looks fine"}, capsys)

    assert out["ok"] is False
    assert out["error"] == "judge_result_missing_outcome"
    assert out["state"] == "await_judge"
    assert cfile.read_bytes() == before


def test_mcp_transport_passes_the_error_through(monkeypatch):
    payload = {"ok": False, "error": "judge_result_missing_outcome"}
    monkeypatch.setattr(
        server.subprocess, "run",
        lambda cmd, **kw: subprocess.CompletedProcess(
            cmd, 0, json.dumps(payload), ""))
    assert server._run_cli_json(
        ["submit-host-result"], timeout_s=5, err_label="submit") == payload
