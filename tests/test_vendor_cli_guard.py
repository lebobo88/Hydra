"""The suite-wide guard against real vendor CLIs (Hydra#246).

Every program that could start here is a stand-in from ``_vendor_guard_bin`` or a
recording fake in ``tmp_path``: ``fakes`` puts it first on ``PATH``,
``later_fakes`` behind the stand-ins.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import _vendor_guard_plugin as plugin
from hydra_core import vendor_guard
from hydra_core.proc import popen_detached, run_text

ROOT = Path(__file__).resolve().parents[1]
SITE = ROOT / "tests" / "_vendor_guard_site"
BIN = ROOT / "tests" / "_vendor_guard_bin"
# Where a PATH lookup lands: the built .exe stand-ins, else the scripts.
FIRST = Path(plugin._EXE_BIN or BIN)
needs_exe = pytest.mark.skipif(os.name == "nt" and not plugin._EXE_BIN,
                               reason="no .exe stand-ins could be built")
CLIS = ("claude", "codex", "agy")
# Windows CreateProcess only appends ".exe" itself, so a batch fake needs its
# extension spelled out. The guard matches on the stem either way.
EXT = ".cmd" if os.name == "nt" else ""


@pytest.fixture
def fakes(tmp_path, monkeypatch) -> Path:
    """Put recording fakes first on PATH; return the call log."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "calls.log"
    for name in CLIS:
        fake = bindir / f"{name}{EXT}"
        if os.name == "nt":
            fake.write_text(f'@echo {name}>>"{log}"\r\n', encoding="ascii")
        else:
            fake.write_text(f'#!/bin/sh\necho {name} >>"{log}"\n', encoding="ascii")
            fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    return log


def _child(code: str, env: dict[str, str] | None = None,
           *flags: str) -> subprocess.CompletedProcess[str]:
    return run_text([sys.executable, *flags, "-c", code], cwd=str(ROOT), env=env,
                    capture_output=True, stdin=subprocess.DEVNULL, timeout=60)


# Tries to start the claude fake without importing hydra_core.
_BARE_ATTEMPT = (
    "import subprocess\n"
    f"try: subprocess.run(['claude{EXT}'])\n"
    "except Exception as e: print(type(e).__name__)\n"
)


@pytest.mark.parametrize("name", CLIS)
def test_blocks_and_records_a_vendor_cli(fakes, name):
    with pytest.raises(vendor_guard.VendorCLIBlocked):
        run_text([f"{name}{EXT}", "-p", "hi"], capture_output=True)
    attempts = vendor_guard.drain()
    assert len(attempts) == 1 and name in attempts[0]
    assert not fakes.exists()


def test_blocks_shell_and_detached_starts(fakes):
    with pytest.raises(vendor_guard.VendorCLIBlocked):
        subprocess.run("echo x && codex --version", shell=True)
    with pytest.raises(vendor_guard.VendorCLIBlocked):
        popen_detached([f"agy{EXT}"])
    assert len(vendor_guard.drain()) == 2
    assert not fakes.exists()


# 1. Shell forms. The parser is called directly, so nothing is started.
SHELL_FORMS = [
    ["bash", "-lc", "claude -p"],
    ["sh", "-ic", "claude -p"],
    ["bash", "-cl", "claude"],
    ["bash", "-euo", "pipefail", "-c", "claude -p"],
    ["/bin/sh", "-c", "cd /x && FOO='a b' claude -p"],
    ["bash", "-c", "exec claude"],
    ["bash", "-c", "env -i -u HOME A=1 claude"],
    ["bash", "-c", "sh -lc 'claude -p'"],
    ["cmd", "/k", "claude"],
    ["cmd", "/K", "claude -p"],
    ["cmd", "/cclaude"],
    ["cmd", "/d/s/c", "claude"],
    ["cmd", "/c", "call claude.cmd"],
    ["cmd", "/c", 'start "" /b claude'],
    ["cmd", "/c", "start /wait claude"],
    ["cmd", "/c", "@claude"],
    ["powershell", "-c", "claude -p"],
    ["pwsh", "-co", "claude"],
    ["pwsh", "-NoProfile", "-Com", "& claude -p"],
    ["pwsh", "-Command", "& { claude }"],
    ["env", "A=1", "claude"],
    ["powershell", "claude"],
    ["powershell", "-NoProfile", "claude", "-p", "x"],
    ["powershell", "-ExecutionPolicy", "Bypass", "-w", "Hidden", "claude"],
    ["powershell", "-NoProfile", "& claude -p x"],
    ["pwsh", "-wd", "somewhere", "-c", "claude"],
]


