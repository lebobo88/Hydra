"""W3.3 (Hydra#96) -- the bare ``hydra`` launcher in ``plugins/hydra/bin``.

The launcher resolves the checkout without ``CLAUDE_PLUGIN_ROOT`` (HYDRA_ROOT,
then the ``../../..`` script anchor, then ``$AIAPP_BASE/Hydra``) and runs
``hydra_core.cli``. Hermetic: no daemon, no network. The one live probe is
marked ``live_daemon`` and excluded by default.
"""
from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
BIN = REPO / "plugins" / "hydra" / "bin"
BASH_LAUNCHER = BIN / "hydra"
CMD_LAUNCHER = BIN / "hydra.cmd"
HOOK = REPO / "plugins" / "hydra" / "hooks" / "hydra-block-bash-writes.ps1"

_BASH = shutil.which("bash")
_PWSH = shutil.which("pwsh") or shutil.which("powershell")

_needs_bash = pytest.mark.skipif(_BASH is None, reason="bash not on PATH")
_needs_nt = pytest.mark.skipif(os.name != "nt", reason="cmd launcher is Windows-only")
_needs_pwsh = pytest.mark.skipif(_PWSH is None, reason="pwsh/powershell not on PATH")


def _clean_env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items()
           if k not in ("HYDRA_ROOT", "AIAPP_BASE", "HYDRA_PYTHON", "CLAUDE_PLUGIN_ROOT")}
    env.update(extra)
    return env


