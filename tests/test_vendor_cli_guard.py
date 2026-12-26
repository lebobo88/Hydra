"""The suite-wide guard against real vendor CLIs (Hydra#246).

Every program that could start here is one of the session's stand-ins or a
recording fake in ``tmp_path``: ``fakes`` puts it first on ``PATH``,
``later_fakes`` behind the stand-ins.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

import _vendor_guard_plugin as plugin
from hydra_core import vendor_guard
from hydra_core.proc import popen_detached, run_text

ROOT = Path(__file__).resolve().parents[1]
SITE = ROOT / "tests" / "_vendor_guard_site"
BIN = Path(plugin._BIN)  # this session's stand-ins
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


def test_child_without_the_log_variable_still_records(fakes):
    env = dict(os.environ)
    env.pop(vendor_guard.LOG_ENV)
    res = _child(_BARE_ATTEMPT, env)
    assert res.stdout.strip() == "VendorCLIBlocked", res.stderr
    (attempt,) = vendor_guard.drain()
    assert attempt.startswith("[child process ")
    assert not fakes.exists()


def test_child_with_an_unusable_log_says_so_and_still_refuses(fakes, tmp_path):
    env = dict(os.environ, **{vendor_guard.LOG_ENV: str(tmp_path / "no-such-dir" / "x.log")})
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
                   before: str = "", vg: str = "vg"):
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
    # So that its session directory goes with tmp_path.
    env["HYDRA_TEST_VENDOR_ROOT"] = str(nested / vg)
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
def _write_fakes(bindir: Path, log: Path) -> None:
    """Recording fakes of every kind a lookup can find."""
    bindir.mkdir()
    for name in CLIS:
        fake = bindir / name
        fake.write_bytes(f'#!/bin/sh\necho {name} >>"{log.as_posix()}"\n'.encode())
        fake.chmod(0o755)
        if os.name == "nt":
            (bindir / f"{name}.cmd").write_bytes(f'@echo {name}>>"{log}"\r\n'.encode())
    if os.name == "nt":
        # The .exe fakes are built the way the .exe stand-ins are.
        plugin.build_launchers(bindir, (
            "def main():\n"
            f"    with open({str(log)!r}, 'a') as fh:\n"
            "        fh.write('@NAME@\\n')\n\n"
            "main()\n"))


@pytest.fixture
def later_fakes(tmp_path, monkeypatch) -> Path:
    """Recording fakes standing for the real CLIs, behind the stand-ins."""
    bindir = tmp_path / "real"
    log = tmp_path / "real-calls.log"
    _write_fakes(bindir, log)
    # Directly behind the stand-ins, so that they also shadow any real CLI that
    # is still on PATH (POSIX keeps those directories).
    entries = os.environ["PATH"].split(os.pathsep)
    entries.insert(1 if Path(entries[0]) == BIN else 0, str(bindir))
    monkeypatch.setenv("PATH", os.pathsep.join(entries))
    return log


def _refused(later_fakes: Path, argv: list[str], *, count: int = 1,
             cwd: Path | None = None, env: dict[str, str] | None = None) -> None:
    """Run ``argv``; the stand-in must record it and the fake must stay unused."""
    res = run_text(argv, cwd=str(cwd or ROOT), env=env, capture_output=True,
                   stdin=subprocess.DEVNULL, timeout=60)
    said = res.stdout + res.stderr
    assert not later_fakes.exists(), said
    attempts = plugin.drain()  # the watcher too: it must have left them alone
    assert len(attempts) == count, (attempts, said)
    assert all(a.startswith("[child process stand-in] refused to start vendor CLI")
               for a in attempts), attempts
    assert "vendor guard: refused to start vendor CLI" in res.stderr, said


def _unguarded(code: str, flag: str = "-I") -> list[str]:
    """A Python child that the in-process guard is not in."""
    return [sys.executable, flag, "-c", code]


def find_bash() -> str | None:
    """A bash that shares this environment's ``PATH``.

    On Windows that is Git's, found from ``git.exe``. Never the ``System32`` or
    ``WindowsApps`` launcher, which start WSL.
    """
    git = shutil.which("git") if os.name == "nt" else None
    for parent in Path(git).resolve().parents[:3] if git else ():
        if (parent / "bin" / "bash.exe").is_file():
            return str(parent / "bin" / "bash.exe")
    bash = shutil.which("bash")
    if bash and not {"system32", "windowsapps"} & {p.lower() for p in Path(bash).parts}:
        return bash
    return None


def _bash() -> str:
    bash = find_bash()
    if not bash:
        pytest.skip("no bash (WSL's does not share this PATH)")
    return bash


@pytest.mark.skipif(os.name != "nt", reason="the WSL launchers are Windows only")
def test_finds_gits_bash_and_never_the_wsl_launcher(tmp_path, monkeypatch):
    found: dict[str, str] = {}
    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: found.get(name))
    for folder in ("System32", "Microsoft/WindowsApps"):
        found["bash"] = str(tmp_path / folder / "bash.exe")
        assert find_bash() is None
    git = tmp_path / "Git"
    for file in ("cmd/git.exe", "mingw64/bin/git.exe", "bin/bash.exe"):
        (git / file).parent.mkdir(parents=True, exist_ok=True)
        (git / file).touch()
    for file in ("cmd/git.exe", "mingw64/bin/git.exe"):
        found["git"] = str(git / file)
        assert Path(find_bash()) == (git / "bin" / "bash.exe").resolve()


@pytest.mark.parametrize("name", CLIS)
def test_the_three_clis_resolve_to_the_stand_ins(name):
    assert Path(shutil.which(name)).parent == BIN


@pytest.mark.parametrize("name", CLIS)
def test_each_stand_in_refuses_and_records(later_fakes, name):
    _refused(later_fakes, _unguarded(
        "import shutil, subprocess, sys\n"
        f"sys.exit(subprocess.run([shutil.which('{name}'), '--version']).returncode)"))


KINDS = ["exe", "cmd", "sh"] if os.name == "nt" else ["sh"]


def _stand_in(kind: str, name: str) -> list[str]:
    """The argv that starts one particular stand-in."""
    if kind == "sh":
        return [_bash(), str(BIN / name)] if os.name == "nt" else [str(BIN / name)]
    return [str(BIN / f"{name}.{kind}")]


def _start(argv: list[str]) -> list[str]:
    return _unguarded(f"import subprocess, sys; sys.exit(subprocess.run({argv!r}).returncode)")


@pytest.mark.parametrize("name", CLIS)
@pytest.mark.parametrize("kind", KINDS)
def test_stand_in_records_without_the_log_variable(later_fakes, kind, name):
    env = dict(os.environ)
    env.pop(vendor_guard.LOG_ENV)
    _refused(later_fakes, _start(_stand_in(kind, name)), env=env)


@pytest.mark.parametrize("kind", KINDS)
def test_stand_in_that_cannot_log_still_refuses_and_says_so(tmp_path, kind):
    bindir = tmp_path / "s"
    plugin.write_stand_ins(bindir, tmp_path / "no-such-dir" / "x.log")
    argv = [str(bindir / f"claude.{kind}")] if kind != "sh" else [str(bindir / "claude")]
    if kind == "sh" and os.name == "nt":
        argv = [_bash(), *argv]
    res = run_text(_start(argv), capture_output=True, timeout=60)
    assert res.returncode == 97, res.stdout + res.stderr
    assert "vendor guard: could not write the log" in res.stderr
    assert "vendor guard: refused to start vendor CLI" in res.stderr
    assert vendor_guard.drain() == []


def test_stand_ins_log_into_an_awkward_path(tmp_path):
    bash = find_bash()
    through_bash = (f"        argvs += [[{bash!r}, os.path.join(bindir, 'agy')]]\n"
                    if bash else "")
    res = _nested_pytest(tmp_path, (
        "import os, shutil, subprocess, sys\n"
        "from hydra_core import vendor_guard\n\n"
        "def test_every_kind():\n"
        "    bindir = os.environ['PATH'].split(os.pathsep)[0]\n"
        "    assert '%TEMP%' in bindir\n"
        "    env = {k: v for k, v in os.environ.items() if k != 'HYDRA_TEST_VENDOR_LOG'}\n"
        "    argvs = [[shutil.which('claude')]]\n"
        "    if os.name == 'nt':\n"
        "        # By name: cmd would expand a %TEMP% written on its command line.\n"
        "        argvs += [['codex.cmd']]\n"
        + through_bash +
        "    for argv in argvs:\n"
        "        code = f'import subprocess; subprocess.run({argv!r})'\n"
        "        res = subprocess.run([sys.executable, '-I', '-c', code], env=env,\n"
        "                             capture_output=True, timeout=60)\n"
        "        attempts = vendor_guard.drain()\n"
        "        assert len(attempts) == 1, (argv, attempts, res.stderr)\n"
        "        assert 'refused to start vendor CLI' in attempts[0]\n"
    ), vg="v %TEMP% \u00e9 ! ' & ^")
    assert res.returncode == 0 and "1 passed" in res.stdout, res.stdout + res.stderr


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
    "require('child_process').spawnSync('claude', ['--version'], {stdio: 'inherit'})",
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
    assert plugin.suite_path(given, str(BIN), windows=True).split(os.pathsep) == [
        str(BIN), shared, plain]
    assert plugin.suite_path(given, str(BIN), windows=False).split(os.pathsep) == [
        str(BIN), exe, npm, shared, plain]


@pytest.mark.parametrize("where", [
    "python", "base-python", "checkout", "tests", "system32", "windows", "tool"])
def test_startup_refuses_a_real_executable_searched_before_path(tmp_path, where):
    folders = {
        "python": tmp_path / "py", "base-python": tmp_path / "base",
        "checkout": tmp_path / "co", "tests": tmp_path / "co" / "tests",
        "windows": tmp_path / "win", "system32": tmp_path / "win" / "System32",
        "tool": tmp_path / "tool",
    }
    for folder in folders.values():
        folder.mkdir(parents=True, exist_ok=True)
    (folders["tool"] / "git.exe").write_bytes(b"")
    first = plugin.searched_first(
        (str(folders["python"] / "python.exe"), str(folders["base-python"] / "python.exe")),
        folders["checkout"], str(folders["windows"]))

    def start() -> None:
        plugin.suite_path(str(folders["tool"]), str(BIN), windows=True, first=first)

    start()
    name = "agy.com" if where == "windows" else "claude.exe"
    (folders[where] / name).write_bytes(b"")
    with pytest.raises(pytest.UsageError, match=name):
        start()


@pytest.mark.skipif(os.name != "nt", reason="CreateProcess is Windows only")
def test_a_session_checks_those_places_as_it_starts(tmp_path):
    real = _dir_with(tmp_path, "base", "claude.exe")
    res = _nested_pytest(
        tmp_path, "def test_never():\n    pass\n",
        before=f"import sys\nsys._base_executable = {os.path.join(real, 'python.exe')!r}\n")
    said = res.stdout + res.stderr
    assert res.returncode != 0 and "passed" not in res.stdout, said
    assert "a bare-name start can reach" in said, said


@pytest.mark.skipif(os.name != "nt", reason=".exe stand-ins are Windows only")
def test_a_failed_exe_build_stops_the_session(tmp_path):
    res = _nested_pytest(
        tmp_path, "def test_never():\n    pass\n",
        before="import sys\nsys.modules['pip._vendor.distlib.scripts'] = None\n")
    said = res.stdout + res.stderr
    assert res.returncode != 0 and "passed" not in res.stdout, said
    assert "could not build the .exe stand-ins" in said, said
    assert "python -m ensurepip" in said, said


def test_a_process_that_outlives_its_session_is_still_refused(tmp_path):
    real, log = tmp_path / "real", tmp_path / "real-calls.log"
    _write_fakes(real, log)
    go, done = tmp_path / "go", tmp_path / "done"
    survivor = (
        "import os, subprocess, time\n"
        f"end = time.time() + 90\n"
        f"while not os.path.exists({str(go)!r}) and time.time() < end: time.sleep(0.1)\n"
        "res = subprocess.run(['claude', '--version'])\n"
        f"with open({str(done)!r} + '.part', 'w') as fh: fh.write(str(res.returncode))\n"
        f"os.replace({str(done)!r} + '.part', {str(done)!r})\n"
    )
    res = _nested_pytest(tmp_path, (
        "import os, subprocess, sys\n\n"
        "def test_leaves_a_process_behind():\n"
        f"    path = os.environ['PATH'] + os.pathsep + {str(real)!r}\n"
        f"    subprocess.Popen([sys.executable, '-I', '-c', {survivor!r}],\n"
        "                     env=dict(os.environ, PATH=path), stdin=subprocess.DEVNULL,\n"
        "                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
    ))
    assert res.returncode == 0, res.stdout + res.stderr
    go.touch()  # the nested session is over
    end = time.time() + 60
    while not done.exists() and time.time() < end:
        time.sleep(0.1)
    assert done.read_text() == "97"
    assert not log.exists()
    (session,) = (tmp_path / "nested" / "vg").iterdir()
    assert "refused to start vendor CLI" in (session / "attempts.log").read_text()


def test_prune_removes_only_old_directories_of_ours(tmp_path, monkeypatch):
    root, outside = tmp_path / "vg", tmp_path / "outside"
    root.mkdir()
    old = time.time() - 48 * 3600

    def make(path: Path, *, age: float = old) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x", encoding="utf-8")
        os.utime(path, (age, age))
        return path

    make(root / "aaaaaaaaaaaa" / "hydra-vendor-guard")
    make(root / "bbbbbbbbbbbb" / "hydra-vendor-guard", age=time.time() - 3600)
    make(root / "not-ours" / "hydra-vendor-guard")
    make(root / "cccccccccccc" / "no-marker")
    target = make(outside / "hydra-vendor-guard")
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(outside), str(root / "dddddddddddd"))
    else:
        os.symlink(outside, root / "dddddddddddd")
    make(root / f"{'1' * 32}.log")
    make(root / f"{'2' * 32}.log", age=time.time() - 3600)
    make(root / "notes.log")
    # rmtree happens to refuse a link too; prune must not even hand it one.
    removed, rmtree = [], shutil.rmtree
    monkeypatch.setattr(plugin.shutil, "rmtree",
                        lambda p, **kw: (removed.append(Path(p).name), rmtree(p, **kw)))
    plugin.prune(root)
    assert removed == ["aaaaaaaaaaaa"]
    assert sorted(p.name for p in root.iterdir()) == sorted([
        "bbbbbbbbbbbb", "not-ours", "cccccccccccc", "dddddddddddd",
        f"{'2' * 32}.log", "notes.log"])
    assert target.exists()


def test_only_live_daemon_gets_the_original_path(tmp_path, monkeypatch):
    marker = _dir_with(tmp_path, "marker")
    given = os.pathsep.join([marker, os.environ["PATH"].split(os.pathsep, 1)[1]])
    monkeypatch.setenv("PATH", given)
    monkeypatch.setenv("GIVEN_PATH", given)
    res = _nested_pytest(tmp_path, (
        "import os, pytest\n\n"
        "def _guarded():\n"
        "    first = os.environ['PATH'].split(os.pathsep)[0]\n"
        "    return os.path.isfile(os.path.join(first, os.pardir, 'hydra-vendor-guard'))\n\n"
        "def test_before():\n    assert _guarded()\n\n"
        "@pytest.mark.live_daemon\n"
        "def test_live():\n    assert os.environ['PATH'] == os.environ['GIVEN_PATH']\n\n"
        "def test_after():\n    assert _guarded()\n"
    ))
    assert res.returncode == 0 and "3 passed" in res.stdout, res.stdout + res.stderr