@pytest.mark.parametrize("argv", SHELL_FORMS, ids=subprocess.list2cmdline)
@pytest.mark.parametrize("joined", [False, True], ids=["list", "command-line"])
def test_sees_a_vendor_cli_behind_a_shell(argv, joined):
    args = subprocess.list2cmdline(argv) if joined else argv
    assert any(vendor_guard._stem(p) == "claude"
               for p in vendor_guard._programs(None, args))


@pytest.mark.parametrize("argv", [
    ["bash", "-c", "echo claude"],
    ["bash", "-c", "echo 'a && claude'"],
    ["bash", "script.sh", "-c", "claude"],
    ["cmd", "/c", "echo claude"],
    ["pwsh", "-File", "x.ps1", "claude"],
    ["pwsh", "-NoProfile", "claude"],
    ["powershell", "-NoProfile", "Write-Output", "claude"],
    ["powershell", "-ExecutionPolicy", "Bypass", "-File", "x.ps1", "claude"],
    ["git", "commit", "-m", "claude & codex"],
], ids=subprocess.list2cmdline)
def test_does_not_flag_a_mere_mention(argv):
    for args in (argv, subprocess.list2cmdline(argv)):
        assert not vendor_guard.VENDOR_CLIS & {
            vendor_guard._stem(p) for p in vendor_guard._programs(None, args)}


@pytest.mark.parametrize("argv", [
    ["cmd", "/k", "claude.cmd"] if os.name == "nt" else ["sh", "-ic", "claude"],
])
def test_a_shell_start_is_refused(fakes, argv):
    with pytest.raises(vendor_guard.VendorCLIBlocked):
        subprocess.run(argv, stdin=subprocess.DEVNULL, timeout=30)
    assert vendor_guard.drain()
    assert not fakes.exists()


# 2. A child's attempt is reported whatever its HYDRA_HOME is.
@pytest.mark.parametrize("home", [None, "elsewhere"])
def test_child_attempt_is_reported_without_hydra_home(fakes, tmp_path, home):
    env = dict(os.environ)
    env.pop("HYDRA_HOME")
    if home:
        env["HYDRA_HOME"] = str(tmp_path / home)
    res = _child(_BARE_ATTEMPT, env)
    assert res.stdout.strip() == "VendorCLIBlocked", res.stderr
    attempts = vendor_guard.drain()
    assert len(attempts) == 1 and attempts[0].startswith("[child process ")
    assert not fakes.exists()


@pytest.mark.parametrize("log", [None, "no-such-dir/x.log"])
def test_child_without_a_usable_log_says_so_and_still_refuses(fakes, tmp_path, log):
    env = dict(os.environ)
    env.pop(vendor_guard.LOG_ENV)
    if log:
        env[vendor_guard.LOG_ENV] = str(tmp_path / log)
    res = _child(_BARE_ATTEMPT, env)
    assert res.stdout.strip() == "VendorCLIBlocked", res.stderr
    assert "vendor guard: refused to start vendor CLI" in res.stderr
    assert not fakes.exists()


# 3. No path is exempt.
def test_a_fake_named_by_its_temp_path_is_refused_too(fakes):
    with pytest.raises(vendor_guard.VendorCLIBlocked):
        run_text([str(fakes.parent / "bin" / f"claude{EXT}")])
    assert vendor_guard.drain()
    assert not fakes.exists()


