"""Hydra#101: the hydra_control MCP launch surfaces follow the engine policy."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from mcp_servers.hydra_control import server


@pytest.fixture
def popen_calls(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[list[str]]:
    monkeypatch.delenv("HYDRA_ALLOW_DETACHED", raising=False)
    monkeypatch.setattr(server, "_HYDRA_ROOT", tmp_path)
    calls: list[list[str]] = []

    class _RecordPopen:
        pid = 4321

        def __init__(self, cmd, **_kw) -> None:
            calls.append(list(cmd))

    monkeypatch.setattr(subprocess, "Popen", _RecordPopen)
    return calls


@pytest.mark.parametrize("goal", [
    "fix bug --repos agentsmith,theeights",
    "fix bug --fleet=agentsmith,theeights",
    "run this across the fleet of repos",
])
def test_launch_goal_text_fleet_mention_does_not_open_gate(
    goal: str, popen_calls: list[list[str]], tmp_path: Path
) -> None:
    out = server._launch_run(goal, squad=None, budget=None, workflow_id="wf-x")
    assert popen_calls == []
    assert out["ok"] is False
    assert out["error"] == "detached_disabled"
    assert out["reason"] == "no_authorization"
    assert out["detail"] and out["remediation"]
    assert not (tmp_path / ".hydra" / "wf-x").exists()


def test_launch_structured_fleet_allowed_without_env(
    popen_calls: list[list[str]],
) -> None:
    out = server._launch_run("fix bug", squad=None, budget=None,
                             workflow_id="wf-fleet", repos="agentsmith,theeights")
    assert out["ok"] is True, out
    argv = popen_calls[0]
    assert argv[argv.index("--repos") + 1] == "agentsmith,theeights"


def test_launch_env_allows_single_repo(
    popen_calls: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HYDRA_ALLOW_DETACHED", "1")
    out = server._launch_run("fix bug", squad=None, budget=None, workflow_id="wf-env")
    assert out["ok"] is True, out
    assert len(popen_calls) == 1


def test_goal_text_fleet_helpers_are_gone() -> None:
    source = Path(server.__file__).read_text(encoding="utf-8")
    assert "_FLEET_GOAL_RE" not in source
    assert "_is_fleet_goal" not in source


def test_launch_ingest_argv_names_the_continuation_transport(
    popen_calls: list[list[str]], tmp_path: Path
) -> None:
    out = server._launch_ingest(
        "wf-ing", [{"type": "DEV_TASK", "origin_squad": "garland", "id": "e1"}])
    assert out["ok"] is True, out
    argv = popen_calls[0]
    assert argv[argv.index("--transport") + 1] == "skill-continuation"
    # The payload sits where verify_skill_continuation looks: the child gets no
    # --project, so its project is its cwd, _HYDRA_ROOT.
    assert "--project" not in argv
    payload = Path(argv[argv.index("--envelopes") + 1])
    assert payload.parent == tmp_path / ".hydra" / "wf-ing"