def _run_bash(args: list[str], cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run([_BASH, str(BASH_LAUNCHER), *args], cwd=cwd, env=env,
                          capture_output=True, text=True, timeout=120)


def _run_cmd(args: list[str], cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(["cmd", "/c", str(CMD_LAUNCHER), *args], cwd=cwd, env=env,
                          capture_output=True, text=True, timeout=120)


def _assert_root_discovered(res: subprocess.CompletedProcess) -> None:
    assert res.returncode == 0, "launcher root discovery failed (exit != 0)"
    out = res.stdout.strip()
    assert Path(out).resolve() == REPO.resolve(), "launcher root is not the repo root"
    assert (Path(out) / "hydra_core" / "cli.py").exists(), "launcher root lacks hydra_core/cli.py"
    assert Path(out).name != "plugins", "launcher anchor stopped at plugins/"


@_needs_bash
def test_launcher_discovers_root_without_env(tmp_path: Path) -> None:
    res = _run_bash(["--launcher-root"], tmp_path, _clean_env())
    _assert_root_discovered(res)


@_needs_nt
def test_cmd_launcher_discovers_root_without_env(tmp_path: Path) -> None:
    res = _run_cmd(["--launcher-root"], tmp_path, _clean_env())
    _assert_root_discovered(res)


@_needs_bash
def test_bash_launcher_help(tmp_path: Path) -> None:
    res = _run_bash(["tool", "--help"], tmp_path, _clean_env())
    assert res.returncode == 0, res.stderr
    for word in ("list", "describe", "call"):
        assert word in res.stdout


@_needs_nt
def test_cmd_launcher_help(tmp_path: Path) -> None:
    res = _run_cmd(["tool", "--help"], tmp_path, _clean_env())
    assert res.returncode == 0, res.stderr
    for word in ("list", "describe", "call"):
        assert word in res.stdout


def test_launcher_files_are_lf_and_executable() -> None:
    data = BASH_LAUNCHER.read_bytes()
    assert data.startswith(b"#!/usr/bin/env bash\n")
    assert b"\r" not in data
    attrs = (BIN / ".gitattributes").read_text(encoding="utf-8")
    assert "hydra text eol=lf" in attrs


def test_launcher_never_reads_plugin_root() -> None:
    for f in (BASH_LAUNCHER, CMD_LAUNCHER):
        assert "CLAUDE_PLUGIN_ROOT" not in f.read_text(encoding="utf-8"), f.name


@_needs_bash
def test_launcher_unresolvable_root(tmp_path: Path) -> None:
    # Copy the launcher outside any checkout so the ../../.. anchor misses too.
    d = tmp_path / "a" / "b" / "c"
    d.mkdir(parents=True)
    script = d / "hydra"
    script.write_bytes(BASH_LAUNCHER.read_bytes())
    secret = "SECRET-ARGV-TOKEN-12345"
    res = subprocess.run([_BASH, str(script), secret, "tool"], cwd=tmp_path,
                         env=_clean_env(HYDRA_ROOT=str(tmp_path / "nope")),
                         capture_output=True, text=True, timeout=60)
    assert res.returncode == 127
    assert "cannot locate the Hydra checkout; set HYDRA_ROOT" in res.stderr
    assert secret not in res.stdout + res.stderr


@_needs_pwsh
def test_bash_writes_hook_allows_tool_call(tmp_path: Path) -> None:
    payload = {"tool_name": "Bash", "cwd": str(tmp_path),
               "tool_input": {"command": "hydra tool call hydra_control hydra.squad.list '{}'"}}
    env = dict(os.environ)
    env["HYDRA_ENFORCE_ROUTING"] = "1"
    env["CLAUDE_PROJECT_DIR"] = str(REPO)
    env.pop("HYDRA_PP_STAGE_ACTIVE", None)
    res = subprocess.run([_PWSH, "-NoProfile", "-File", str(HOOK)], input=json.dumps(payload),
                         capture_output=True, text=True, env=env, timeout=120)
    assert res.returncode == 0, f"hook blocked `hydra tool call`: {res.stderr}"


# ---------------------------------------------------------------------------
# Boundary coverage (Reflexion retry): metacharacters, delayed expansion, exact
# argv forwarding, interpreter probing.
# ---------------------------------------------------------------------------

_ARGV_PY = "import json, sys\nprint(json.dumps(sys.argv[1:]))\n"
_WEIRD_ARGS = ["tool", "has space", 'say "hi"', "$HOME", "*", "--secret=x", "", "it's"]


def _argv_shim_bash(d: Path) -> Path:
    """Fake interpreter (pure bash, no native exec) printing argv NUL-separated."""
    shim = d / "fakepy"
    shim.write_bytes(b"#!/usr/bin/env bash\nprintf '%s\\0' \"$@\"\n")
    shim.chmod(0o755)
    return shim


def _sys32_only_path() -> str:
    """PATH holding only System32 (cmd, findstr): no python, python3 or py."""
    return os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")


def _fake_cli_root(base: Path, body: str) -> Path:
    fake = base / "fake_root"
    (fake / "hydra_core").mkdir(parents=True)
    (fake / "hydra_core" / "__init__.py").write_text("", encoding="utf-8")
    (fake / "hydra_core" / "cli.py").write_text(body, encoding="utf-8")
    return fake


@_needs_nt
def test_cmd_root_with_metacharacters(tmp_path: Path) -> None:
    msg = "cmd launcher misprinted or executed root path"
    root = tmp_path / "Hydra & echo PWNED & Tools ^ (x) !y!"
    (root / "plugins" / "hydra" / "bin").mkdir(parents=True)
    (root / "hydra_core").mkdir()
    (root / "hydra_core" / "cli.py").write_text("", encoding="utf-8")
    launcher = root / "plugins" / "hydra" / "bin" / "hydra.cmd"
    launcher.write_bytes(CMD_LAUNCHER.read_bytes())
    # /s /c "..." keeps the single outer quote pair strippable regardless of the path.
    cmdline = f'cmd /d /s /c ""{launcher}" --launcher-root"'
    # PATH has no python/py at all: the root print must be interpreter-independent.
    env = _clean_env(PATH=_sys32_only_path())
    res = subprocess.run(cmdline, cwd=tmp_path, env=env, capture_output=True,
                         text=True, timeout=60)
    assert res.returncode == 0, msg
    assert res.stderr.strip() == "", msg
    lines = res.stdout.splitlines()
    assert len(lines) == 1, msg
    assert os.path.normcase(os.path.realpath(lines[0])) == \
        os.path.normcase(os.path.realpath(str(root))), msg


@_needs_nt
def test_cmd_delayed_expansion_preserves_bang(tmp_path: Path) -> None:
    msg = "cmd launcher altered argument under delayed expansion"
    # A .cmd/.bat interpreter shim would hide the defect (cmd re-reads its own argv),
    # so the interpreter is the real native python and the "cli" is a fake checkout
    # module that echoes sys.argv as JSON.
    fake = tmp_path / "fake_root"
    (fake / "hydra_core").mkdir(parents=True)
    (fake / "hydra_core" / "__init__.py").write_text("", encoding="utf-8")
    (fake / "hydra_core" / "cli.py").write_text(_ARGV_PY, encoding="utf-8")
    env = _clean_env(HYDRA_PYTHON=sys.executable, HYDRA_ROOT=str(fake))
    # `cmd /V:ON` itself consumes `^` on a command line that also contains `!`
    # (before the launcher runs), so bang-bearing and caret-bearing arguments are
    # exercised in separate invocations; each must arrive byte-exact.
    for args in (["tool", "p !x! q", "!NOPE_UNDEF!y", "a!b", "!!", "plain"],
                 ["tool", "c ^ d", "^^ ^^", "e ^ f ^ g", "plain"]):
        cmdline = subprocess.list2cmdline(["cmd", "/V:ON", "/c", str(CMD_LAUNCHER), *args])
        res = subprocess.run(cmdline, cwd=tmp_path, env=env, capture_output=True,
                             text=True, timeout=60)
        assert res.returncode == 0, msg + ": " + res.stderr
        got = json.loads(res.stdout.strip().splitlines()[-1])
        assert got == args, msg


@_needs_bash
def test_bash_forwards_args_exactly(tmp_path: Path) -> None:
    shim = _argv_shim_bash(tmp_path)
    (tmp_path / "glob_a").write_text("", encoding="utf-8")
    # The call is made from a bash driver with literal quoting so no Windows
    # command-line parsing (MSYS globbing / quote rules) sits between test and launcher.
    call = " ".join(shlex.quote(a) for a in _WEIRD_ARGS)
    driver = tmp_path / "driver.sh"
    driver.write_bytes(f"bash {shlex.quote(BASH_LAUNCHER.as_posix())} {call}\n".encode())
    env = _clean_env(HYDRA_PYTHON=shim.as_posix(), HYDRA_ROOT=str(REPO))
    res = subprocess.run([_BASH, driver.as_posix()], cwd=tmp_path, env=env,
                         capture_output=True, timeout=60)
    assert res.returncode == 0, res.stderr
    got = res.stdout.decode("utf-8").split("\0")[:-1]
    assert got == ["-m", "hydra_core.cli", *_WEIRD_ARGS], "bash launcher altered arguments"


# -- interpreter selection -------------------------------------------------

_SECRET = "SECRET-ARGV-TOKEN-98765"


def _fake_bash(d: Path, name: str, kind: str) -> None:
    probe_310 = ('import sys; sys.version_info = (3, 10, 12, "final", 0); '
                 'exec(sys.argv[1])')
    body = {
        "old": "exit 1\n",                      # runs probe, version too old
        "stub": "exit 0\n",                     # Store shim: exits 0, runs nothing
        "sentinel_rc1": ('if [ "$1" = "-c" ]; then echo HYDRA_PY_OK; fi\n'
                         "exit 1\n"),           # prints the sentinel but fails
        # a real interpreter that reports version 3.10 while running the real probe
        "py310": ('if [ "$1" = "-c" ]; then exec "$HYDRA_TEST_REAL_PY" -c '
                  f"'{probe_310}' \"$2\"; fi\n" "exit 1\n"),
        "good": ('if [ "$1" = "-3" ]; then shift; fi\n'
                 'if [ "$1" = "-c" ]; then exec "$HYDRA_TEST_REAL_PY" "$@"; fi\n'
                 f'echo "FAKE-OK {name} $*"\n'),
    }[kind]
    f = d / name
    f.write_bytes(("#!/usr/bin/env bash\n" + body).encode())
    f.chmod(0o755)


def _fake_cmd(d: Path, name: str, kind: str) -> None:
    probe_310 = ('import sys; sys.version_info = (3, 10, 12, ' + "'final'" +
                 ', 0); exec(sys.argv[1])')
    body = {
        "old": "@exit /b 1\r\n",
        "stub": "@exit /b 0\r\n",
        "sentinel_rc1": ('@echo off\r\nif "%~1"=="-c" echo HYDRA_PY_OK\r\n'
                         'exit /b 1\r\n'),
        "py310": ('@echo off\r\nif not "%~1"=="-c" exit /b 1\r\n'
                  f'"%HYDRA_TEST_REAL_PY%" -c "{probe_310}" %2\r\nexit /b %ERRORLEVEL%\r\n'),
        "good": ('@echo off\r\nif "%~1"=="-3" goto py3\r\n'
                 'echo %2| findstr /c:HYDRA_PY_OK >nul\r\nif not errorlevel 1 goto probe\r\n'
                 f'echo FAKE-OK {name} %*\r\nexit /b 0\r\n'
                 ':probe\r\n"%HYDRA_TEST_REAL_PY%" %*\r\nexit /b %ERRORLEVEL%\r\n'
                 ':py3\r\necho %3| findstr /c:HYDRA_PY_OK >nul\r\n'
                 'if not errorlevel 1 goto probe3\r\n'
                 f'echo FAKE-OK {name} %*\r\nexit /b 0\r\n'
                 ':probe3\r\n"%HYDRA_TEST_REAL_PY%" -c %3\r\nexit /b %ERRORLEVEL%\r\n'),
    }[kind]
    (d / f"{name}.bat").write_bytes(body.encode())


def _restricted_path(d: Path, tools: list[str]) -> str:
    """PATH = fake dir + only the dirs holding required tools, none with a real python."""
    dirs = [str(d)]
    for t in tools:
        w = shutil.which(t)
        assert w, t
        td = str(Path(w).parent)
        if td not in dirs:
            dirs.append(td)
    for td in dirs[1:]:
        for py in ("python", "python3", "py", "python.exe", "py.exe", "python3.exe"):
            if (Path(td) / py).exists():
                pytest.skip(f"real interpreter {py} lives beside required tool in {td}")
    return os.pathsep.join(dirs)


_LAUNCHERS = [
    pytest.param("bash", marks=_needs_bash),
    pytest.param("cmd", marks=_needs_nt),
]


def _setup_and_run(kind: str, tmp_path: Path, fakes: dict[str, str], restrict: bool):
    d = tmp_path / "fakebin"
    d.mkdir()
    for name, k in fakes.items():
        (_fake_bash if kind == "bash" else _fake_cmd)(d, name, k)
    tools = ["bash", "dirname"] + (["cygpath"] if shutil.which("cygpath") else []) \
        if kind == "bash" else ["findstr"]
    path = _restricted_path(d, tools) if restrict else str(d) + os.pathsep + os.environ["PATH"]
    env = _clean_env(PATH=path, HYDRA_TEST_REAL_PY=sys.executable, HYDRA_ROOT=str(REPO))
    args = [_SECRET, "tool"]
    return (_run_bash if kind == "bash" else _run_cmd)(args, tmp_path, env)


@pytest.mark.parametrize("kind", _LAUNCHERS)
def test_interpreter_fallback_skips_old_python(kind: str, tmp_path: Path) -> None:
    res = _setup_and_run(kind, tmp_path, {"python": "old", "python3": "good"}, restrict=False)
    out = res.stdout
    assert "FAKE-OK python3" in out and "FAKE-OK python " not in out, out + res.stderr
    assert "hydra_core.cli" in out


@pytest.mark.parametrize("kind", _LAUNCHERS)
def test_interpreter_rejects_stub_that_exits_zero(kind: str, tmp_path: Path) -> None:
    res = _setup_and_run(kind, tmp_path, {"python": "stub", "python3": "good"}, restrict=False)
    assert "FAKE-OK python3" in res.stdout, res.stdout + res.stderr


@pytest.mark.parametrize("kind", _LAUNCHERS)
def test_interpreter_none_found_exits_nonzero(kind: str, tmp_path: Path) -> None:
    fakes = {"python": "stub", "python3": "old", "py": "stub"}
    res = _setup_and_run(kind, tmp_path, fakes, restrict=True)
    assert res.returncode == 127, res.stdout + res.stderr
    assert "no Python" in res.stderr
    assert _SECRET not in res.stdout + res.stderr
    assert "FAKE-OK" not in res.stdout


@pytest.mark.parametrize("kind", _LAUNCHERS)
def test_interpreter_rejects_sentinel_with_nonzero_exit(kind: str, tmp_path: Path) -> None:
    res = _setup_and_run(kind, tmp_path, {"python": "sentinel_rc1", "python3": "good"},
                         restrict=False)
    assert "FAKE-OK python3" in res.stdout, res.stdout + res.stderr


@pytest.mark.parametrize("kind", _LAUNCHERS)
def test_interpreter_rejects_real_old_version(kind: str, tmp_path: Path) -> None:
    res = _setup_and_run(kind, tmp_path, {"python": "py310", "python3": "good"},
                         restrict=False)
    assert "FAKE-OK python3" in res.stdout, res.stdout + res.stderr
    assert "FAKE-OK python " not in res.stdout


@pytest.mark.parametrize("kind", _LAUNCHERS)
def test_interpreter_py3_fallback_used(kind: str, tmp_path: Path) -> None:
    fakes = {"python": "stub", "python3": "sentinel_rc1", "py": "good"}
    res = _setup_and_run(kind, tmp_path, fakes, restrict=False)
    assert "FAKE-OK py" in res.stdout, res.stdout + res.stderr
    assert "hydra_core.cli" in res.stdout


@_needs_nt
def test_cmd_quote_in_first_argument(tmp_path: Path) -> None:
    msg = "cmd launcher mis-parsed a quote-bearing first argument"
    fake = _fake_cli_root(tmp_path, _ARGV_PY)
    cli = fake / "hydra_core" / "cli.py"
    tmpd = tmp_path / "tmpdir"
    tmpd.mkdir()
    env = _clean_env(HYDRA_PYTHON=sys.executable, HYDRA_ROOT=str(fake),
                     TEMP=str(tmpd), TMP=str(tmpd))
    # Raw command-line tails. Embedded quotes are given both unbalanced and, for the
    # metacharacter cases, doubled so the CALLER's own cmd /c parse stays quoted.
    q = chr(34)
    evil = q + "a" + q + q + " & echo PWNED & " + q + q + q
    raws = [
        "a" + q + "b",
        q,
        "--launcher-root" + q + "x",
        evil,
        q + "--launcher-root" + q,
        "--launcher-root " + evil,          # reserved first arg + quote-bearing second
        "--launcher-root " + q,
    ]
    for raw in raws:
        ref = subprocess.run(f'{q}{sys.executable}{q} {q}{cli}{q} {raw}', cwd=tmp_path,
                             env=env, capture_output=True, text=True, timeout=60)
        res = subprocess.run(f"cmd /d /c {CMD_LAUNCHER} {raw}", cwd=tmp_path, env=env,
                             capture_output=True, text=True, timeout=60)
        label = f"{msg}: {raw!r}: rc={res.returncode} out={res.stdout!r} err={res.stderr!r}"
        assert "PWNED" not in res.stdout.splitlines(), label
        assert "PWNED" not in res.stderr, label
        if raw.startswith(("--launcher-root ", q + "--launcher-root" + q)):
            assert res.returncode == 0 and res.stdout.strip() == str(fake), label
        else:
            assert res.returncode == 0 and res.stderr.strip() == "", label
            assert json.loads(res.stdout.strip().splitlines()[-1]) ==                 json.loads(ref.stdout.strip().splitlines()[-1]), label
        assert list(tmpd.iterdir()) == [], "temp file left behind: " + label


@_needs_nt
def test_cmd_launcher_root_without_interpreter(tmp_path: Path) -> None:
    msg = "cmd --launcher-root required an interpreter"
    tmpd = tmp_path / "tmpdir"
    tmpd.mkdir()
    env = _clean_env(PATH=_sys32_only_path(), TEMP=str(tmpd), TMP=str(tmpd))
    env.pop("HYDRA_PYTHON", None)
    res = _run_cmd(["--launcher-root"], tmp_path, env)
    assert res.returncode == 0, msg + ": " + res.stderr
    assert Path(res.stdout.strip()).resolve() == REPO.resolve(), msg
    assert list(tmpd.iterdir()) == [], "temp file left behind"
    # and a normal command with no interpreter fails cleanly without echoing argv
    res = _run_cmd(["SECRET-ARGV-TOKEN-1", "tool"], tmp_path, env)
    assert res.returncode == 127 and "SECRET-ARGV-TOKEN-1" not in res.stdout + res.stderr
    assert list(tmpd.iterdir()) == [], "temp file left behind"


def _snapshot(d: Path) -> dict[str, bytes | None]:
    out: dict[str, bytes | None] = {}
    for f in sorted(d.rglob("*")):
        out[str(f.relative_to(d))] = f.read_bytes() if f.is_file() else None
    return out


@_needs_nt
def test_cmd_launcher_root_quoted_without_interpreter(tmp_path: Path) -> None:
    msg = "cmd quoted --launcher-root required an interpreter"
    tmpd = tmp_path / "tmpdir"
    tmpd.mkdir()
    env = _clean_env(PATH=_sys32_only_path(), TEMP=str(tmpd), TMP=str(tmpd))
    res = subprocess.run(f'cmd /d /c {CMD_LAUNCHER} "--launcher-root"', cwd=tmp_path, env=env,
                         capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, msg + ": " + res.stderr
    assert Path(res.stdout.strip()).resolve() == REPO.resolve(), msg
    assert list(tmpd.iterdir()) == [], "temp file left behind"


_NO_INTERP_MSG = "cannot inspect arguments (TEMP unusable) and no Python 3.11+ found"


@_needs_nt
def test_cmd_temp_unwritable(tmp_path: Path) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("i am a file", encoding="utf-8")
    bad = str(blocker / "sub")          # a path under an existing FILE cannot be created
    # (a) interpreter available: the Python side still recognises --launcher-root
    env = _clean_env(HYDRA_PYTHON=sys.executable, TEMP=bad, TMP=bad)
    for raw in ("--launcher-root", chr(34) + "--launcher-root" + chr(34)):
        res = subprocess.run(f"cmd /d /c {CMD_LAUNCHER} {raw}", cwd=tmp_path, env=env,
                             capture_output=True, text=True, timeout=60)
        assert res.returncode == 0, res.stderr
        assert Path(res.stdout.strip()).resolve() == REPO.resolve(), raw
    # (b) no interpreter: distinct exit code, fixed message, nothing echoed
    env = _clean_env(PATH=_sys32_only_path(), TEMP=bad, TMP=bad)
    secret = "SECRET-ARGV-TOKEN-TEMP"
    for args in ([secret, "tool"], ["--launcher-root"]):
        res = _run_cmd(args, tmp_path, env)
        assert res.returncode == 126, res.stdout + res.stderr
        assert _NO_INTERP_MSG in res.stderr
        assert secret not in res.stdout + res.stderr
    assert blocker.read_text(encoding="utf-8") == "i am a file"


@_needs_nt
def test_cmd_temp_collision_does_not_clobber(tmp_path: Path) -> None:
    fake = _fake_cli_root(tmp_path, _ARGV_PY)
    tmpd = tmp_path / "tmpdir"
    tmpd.mkdir()
    # RANDOM pinned in the environment => every allocation attempt collides with the decoy.
    decoy_dir = tmpd / "hydra-launch-7-7-7"
    decoy_dir.mkdir()
    (decoy_dir / "arg.txt").write_text("DECOY-DIR-CONTENT", encoding="utf-8")
    (decoy_dir / "probe.txt").write_text("DECOY-PROBE", encoding="utf-8")
    (tmpd / "hydra-launch-file.txt").write_text("DECOY-FILE", encoding="utf-8")
    (tmpd / "arg.txt").write_text("DECOY-ROOT-ARG", encoding="utf-8")
    (tmpd / "hydra-launch-7-7-7.txt").write_text("DECOY-NAMED", encoding="utf-8")
    before = _snapshot(tmpd)
    base = dict(TEMP=str(tmpd), TMP=str(tmpd))
    pinned = _clean_env(RANDOM="7", HYDRA_PYTHON=sys.executable, HYDRA_ROOT=str(fake), **base)
    # allocation fails 20 times, args are not inspected; Python side still works
    res = _run_cmd(["tool", "x"], tmp_path, pinned)
    assert json.loads(res.stdout.strip().splitlines()[-1]) == ["tool", "x"], res.stderr
    assert _snapshot(tmpd) == before, "decoy clobbered (pinned RANDOM, forward)"
    res = _run_cmd(["--launcher-root"], tmp_path, pinned)
    assert res.returncode == 0 and Path(res.stdout.strip()) == fake, res.stderr
    assert _snapshot(tmpd) == before, "decoy clobbered (pinned RANDOM, root)"
    # no interpreter + pinned RANDOM: probe dir cannot be allocated either
    noint = _clean_env(RANDOM="7", PATH=_sys32_only_path(), **base)
    res = _run_cmd(["tool"], tmp_path, noint)
    assert res.returncode == 126 and _NO_INTERP_MSG in res.stderr, res.stderr
    assert _snapshot(tmpd) == before, "decoy clobbered (pinned RANDOM, no interpreter)"
    # ordinary random names next to the decoys: decoys untouched, nothing new remains
    plain = _clean_env(HYDRA_PYTHON=sys.executable, HYDRA_ROOT=str(fake), **base)
    for n in range(12):
        res = _run_cmd(["--launcher-root"] if n % 2 else ["tool", str(n)], tmp_path, plain)
        assert res.returncode == 0, res.stderr
    assert _snapshot(tmpd) == before, "decoy clobbered or temp entry left behind"


@_needs_nt
def test_cmd_concurrent_launches(tmp_path: Path) -> None:
    fake = _fake_cli_root(tmp_path, _ARGV_PY)
    tmpd = tmp_path / "tmpdir"
    tmpd.mkdir()
    env = _clean_env(HYDRA_PYTHON=sys.executable, HYDRA_ROOT=str(fake),
                     TEMP=str(tmpd), TMP=str(tmpd))
    argsets = [["--launcher-root"] if n % 3 == 0 else [f"arg{n}", "tool"] for n in range(16)]
    procs = [subprocess.Popen(["cmd", "/d", "/c", str(CMD_LAUNCHER), *a], cwd=tmp_path,
                              env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True) for a in argsets]
    for a, pr in zip(argsets, procs):
        out, err = pr.communicate(timeout=120)
        assert pr.returncode == 0 and err.strip() == "", (a, err)
        if a == ["--launcher-root"]:
            assert Path(out.strip()) == fake, a
        else:
            assert json.loads(out.strip().splitlines()[-1]) == a, a
    assert list(tmpd.iterdir()) == [], "hydra-launch-* directory left behind"


@_needs_bash
def test_bash_launcher_root_without_interpreter(tmp_path: Path) -> None:
    d = tmp_path / "emptybin"
    d.mkdir()
    tools = ["bash", "dirname"] + (["cygpath"] if shutil.which("cygpath") else [])
    env = _clean_env(PATH=_restricted_path(d, tools))
    res = _run_bash(["--launcher-root"], tmp_path, env)
    assert res.returncode == 0, "bash --launcher-root required an interpreter: " + res.stderr
    assert Path(res.stdout.strip()).resolve() == REPO.resolve()


@pytest.mark.parametrize("kind", _LAUNCHERS)
def test_cli_nonzero_exit_propagates(kind: str, tmp_path: Path) -> None:
    fake = _fake_cli_root(tmp_path, "import sys" + chr(10) + "sys.exit(3)" + chr(10))
    env = _clean_env(HYDRA_PYTHON=sys.executable, HYDRA_ROOT=str(fake))
    res = (_run_bash if kind == "bash" else _run_cmd)(["tool", "x"], tmp_path, env)
    assert res.returncode == 3, f"exit status not propagated: {res.returncode} {res.stderr}"


@pytest.mark.live_daemon
@_needs_bash
def test_live_bare_hydra_on_bash_path() -> None:
    msg = "bin/ not on Bash PATH: revision gate, return to operator"
    found = subprocess.run([_BASH, "-c", "command -v hydra"], capture_output=True,
                           text=True, timeout=60)
    assert found.returncode == 0 and found.stdout.strip(), msg
    root = subprocess.run([_BASH, "-c", "hydra --launcher-root"], capture_output=True,
                          text=True, timeout=120)
    assert root.returncode == 0, msg
    launcher_root = root.stdout.strip()

    def _norm(p: str) -> str:
        if shutil.which("cygpath"):
            p = subprocess.run(["cygpath", "-m", p], capture_output=True, text=True).stdout.strip()
        return os.path.normcase(os.path.normpath(p))

    expected = Path(launcher_root) / "plugins" / "hydra" / "bin" / "hydra"
    assert _norm(found.stdout.strip()) == _norm(str(expected)), msg
    assert (Path(launcher_root) / "hydra_core" / "cli.py").exists(), msg