def test_stays_armed_when_a_test_deletes_the_variable(fakes, monkeypatch):
    monkeypatch.delenv(vendor_guard.ENABLE_ENV)
    with pytest.raises(vendor_guard.VendorCLIBlocked):
        run_text([f"claude{EXT}"])
    assert vendor_guard.drain()


def test_nothing_is_blocked_with_the_variable_unset(fakes):
    env = dict(os.environ)
    env.pop(vendor_guard.ENABLE_ENV)
    calls = "".join(f"run_text(['{n}{EXT}'], check=True)\n" for n in CLIS)
    res = _child("from hydra_core.proc import run_text\n" + calls, env)
    assert res.returncode == 0, res.stderr
    assert fakes.read_text().split() == list(CLIS)


# 4. Children that never import hydra_core.
def test_child_that_never_imports_hydra_core_is_guarded(fakes):
    res = _child(
        _BARE_ATTEMPT
        + "import sys; print(sorted(m for m in sys.modules if m.startswith('hydra')))")
    assert res.stdout.split("\n")[:2] == [
        "VendorCLIBlocked", "['hydra_core.vendor_guard']"], res.stdout + res.stderr
    assert vendor_guard.drain()
    assert not fakes.exists()


def test_shim_and_package_share_one_guard(fakes):
    res = _child(
        "from hydra_core import vendor_guard\n"
        "import hydra_core, subprocess\n"
        "with hydra_core.vendor_guard.suspended():\n"
        f"    subprocess.run(['claude{EXT}'], check=True)\n")
    assert res.returncode == 0, res.stderr
    assert fakes.read_text().split() == ["claude"]


def test_shim_runs_the_sitecustomize_it_shadows(tmp_path):
    (tmp_path / "sitecustomize.py").write_text("print('shadowed ran')\n", encoding="utf-8")
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([env["PYTHONPATH"], str(tmp_path)])
    res = _child("print('body')", env)
    assert res.stdout.split("\n")[:2] == ["shadowed ran", "body"], res.stderr


def test_shim_load_failure_is_reported_and_child_still_runs(tmp_path):
    # A copy of the shim with no hydra_core two levels up.
    broken = tmp_path / "a" / "b"
    broken.mkdir(parents=True)
    shutil.copy(SITE / "sitecustomize.py", broken)
    res = _child("print('body')", dict(os.environ, PYTHONPATH=str(broken)))
    assert res.stdout.strip() == "body" and res.returncode == 0
    assert "vendor guard: NOT installed" in res.stderr
    (recorded,) = vendor_guard.drain()
    assert "vendor guard: NOT installed" in recorded


def _nested_pytest(tmp_path: Path, test_code: str, conftest: str = "",
                   before: str = ""):
    """Run one test file under the guard; ``before`` is a plugin loaded first."""
    nested = tmp_path / "nested"
    nested.mkdir(parents=True)
    plugins = ["-p", "_vendor_guard_plugin", "-p", "no:cacheprovider"]
    if before:
        (nested / "_before.py").write_text(before, encoding="utf-8")
        plugins = ["-p", "_before", *plugins]
    (nested / "pytest.ini").write_text(
        "[pytest]\nmarkers =\n    live_daemon: opt out\n", encoding="utf-8")
    (nested / "conftest.py").write_text(conftest, encoding="utf-8")
    (nested / "test_nested.py").write_text(test_code, encoding="utf-8")
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [env["PYTHONPATH"], str(ROOT), str(ROOT / "tests"), str(nested)])
    # So that a run failed on purpose leaves nothing behind.
    env["HYDRA_TEST_VENDOR_ROOT"] = str(nested / "vg")
    return run_text(
        [sys.executable, "-m", "pytest", *plugins,
         "-q", "-s", "--basetemp", str(nested / "bt"),
         "test_nested.py"],
        cwd=str(nested), env=env, capture_output=True, timeout=120,
    )


