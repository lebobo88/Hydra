"""Hydra#277 -- baseline, smoke and excuse re-run share one command, and the
excuse reads pytest's exit code and collection errors, not only failing IDs.

Each fixture repo writes its own ``pytest.ini`` (or ``pyproject.toml``) so the
outer Hydra conftest is never picked up. Only local git and pytest run.
"""
from __future__ import annotations

import json
import subprocess
import sys

import pytest

from hydra_core import host_bridge, squad_node

_CRASH = "import sys\nsys.exit(0)\n"
_OK = "def test_ok():\n    assert True\n"
_ONE_FAIL = "def test_bad():\n    assert False\n"
_BROKEN_IMPORT = "import no_such_module_hydra277\n"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in ("HYDRA_SMOKE_BASELINE_TESTS", "HYDRA_SMOKE_BASELINE_MAX",
                 "HYDRA_BASELINE_TIMEOUT_S", "PYTEST_ADDOPTS"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture()
def traces(monkeypatch):
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(host_bridge, "_trace",
                        lambda cursor, kind, payload: events.append((kind, payload)))
    return events


def _write(repo, rel, text):
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _repo(tmp_path, files, marker=("pytest.ini", "[pytest]\n")):
    repo = tmp_path / "repo"
    repo.mkdir()
    _write(repo, marker[0], marker[1])
    for rel, text in files.items():
        _write(repo, rel, text)
    for args in (["init", "-q"], ["add", "-A"],
                 ["-c", "user.email=t@example.invalid", "-c", "user.name=t",
                  "-c", "commit.gpgsign=false", "commit", "-q", "-m", "base"]):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
    return repo


def _cursor(repo):
    """Capture a baseline and build the cursor keys ``begin_stage`` writes."""
    base = host_bridge._capture_baseline(str(repo), repo_root=str(repo))
    return {
        "stage_id": "s",
        "baseline_failures": base["failing"],
        "baseline_exit_code": base["exit_code"],
        "baseline_collection_errors": base["collection_errors"],
        "baseline_command": base["command"],
    }


def _excuse(cursor, repo):
    return host_bridge._apply_smoke_baseline_excuse(
        cursor, str(repo), "fail", "smoke failed")


def _decisions(traces):
    return [p for k, p in traces if k == "attended.smoke.baseline_excuse_decision"]


def _record_pytest_runs(monkeypatch):
    calls: list[tuple[list[str], str]] = []
    real = host_bridge.run_text

    def _spy(cmd, **kwargs):
        if cmd[0] != "git":
            calls.append((list(cmd), str(kwargs.get("cwd"))))
        return real(cmd, **kwargs)

    monkeypatch.setattr(host_bridge, "run_text", _spy)
    return calls


def test_baseline_and_smoke_commands_identical(tmp_path, monkeypatch):
    repo = _repo(tmp_path, {"tests/test_ok.py": _OK},
                 marker=("pyproject.toml", "[tool.pytest.ini_options]\n"))
    calls = _record_pytest_runs(monkeypatch)
    cursor = _cursor(repo)
    _excuse(cursor, repo)
    cmd, cwd = squad_node._detect_smoke_command_and_cwd(str(repo))
    assert calls == [(cmd, cwd), (cmd, cwd)]


def test_preexisting_collection_crash_excused(tmp_path, traces):
    repo = _repo(tmp_path, {"tests/test_ok.py": _OK, "scripts/test_tool.py": _CRASH})
    cursor = _cursor(repo)
    assert cursor["baseline_exit_code"] not in (None, 0)
    _write(repo, "change.py", "x = 1\n")
    status, reason = _excuse(cursor, repo)
    assert status == "pass", (reason, _decisions(traces))
    assert _decisions(traces)[-1]["exit_code"] == cursor["baseline_exit_code"]


def test_new_collection_crash_not_excused(tmp_path):
    repo = _repo(tmp_path, {"tests/test_ok.py": _OK})
    cursor = _cursor(repo)
    assert cursor["baseline_exit_code"] == 0
    _write(repo, "scripts/test_tool.py", _CRASH)
    assert _excuse(cursor, repo)[0] == "fail"


def test_new_collection_crash_with_failing_baseline_not_excused(tmp_path, traces):
    repo = _repo(tmp_path, {"tests/test_bad.py": _ONE_FAIL})
    cursor = _cursor(repo)
    assert cursor["baseline_exit_code"] == 1
    assert cursor["baseline_failures"] == ["tests/test_bad.py::test_bad"]
    _write(repo, "tests/test_broken.py", _BROKEN_IMPORT)
    assert _excuse(cursor, repo)[0] == "fail"
    decision = _decisions(traces)[-1]
    assert decision["exit_code"] == 2 and decision["current_failing"] == []


def test_new_collection_error_with_same_exit_code_not_excused(tmp_path, traces):
    repo = _repo(tmp_path, {"tests/test_old_broken.py": _BROKEN_IMPORT})
    cursor = _cursor(repo)
    assert cursor["baseline_exit_code"] == 2
    assert _excuse(cursor, repo)[0] == "pass"
    _write(repo, "tests/test_new_broken.py", _BROKEN_IMPORT)
    assert _excuse(cursor, repo)[0] == "fail"
    decision = _decisions(traces)[-1]
    assert decision["exit_code"] == decision["baseline_exit_code"] == 2
    assert decision["new_collection_errors"] == ["tests/test_new_broken.py"]


def test_new_fixture_error_with_same_exit_code_not_excused(tmp_path):
    repo = _repo(tmp_path, {"tests/test_bad.py": _ONE_FAIL})
    cursor = _cursor(repo)
    _write(repo, "tests/test_fixture.py",
           "def test_needs(no_such_fixture):\n    pass\n")
    assert _excuse(cursor, repo)[0] == "fail"


def test_legacy_list_cache_read_as_unknown_exit(tmp_path, monkeypatch):
    repo = _repo(tmp_path, {"tests/test_ok.py": _OK})
    sha = host_bridge._git(["rev-parse", "HEAD"], str(repo)).stdout.strip()
    _write(repo, f".harness/baseline/{sha}.json", json.dumps(["tests/t.py::t"]))
    calls = _record_pytest_runs(monkeypatch)
    assert host_bridge._capture_baseline_failures(
        str(repo), repo_root=str(repo)) == ["tests/t.py::t"]
    base = host_bridge._capture_baseline(str(repo), repo_root=str(repo))
    assert base["failing"] == ["tests/t.py::t"]
    assert base["exit_code"] is None and base["command"] is None
    assert base["collection_errors"] == []
    assert calls == []


def test_dict_cache_round_trips_and_other_command_is_a_miss(tmp_path, monkeypatch):
    repo = _repo(tmp_path, {"tests/test_ok.py": _OK})
    calls = _record_pytest_runs(monkeypatch)
    first = host_bridge._capture_baseline(str(repo), repo_root=str(repo))
    assert host_bridge._capture_baseline(str(repo), repo_root=str(repo)) == first
    assert len(calls) == 1
    cache = next((repo / ".harness" / "baseline").glob("*.json"))
    stale = json.loads(cache.read_text(encoding="utf-8"))
    stale["command"] = ["other"]
    cache.write_text(json.dumps(stale), encoding="utf-8")
    host_bridge._capture_baseline(str(repo), repo_root=str(repo))
    assert len(calls) == 2


@pytest.mark.parametrize("files, expected", [
    ({"tests/test_bad.py": _ONE_FAIL}, "pass"),
    ({"tests/test_bad.py": _ONE_FAIL, "tests/test_broken.py": _BROKEN_IMPORT}, "fail"),
    ({"tests/test_ok.py": _OK}, "fail"),
])
def test_unknown_baseline_exit_is_strict(tmp_path, traces, files, expected):
    """Legacy cursor: excused only on exit 1 with known failures and no error."""
    repo = _repo(tmp_path, files)
    cursor = {"stage_id": "s",
              "baseline_failures": ["tests/test_bad.py::test_bad"]}
    assert _excuse(cursor, repo)[0] == expected
    assert _decisions(traces)[-1]["baseline_exit_code"] is None


def test_non_pytest_smoke_command_never_excused(tmp_path, monkeypatch, traces):
    cmd = [sys.executable, "-c", "print('FAILED a::b'); raise SystemExit(1)"]
    repo = _repo(tmp_path, {
        "tests/test_ok.py": _OK,
        ".harness/smoke_cmd.json": json.dumps({"cmd": cmd}),
    })
    calls = _record_pytest_runs(monkeypatch)
    cursor = {"stage_id": "s", "baseline_failures": ["a::b"],
              "baseline_exit_code": 1, "baseline_command": cmd}
    assert _excuse(cursor, repo)[0] == "fail"
    assert calls == []
    assert _decisions(traces)[-1]["decision"] == "not_excused"


def test_rerun_that_raises_stays_fail(tmp_path, monkeypatch, traces):
    repo = _repo(tmp_path, {"tests/test_ok.py": _OK})

    def _boom(*_a, **_k):
        raise OSError("cannot launch")

    monkeypatch.setattr(host_bridge, "run_text", _boom)
    cursor = {"stage_id": "s", "baseline_failures": ["a::b"]}
    assert _excuse(cursor, repo)[0] == "fail"
    assert _decisions(traces)[-1]["decision"] == "not_excused"


def _git_out(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True,
                          capture_output=True, text=True).stdout


def _xenia(tmp_path, monkeypatch, base_files):
    """Base commit with no tests/ and no pytest config; returns the repo and the
    cursor begin_stage would write. ``pytest.ini`` sits above the repo, so it
    stops rootdir discovery without making detection see a pytest project."""
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    monkeypatch.setenv("HYDRA_WORKTREE_ROOT", str(tmp_path / "wt"))
    repo = _repo(tmp_path, base_files, marker=("README.md", "base\n"))
    cursor = _cursor(repo)
    assert cursor["baseline_command"] is None and cursor["baseline_exit_code"] is None
    cursor["repo_root"] = str(repo)
    cursor["baseline_base_sha"] = _git_out(repo, "rev-parse", "HEAD").strip()
    return repo, cursor


def _assert_no_base_tree(tmp_path, repo):
    assert _git_out(repo, "worktree", "list", "--porcelain").count("worktree ") == 1
    assert list((tmp_path / "wt").rglob("baseline-*")) == []


def test_xenia_shape_excused_from_base_tree(tmp_path, monkeypatch, traces):
    repo, cursor = _xenia(tmp_path, monkeypatch, {"scripts/test_tool.py": _CRASH})
    _write(repo, "tests/test_ok.py", _OK)
    calls = _record_pytest_runs(monkeypatch)
    status, reason = _excuse(cursor, repo)
    assert status == "pass", (reason, _decisions(traces))
    decision = _decisions(traces)[-1]
    assert decision["baseline_source"] == "base_tree"
    assert decision["exit_code"] == decision["baseline_exit_code"] != 0
    assert calls[0][0] == calls[1][0] and calls[0][1] != calls[1][1]
    _assert_no_base_tree(tmp_path, repo)
    # Second stage on the same base: served from the cache, no base run.
    assert _excuse(cursor, repo)[0] == "pass"
    assert len(calls) == 3


def test_xenia_shape_new_crash_not_excused(tmp_path, monkeypatch, traces):
    repo, cursor = _xenia(tmp_path, monkeypatch, {"scripts/tool.py": "x = 1\n"})
    _write(repo, "tests/test_ok.py", _OK)
    _write(repo, "scripts/test_tool.py", _CRASH)
    assert _excuse(cursor, repo)[0] == "fail"
    assert _decisions(traces)[-1]["baseline_source"] == "base_tree"
    _assert_no_base_tree(tmp_path, repo)


def test_base_tree_run_that_raises_stays_fail_and_cleans_up(
        tmp_path, monkeypatch, traces):
    repo, cursor = _xenia(tmp_path, monkeypatch, {"scripts/test_tool.py": _CRASH})
    _write(repo, "tests/test_ok.py", _OK)
    real = host_bridge.run_text
    seen: list[str] = []

    def _raise_in_base_tree(cmd, **kwargs):
        if cmd[0] != "git" and "baseline-" in str(kwargs.get("cwd")):
            seen.append(kwargs["cwd"])
            raise subprocess.TimeoutExpired(cmd, 1)
        return real(cmd, **kwargs)

    monkeypatch.setattr(host_bridge, "run_text", _raise_in_base_tree)
    assert _excuse(cursor, repo)[0] == "fail"
    assert len(seen) == 1
    assert _decisions(traces)[-1]["baseline_source"] == "none"
    _assert_no_base_tree(tmp_path, repo)
    assert list((repo / ".harness" / "baseline").glob("*.base-*")) == []


def test_base_tree_that_cannot_be_created_stays_fail(tmp_path, monkeypatch, traces):
    """Even a re-run the unknown-exit rule would accept is refused."""
    repo, cursor = _xenia(tmp_path, monkeypatch, {"scripts/tool.py": "x = 1\n"})
    _write(repo, "tests/test_bad.py", _ONE_FAIL)
    cursor["baseline_base_sha"] = "0" * 40
    cmd, cwd = squad_node._detect_smoke_command_and_cwd(str(repo))
    run = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    assert run.returncode == 1
    cursor["baseline_failures"] = sorted(host_bridge._parse_failing_tests(run.stdout))
    assert cursor["baseline_failures"]
    assert _excuse(cursor, repo)[0] == "fail"
    decision = _decisions(traces)[-1]
    assert decision["current_failing"] == cursor["baseline_failures"]
    assert decision["baseline_source"] == "none"


def test_retry_restamped_generate_base_sha_is_not_a_base(tmp_path):
    cursor = {"generate_base_sha": "a" * 40, "generate_index": 1}
    assert host_bridge._baseline_base_sha(cursor) is None
    cursor["baseline_base_sha"] = "b" * 40
    assert host_bridge._baseline_base_sha(cursor) == "b" * 40


def test_allowlist_does_not_override_clean_baseline(tmp_path, monkeypatch, traces):
    repo = _repo(tmp_path, {"tests/test_x.py": _OK})
    cursor = _cursor(repo)
    assert cursor["baseline_exit_code"] == 0
    monkeypatch.setenv("HYDRA_SMOKE_BASELINE_TESTS", "tests/test_x.py::test_ok")
    _write(repo, "tests/test_x.py", "def test_ok():\n    assert False\n")
    assert _excuse(cursor, repo)[0] == "fail"
    decision = _decisions(traces)[-1]
    assert decision["exit_code"] == 1 and decision["baseline_exit_code"] == 0
    assert decision["excusable_set_size"] == 0


def test_clean_baseline_from_another_command_is_not_downgraded(tmp_path):
    repo = _repo(tmp_path, {"tests/test_bad.py": _ONE_FAIL})
    cursor = {"stage_id": "s",
              "baseline_failures": ["tests/test_bad.py::test_bad"],
              "baseline_exit_code": 0, "baseline_command": ["other"]}
    assert _excuse(cursor, repo)[0] == "fail"


def test_allowlist_does_not_widen_a_measured_baseline(tmp_path, monkeypatch):
    """Baseline exit 1 from a fixture error only: no FAILED id was captured, so
    an allowlisted test that now fails is still new."""
    fixture_error = "def test_needs(no_such_fixture):\n    pass\n"
    repo = _repo(tmp_path, {"tests/test_fixture.py": fixture_error,
                            "tests/test_x.py": _OK})
    cursor = _cursor(repo)
    assert cursor["baseline_exit_code"] == 1 and cursor["baseline_failures"] == []
    monkeypatch.setenv("HYDRA_SMOKE_BASELINE_TESTS", "tests/test_x.py::test_ok")
    _write(repo, "tests/test_x.py", "def test_ok():\n    assert False\n")
    assert _excuse(cursor, repo)[0] == "fail"


def _linked_base_tree(tmp_path, link):
    """A detached worktree holding ``squads/pack`` -> an outside directory."""
    repo = _repo(tmp_path, {".gitignore": "squads/\n"})
    target = tmp_path / "pack"
    _write(target, "keep.txt", "keep\n")
    tree = tmp_path / "base-tree"
    _git_out(repo, "worktree", "add", "-q", "--detach", str(tree), "HEAD")
    (tree / "squads").mkdir()
    link(target, tree / "squads" / "pack")
    return repo, tree, target


def _assert_tree_removed(repo, tree, target):
    assert not tree.exists()
    assert _git_out(repo, "worktree", "list", "--porcelain").count("worktree ") == 1
    assert (target / "keep.txt").read_text(encoding="utf-8") == "keep\n"


@pytest.mark.skipif(sys.platform != "win32", reason="directory junctions")
def test_base_tree_cleanup_with_junction(tmp_path, caplog):
    import _winapi

    repo, tree, target = _linked_base_tree(
        tmp_path, lambda to, at: _winapi.CreateJunction(str(to), str(at)))
    host_bridge._remove_base_tree(str(repo), tree, ["pack"])
    _assert_tree_removed(repo, tree, target)
    assert "not removed" not in caplog.text


def test_base_tree_removed_when_link_removal_fails(tmp_path, monkeypatch, caplog):
    repo, tree, target = _linked_base_tree(tmp_path, host_bridge._create_dir_link)

    def _boom(link):
        raise PermissionError("held open")

    monkeypatch.setattr(host_bridge, "_unlink_dir_link", _boom)
    host_bridge._remove_base_tree(str(repo), tree, ["pack"])
    assert "not removed" in caplog.text
    _assert_tree_removed(repo, tree, target)


def test_base_tree_run_with_space_in_temp_dir(tmp_path, monkeypatch, traces):
    import tempfile

    repo, cursor = _xenia(tmp_path, monkeypatch, {"scripts/test_tool.py": _CRASH})
    _write(repo, "tests/test_ok.py", _OK)
    spaced = tmp_path / "temp dir"
    spaced.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(spaced))
    assert _excuse(cursor, repo)[0] == "pass", _decisions(traces)
    decision = _decisions(traces)[-1]
    assert decision["baseline_exit_code"] == decision["exit_code"] != 4


