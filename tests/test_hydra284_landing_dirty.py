"""Hydra#284: dirty landing checkout -- overlap refusal and step warning.

Hermetic: tmp git repos + the fake dispatcher; no daemons, no network.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from hydra_core import host_bridge

from tests.test_hydra230_landing_guard import (
    RUN, _begin, _commit, _events, _g, _out,
)
from tests.test_hydra230_landing_guard import _env, repo  # noqa: F401 -- fixtures


def _open(repo):
    """Open a stage and let the engineer change x.txt and add new.txt."""
    disp, res = _begin(repo)
    wt = Path(res["host_action"]["cwd"])
    (wt / "x.txt").write_text("from engineer\n", encoding="utf-8")
    (wt / "new.txt").write_text("engineer new\n", encoding="utf-8")
    return disp, res


def _finish(disp, res):
    cfile = res["cursor_path"]
    host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key="generate-0",
        result={"text": "edited x.txt"})
    return host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key=f"judge-{RUN}-stage-1-att-1-0",
        result={"outcome": "pass", "judge_producer": "codex"})


def _snapshot(repo):
    # The engine's own untracked state dirs are not operator changes.
    status = _g(["status", "--porcelain", "--", ".", ":(exclude).hydra",
                 ":(exclude).harness"], repo).stdout
    return (_out(["rev-parse", "HEAD"], repo), status,
            {p.name: p.read_bytes() for p in repo.iterdir() if p.is_file()})


@pytest.fixture()
def base(repo):
    _commit(repo, "x.txt")
    _commit(repo, "other.txt")
    return repo


@pytest.mark.parametrize("dirty, stage", [
    ("x.txt", False),      # unstaged edit of a path the branch changes
    ("x.txt", True),       # staged edit
    ("new.txt", False),    # untracked file at a path the branch adds
])
def test_overlap_is_refused_and_repo_unchanged(base, dirty, stage):
    disp, res = _open(base)
    (base / dirty).write_text("operator work\n", encoding="utf-8")
    if stage:
        _g(["add", dirty], base)
    before = _snapshot(base)

    res = _finish(disp, res)

    assert res["merge"]["merged"] is False, res
    assert res["merge"]["error"] == "landing_dirty_overlap"
    assert res["merge"]["paths"] == [dirty]
    assert res["stage_outcome"] == "pass_unlanded"
    assert dirty in res["error"]
    assert _snapshot(base) == before
    branch = res["preserved_branch"]
    assert _out(["show", f"{branch}:x.txt"], base) == "from engineer"
    assert _events(base, "attended.landing_dirty_overlap")[0]["paths"] == [dirty]


def test_dirty_without_overlap_merges(base):
    disp, res = _open(base)
    (base / "other.txt").write_text("operator work\n", encoding="utf-8")
    (base / "scratch.txt").write_text("untracked\n", encoding="utf-8")

    res = _finish(disp, res)

    assert res["merge"]["merged"] is True, res
    assert (base / "x.txt").read_text(encoding="utf-8") == "from engineer\n"
    assert (base / "other.txt").read_text(encoding="utf-8") == "operator work\n"
    assert (base / "scratch.txt").exists()


def test_clean_checkout_merges_without_warning(base):
    disp, res = _open(base)
    assert "landing_dirty" not in res
    assert _events(base, "attended.landing_dirty") == []

    res = _finish(disp, res)

    assert res["merge"]["merged"] is True, res
    assert "paths" not in res["merge"]


def test_commits_on_head_since_open_are_not_overlap(base):
    disp, res = _open(base)
    _commit(base, "later.txt")
    (base / "later.txt").write_text("operator work\n", encoding="utf-8")

    res = _finish(disp, res)

    assert res["merge"]["merged"] is True, res


def test_step_warns_on_tracked_changes_only(base):
    (base / "other.txt").write_text("operator work\n", encoding="utf-8")
    (base / "scratch.txt").write_text("untracked\n", encoding="utf-8")

    _disp, res = _begin(base)

    assert res["status"] == "awaiting_host", res  # non-blocking
    assert res["landing_dirty"] == ["other.txt"]
    assert _events(base, "attended.landing_dirty")[0]["paths"] == ["other.txt"]


def test_merge_branch_back_refuses_overlap(base):
    _g(["checkout", "-b", "work"], base)
    (base / "x.txt").write_text("branch\n", encoding="utf-8")
    _g(["commit", "-am", "b", "--no-verify"], base)
    _g(["checkout", "main"], base)
    (base / "x.txt").write_text("operator work\n", encoding="utf-8")
    before = _snapshot(base)

    merge = host_bridge._merge_branch_back(str(base), "work")

    assert merge["error"] == "landing_dirty_overlap"
    assert merge["paths"] == ["x.txt"]
    assert merge["merged"] is False
    assert _snapshot(base) == before
