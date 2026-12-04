"""Hydra#230 (C)(D)(E): begin_stage landing-base guard + merge landing guard.

Hermetic: tmp git repos + the fake dispatcher; no daemons, no network.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from hydra_core import host_bridge
from hydra_core.telemetry import trace_path

from tests.test_host_bridge import FakeDispatcher, _init_repo

WF = "wf-230"
RUN = "run-230"


def _g(args, cwd):
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True,
                          text=True, check=False)


def _out(args, cwd):
    r = _g(args, cwd)
    assert r.returncode == 0, (args, r.stderr)
    return r.stdout.strip()


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("HYDRA_ATTENDED_SMOKE_MODE", "sync")
    monkeypatch.setenv("HYDRA_WORKTREE_ROOT", str(tmp_path / "wt-root"))
    monkeypatch.setattr(host_bridge, "_run_smoke",
                        lambda *a, **k: ("pass", "fake smoke pass"))
    monkeypatch.setattr(host_bridge, "_capture_baseline_failures",
                        lambda *a, **k: [])


@pytest.fixture()
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    _init_repo(r)
    _g(["branch", "-M", "main"], r)
    return r


def _begin(repo, disp=None, **kw):
    disp = disp or FakeDispatcher()
    kw.setdefault("project_path", str(repo))
    res = host_bridge.begin_stage(
        disp, workflow_id=WF, run_id=RUN, request_text="do it",
        project_root=str(repo), **kw)
    return disp, res


def _commit(repo, name="x.txt"):
    (repo / name).write_text(name, encoding="utf-8")
    _g(["add", "-A"], repo)
    _g(["commit", "-m", name, "--no-verify"], repo)


def _events(repo, kind):
    p = trace_path(repo, WF)
    rows = [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines()
            if ln.strip()]
    return [r for r in rows if r.get("kind") == kind]


def _refused(res, reason):
    assert res["state"] == "wrong_base", res
    assert res["reason"] == reason, res


def _no_side_effects(repo, disp):
    assert disp.calls == []
    att = repo / ".hydra" / WF / "attended"
    assert not att.exists() or not list(att.iterdir())
    wtr = host_bridge.resolve_worktree_root(str(repo))
    assert not wtr.exists() or not list(wtr.iterdir())
    assert not host_bridge._stage_active_sentinel_path(repo).exists()


# ---- (C) wrong branch + refusal side effects ----

def test_wrong_branch_refused_with_no_side_effects(repo):
    head0 = _out(["rev-parse", "HEAD"], repo)
    _g(["checkout", "-b", "other"], repo)
    disp, res = _begin(repo, target_branch="main")
    _refused(res, "wrong_branch")
    assert res["expected"]["branch"] == "main"
    assert res["actual"]["branch"] == "other"
    assert res["actual"]["head_sha"] == head0
    ev = _events(repo, "attended.wrong_base")
    assert len(ev) == 1
    assert ev[0]["reason"] == "wrong_branch"
    assert ev[0]["expected"]["branch"] == "main"
    assert ev[0]["actual"]["branch"] == "other"
    assert ev[0]["actual"]["head_sha"] == head0
    _no_side_effects(repo, disp)
    assert _out(["symbolic-ref", "--short", "HEAD"], repo) == "other"
    assert _out(["rev-parse", "HEAD"], repo) == head0


# ---- ancestry ----

def test_base_equal_head_opens(repo):
    head = _out(["rev-parse", "HEAD"], repo)
    _, res = _begin(repo, target_branch="main", base_sha=head)
    assert res["state"] == "await_generate", res


def test_advanced_head_past_base_opens(repo):
    base = _out(["rev-parse", "HEAD"], repo)
    _commit(repo)
    assert _out(["rev-parse", "HEAD"], repo) != base
    _, res = _begin(repo, target_branch="main", base_sha=base)
    assert res["state"] == "await_generate", res


def test_sibling_without_base_refused_not_ancestor(repo):
    _g(["checkout", "-b", "feature"], repo)
    _commit(repo, "f.txt")
    feature_sha = _out(["rev-parse", "HEAD"], repo)
    _g(["checkout", "main"], repo)
    disp, res = _begin(repo, target_branch="main", base_sha=feature_sha)
    _refused(res, "base_not_ancestor")
    _no_side_effects(repo, disp)


def test_unknown_base_sha_refused(repo):
    disp, res = _begin(repo, base_sha="deadbeefdeadbeef")
    _refused(res, "base_sha_unknown")
    _no_side_effects(repo, disp)


# ---- detached ----

@pytest.mark.parametrize("pin_kind", ["target_branch", "base_sha"])
def test_detached_head_refused(repo, pin_kind):
    _g(["checkout", "--detach"], repo)
    head = _out(["rev-parse", "HEAD"], repo)
    pin = {"target_branch": "main"} if pin_kind == "target_branch" \
        else {"base_sha": head}
    disp, res = _begin(repo, **pin)
    _refused(res, "detached_head")
    _no_side_effects(repo, disp)


# ---- (D) worktree unavailable ----

def _variant_not_git(repo, tmp_path, monkeypatch):
    d = tmp_path / "plain"
    d.mkdir()
    return {"project_path": str(d)}


def _variant_no_isolate(repo, tmp_path, monkeypatch):
    return {"isolate": False}


def _variant_prov_none(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(host_bridge, "_provision_worktree", lambda *a, **k: None)
    return {}


_VARIANTS = [_variant_not_git, _variant_no_isolate, _variant_prov_none]


@pytest.mark.parametrize("variant", _VARIANTS)
def test_pinned_worktree_unavailable_refuses(repo, tmp_path, monkeypatch, variant):
    kw = variant(repo, tmp_path, monkeypatch)
    disp, res = _begin(repo, target_branch="main", **kw)
    _refused(res, "worktree_unavailable")
    assert disp.calls == []
    assert not host_bridge.cursor_path(repo, WF, RUN).exists()


@pytest.mark.parametrize("variant", _VARIANTS)
def test_unpinned_keeps_in_place_fallback(repo, tmp_path, monkeypatch, variant):
    kw = variant(repo, tmp_path, monkeypatch)
    disp, res = _begin(repo, **kw)
    assert res["state"] == "await_generate", res
    assert res["host_action"]["cwd"] == kw.get("project_path", str(repo))
    assert disp.count("start_stage") == 1


# ---- (E) landing_ref on cursors ----

def test_matching_open_records_landing_ref(repo):
    head = _out(["rev-parse", "HEAD"], repo)
    _, res = _begin(repo, target_branch="main", base_sha=head[:9])
    assert res["state"] == "await_generate", res
    cur = host_bridge.load_cursor(res["cursor_path"])
    assert cur["landing_ref"] == "branch:main"
    assert cur["landing_ref_version"] == 1
    assert cur["landing_branch"] == "main"
    assert res["host_action"]["isolated_worktree"] is True


def test_unpinned_open_records_landing_ref(repo):
    _, res = _begin(repo)
    cur = host_bridge.load_cursor(res["cursor_path"])
    assert res["host_action"]["isolated_worktree"] is True
    assert cur["landing_ref"] == "branch:main"
    assert cur["landing_ref_version"] == 1


def test_detached_landing_then_head_move_refuses_merge(repo):
    _g(["checkout", "--detach"], repo)
    head = _out(["rev-parse", "HEAD"], repo)
    _, res = _begin(repo)
    cur = host_bridge.load_cursor(res["cursor_path"])
    assert cur["landing_ref"] == f"detached:{head}" and len(head) == 40
    assert cur["landing_branch"] is None
    wt = Path(cur["worktree_path"])
    (wt / "new.txt").write_text("n", encoding="utf-8")
    _g(["commit", "--allow-empty", "-m", "move", "--no-verify"], repo)
    out = host_bridge._merge_worktree_back(
        cur["repo_root"], cur["worktree_path"], cur["branch"],
        landing_ref=cur["landing_ref"], check_landing=True)
    assert out["error"] == "landing_branch_changed"
    assert out["expected"] == f"detached:{head}"
    assert out["merged"] is False
    assert wt.exists()
    assert _g(["rev-parse", "--verify", cur["branch"]], repo).returncode == 0


def _wt_branch(repo):
    _, res = _begin(repo)
    cur = host_bridge.load_cursor(res["cursor_path"])
    (Path(cur["worktree_path"]) / "n.txt").write_text("n", encoding="utf-8")
    return cur


def test_legacy_cursor_without_version_merges_as_before(repo):
    cur = _wt_branch(repo)
    _g(["checkout", "-b", "elsewhere"], repo)
    # legacy: caller passes no landing_ref and no check_landing -> guard skipped
    out = host_bridge._merge_worktree_back(
        cur["repo_root"], cur["worktree_path"], cur["branch"])
    assert out["merged"] is True and out["error"] is None


def test_versioned_cursor_with_none_landing_ref_is_not_exempt(repo):
    cur = _wt_branch(repo)
    before = _out(["rev-parse", "HEAD"], repo)
    out = host_bridge._merge_worktree_back(
        cur["repo_root"], cur["worktree_path"], cur["branch"],
        landing_ref=None, check_landing=True)
    assert out["error"] == "landing_branch_changed", out
    assert out["merged"] is False
    assert _out(["rev-parse", "HEAD"], repo) == before


# ---- (d) real finalize path: _finalize is the caller ----

def test_finalize_refuses_merge_after_branch_switch(repo):
    disp, res = _begin(repo)
    cfile = res["cursor_path"]
    cur = host_bridge.load_cursor(cfile)
    wt = Path(cur["worktree_path"])
    attended = cur["branch"]
    (wt / "feature.txt").write_text("work", encoding="utf-8")

    res = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key="generate-0",
        result={"text": "edited feature.txt"})
    assert res["state"] == "await_judge", res
    # operator switches the repo to another branch mid-stage
    _g(["checkout", "-b", "other"], repo)
    br_after = _out(["symbolic-ref", "--short", "HEAD"], repo)
    head_after = _out(["rev-parse", "HEAD"], repo)
    main_head = _out(["rev-parse", "main"], repo)

    res = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key="judge-run-230-stage-1-att-1-0",
        result={"outcome": "pass", "judge_producer": "codex",
                "critique_md": "ok"})
    final = host_bridge.load_cursor(cfile)
    assert final["outcome"] == "landing_branch_changed", final
    assert final["merge"]["error"] == "landing_branch_changed"
    assert final["merge"]["expected"] == "branch:main"
    assert final["merge"]["actual"] == "branch:other"
    assert res["stage_outcome"] == "landing_branch_changed", res
    assert res["merge"]["error"] == "landing_branch_changed", res
    assert res["final_status"] == "surfaced"
    assert wt.exists(), "worktree must be preserved"
    assert _g(["rev-parse", "--verify", attended], repo).returncode == 0
    assert _out(["symbolic-ref", "--short", "HEAD"], repo) == br_after
    assert _out(["rev-parse", "HEAD"], repo) == head_after
    assert _out(["rev-parse", "main"], repo) == main_head
    merges = _out(["log", "--merges", "--format=%H", "--all"], repo)
    assert merges == "", "no merge commit may exist on any branch"


def test_finalize_still_merges_when_branch_unchanged(repo):
    disp, res = _begin(repo)
    cfile = res["cursor_path"]
    cur = host_bridge.load_cursor(cfile)
    (Path(cur["worktree_path"]) / "feature.txt").write_text("w", encoding="utf-8")
    host_bridge.submit_host_result(disp, cursor_file=cfile, call_key="generate-0",
                                   result={"text": "edited"})
    res = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key="judge-run-230-stage-1-att-1-0",
        result={"outcome": "pass", "judge_producer": "codex"})
    assert res["status"] == "complete", res
    assert res["merge"]["merged"] is True


# ---- retry: start_stage failure cleanup ----

class _StartStageBoom(FakeDispatcher):
    def call_mcp(self, server, tool, args, squad_id=None):
        if tool == "start_stage":
            self.calls.append((server, tool, dict(args), squad_id))
            raise RuntimeError("start_stage boom")
        return super().call_mcp(server, tool, args, squad_id)


def test_start_stage_failure_removes_early_worktree_and_reraises(repo):
    with pytest.raises(RuntimeError, match="start_stage boom"):
        _begin(repo, disp=_StartStageBoom(), target_branch="main")
    wtr = host_bridge.resolve_worktree_root(str(repo))
    assert not wtr.exists() or not list(wtr.iterdir())
    assert not host_bridge._stage_active_sentinel_path(repo).exists()
    tp = trace_path(repo, WF)
    assert not tp.exists() or _events(
        repo, "attended.worktree_cleanup_failed") == []


def test_start_stage_failure_reports_cleanup_failure_and_reraises(
        repo, monkeypatch):
    monkeypatch.setattr(
        host_bridge, "_remove_worktree",
        lambda root, path: {"removed": False, "error": "locked by AV"})
    with pytest.raises(RuntimeError, match="start_stage boom"):
        _begin(repo, disp=_StartStageBoom(), target_branch="main")
    ev = _events(repo, "attended.worktree_cleanup_failed")
    assert len(ev) == 1
    assert ev[0]["error"] == "locked by AV"
    assert ev[0]["worktree_path"]