def test_swallowed_attempts_fail_the_test_and_live_daemon_opts_out(fakes, tmp_path):
    res = _nested_pytest(tmp_path, (
        "import os, pytest\n"
        "from hydra_core.proc import run_text\n\n"
        "def test_swallowed():\n"
        "    print('LOG=' + os.environ['HYDRA_TEST_VENDOR_LOG'])\n"
        "    try:\n"
        f"        run_text(['claude{EXT}'])\n"
        "    except Exception:\n"
        "        pass\n\n"
        "@pytest.mark.live_daemon\n"
        "def test_opted_out():\n"
        f"    run_text(['codex{EXT}'], check=True)\n"
    ))
    assert res.returncode == 1, res.stdout + res.stderr
    # Both bodies pass; the swallowed attempt errors at teardown.
    assert "2 passed, 1 error" in res.stdout, res.stdout
    assert "ERROR test_nested.py::test_swallowed" in res.stdout, res.stdout
    assert fakes.read_text().split() == ["codex"]
    # Each session has its own log, so the nested run cannot fail this one.
    nested_log = res.stdout.split("LOG=")[1].split()[0]
    assert nested_log != os.environ[vendor_guard.LOG_ENV]


# 5. After the last test's teardown, before the session ends.
def test_attempt_after_the_last_teardown_fails_the_session(fakes, tmp_path):
    res = _nested_pytest(
        tmp_path,
        "def test_passes(late_child):\n    pass\n",
        "import subprocess, sys, pytest\n\n"
        "@pytest.fixture(scope='session')\n"
        "def late_child():\n"
        "    yield\n"
        "    subprocess.run([sys.executable, '-c',\n"
        f"                    {_BARE_ATTEMPT!r}], check=True, timeout=60)\n",
    )
    assert res.returncode == 1, res.stdout + res.stderr
    assert "1 passed" in res.stdout and "1 error" not in res.stdout, res.stdout
    assert "[child process " in res.stdout, res.stdout
    assert not fakes.exists()


# 6. A child whose guard did not install fails the parent.
def test_failed_install_in_a_child_fails_the_run(tmp_path):
    broken = tmp_path / "a" / "b"
    broken.mkdir(parents=True)
    shutil.copy(SITE / "sitecustomize.py", broken)
    res = _nested_pytest(tmp_path, (
        "import os, subprocess, sys\n\n"
        "def test_child():\n"
        "    subprocess.run([sys.executable, '-c', 'pass'], check=True, timeout=60,\n"
        f"                   env=dict(os.environ, PYTHONPATH={str(broken)!r}))\n"
    ))
    assert res.returncode == 1, res.stdout + res.stderr
    assert "vendor guard: NOT installed" in res.stdout, res.stdout


# 7. The PATH stand-ins, which do not depend on how a child is launched.
@pytest.fixture
def later_fakes(tmp_path, monkeypatch) -> Path:
    """Recording fakes standing for the real CLIs, behind the stand-ins."""
    bindir = tmp_path / "real"
    bindir.mkdir()
    log = tmp_path / "real-calls.log"
    for name in CLIS:
        fake = bindir / name
        fake.write_bytes(f'#!/bin/sh\necho {name} >>"{log.as_posix()}"\n'.encode())
        fake.chmod(0o755)
        if os.name == "nt":
            (bindir / f"{name}.cmd").write_bytes(f'@echo {name}>>"{log}"\r\n'.encode())
    if plugin._EXE_BIN:
        # The .exe fakes are built the way the .exe stand-ins are.
        plugin.build_launchers(bindir, (
            "def main():\n"
            f"    with open({str(log)!r}, 'a') as fh:\n".replace("%", "%%")
            + "        fh.write('%(module)s\\n')\n\n"
            "main()\n"))
    # Directly behind the stand-ins, so that they also shadow any real CLI that
    # is still on PATH (POSIX keeps those directories).
    entries = os.environ["PATH"].split(os.pathsep)
    at = 0
    while at < len(entries) and Path(entries[at]) in (FIRST, BIN):
        at += 1
    entries.insert(at, str(bindir))
    monkeypatch.setenv("PATH", os.pathsep.join(entries))
    return log


