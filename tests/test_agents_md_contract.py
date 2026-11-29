"""AGENTS.md Hard Rule 9 (Engineering Execution Contract) stays attended-first."""

from __future__ import annotations

import re
from pathlib import Path

AGENTS_MD = Path(__file__).resolve().parents[1] / "AGENTS.md"


def _rule9() -> str:
    text = AGENTS_MD.read_text(encoding="utf-8")
    match = re.search(r"^9\. .*?(?=^\d+\. |^## |\Z)", text, re.MULTILINE | re.DOTALL)
    assert match, "AGENTS.md has no Hard Rule 9"
    return match.group(0)


def _sentences(text: str) -> list[str]:
    return re.split(r"(?<=[.!?])\s+", text)


def test_rule9_is_attended_and_self_contained() -> None:
    rule = _rule9()
    for banned in ("hydra-supervisor", "phase_batch_index"):
        assert banned not in rule, f"rule 9 must not mention {banned!r}"
    for needle in (
        "hydra.workflow.plan",
        "hydra.workflow.step",
        "hydra.workflow.submit_host_result",
        "hydra.workflow.finalize",
        "HYDRA_ALLOW_DETACHED=1",
        "worktree",
        "fleet",
    ):
        assert needle in rule, f"rule 9 missing {needle!r}"
    assert not re.search(
        r"direct engineering[^.]*hydra\.workflow\.launch", rule, re.IGNORECASE
    )


def test_rule9_lifecycle_order_and_launch_is_automation_only() -> None:
    rule = _rule9()
    order = [
        rule.index(name)
        for name in (
            "hydra.workflow.plan",
            "hydra.workflow.step",
            "hydra.workflow.submit_host_result",
            "hydra.workflow.finalize",
        )
    ]
    assert order == sorted(order), "lifecycle verbs out of order in rule 9"
    launch = [s for s in _sentences(rule) if "hydra.workflow.launch" in s]
    assert len(launch) == 1
    assert "automation-only" in launch[0]
    assert "HYDRA_ALLOW_DETACHED=1" in launch[0]


def test_agents_md_under_200_lines() -> None:
    lines = AGENTS_MD.read_text(encoding="utf-8").splitlines()
    assert len(lines) < 200
