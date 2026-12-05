"""Doc pins for Hydra#230: planner rule + operator SKILL note must exist."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKILL = ROOT / "plugins" / "hydra" / "skills" / "run" / "SKILL.md"
COV = ROOT / "covenant" / "plan-author.cov"
AGENT = ROOT / "plugins" / "hydra" / "agents" / "plan-author.md"

REASONS = (
    "wrong_branch",
    "detached_head",
    "base_not_ancestor",
    "base_sha_unknown",
    "worktree_unavailable",
    "landing_branch_changed",
)


def _flat(path: Path) -> str:
    return " ".join(path.read_text(encoding="utf-8").split())


def test_skill_note_names_every_reason() -> None:
    text = _flat(SKILL)
    for reason in REASONS:
        assert f"`{reason}`" in text, reason
    assert "check out the named branch" in text
    assert "re-finalize" not in text
    assert "refinalize" not in text.replace("-", "").lower()
    assert "preserved_branch" in text
    assert "new workflow" in text


def test_plan_author_rule_in_source_and_generated() -> None:
    for path in (COV, AGENT):
        text = _flat(path)
        assert "every engineering DEV_TASK step sets `target_branch` and `base_sha`" in text, path
        assert "the same pair is valid on every step" in text, path