def test_parse_collection_errors(tmp_path):
    outside = (tmp_path.parent / "Lib" / "site-packages" / "pluggy" / "_hooks.py")
    inside = tmp_path / "integrations" / "http_bridge" / "test_logic.py"
    output = "\n".join([
        "_______________ ERROR collecting a/test_x.py _______________",
        "ERROR b/test_y.py - ImportError",
        "ERROR    root:logger.py:12 a captured log record",
        "ERROR: file or directory not found: zzz",
        "INTERNALERROR> Traceback (most recent call last):",
        f'INTERNALERROR>   File "{outside}", line 1, in __call__',
        f'INTERNALERROR>   File "{inside}", line 285, in <module>',
        "INTERNALERROR> SystemExit: 0",
    ])
    assert host_bridge._parse_collection_errors(output, tmp_path) == {
        "a/test_x.py", "b/test_y.py", "integrations/http_bridge/test_logic.py"}


def test_excuse_decision_trace_names_command(tmp_path, traces):
    repo = _repo(tmp_path, {"tests/test_bad.py": _ONE_FAIL})
    cursor = _cursor(repo)
    assert _excuse(cursor, repo)[0] == "pass"
    payload = _decisions(traces)[-1]
    cmd, cwd = squad_node._detect_smoke_command_and_cwd(str(repo))
    assert payload["command"] == cmd and payload["cwd"] == cwd
    assert payload["baseline_command"] == cmd
    assert payload["exit_code"] == 1 and payload["baseline_exit_code"] == 1
    assert payload["decision"] == "excused"
    assert payload["new_collection_errors"] == []