def _refused(later_fakes: Path, argv: list[str], *, count: int = 1,
             cwd: Path | None = None, env: dict[str, str] | None = None) -> None:
    """Run ``argv``; the stand-in must record it and the fake must stay unused."""
    res = run_text(argv, cwd=str(cwd or ROOT), env=env, capture_output=True,
                   stdin=subprocess.DEVNULL, timeout=60)
    said = res.stdout + res.stderr
    assert not later_fakes.exists(), said
    attempts = vendor_guard.drain()
    assert len(attempts) == count, (attempts, said)
    assert all(a.startswith("[child process stand-in] refused to start vendor CLI")
               for a in attempts), attempts
    assert "vendor guard: refused to start vendor CLI" in res.stderr, said


def _unguarded(code: str, flag: str = "-I") -> list[str]:
    """A Python child that the in-process guard is not in."""
    return [sys.executable, flag, "-c", code]


def _bash() -> str:
    bash = shutil.which("bash")
    if not bash or "system32" in bash.lower():
        pytest.skip("no bash (WSL's does not share this PATH)")
    return bash


@pytest.mark.parametrize("name", CLIS)
def test_the_three_clis_resolve_to_the_stand_ins(name):
    assert Path(shutil.which(name)).parent == FIRST


@pytest.mark.parametrize("name", CLIS)
def test_each_stand_in_refuses_and_records(later_fakes, name):
    _refused(later_fakes, _unguarded(
        "import shutil, subprocess, sys\n"
        f"sys.exit(subprocess.run([shutil.which('{name}'), '--version']).returncode)"))


@pytest.mark.parametrize("name", CLIS)
def test_script_stand_ins_refuse_and_record(later_fakes, name):
    """The committed scripts, which the .exe ones shadow on Windows."""
    argvs = [[str(BIN / name)]]
    if os.name == "nt":
        argvs = [[str(BIN / f"{name}.cmd")], [_bash(), str(BIN / name)]]
    for argv in argvs:
        _refused(later_fakes, _unguarded(f"import subprocess; subprocess.run({argv!r})"))


@needs_exe
@pytest.mark.parametrize("mode", ["-I", "-S", "-E", "PYTHONPATH"])
def test_unguarded_python_child_meets_the_stand_in(later_fakes, tmp_path, mode):
    code = (
        "import shutil, subprocess, sys\n"
        "assert 'hydra_core.vendor_guard' not in sys.modules\n"
        "subprocess.run('claude --version', shell=True)\n"
        "subprocess.run([shutil.which('claude'), '--version'])\n"
        # The shape production uses: on Windows only a .exe answers it.
        "subprocess.run(['claude', '--version'])\n"
    )
    if mode == "PYTHONPATH":
        _refused(later_fakes, [sys.executable, "-c", code], count=3,
                 env=dict(os.environ, PYTHONPATH=str(tmp_path)))
    else:
        _refused(later_fakes, _unguarded(code, mode), count=3)


def test_spawnv_does_not_search_path(later_fakes, tmp_path):
    """A bare name starts nothing, so there is nothing to record."""
    res = run_text(_unguarded(
        "import os\n"
        "try: print(os.spawnv(os.P_WAIT, 'claude', ['claude', '--version']))\n"
        "except FileNotFoundError: print('not found')\n"),
        cwd=str(tmp_path), capture_output=True, timeout=60)
    # POSIX reports the failed exec as status 127.
    assert res.stdout.strip() in ("not found", "127"), res.stdout + res.stderr
    assert not later_fakes.exists()
    assert vendor_guard.drain() == []


