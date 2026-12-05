"""Hydra#119: attended worktrees mirror gitignored ``squads/<name>`` links.

Hermetic: tmp_path git repos only; no real AIAPP_BASE / MarketBliss.
"""
from __future__ import annotations

import hashlib
import logging
import os
import stat
import subprocess
from pathlib import Path

import pytest

from hydra_core import host_bridge as hb


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args], cwd=str(cwd), check=True, capture_output=True,
        encoding="utf-8", errors="replace",
    )


def _try_link(target: Path, dst: Path) -> bool:
    """Create a dir symlink or junction; False if the OS can do neither."""
    try:
        hb._create_dir_link(target, dst)
        return True
    except Exception:  # noqa: BLE001
        return False


def _os_can_link(target: Path, dst: Path) -> bool:
    """Probe the OS directly (os.symlink, then _winapi.CreateJunction)."""
    try:
        os.symlink(target, dst, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        pass
    if os.name != "nt":
        return False
    try:
        import _winapi

        _winapi.CreateJunction(str(target), str(dst))
        return True
    except Exception:  # noqa: BLE001
        return False


def _is_mount_point_junction(p: Path) -> bool:
    """Independent junction check (no helper under test, no os.path.isjunction)."""
    try:
        st = os.lstat(p)
    except OSError:
        return False
    return bool(
        st.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
        and getattr(st, "st_reparse_tag", None) == stat.IO_REPARSE_TAG_MOUNT_POINT
    )


def _snapshot(d: Path) -> dict[str, str]:
    return {
        str(p.relative_to(d)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(d.rglob("*")) if p.is_file()
    }


@pytest.fixture()
def env(tmp_path, monkeypatch):
    probe_t = tmp_path / "probe_t"
    probe_t.mkdir()
    if not _os_can_link(probe_t, tmp_path / "probe_l"):
        pytest.skip("OS cannot create either a directory symlink or a junction")
    monkeypatch.setenv("HYDRA_WORKTREE_ROOT", str(tmp_path / "wtroot"))
    monkeypatch.delenv("AIAPP_BASE", raising=False)

    repo = tmp_path / "repo"
    (repo / "squads" / "real").mkdir(parents=True)
    (repo / "squads" / "real" / "squad.yaml").write_text("slug: real\n", encoding="utf-8")
    (repo / ".gitignore").write_text("squads/link-*\n", encoding="utf-8")
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "t")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")

    target = tmp_path / "pack" / "link-a"
    target.mkdir(parents=True)
    (target / "a.txt").write_bytes(b"alpha\n")
    (target / "sub").mkdir()
    (target / "sub" / "b.bin").write_bytes(b"\x00\x01\x02")
    assert _try_link(target, repo / "squads" / "link-a")
    return {"repo": repo, "target": target, "tmp": tmp_path}


def test_gitignored_squad_link_is_mirrored(env):
    prov = hb._provision_worktree(str(env["repo"]), "t119a")
    assert prov is not None
    wt = Path(prov[0])
    dst = wt / "squads" / "link-a"
    assert hb._is_link_or_junction(dst), "gitignored squad link was not mirrored"
    assert Path(os.path.realpath(dst)) == Path(os.path.realpath(env["target"]))
    assert (dst / "a.txt").read_bytes() == b"alpha\n"


def test_tracked_real_squad_dir_untouched(env):
    wt = Path(hb._provision_worktree(str(env["repo"]), "t119b")[0])
    real = wt / "squads" / "real"
    assert real.is_dir() and not hb._is_link_or_junction(real)
    assert (real / "squad.yaml").read_text(encoding="utf-8") == "slug: real\n"
    assert hb._mirror_squad_links(str(env["repo"]), str(wt)) == []


def test_dangling_link_is_skipped(env):
    gone = env["tmp"] / "pack" / "gone"
    gone.mkdir()
    assert _try_link(gone, env["repo"] / "squads" / "link-dead")
    gone.rmdir()
    wt = Path(hb._provision_worktree(str(env["repo"]), "t119c")[0])
    assert not os.path.lexists(wt / "squads" / "link-dead")
    assert hb._is_link_or_junction(wt / "squads" / "link-a")


def test_existing_destination_not_overwritten(env):
    wt = Path(hb._provision_worktree(str(env["repo"]), "t119d")[0])
    dst = wt / "squads" / "link-a"
    dst.unlink() if os.path.islink(dst) else os.rmdir(dst)
    dst.mkdir()
    (dst / "keep.txt").write_text("mine", encoding="utf-8")
    assert hb._mirror_squad_links(str(env["repo"]), str(wt)) == []
    assert not hb._is_link_or_junction(dst)
    assert (dst / "keep.txt").read_text(encoding="utf-8") == "mine"


def test_worktree_removal_leaves_target_unchanged(env):
    before = _snapshot(env["target"])
    before_listing = sorted(os.listdir(env["target"]))
    wt = Path(hb._provision_worktree(str(env["repo"]), "t119e")[0])
    assert hb._is_link_or_junction(wt / "squads" / "link-a")
    r = subprocess.run(
        ["git", "worktree", "remove", "--force", str(wt)], cwd=str(env["repo"]),
        capture_output=True, encoding="utf-8", errors="replace",
    )
    assert r.returncode == 0, r.stderr
    assert not wt.exists()
    assert _snapshot(env["target"]) == before
    assert sorted(os.listdir(env["target"])) == before_listing


def test_reprovision_over_existing_worktree_leaves_target_unchanged(env):
    """_provision_worktree's own `git worktree remove --force` on a stale wt."""
    before = _snapshot(env["target"])
    hb._provision_worktree(str(env["repo"]), "t119r")
    prov = hb._provision_worktree(str(env["repo"]), "t119r")
    assert prov is not None
    assert hb._is_link_or_junction(Path(prov[0]) / "squads" / "link-a")
    assert _snapshot(env["target"]) == before


def test_orphan_directory_removal_does_not_follow_link(env):
    """_remove_orphan_directory (raw rmtree) must unlink, not recurse into, a link."""
    before = _snapshot(env["target"])
    before_listing = sorted(os.listdir(env["target"]))
    scan_root = env["tmp"] / "orphans"
    orphan = scan_root / "attended-orph"
    (orphan / "squads").mkdir(parents=True)
    (orphan / "file.txt").write_text("x", encoding="utf-8")
    assert _try_link(env["target"], orphan / "squads" / "link-a")
    out = hb._remove_orphan_directory(orphan, scan_root, str(env["repo"]))
    assert out == {"removed": True, "error": None}
    assert not orphan.exists()
    assert _snapshot(env["target"]) == before
    assert sorted(os.listdir(env["target"])) == before_listing


def test_link_creation_failure_still_returns_worktree(env, monkeypatch):
    def boom(*a, **k):
        raise OSError("no links for you")

    monkeypatch.setattr(os, "symlink", boom)
    if os.name == "nt":
        import _winapi

        monkeypatch.setattr(_winapi, "CreateJunction", boom)
    prov = hb._provision_worktree(str(env["repo"]), "t119f")
    assert prov is not None
    wt = Path(prov[0])
    assert wt.is_dir()
    assert not os.path.lexists(wt / "squads" / "link-a")
    assert (wt / "squads" / "real" / "squad.yaml").exists()


def test_link_failure_error_names_both_causes(env, monkeypatch):
    def boom_sym(*a, **k):
        raise OSError("sym-cause")

    monkeypatch.setattr(os, "symlink", boom_sym)
    if os.name == "nt":
        import _winapi

        def boom_jct(*a, **k):
            raise OSError("jct-cause")

        monkeypatch.setattr(_winapi, "CreateJunction", boom_jct)
    with pytest.raises(OSError) as ei:
        hb._create_dir_link(env["target"], env["tmp"] / "never")
    if os.name == "nt":
        assert "sym-cause" in str(ei.value) and "jct-cause" in str(ei.value)


@pytest.mark.skipif(os.name != "nt", reason="directory junctions are Windows-only")
def test_junction_fallback_mirrors_when_symlink_unavailable(env, monkeypatch):
    def boom(*a, **k):
        raise OSError("symlink unavailable")

    monkeypatch.setattr(os, "symlink", boom)
    prov = hb._provision_worktree(str(env["repo"]), "t119j")
    assert prov is not None
    dst = Path(prov[0]) / "squads" / "link-a"
    assert _is_mount_point_junction(dst) and not os.path.islink(dst)
    assert Path(os.path.realpath(dst)) == Path(os.path.realpath(env["target"]))
    assert hb._is_link_or_junction(dst)
    assert (dst / "a.txt").read_bytes() == b"alpha\n"


@pytest.mark.skipif(os.name != "nt", reason="directory junctions are Windows-only")
def test_junction_detected_without_isjunction(env, monkeypatch):
    import _winapi

    jct = env["tmp"] / "jct"
    _winapi.CreateJunction(str(env["target"]), str(jct))
    plain = env["tmp"] / "plain"
    plain.mkdir()
    monkeypatch.delattr(os.path, "isjunction", raising=False)
    assert not hasattr(os.path, "isjunction")
    assert hb._is_link_or_junction(jct) is True
    assert hb._is_link_or_junction(plain) is False


def test_junction_fallback_uses_no_shell(env, monkeypatch):
    def boom(*a, **k):
        raise OSError("symlink unavailable")

    monkeypatch.setattr(os, "symlink", boom)
    shell_calls: list[str] = []
    real_run_text = hb.run_text
    real_run = subprocess.run

    def _flat(cmd) -> str:
        return cmd if isinstance(cmd, str) else " ".join(map(str, cmd))

    def guard_run_text(cmd, *a, **k):
        if "mklink" in _flat(cmd):
            shell_calls.append(_flat(cmd))
            raise AssertionError(f"mklink via run_text: {cmd!r}")
        return real_run_text(cmd, *a, **k)

    def guard_run(cmd, *a, **k):
        if "mklink" in _flat(cmd):
            shell_calls.append(_flat(cmd))
            raise AssertionError(f"mklink via subprocess.run: {cmd!r}")
        return real_run(cmd, *a, **k)

    monkeypatch.setattr(hb, "run_text", guard_run_text)
    monkeypatch.setattr(subprocess, "run", guard_run)
    prov = hb._provision_worktree(str(env["repo"]), "t119n")
    assert prov is not None
    assert shell_calls == [], f"junction fallback shelled out: {shell_calls}"
    if os.name == "nt":
        assert hb._is_link_or_junction(Path(prov[0]) / "squads" / "link-a")


def _capture_link_events(monkeypatch) -> list[tuple]:
    calls: list[tuple] = []

    def fake_emit(root, wf, kind, payload=None, *a, **k):
        calls.append((wf, kind, payload))

    monkeypatch.setattr(hb._telemetry, "emit", fake_emit)
    return calls


def test_mirror_failure_is_recorded_in_telemetry(env, monkeypatch):
    calls = _capture_link_events(monkeypatch)

    def boom(*a, **k):
        raise OSError("link boom")

    monkeypatch.setattr(hb, "_create_dir_link", boom)
    prov = hb._provision_worktree(str(env["repo"]), "t119t", workflow_id="wf-x")
    assert prov is not None
    evs = [c for c in calls if c[1] == "worktree_squad_link" and c[2]["name"] == "link-a"]
    assert evs, calls
    assert evs[0][0] == "wf-x"
    assert evs[0][2]["status"] == "skipped"
    assert evs[0][2]["reason"].startswith("error:")


def test_mirror_success_is_recorded_in_telemetry(env, monkeypatch):
    calls = _capture_link_events(monkeypatch)
    prov = hb._provision_worktree(str(env["repo"]), "t119u", workflow_id="wf-y")
    assert prov is not None
    evs = [c for c in calls if c[1] == "worktree_squad_link" and c[2]["name"] == "link-a"]
    assert evs, calls
    assert evs[0][0] == "wf-y"
    assert evs[0][2]["status"] == "mirrored"


def test_link_untracked_distinguishes_tracked_from_ignored(env):
    """_link_untracked is the tracked-skip guard (squads/real is not a link,
    so the provisioning-level test cannot reach it)."""
    repo = str(env["repo"])
    assert hb._link_untracked(repo, "squads/link-a") is True  # gitignored
    assert hb._link_untracked(repo, "squads/not-there") is True  # untracked
    assert hb._link_untracked(repo, "squads/real") is False  # tracked


def test_existing_destination_is_reported_not_attempted(env, monkeypatch):
    wt = Path(hb._provision_worktree(str(env["repo"]), "t119x")[0])
    dst = wt / "squads" / "link-a"
    dst.unlink() if os.path.islink(dst) else os.rmdir(dst)
    dst.mkdir()
    attempts: list[object] = []
    monkeypatch.setattr(hb, "_create_dir_link", lambda *a, **k: attempts.append(a))
    calls = _capture_link_events(monkeypatch)
    assert hb._mirror_squad_links(str(env["repo"]), str(wt), workflow_id="wf-z") == []
    assert attempts == []
    assert any(
        c[2]["name"] == "link-a" and c[2]["reason"] == "destination_exists"
        for c in calls
    ), calls


def test_mirror_helper_raising_still_returns_worktree(env, monkeypatch, caplog):
    def boom(*a, **k):
        raise RuntimeError("mirror exploded")

    events: list[tuple] = []

    def fake_emit(root, wf, kind, payload=None, *a, **k):
        events.append((wf, kind, payload))

    monkeypatch.setattr(hb, "_mirror_squad_links", boom)
    monkeypatch.setattr(hb._telemetry, "emit", fake_emit)
    caplog.set_level(logging.WARNING, logger="hydra_core.host_bridge")
    prov = hb._provision_worktree(
        str(env["repo"]), "t119h", workflow_id="wf-h")
    assert prov is not None and Path(prov[0]).is_dir()
    errs = [
        p for (wf, kind, p) in events
        if wf == "wf-h" and kind == "worktree_squad_link"
        and p.get("status") == "error"
    ]
    assert errs and errs[0]["reason"].startswith("mirror_failed:")
    assert any(
        "squad link mirroring raised" in r.getMessage()
        for r in caplog.records
    )


def test_link_failure_without_workflow_id_is_logged(env, monkeypatch, caplog):
    def boom(*a, **k):
        raise OSError("link boom")

    monkeypatch.setattr(hb, "_create_dir_link", boom)
    caplog.set_level(logging.WARNING, logger="hydra_core.host_bridge")
    prov = hb._provision_worktree(str(env["repo"]), "t119w")
    assert prov is not None and Path(prov[0]).is_dir()
    assert any(
        "link-a" in r.getMessage() and "not mirrored" in r.getMessage()
        for r in caplog.records
    )


def test_link_failure_with_failing_telemetry_is_logged(env, monkeypatch, caplog):
    def boom(*a, **k):
        raise OSError("link boom")

    def emit_down(*a, **k):
        raise RuntimeError("emit down")

    monkeypatch.setattr(hb, "_create_dir_link", boom)
    monkeypatch.setattr(hb._telemetry, "emit", emit_down)
    caplog.set_level(logging.WARNING, logger="hydra_core.host_bridge")
    prov = hb._provision_worktree(
        str(env["repo"]), "t119t", workflow_id="wf-t")
    assert prov is not None and Path(prov[0]).is_dir()
    msgs = [r.getMessage() for r in caplog.records]
    assert any("link-a" in m and "not mirrored" in m for m in msgs)
    assert any("telemetry emit failed" in m for m in msgs)