def test_baseline_max_and_allowlist_semantics_preserved(tmp_path, monkeypatch, traces):
    repo = _repo(tmp_path, {
        "tests/test_bad.py": "def test_a():\n    assert False\n\n"
                             "def test_b():\n    assert False\n"})
    cursor = _cursor(repo)
    assert len(cursor["baseline_failures"]) == 2

    monkeypatch.setenv("HYDRA_SMOKE_BASELINE_MAX", "1")
    status, reason = _excuse(cursor, repo)
    assert status == "fail" and "too broad" in reason
    assert any(k == "attended.smoke.baseline_too_broad" for k, _ in traces)

    monkeypatch.delenv("HYDRA_SMOKE_BASELINE_MAX")
    monkeypatch.setenv("HYDRA_SMOKE_BASELINE_TESTS", "tests/test_bad.py::test_a")
    assert _excuse(cursor, repo)[0] == "fail"
    decision = _decisions(traces)[-1]
    assert decision["excusable_set_size"] == 1
    assert decision["new_failures"] == ["tests/test_bad.py::test_b"]


def test_no_detected_command_keeps_legacy_behavior(tmp_path, monkeypatch):
    repo = _repo(tmp_path, {"tests/test_bad.py": _ONE_FAIL})
    monkeypatch.setattr(squad_node, "_detect_smoke_command_and_cwd",
                        lambda path: (None, path))
    calls = _record_pytest_runs(monkeypatch)
    base = host_bridge._capture_baseline(str(repo), repo_root=str(repo))
    assert calls == [([sys.executable, "-m", "pytest", "tests/",
                       "--no-header", "-q", "--tb=no"], str(repo))]
    assert base["failing"] == ["tests/test_bad.py::test_bad"]
    assert base["command"] is None and base["exit_code"] == 1