@pytest.mark.parametrize("wrapper", ["timeout 30", "nohup"])
def test_wrapper_meets_the_stand_in(later_fakes, tmp_path, wrapper):
    bash, tool = _bash(), wrapper.split()[0]
    if run_text([bash, "-c", f"command -v {tool}"], capture_output=True).returncode:
        pytest.skip(f"no {tool} in bash")
    _refused(later_fakes, [bash, "-c", f"{wrapper} claude --version"], cwd=tmp_path)


@pytest.mark.parametrize("kind", ["cmd", "ps1"] if os.name == "nt" else ["sh"])
def test_script_file_meets_the_stand_in(later_fakes, tmp_path, kind):
    script = tmp_path / f"route.{kind}"
    script.write_text("claude --version\n", encoding="ascii")
    if kind == "ps1":
        shell = shutil.which("pwsh") or shutil.which("powershell")
        argv = [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)]
    else:
        argv = [str(script)] if kind == "cmd" else ["/bin/sh", str(script)]
    _refused(later_fakes, argv)


_ARGV = "['claude', '--version']"


@pytest.mark.parametrize("call", ["spawnvp", "spawnvpe", "execvp", "spawnv", "spawnve"])
def test_os_exec_and_spawn_meet_the_stand_in(later_fakes, call):
    if not hasattr(os, call):
        pytest.skip(f"os.{call} does not exist on this platform")
    if os.name == "nt" and call == "spawnve":
        pytest.skip("os.spawnve crashes the interpreter on Windows (seen on 3.14, any program)")
    env = ", dict(os.environ)" if call.endswith("e") else ""
    if call == "execvp":
        line = f"os.execvp('claude', {_ARGV})"
    elif "vp" in call:
        line = f"sys.exit(os.{call}(os.P_WAIT, 'claude', {_ARGV}{env}))"
    else:
        line = f"sys.exit(os.{call}(os.P_WAIT, shutil.which('claude'), {_ARGV}{env}))"
    _refused(later_fakes, _unguarded(f"import os, shutil, sys\n{line}"))


@pytest.mark.parametrize("js", [
    "require('child_process').execSync('claude --version', {stdio: 'inherit'})",
    "require('child_process').spawnSync('claude', ['--version'], "
    "{shell: true, stdio: 'inherit'})",
    pytest.param(
        "require('child_process').spawnSync('claude', ['--version'], {stdio: 'inherit'})",
        marks=needs_exe),
], ids=["execSync", "spawn-shell", "spawn"])
def test_node_child_process_meets_the_stand_in(later_fakes, js):
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    _refused(later_fakes, [node, "-e", js])


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell only")
def test_positional_powershell_command_meets_the_stand_in(later_fakes):
    _refused(later_fakes, _unguarded(
        "import subprocess\n"
        "subprocess.run(['powershell', '-NoProfile', 'claude', '-p', 'x'])"))


# 8. Which PATH the suite uses.
def _dir_with(parent: Path, name: str, *files: str) -> str:
    folder = parent / name
    folder.mkdir()
    for file in files:
        (folder / file).write_bytes(b"")
    return str(folder)


def test_suite_path_drops_the_real_clis_on_windows_only(tmp_path):
    exe = _dir_with(tmp_path, "exe", "claude.exe")
    npm = _dir_with(tmp_path, "npm", "codex", "codex.cmd", "codex.ps1")
    shared = _dir_with(tmp_path, "shared", "agy.cmd", "node.exe")
    plain = _dir_with(tmp_path, "plain", "other.exe")
    given = os.pathsep.join([exe, npm, str(BIN), shared, plain])
    assert plugin.suite_path(given, windows=True).split(os.pathsep) == [
        str(BIN), shared, plain]
    assert plugin.suite_path(given, windows=False).split(os.pathsep) == [
        str(BIN), exe, npm, shared, plain]


def test_suite_path_refuses_to_run_beside_an_unremovable_executable(tmp_path):
    shared = _dir_with(tmp_path, "shared", "claude.exe", "git.exe")
    with pytest.raises(pytest.UsageError, match="claude.exe"):
        plugin.suite_path(shared, windows=True)


