"""Vendor CLIs that ``PATH`` does not stand between (Hydra#246).

Every ``claude``, ``codex`` or ``agy`` here is a copy of this interpreter or an
empty file in ``tmp_path``. A copy that is allowed to run writes a marker file
after a delay, so a missing marker shows that it did not run to completion.

Most cases run a nested pytest: its watcher handles its own processes, and this
session's watcher leaves them to it.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

import _vendor_guard_plugin as plugin
import _vendor_guard_watcher as watcher_module
from hydra_core import vendor_guard
from hydra_core.proc import run_text
from test_vendor_cli_guard import BIN, ROOT, _nested_pytest

windows = pytest.mark.skipif(os.name != "nt", reason="Windows only")


def _python_as(folder: Path, name: str) -> Path:
    """A small single-process program called ``name``: the interpreter itself."""
    folder.mkdir(parents=True, exist_ok=True)
    base = Path(getattr(sys, "_base_executable", sys.executable))
    for library in base.parent.glob("*.dll"):
        shutil.copy(library, folder)
    return Path(shutil.copy(base, folder / f"{name}.exe"))


def _writes(marker: Path, after: float = 2.0) -> str:
    return f"import time; time.sleep({after}); open({str(marker)!r}, 'w').close()"


def _fake_env(**extra: str) -> dict[str, str]:
    """The environment a copied interpreter needs to find its library."""
    return dict(os.environ, PYTHONHOME=sys.base_prefix, **extra)


def _unguarded(argv: list[str], *, swallow: bool = False) -> list[str]:
    """A Python child without the in-process guard that runs ``argv``."""
    run = f"sys.exit(subprocess.run({argv!r}).returncode)"
    if swallow:
        run = (f"try: subprocess.run({argv!r}, check=True)\n"
               "except Exception: pass")
    return [sys.executable, "-I", "-c", f"import subprocess, sys\n{run}"]


# -- in process: a program that sits beside a real CLI --------------------------


def _beside(folder: Path, cli: str) -> Path:
    """An empty ``tool.exe`` with an empty vendor executable next to it."""
    folder.mkdir()
    (folder / cli).write_bytes(b"")
    tool = folder / "tool.exe"
    tool.write_bytes(b"")
    return tool


@windows
@pytest.mark.parametrize("how", ["absolute", "bare", "extensionless", "shell"])
@pytest.mark.parametrize("cli", ["claude.exe", "codex.exe", "agy.com"])
def test_refuses_a_program_beside_a_real_cli(tmp_path, monkeypatch, cli, how):
    tool = _beside(tmp_path / "d", cli)
    monkeypatch.setenv("PATH", f"{tool.parent}{os.pathsep}{os.environ['PATH']}")
    argv = {"absolute": [str(tool)], "bare": ["tool.exe"], "extensionless": ["tool"],
            "shell": ["cmd", "/c", "tool.exe"]}[how]
    with pytest.raises(vendor_guard.VendorCLIBlocked):
        subprocess.run(argv, stdin=subprocess.DEVNULL, timeout=30)
    (attempt,) = vendor_guard.drain()
    assert "sits beside the real" in attempt and cli in attempt


@windows
def test_a_session_stand_in_directory_is_not_real(tmp_path):
    session = tmp_path / "0123456789ab"
    session.mkdir()
    (session / vendor_guard.MARKER).touch()
    tool = _beside(session / "bin", "claude.exe")
    with pytest.raises(OSError):  # started, and an empty file is no program
        subprocess.run([str(tool)])
    assert vendor_guard.drain() == []


@windows
def test_a_swallowed_start_beside_a_real_cli_fails_the_run(tmp_path):
    tool = _beside(tmp_path / "d", "claude.exe")
    res = _nested_pytest(tmp_path, (
        "import subprocess\n\n"
        "def test_swallows():\n"
        f"    try: subprocess.run([{str(tool)!r}])\n"
        "    except Exception: pass\n"
    ))
    assert res.returncode == 1, res.stdout + res.stderr
    assert "1 passed, 1 error" in res.stdout and "sits beside the real" in res.stdout, res.stdout


# -- routes that only the working-directory switch or the watcher cover ---------


@windows
@pytest.mark.parametrize("swallow", [False, True], ids=["checked", "swallowed"])
@pytest.mark.parametrize("route", [
    "cwd", "start-process", "own-directory", "absolute-path", "replaced-path"])
def test_an_unguarded_start_is_stopped_and_fails_the_run(tmp_path, monkeypatch, route, swallow):
    fakes, marker = tmp_path / "fakes", tmp_path / "ran"
    claude = _python_as(fakes, "claude")
    args = ["-S", "-c", _writes(marker)]
    env, cwd = _fake_env(), tmp_path
    said = "found by the process watcher; terminated"
    if route == "cwd":
        # The nested session has to set the switch itself.
        env.pop("NODEFAULTCURRENTDIRECTORYINEXEPATH", None)
        monkeypatch.delenv("NoDefaultCurrentDirectoryInExePath", raising=False)
        argv, cwd = ["claude", *args], fakes
        said = "through the PATH stand-in"
    elif route == "start-process":
        # ShellExecute ignores the switch. It looks along PATH first, where the
        # stand-in answers, so this takes a PATH without one.
        (fakes / "fake.py").write_text(_writes(marker), encoding="utf-8")
        shell = shutil.which("powershell")
        argv = [shell, "-NoProfile", "-Command",
                "Start-Process claude.exe -ArgumentList '-S','fake.py' -Wait -WindowStyle Hidden"]
        cwd = fakes
    elif route == "own-directory":
        tool = _python_as(fakes, "tool")
        argv = [str(tool), "-S", "-c",
                f"import subprocess, sys; sys.exit(subprocess.run({['claude', *args]!r}).returncode)"]
    elif route == "absolute-path":
        argv = [str(claude), *args]
    else:
        argv = ["claude", *args]
        env["PATH"] = str(fakes)
    check = "" if swallow or route == "start-process" else "    assert res.returncode == 0\n"
    test_code = (
        "import os, subprocess\n\n"
        "def test_attempt():\n"
        f"    env = dict(os.environ, PYTHONHOME={env['PYTHONHOME']!r})\n"
        + (f"    env['PATH'] = {str(fakes)!r}\n"
           if route in ("start-process", "replaced-path") else "")
        + f"    res = subprocess.run({_unguarded(argv, swallow=swallow)!r}, cwd={str(cwd)!r},\n"
        "                         env=env, capture_output=True, timeout=60)\n"
        + check
    )
    res = _nested_pytest(tmp_path, test_code)
    assert not marker.exists(), res.stdout
    assert said in res.stdout, res.stdout + res.stderr
    assert res.returncode == 1 and "1 error" in res.stdout, res.stdout


@windows
def test_live_daemon_exempts_what_its_test_starts(tmp_path):
    """Its children, theirs, and those started after it ends; nothing else."""
    claude = _python_as(tmp_path / "fakes", "claude")
    during, later, guarded = tmp_path / "during", tmp_path / "later", tmp_path / "guarded"
    go = tmp_path / "go"

    def start(marker: Path) -> list[str]:
        return _unguarded([str(claude), "-S", "-c", _writes(marker, 0.5)])

    survivor = (
        "import os, subprocess, time\n"
        "end = time.time() + 60\n"
        f"while not os.path.exists({str(go)!r}) and time.time() < end: time.sleep(0.1)\n"
        f"subprocess.run({start(later)!r})\n"
    )
    res = _nested_pytest(tmp_path, (
        "import os, subprocess, sys, pytest\n\n"
        "def _env():\n"
        f"    return dict(os.environ, PYTHONHOME={sys.base_prefix!r})\n\n"
        "@pytest.mark.live_daemon\n"
        "def test_live(request):\n"
        f"    subprocess.run({start(during)!r}, env=_env(), check=True, timeout=60)\n"
        f"    request.config.left = subprocess.Popen(\n"
        f"        [sys.executable, '-I', '-c', {survivor!r}], env=_env())\n\n"
        "def test_after(request):\n"
        f"    open({str(go)!r}, 'w').close()\n"
        "    request.config.left.wait(60)\n\n"
        "def test_guarded_again():\n"
        f"    subprocess.run({start(guarded)!r}, env=_env(), timeout=60)\n"
    ))
    assert during.exists() and later.exists(), res.stdout + res.stderr
    assert not guarded.exists(), res.stdout
    assert res.returncode == 1 and "3 passed, 1 error" in res.stdout, res.stdout
    assert "ERROR test_nested.py::test_guarded_again" in res.stdout, res.stdout


@windows
def test_a_watcher_that_cannot_start_stops_the_session(tmp_path):
    res = _nested_pytest(
        tmp_path, "def test_never():\n    pass\n",
        before=("import _vendor_guard_watcher as w\n"
                "def fail(*args):\n    raise OSError('no job for you')\n"
                "w.Watcher.__init__ = fail\n"))
    said = res.stdout + res.stderr
    assert res.returncode != 0 and "passed" not in res.stdout, said
    assert "could not set up the process watcher" in said and "no job for you" in said, said


# -- CLIs that run inside a script host ----------------------------------------

_SHIM = r"C:\Users\x\AppData\Roaming\npm" + "\\\\node_modules\\@openai\\codex\\bin\\codex.js"

VENDOR_SCRIPTS = [
    ["node", _SHIM, "exec"],  # as codex.cmd builds it, with a doubled separator
    ["node.exe", "C:/p/NODE_MODULES/@Anthropic-AI/Claude-Code/cli.js"],
    ["node", "--require", "hook.js", "--", "node_modules/@openai/codex/bin/codex.js"],
    ["node", "--max-old-space-size=4096", "/x/claude.mjs"],
    ["bun", "run", "/x/codex.ts"],
    ["deno", "run", "--allow-all", "-c", "deno.json", "claude.ts"],
    ["python", "-W", "ignore", "-IS", r"C:\my tools\Claude.PY"],
    ["pythonw.exe", "-Xutf8", "agy.pyw"],
    ["python3.14", "/x/codex.py"],
    # Only the package says whose these are, however its path is spelled.
    ["node", "C:/x/node_modules//@openai/./codex/bin/other.js"],
    ["node", "x\\node_modules\\@anthropic-ai\\\\claude-code\\cli.js"],
]
INNOCENT = [
    ["python", "-m", "pytest", "tests/test_codex_x.py"],
    ["node", "other.js", "--model", "claude"],
    ["git", "commit", "-m", "claude"],
    ["python", "tool.py", "codex.py"],
    ["python", "-c", "print()", "claude.py"],
    ["python", "-Ic", "pass", "codex.py"],
    ["node", "-e", "1", "codex.js"],
    ["node", "--require", "claude.js", "other.js"],
    ["node", "claude-tools.js"],
    ["node", "node_modules/@openai/other/codex-like.js"],
    ["node", "codex"],
    ["python"],
]


@pytest.mark.parametrize("joined", [False, True], ids=["list", "command-line"])
@pytest.mark.parametrize("argv", VENDOR_SCRIPTS, ids=subprocess.list2cmdline)
def test_finds_the_vendor_script_a_host_runs(argv, joined):
    if joined:
        argv = vendor_guard.split_command_line(subprocess.list2cmdline(argv))
    assert vendor_guard.vendor_script(argv[0], argv)


@pytest.mark.parametrize("joined", [False, True], ids=["list", "command-line"])
@pytest.mark.parametrize("argv", INNOCENT, ids=subprocess.list2cmdline)
def test_reads_only_the_script_argument(argv, joined):
    if joined:
        argv = vendor_guard.split_command_line(subprocess.list2cmdline(argv))
    assert vendor_guard.vendor_script(argv[0], argv) is None


def _script(folder: Path, relative: str, marker: Path, after: float = 2.0) -> Path:
    """A fake CLI script that writes ``marker`` after a delay."""
    path = folder / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    millis = int(after * 1000)
    if path.suffix == ".py":
        text = _writes(marker, after)
    elif path.suffix == ".mjs":
        text = ("import fs from 'node:fs';\n"
                f"setTimeout(() => fs.writeFileSync({json.dumps(str(marker))}, ''), {millis});\n")
    else:
        text = ("setTimeout(() => require('fs')"
                f".writeFileSync({json.dumps(str(marker))}, ''), {millis});\n")
    path.write_text(text, encoding="utf-8")
    return path


def _node() -> str:
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    return node


_CODEX_JS = "node_modules/@openai/codex/bin/codex.js"


@pytest.mark.parametrize("how", ["list", "relative", "shell", "python"])
def test_the_hook_refuses_a_vendor_script(tmp_path, how):
    marker = tmp_path / "ran"
    relative = {"python": "claude.py",  # only the cwd says whose cli.js this is
                "relative": "node_modules/@anthropic-ai/claude-code/cli.js"}.get(how, _CODEX_JS)
    script = _script(tmp_path, relative, marker, 0.0)
    argv: object = ["node", str(script)]
    kwargs: dict = {}
    if how == "relative":
        argv, kwargs = ["node", "cli.js"], {"cwd": str(script.parent)}
    elif how == "shell":
        argv, kwargs = f'node "{script}"', {"shell": True}
    elif how == "python":
        argv = [sys.executable, str(script)]
    with pytest.raises(vendor_guard.VendorCLIBlocked):
        subprocess.run(argv, stdin=subprocess.DEVNULL, timeout=30, **kwargs)
    (attempt,) = vendor_guard.drain()
    assert "vendor CLI script" in attempt
    assert not marker.exists()


@windows
@pytest.mark.parametrize("relative", [
    _CODEX_JS, "node_modules/@anthropic-ai/claude-code/cli.js", "tools/claude.mjs",
    "tools/agy.py"], ids=["codex-package", "claude-package", "by-name", "python"])
def test_an_unguarded_script_start_is_stopped_and_fails_the_run(tmp_path, relative):
    marker = tmp_path / "ran"
    script = _script(tmp_path / "npm", relative, marker)
    if script.suffix == ".py":
        host, path_dir = sys.executable, str(tmp_path)
        argv = [host, "-S", str(script)]
    else:
        path_dir = os.path.dirname(_node())
        # The shim's own spelling: a doubled separator before node_modules.
        argv = ["node", f"{tmp_path / 'npm'}\\\\{relative}"]
    res = _nested_pytest(tmp_path, (
        "import os, subprocess\n\n"
        "def test_attempt():\n"
        f"    env = dict(os.environ, PATH={path_dir!r})\n"
        f"    subprocess.run({_unguarded(argv, swallow=True)!r}, env=env,\n"
        "                   capture_output=True, timeout=60)\n"
    ))
    assert not marker.exists(), res.stdout
    assert "vendor CLI script" in res.stdout, res.stdout + res.stderr
    assert "found by the process watcher" in res.stdout, res.stdout
    assert res.returncode == 1 and "1 passed, 1 error" in res.stdout, res.stdout


@windows
def test_innocent_commands_that_mention_a_cli_are_left_alone(tmp_path):
    """Each lives long enough for the watcher to have inspected it."""
    node = _node()
    git = shutil.which("git")
    markers = {n: tmp_path / f"{n}-ran" for n in ("pytest", "node", "tool", "inline", "eval")}
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    _script(tmp_path, "tests/test_codex_x.py", markers["pytest"], 1.0).write_text(
        f"def test_x():\n    {_writes(markers['pytest'], 1.0)}\n", encoding="utf-8")
    _script(tmp_path, "other.js", markers["node"], 1.0)
    _script(tmp_path, "tool.py", markers["tool"], 1.0)
    commands = [
        [sys.executable, "-m", "pytest", "tests/test_codex_x.py", "-q", "-p", "no:cacheprovider"],
        [node, "other.js", "--model", "claude"],
        [git, "init", "-q", "repo"],
        [git, "-C", "repo", "-c", "user.name=x", "-c", "user.email=x@x", "-c",
         "core.hooksPath=none", "commit", "-q", "--allow-empty", "-m", "claude"],
        [sys.executable, "tool.py", "codex.py"],
        [sys.executable, "-c", _writes(markers["inline"], 1.0), "claude.py"],
        [node, "-e", f"setTimeout(() => require('fs').writeFileSync("
                     f"{json.dumps(str(markers['eval']))}, ''), 1000)", "codex.js"],
    ]
    code = ("import subprocess\n"
            f"for argv in {commands!r}:\n"
            f"    subprocess.run(argv, cwd={str(tmp_path)!r}, check=True)\n")
    res = run_text([sys.executable, "-I", "-c", code], capture_output=True,
                   stdin=subprocess.DEVNULL, timeout=120)
    assert plugin.drain() == []
    assert res.returncode == 0, res.stdout + res.stderr
    assert [n for n, m in markers.items() if not m.exists()] == []


# -- detached and breakaway starts ----------------------------------------------

_BREAKAWAY = 0x01000000  # CREATE_BREAKAWAY_FROM_JOB


@windows
@pytest.mark.parametrize("how", ["popen_detached", "breakaway-then-retry"])
def test_a_child_that_tries_to_leave_the_job_is_stopped(tmp_path, how):
    claude = _python_as(tmp_path / "fakes", "claude")
    marker, denied = tmp_path / "ran", tmp_path / "denied"
    argv = [str(claude), "-S", "-c", _writes(marker)]
    # An unguarded child: the variable goes before hydra_core is imported.
    child = ("import os, subprocess, sys\n"
             "os.environ.pop('HYDRA_TEST_NO_DAEMONS')\n"
             f"sys.path.insert(0, {str(ROOT)!r})\n")
    if how == "popen_detached":
        child += ("from hydra_core.proc import popen_detached\n"
                  f"try: popen_detached({argv!r}).wait(30)\n"
                  "except OSError: pass\n")
    else:
        child += (f"try: subprocess.Popen({argv!r}, creationflags={_BREAKAWAY}).wait(30)\n"
                  "except PermissionError:\n"
                  f"    open({str(denied)!r}, 'w').close()\n"
                  f"    try: subprocess.run({argv!r})\n"
                  "    except OSError: pass\n")
    res = _nested_pytest(tmp_path, (
        "import os, subprocess, sys\n\n"
        "def test_attempt():\n"
        f"    env = dict(os.environ, PYTHONHOME={sys.base_prefix!r})\n"
        f"    subprocess.run([sys.executable, '-I', '-c', {child!r}], env=env,\n"
        "                   capture_output=True, timeout=60, check=True)\n"
    ))
    assert not marker.exists(), res.stdout
    assert how == "popen_detached" or denied.exists(), res.stdout
    assert "found by the process watcher" in res.stdout, res.stdout + res.stderr
    assert res.returncode == 1 and "1 passed, 1 error" in res.stdout, res.stdout


@windows
def test_a_detached_child_stays_in_the_job_and_outlives_pytest(tmp_path):
    go, done = tmp_path / "go", tmp_path / "done"
    survivor = (
        "import os, time\n"
        "end = time.time() + 60\n"
        f"while not os.path.exists({str(go)!r}) and time.time() < end: time.sleep(0.1)\n"
        f"open({str(done)!r}, 'w').close()\n"
    )
    res = _nested_pytest(tmp_path, (
        "import subprocess, sys, pytest\n"
        "import _vendor_guard_plugin as plugin\n"
        "from hydra_core.proc import popen_detached\n\n"
        "def test_detaches():\n"
        "    with pytest.raises(PermissionError):\n"
        f"        subprocess.Popen([sys.executable, '-c', 'pass'], creationflags={_BREAKAWAY})\n"
        f"    child = popen_detached([sys.executable, '-c', {survivor!r}],\n"
        "                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,\n"
        "                           stderr=subprocess.DEVNULL)\n"
        "    assert plugin.WATCHER.contains(int(child._handle))\n"
    ))
    assert res.returncode == 0 and "1 passed" in res.stdout, res.stdout + res.stderr
    assert not done.exists()
    go.touch()  # the nested session is over
    end = time.time() + 60
    while not done.exists() and time.time() < end:
        time.sleep(0.1)
    assert done.exists()


# -- the watcher itself, on this session's -------------------------------------

_SUSPENDED = 0x4  # CreateProcess flag


def _start(argv: list[str], **kwargs) -> subprocess.Popen:
    """Start a fake from the pytest process, past the in-process guard."""
    with vendor_guard.suspended():
        return subprocess.Popen(argv, env=_fake_env(), stdin=subprocess.DEVNULL, **kwargs)


def _resume(process: subprocess.Popen) -> None:
    import ctypes

    ctypes.WinDLL("ntdll").NtResumeProcess(ctypes.c_void_p(int(process._handle)))


@pytest.fixture
def deaf(monkeypatch):
    """Lose every notification, as Windows is allowed to."""
    monkeypatch.setattr(plugin.WATCHER, "_on_message", lambda *args: None)


@windows
def test_a_same_named_process_outside_the_job_is_left_alone(tmp_path):
    """A helper starts one fake, then its own watcher, then a second fake.

    Only the second is in that watcher's job. This session's job holds both, so
    their folder is listed for its watcher to leave alone.
    """
    fakes = tmp_path / "fakes"
    claude = _python_as(fakes, "claude")
    outside, inside = tmp_path / "outside-ran", tmp_path / "inside-ran"
    plugin._register("dir", str(fakes), [plugin._REGISTRY])
    helper = (
        "import json, os, subprocess, sys\n"
        "from pathlib import Path\n"
        "os.environ.pop('HYDRA_TEST_NO_DAEMONS')\n"
        f"sys.path[:0] = [{str(ROOT / 'tests')!r}, {str(ROOT)!r}]\n"
        "import _vendor_guard_watcher as w\n"
        f"first = subprocess.Popen([{str(claude)!r}, '-S', '-c', {_writes(outside, 1.0)!r}])\n"
        "reports = []\n"
        f"watcher = w.Watcher(reports.append, Path({str(tmp_path / 'none.tsv')!r}), None)\n"
        "in_job = watcher.contains(int(first._handle))\n"
        "watcher._inspect(first.pid)  # as if the pid had been reported\n"
        f"try: subprocess.run([{str(claude)!r}, '-S', '-c', {_writes(inside)!r}])\n"
        "except OSError: pass\n"
        "code = first.wait(30)\n"
        "watcher.sync()\n"
        "print(json.dumps([in_job, first.pid, code, reports]))\n"
    )
    res = run_text([sys.executable, "-I", "-c", helper], env=_fake_env(),
                   capture_output=True, stdin=subprocess.DEVNULL, timeout=60)
    assert res.returncode == 0, res.stderr
    in_job, pid, code, reports = json.loads(res.stdout)
    assert not in_job
    assert code == 0 and outside.exists(), reports
    # The helper's watcher was working: it stopped the one in its job.
    assert len(reports) == 1 and f"(pid {pid})" not in reports[0], reports
    assert not inside.exists()
    assert plugin.drain() == []


@windows
@pytest.mark.parametrize("error,assigned", [(5, 0), (234, 9000)], ids=["denied", "more-data"])
def test_a_job_that_cannot_be_listed_is_a_failure(monkeypatch, error, assigned):
    import ctypes

    def query(job, information, listed, size, length):
        listed._obj.assigned = assigned
        ctypes.set_last_error(error)
        return 0

    with monkeypatch.context() as patch:
        patch.setattr(plugin.WATCHER._k, "QueryInformationJobObject", query)
        (attempt,) = plugin.drain()
    assert f"process watcher failed: could not list the job (error {error}," in attempt


@windows
@pytest.mark.parametrize("short", [1, 1000], ids=["resolves", "persists"])
def test_a_listing_without_an_exiting_process_is_not_a_failure(monkeypatch, short):
    """The call succeeds, so the process missing from the list is on its way out."""
    calls = []

    def query(job, information, listed, size, length):
        calls.append(None)
        listed._obj.assigned = 2
        listed._obj.count = 1 if len(calls) <= short else 2
        return 1

    with monkeypatch.context() as patch:
        patch.setattr(plugin.WATCHER._k, "QueryInformationJobObject", query)
        listed = plugin.WATCHER._listed()
    assert plugin.drain() == []
    assert len(calls) == min(short + 1, watcher_module._LISTINGS)
    assert len(listed) == (2 if short == 1 else 1)


@windows
def test_reconciling_the_job_catches_a_lost_notification(tmp_path, deaf):
    claude, marker = _python_as(tmp_path, "claude"), tmp_path / "ran"
    process = _start([str(claude), "-S", "-c", _writes(marker)])
    try:
        (attempt,) = plugin.drain()
        assert "terminated" in attempt and str(process.pid) in attempt
        assert process.wait(30) == watcher_module.KILL_EXIT_CODE
        assert not marker.exists()
    finally:
        process.kill()


@windows
def test_an_exited_process_still_held_is_recorded(tmp_path, deaf):
    claude = _python_as(tmp_path, "claude")
    process = _start([str(claude), "-S", "-c", "pass"])
    assert process.wait(30) == 0
    plugin.WATCHER._inspect(process.pid)
    (attempt,) = plugin.drain()
    assert "it had exited" in attempt and "claude.exe" in attempt


@windows
def test_a_running_stand_in_is_not_terminated():
    process = _start([str(BIN / "claude.exe")], creationflags=_SUSPENDED,
                     stderr=subprocess.DEVNULL)
    try:
        assert plugin.drain() == []  # inspected while it cannot exit
        _resume(process)
        assert process.wait(30) == 97
        (attempt,) = plugin.drain()
        assert "through the PATH stand-in" in attempt
    finally:
        process.kill()


def _sleeper() -> subprocess.Popen:
    return _start([sys.executable, "-S", "-c", "import time; time.sleep(60)"])


@windows
def test_a_termination_that_fails_is_recorded(tmp_path, deaf, monkeypatch):
    claude = _python_as(tmp_path, "claude")
    process = _start([str(claude), "-S", "-c", "import time; time.sleep(60)"])
    try:
        with monkeypatch.context() as patch:
            patch.setattr(plugin.WATCHER._k, "TerminateProcess", lambda handle, code: 0)
            (attempt,) = plugin.drain()
        assert "could not be terminated" in attempt and process.poll() is None
    finally:
        process.kill()
        process.wait(30)


@windows
@pytest.mark.parametrize("error,recorded", [(5, True), (87, False)], ids=["denied", "gone"])
def test_a_process_that_cannot_be_opened(deaf, monkeypatch, error, recorded):
    import ctypes

    process = _sleeper()
    real = plugin.WATCHER._k.OpenProcess

    def opening(access, inherit, pid):
        if pid not in (process.pid, 999_999_999):
            return real(access, inherit, pid)
        ctypes.set_last_error(error)
        return 0

    try:
        with monkeypatch.context() as patch:
            patch.setattr(plugin.WATCHER._k, "OpenProcess", opening)
            plugin.WATCHER._inspect(999_999_999)  # not listed in the job
            attempts = plugin.drain()
            assert plugin.drain() == []  # reported once
        assert len(attempts) == recorded
        assert all(f"pid {process.pid}" in a and "access denied" in a for a in attempts)
    finally:
        process.kill()
        process.wait(30)


@windows
def test_a_host_whose_command_line_cannot_be_read(deaf, monkeypatch):
    """Not terminated; the teardown listing fails the run for it, once."""
    import ctypes

    process = _sleeper()
    real = plugin.WATCHER._command_line
    process_id = ctypes.WinDLL("kernel32").GetProcessId
    process_id.argtypes = (ctypes.c_void_p,)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(plugin.WATCHER, "_command_line",
                          lambda h: None if process_id(h) == process.pid else real(h))
            plugin.WATCHER._inspect(process.pid)  # as it is first reported
            assert vendor_guard.drain() == []
            (attempt,) = plugin.drain()
            assert plugin.drain() == []
        assert "could not read the command line" in attempt and str(process.pid) in attempt
        assert process.poll() is None
    finally:
        process.kill()
        process.wait(30)


@windows
def test_a_command_line_that_is_not_there_yet_is_read_again(monkeypatch):
    watcher = plugin.WATCHER
    real, failures = watcher._ntdll.NtQueryInformationProcess, []

    def late(*args):
        if len(failures) < 4:
            failures.append(args)
            return -1
        return real(*args)

    monkeypatch.setattr(watcher._ntdll, "NtQueryInformationProcess", late)
    assert "python" in watcher._command_line(watcher._k.GetCurrentProcess()).lower()
    assert len(failures) == 4


# -- pruning --------------------------------------------------------------------


def test_prune_keeps_a_running_session_however_old(tmp_path):
    root = tmp_path / "vg"
    marker = root / "aaaaaaaaaaaa" / vendor_guard.MARKER
    stand_in = marker.parent / "bin" / "claude"
    stand_in.parent.mkdir(parents=True)
    stand_in.touch()
    marker.touch()
    old = marker.stat().st_mtime - 30 * 24 * 3600
    os.utime(marker, (old, old))
    with plugin.hold(marker):
        plugin.prune(root)
        # Not just the open marker, which Windows would keep anyway.
        assert stand_in.exists()
    plugin.prune(root)
    assert not marker.parent.exists()


def test_this_session_is_marked_as_running():
    assert plugin._running(str(plugin._SESSION / vendor_guard.MARKER))
