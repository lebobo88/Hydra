"""W4.1 f2: `hydra consult open|close|list` and the hydra.consult.* MCP verbs.

Hermetic: tmp_path is the project root, the head resolver is monkeypatched,
the MCP tests swap server._run_cli_json for an in-process shim that calls the
CLI entry point, and subprocess / graph entry points raise if touched.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from hydra_core import cli, consult, curated_cli, gate_clearing, head_registry
from hydra_core.head_registry import HeadResolution
from hydra_core.inproc_tool_catalog import HYDRA_CONTROL_TOOL_SPECS

REPO_ROOT = Path(__file__).resolve().parents[1]
SQUAD = "legal-compliance"
VERBS = ("hydra.consult.open", "hydra.consult.close", "hydra.consult.list")


def _res(agent: str) -> HeadResolution:
    return HeadResolution(squad=SQUAD, head="papinian", plugin="hydra",
                          agent_name=agent.split(":")[-1], qualified_name=agent,
                          agent_path=None, rule="slug")


def _boom(*_a: Any, **_k: Any) -> Any:
    raise AssertionError("forbidden call in consult verb tests")


@pytest.fixture
def agent(monkeypatch):
    box = {"v": "hydra:papinian"}
    monkeypatch.setattr(head_registry, "resolve_head",
                        lambda s, hd, **kw: _res(box["v"]))
    monkeypatch.setattr(subprocess, "run", _boom)
    monkeypatch.setattr(subprocess, "Popen", _boom)
    from hydra_core import supervisor
    monkeypatch.setattr(supervisor, "build_supervisor", _boom)
    return box


@pytest.fixture
def server(agent, monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location(
        "hydra_control_server_consult_verbs",
        REPO_ROOT / "mcp_servers" / "hydra_control" / "server.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    def shim(cli_args, *, timeout_s, err_label, workflow_id=None,
             keep_operator_key=False):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(list(cli_args))
        if rc != 0:  # mirrors the real transport: only stderr survives
            return {"ok": False, "error": f"{err_label}_failed",
                    "workflow_id": workflow_id, "detail": err.getvalue()[-2000:]}
        return json.loads(out.getvalue())

    monkeypatch.setattr(mod, "_run_cli_json", shim)
    return mod


def _cli(tmp_path, capsys, *argv: str) -> tuple[int, dict]:
    rc = cli.main(["--project", str(tmp_path), "consult", *argv])
    out = capsys.readouterr().out
    return rc, json.loads(out)


def _q(tmp_path, text="what is the rule?") -> str:
    p = tmp_path / "q.txt"
    p.write_text(text, encoding="utf-8")
    return f"@{p}"


def _open_cli(tmp_path, capsys):
    return _cli(tmp_path, capsys, "open", "--squad", SQUAD, "--head", "papinian",
                "--question", _q(tmp_path))


def test_cli_open_close_list_roundtrip(agent, tmp_path, capsys):
    rc, opened = _open_cli(tmp_path, capsys)
    assert rc == 0 and opened["ok"] is True
    cid = opened["consult_id"]
    ans = tmp_path / "a.txt"
    ans.write_text("the answer", encoding="utf-8")
    rc, closed = _cli(tmp_path, capsys, "close", cid, "--answer", f"@{ans}",
                      "--cost-usd", "0.01", "--tokens-in", "5", "--tokens-out", "7")
    assert rc == 0 and closed["ok"] is True and closed["status"] == "closed"
    assert closed["escalate"] is False
    rc, listed = _cli(tmp_path, capsys, "list")
    assert rc == 0 and listed["ok"] is True
    assert [e["consult_id"] for e in listed["consults"]] == [cid]
    assert listed["consults"][0]["status"] == "closed"
    assert (tmp_path / ".hydra" / "consults" / cid / "question.md").read_text(
        encoding="utf-8") == "what is the rule?"


def test_cli_open_success_shape(agent, tmp_path, capsys):
    rc, r = _open_cli(tmp_path, capsys)
    assert rc == 0
    assert set(r) == {"ok", "escalate", "consult_id", "agent_type", "prompt", "ticket"}
    assert r["escalate"] is False and r["agent_type"] == "hydra:papinian"


def test_cli_open_escalation_shape(agent, tmp_path, capsys):
    agent["v"] = "hydra:engineer"
    rc, r = _open_cli(tmp_path, capsys)
    assert rc == 0  # escalate true is still ok
    assert set(r) == {"ok", "escalate", "consult_id", "escalation"}
    assert r["escalate"] is True and "agent_type" not in r and "prompt" not in r


def test_mcp_open_success_shape(server, tmp_path):
    h = server._tool_handlers()["hydra.consult.open"]
    r = h({"squad": SQUAD, "head": "papinian", "question": "@not-a-file.txt",
           "project": str(tmp_path)})
    assert set(r) == {"ok", "escalate", "consult_id", "agent_type", "prompt", "ticket"}
    assert r["ok"] is True and r["escalate"] is False
    # '@'-prefixed question text is data, never a path the CLI reads.
    q = (tmp_path / ".hydra" / "consults" / r["consult_id"] / "question.md")
    assert q.read_text(encoding="utf-8") == "@not-a-file.txt"


def test_mcp_open_escalation_shape(server, agent, tmp_path):
    agent["v"] = "hydra:judge-spec"
    h = server._tool_handlers()["hydra.consult.open"]
    r = h({"squad": SQUAD, "head": "papinian", "question": "q",
           "project": str(tmp_path)})
    assert set(r) == {"ok", "escalate", "consult_id", "escalation"}
    assert r["ok"] is True and r["escalate"] is True
    assert "agent_type" not in r and "prompt" not in r


def test_cli_close_tools_used_file_scope(agent, tmp_path, capsys):
    cid = _open_cli(tmp_path, capsys)[1]["consult_id"]
    tools = tmp_path / "tools.json"
    tools.write_text(json.dumps(["Write"]), encoding="utf-8")
    ans = tmp_path / "a.txt"
    ans.write_text("a", encoding="utf-8")
    rc, r = _cli(tmp_path, capsys, "close", cid, "--answer", f"@{ans}",
                 "--cost-usd", "0.0", "--tools-used", f"@{tools}")
    assert rc == 0 and r["ok"] is True and r["escalate"] is True
    assert r["escalation"]["trigger"] == "write_attempt"
    # a read-only list does not escalate (second consult)
    cid2 = _open_cli(tmp_path, capsys)[1]["consult_id"]
    tools.write_text(json.dumps(["Read"]), encoding="utf-8")
    rc, r2 = _cli(tmp_path, capsys, "close", cid2, "--answer", f"@{ans}",
                  "--cost-usd", "0.0", "--tools-used", f"@{tools}")
    assert rc == 0 and r2["escalate"] is False and r2["status"] == "closed"
    # non-list JSON is refused with exit 1
    cid3 = _open_cli(tmp_path, capsys)[1]["consult_id"]
    tools.write_text(json.dumps({"a": 1}), encoding="utf-8")
    rc, r3 = _cli(tmp_path, capsys, "close", cid3, "--answer", f"@{ans}",
                  "--cost-usd", "0.0", "--tools-used", f"@{tools}")
    assert rc == 1 and r3["ok"] is False


def test_cli_lock_timeout_maps_to_consult_state_locked(agent, tmp_path, capsys,
                                                       monkeypatch, server):
    monkeypatch.setattr(consult, "open_consult", lambda *a, **k: (_ for _ in ()).throw(
        TimeoutError("busy")))
    rc, r = _open_cli(tmp_path, capsys)
    assert rc == 1 and r == {"ok": False, "error": "consult_state_locked"}
    capsys.readouterr()
    # and through the MCP transport (refusal recovered from stderr detail)
    out = server._tool_handlers()["hydra.consult.open"](
        {"squad": SQUAD, "head": "papinian", "question": "q",
         "project": str(tmp_path)})
    assert out == {"ok": False, "error": "consult_state_locked"}


def test_mcp_consult_handlers_shape(server, agent, tmp_path):
    handlers = server._tool_handlers()
    assert set(VERBS) <= set(handlers)
    p = str(tmp_path)
    opened = handlers["hydra.consult.open"](
        {"squad": SQUAD, "head": "papinian", "question": "q", "project": p})
    cid = opened["consult_id"]
    closed = handlers["hydra.consult.close"](
        {"consult_id": cid, "answer": "a", "cost_usd": 0.01, "tokens_in": 1,
         "tokens_out": 2, "tools_used": ["Read"], "emitted_envelopes": [],
         "project": p})
    assert closed["ok"] is True and closed["status"] == "closed"
    assert set(closed) == {"ok", "consult_id", "status", "answer_ref", "cost_usd",
                           "escalate", "reason", "suggested", "escalation"}
    listed = handlers["hydra.consult.list"]({"project": p})
    assert listed["ok"] is True and listed["consults"][0]["consult_id"] == cid
    # validation and refusals come back as {ok: False, error}
    assert handlers["hydra.consult.open"]({"squad": SQUAD})["ok"] is False
    assert handlers["hydra.consult.close"]({"consult_id": cid, "answer": "a"})["ok"] is False
    refused = handlers["hydra.consult.close"](
        {"consult_id": "nope", "answer": "a", "cost_usd": 0, "project": p})
    assert refused["ok"] is False and refused["error"] == "invalid_consult_id"

    def raising(*_a, **_k):
        raise RuntimeError("kaboom")
    server._run_cli_json = raising
    r = handlers["hydra.consult.list"]({"project": p})
    assert r["ok"] is False and "kaboom" in r["error"]


def test_control_tool_to_cli_covers_handlers(server):
    assert set(curated_cli.CONTROL_TOOL_TO_CLI) == set(server._tool_handlers())
    assert curated_cli.CONTROL_TOOL_TO_CLI["hydra.consult.open"] == "consult open"
    assert curated_cli.CONTROL_TOOL_TO_CLI["hydra.consult.close"] == "consult close"
    assert curated_cli.CONTROL_TOOL_TO_CLI["hydra.consult.list"] == "consult list"
    assert not [v for v in curated_cli.CURATED_VERBS.values() if "consult" in v]
    assert "consult" not in curated_cli.CURATED_VERBS


def test_consult_verbs_not_gate_clearing():
    for verb in VERBS:
        cls = gate_clearing.classify("hydra_control", verb)
        assert cls is not None and cls.kind == "not_gate_clearing", verb
        assert cls.reason == ("does not clear a HITL, evolution, breaker, "
                              "quarantine, lock or constitution gate")
        assert not gate_clearing.is_gate_clearing("hydra_control", verb)


def test_open_description_says_do_not_spawn():
    desc = HYDRA_CONTROL_TOOL_SPECS["hydra.consult.open"]["description"]
    assert "do not spawn" in desc
    assert "escalate: false" in desc and "escalate: true" in desc
    assert "agent_type" in desc and "prompt" in desc
    close = HYDRA_CONTROL_TOOL_SPECS["hydra.consult.close"]["description"]
    assert "NOT" in close and "plan" in close
    assert "RBAC-authorized" in close and "read-only" in close


def test_escalation_command_parses(agent, tmp_path, capsys):
    agent["v"] = "hydra:engineer"
    _, r = _open_cli(tmp_path, capsys)
    command = r["escalation"]["command"]
    assert command[:3] == ["python", "-m", "hydra_core.cli"]
    ns = cli.build_parser().parse_args(command[3:])
    assert ns.cmd == "plan" and ns.squad == SQUAD
    assert ns.goal == r["escalation"]["goal"]


def test_mcp_close_rejects_unconvertible_cost(server, tmp_path):
    def forbidden(*_a, **_k):
        raise AssertionError("_run_cli_json must not be called")
    server._run_cli_json = forbidden
    h = server._tool_handlers()["hydra.consult.close"]
    for bad in (10**400, float("nan")):
        r = h({"consult_id": "x", "answer": "a", "cost_usd": bad,
               "project": str(tmp_path)})
        assert r == {"ok": False, "error": "missing or invalid argument 'cost_usd'"}
    for k in ("tokens_in", "tokens_out"):
        r = h({"consult_id": "x", "answer": "a", "cost_usd": 0.1, k: True})
        assert r["ok"] is False