def test_exe_stand_ins_make_that_refusal_unnecessary(tmp_path):
    shared = _dir_with(tmp_path, "shared", "claude.exe", "git.exe")
    built = _dir_with(tmp_path, "built", *(f"{n}.exe" for n in CLIS))
    assert plugin.suite_path(shared, windows=True, exe_dir=built).split(os.pathsep) == [
        built, str(BIN), shared]


@pytest.mark.skipif(os.name != "nt", reason=".exe stand-ins are Windows only")
def test_without_the_launcher_builder_the_run_warns_and_falls_back(tmp_path):
    attempt = ("subprocess.run([sys.executable, '-I', '-c', CODE], "
               "capture_output=True, text=True, timeout=60)")
    bare = ("try: subprocess.run(['claude', '--version'])\n"
            "except FileNotFoundError: print('not found')")
    shell = "subprocess.run('claude --version', shell=True)"
    res = _nested_pytest(tmp_path, (
        "import os, subprocess, sys\n"
        "from hydra_core import vendor_guard\n\n"
        "def test_fallback():\n"
        "    first = os.environ['PATH'].split(os.pathsep)[0]\n"
        "    assert os.path.basename(first) == '_vendor_guard_bin'\n"
        f"    res = {attempt.replace('CODE', repr('import subprocess' + chr(10) + bare))}\n"
        "    assert res.stdout.strip() == 'not found', res.stdout + res.stderr\n"
        "    assert vendor_guard.drain() == []\n"
        f"    {attempt.replace('CODE', repr('import subprocess; ' + shell))}\n"
        "    assert 'stand-in' in vendor_guard.drain()[0]\n"
    ), before="import sys\nsys.modules['pip._vendor.distlib.scripts'] = None\n")
    assert res.returncode == 0 and "1 passed" in res.stdout, res.stdout + res.stderr
    assert res.stdout.count("WARNING vendor guard: no .exe stand-ins") == 1, res.stdout


def test_the_session_directory_stays_only_after_an_attempt(tmp_path):
    clean = _nested_pytest(tmp_path / "clean", "def test_ok():\n    pass\n")
    assert clean.returncode == 0, clean.stdout + clean.stderr
    assert list((tmp_path / "clean" / "nested" / "vg").iterdir()) == []
    leaked = _nested_pytest(tmp_path / "leaked", (
        "import contextlib\n"
        "from hydra_core.proc import run_text\n\n"
        "def test_swallowed():\n"
        "    with contextlib.suppress(Exception):\n"
        f"        run_text(['claude{EXT}'])\n"))
    assert leaked.returncode == 1, leaked.stdout + leaked.stderr
    (kept,) = (tmp_path / "leaked" / "nested" / "vg").iterdir()
    assert "refused to start vendor CLI" in (kept / "attempts.log").read_text()


def test_only_live_daemon_gets_the_original_path(tmp_path, monkeypatch):
    marker = _dir_with(tmp_path, "marker")
    given = os.pathsep.join([marker, os.environ["PATH"].split(os.pathsep, 1)[1]])
    monkeypatch.setenv("PATH", given)
    monkeypatch.setenv("GIVEN_PATH", given)
    res = _nested_pytest(tmp_path, (
        "import os, pytest\n\n"
        "def _guarded():\n"
        "    first = os.environ['PATH'].split(os.pathsep)[:2]\n"
        "    return '_vendor_guard_bin' in map(os.path.basename, first)\n\n"
        "def test_before():\n    assert _guarded()\n\n"
        "@pytest.mark.live_daemon\n"
        "def test_live():\n    assert os.environ['PATH'] == os.environ['GIVEN_PATH']\n\n"
        "def test_after():\n    assert _guarded()\n"
    ))
    assert res.returncode == 0 and "3 passed" in res.stdout, res.stdout + res.stderr
