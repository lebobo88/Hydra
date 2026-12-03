"""W3.4 -- no LEAF child process Hydra spawns inherits HYDRA_OPERATOR_KEY.

Every process that launches MCP stdio backends (constructs
``MCPStdioDispatcher`` or the gateway ``AsyncBackendPool``) KEEPS the key in
its own env, because ``hydra_core.backends_env.expand_spec_env`` resolves the
``"HYDRA_OPERATOR_KEY": "${HYDRA_OPERATOR_KEY}"`` references declared by the
in-repo templates (``hydra_core/gateway_templates.json``,
``scripts/backends.template.json``) from the LAUNCHING process's os.environ.
Every other (leaf) child -- claude -p, smoke, pytest, git -- is scrubbed.

``NEEDS_OPERATOR_KEY_SPAWNS`` is the one explicit allow table of kept sites.
The AST scan fails on any spawn site that is neither scrubbed nor listed.
Only throwaway ``secrets.token_hex`` keys are used here.
"""
from __future__ import annotations

import ast
import asyncio
import importlib.util
import os
import re
import secrets
import subprocess
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
_SCANNED_DIRS = ("hydra_core", "mcp_servers")
KEY = "HYDRA_OPERATOR_KEY"
KEY_ID = "HYDRA_OPERATOR_KEY_ID"

_CONTROL = "mcp_servers/hydra_control/server.py"
_DISPATCHER = "hydra_core/dispatcher.py"
_GATEWAY = "mcp_servers/hydra_gateway/server.py"

# (file, enclosing function) -> reason this site must keep HYDRA_OPERATOR_KEY.
NEEDS_OPERATOR_KEY_SPAWNS: dict[tuple[str, str], str] = {
    # --- mandatory kept hydra_control launchers ---
    (_CONTROL, "_run_resume_attended"): (
        "gate-only resume child builds MCPStdioDispatcher for TheEights "
        "(cli.py _build_gate_only_eights_client): a stdio backend launch that "
        "expands ${HYDRA_OPERATOR_KEY} from the child's own env"),
    (_CONTROL, "_launch_resume"): (
        "`hydra resume --live` (cli.py _cmd_resume_locked) builds "
        "MCPStdioDispatcher: stdio backend launch needing ${HYDRA_OPERATOR_KEY}"),
    (_CONTROL, "workflow_budget"): (
        "`budget --set` (cli.py _cmd_budget) mints and verifies the "
        "budget_set operator capability: the backend's own key check"),
    # --- other hydra_control children classified as kept ---
    (_CONTROL, "_launch_run"): (
        "`hydra run --live` (cli.py _cmd_run) builds MCPStdioDispatcher: "
        "stdio backend launch needing ${HYDRA_OPERATOR_KEY}"),
    (_CONTROL, "_launch_ingest"): (
        "`hydra ingest --live` (cli.py _cmd_ingest_locked) builds "
        "MCPStdioDispatcher: stdio backend launch"),
    (_CONTROL, "_run_step"): (
        "`hydra step` (cli.py _cmd_attended_step) uses "
        "_attended_live_dispatcher -> MCPStdioDispatcher: stdio backend launch"),
    (_CONTROL, "_run_submit_host_result"): (
        "`hydra submit-host-result` (cli.py _cmd_attended_submit) uses "
        "_attended_live_dispatcher -> MCPStdioDispatcher: stdio backend launch"),
    (_CONTROL, "_run_finalize"): (
        "`hydra finalize` (cli.py _cmd_finalize) uses "
        "_attended_live_dispatcher -> MCPStdioDispatcher: stdio backend launch"),
    (_CONTROL, "_run_cli_json"): (
        "parameterised sink: env = child_env(needs_operator_key="
        "keep_operator_key); scrubbed unless a kept call site opts in"),
    # --- MCP StdioServerParameters spec-env sites (spawn behaviour unchanged) ---
    (_DISPATCHER, "_async_call"): (
        "MCPStdioDispatcher one-shot stdio spawn; spec env expanded by "
        "expand_spec_env from this (launching) process's env"),
    (_DISPATCHER, "_get_or_connect_pooled_session"): (
        "MCPStdioDispatcher pooled stdio spawn; spec env expanded by "
        "expand_spec_env from this (launching) process's env"),
    (_GATEWAY, "_do_connect"): (
        "gateway AsyncBackendPool stdio spawn; spec env expanded by "
        "expand_spec_env from this (launching) process's env"),
}

# Helper internals that scrub for every caller (the key only passes when a
# caller opts in with needs_operator_key=True, which the scan then lists above).
SCRUBBING_SINKS: dict[tuple[str, str], str] = {
    ("hydra_core/proc.py", "run_text"): "env = child_env(env, needs_operator_key=...)",
    ("hydra_core/proc.py", "popen_detached"): "kwargs['env'] = child_env(...)",
}

_SPAWN_ATTRS = {
    ("subprocess", "run"), ("subprocess", "Popen"),
    ("subprocess", "check_output"), ("subprocess", "check_call"),
    ("asyncio", "create_subprocess_exec"),
}


# --------------------------------------------------------------------------- #
# AST scan                                                                    #
# --------------------------------------------------------------------------- #

def _src(node: ast.AST | None) -> str:
    return "" if node is None else ast.unparse(node)


def _kw(call: ast.Call, name: str) -> ast.expr | None:
    for k in call.keywords:
        if k.arg == name:
            return k.value
    return None


def _is_false(node: ast.expr | None) -> bool:
    return isinstance(node, ast.Constant) and node.value is False


def _call_kind(call: ast.Call) -> str | None:
    f = call.func
    if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name):
        if (f.value.id, f.attr) in _SPAWN_ATTRS:
            return "spawn"
    name = f.id if isinstance(f, ast.Name) else (f.attr if isinstance(f, ast.Attribute) else "")
    return {
        "run_text": "run_text", "popen_detached": "popen_detached",
        "StdioServerParameters": "stdio", "_run_cli_json": "cli_json",
    }.get(name)


def _scan() -> list[dict]:
    """One record per spawn site: file, function, kind, classification."""
    out: list[dict] = []
    for d in _SCANNED_DIRS:
        for path in sorted((REPO_ROOT / d).rglob("*.py")):
            rel = path.relative_to(REPO_ROOT).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module == "subprocess":
                    bad = [a.name for a in node.names
                           if a.name in {"run", "Popen", "check_output", "check_call"}]
                    assert not bad, f"{rel}: bare `from subprocess import {bad}` evades the scan"

            def visit(node: ast.AST, fn_stack: list[ast.AST]) -> None:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    fn_stack = fn_stack + [node]
                if isinstance(node, ast.Call):
                    kind = _call_kind(node)
                    if kind:
                        out.append(_classify(rel, node, kind, fn_stack))
                for child in ast.iter_child_nodes(node):
                    visit(child, fn_stack)

            visit(tree, [])
    return out


def _env_src(call: ast.Call, fn_stack: list[ast.AST]) -> str:
    env = _kw(call, "env")
    if env is None:
        return ""
    if isinstance(env, ast.Name) and fn_stack:
        vals = [_src(n.value) for n in ast.walk(fn_stack[-1])
                if isinstance(n, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == env.id for t in n.targets)]
        return " | ".join(vals)
    return _src(env)


def _classify(rel: str, call: ast.Call, kind: str, fn_stack: list[ast.AST]) -> dict:
    fn = fn_stack[-1].name if fn_stack else "<module>"
    rec = {"file": rel, "fn": fn, "line": call.lineno, "kind": kind}
    if kind == "stdio":
        rec["cls"] = "kept"
    elif kind == "cli_json":
        k = _kw(call, "keep_operator_key")
        rec["cls"] = "scrubbed" if (k is None or _is_false(k)) else "kept"
    elif kind in ("run_text", "popen_detached"):
        k = _kw(call, "needs_operator_key")
        rec["cls"] = "scrubbed" if (k is None or _is_false(k)) else "kept"
    else:  # raw subprocess / asyncio spawn
        if (rel, fn) in SCRUBBING_SINKS:
            rec["cls"] = "sink"
        else:
            es = _env_src(call, fn_stack)
            if "child_env(" in es or "scrub_operator_key(" in es:
                m = re.search(r"needs_operator_key\s*=\s*(\w+)", es)
                rec["cls"] = "scrubbed" if (m is None or m.group(1) == "False") else "kept"
            else:
                rec["cls"] = "unscrubbed"
    return rec


def test_every_spawn_site_is_scrubbed_or_allowlisted():
    recs = _scan()
    assert recs, "scan found nothing -- the scanner is broken"
    problems = []
    kept_keys = set()
    for r in recs:
        key = (r["file"], r["fn"])
        if r["cls"] == "unscrubbed":
            problems.append(f"{r['file']}:{r['line']} ({r['fn']}) spawns without a "
                            "child_env()/scrub_operator_key() env")
        elif r["cls"] == "kept":
            kept_keys.add(key)
            if key not in NEEDS_OPERATOR_KEY_SPAWNS:
                problems.append(f"{r['file']}:{r['line']} ({r['fn']}) keeps the "
                                "operator key but is not in NEEDS_OPERATOR_KEY_SPAWNS")
    assert not problems, "\n".join(problems)
    stale = set(NEEDS_OPERATOR_KEY_SPAWNS) - kept_keys
    assert not stale, f"allow table entries with no matching kept site: {sorted(stale)}"
    for k, reason in NEEDS_OPERATOR_KEY_SPAWNS.items():
        assert reason.strip(), k
    mandatory = {
        (_CONTROL, "_run_resume_attended"), (_CONTROL, "_launch_resume"),
        (_CONTROL, "workflow_budget"),
    }
    assert mandatory <= set(NEEDS_OPERATOR_KEY_SPAWNS)
    for k in mandatory:
        assert re.search(r"stdio|key check", NEEDS_OPERATOR_KEY_SPAWNS[k])
    for k in SCRUBBING_SINKS:
        assert any((r["file"], r["fn"]) == k for r in recs), f"stale sink {k}"


# --------------------------------------------------------------------------- #
# SDK / stdio spawn env                                                       #
# --------------------------------------------------------------------------- #

@pytest.fixture(scope="module", autouse=True)
def _collect_garbage_at_module_end():
    """Finalise cycles created here (fake Popen, event loops) inside this
    module, so a GC pass can never land in a later in-process pytester test
    (tests/test_conftest_pollution_guard.py runs under -W error)."""
    yield
    import gc
    gc.collect()


@pytest.fixture
def key(monkeypatch) -> str:
    k = secrets.token_hex(16)
    monkeypatch.setenv(KEY, k)
    monkeypatch.setenv(KEY_ID, "kid-" + secrets.token_hex(4))
    return k


def test_mcp_sdk_default_env_cannot_carry_operator_key(key):
    import mcp.client.stdio as stdio
    assert KEY not in stdio.DEFAULT_INHERITED_ENV_VARS
    assert KEY not in stdio.get_default_environment()


def _capture_stdio_env(monkeypatch, run_spec) -> dict | None:
    """Patch stdio_client; return the effective child env the SDK would build."""
    import mcp.client.stdio as stdio
    seen: dict = {}

    def _fake(params, *a, **kw):
        seen["env"] = stdio.get_default_environment() | (params.env or {})
        raise RuntimeError("stop-after-capture")

    monkeypatch.setattr(stdio, "stdio_client", _fake)
    try:
        run_spec()
    except Exception:  # noqa: BLE001
        pass
    return seen.get("env")


def _dispatcher_runner(spec: dict, pooled: bool):
    from hydra_core.dispatcher import MCPStdioDispatcher

    def run():
        d = MCPStdioDispatcher(REPO_ROOT)
        d._servers = {"fake": spec}
        coro = (d._get_or_connect_pooled_session("fake") if pooled
                else d._async_call("fake", "noop", {}))
        asyncio.run(coro)
    return run


def _gateway_runner(spec: dict):
    from mcp_servers.hydra_gateway import server as gw

    def run():
        pool = gw.AsyncBackendPool({"fake": spec})
        asyncio.run(pool._do_connect("fake", 0))
    return run


@pytest.mark.parametrize("path", ["dispatcher", "dispatcher_pooled", "gateway"])
def test_stdio_spawn_env_without_declared_key_lacks_it(monkeypatch, key, path):
    spec = {"command": "x", "env": {"FOO": "1"}}
    run = (_gateway_runner(spec) if path == "gateway"
           else _dispatcher_runner(spec, pooled=path == "dispatcher_pooled"))
    env = _capture_stdio_env(monkeypatch, run)
    assert env is not None, "stdio spawn path was never reached"
    assert env["FOO"] == "1"
    assert KEY not in env


@pytest.mark.parametrize("path", ["dispatcher", "dispatcher_pooled", "gateway"])
def test_stdio_spawn_env_with_declared_key_gets_launcher_value(monkeypatch, key, path):
    spec = {"command": "x", "env": {KEY: "${HYDRA_OPERATOR_KEY}"}}
    run = (_gateway_runner(spec) if path == "gateway"
           else _dispatcher_runner(spec, pooled=path == "dispatcher_pooled"))
    env = _capture_stdio_env(monkeypatch, run)
    assert env is not None
    assert env[KEY] == key


def test_expand_spec_env_resolves_from_launcher_env(key):
    from hydra_core.backends_env import expand_spec_env
    out = expand_spec_env({"command": "x", "env": {KEY: "${HYDRA_OPERATOR_KEY}"}},
                          server="s")
    assert out["env"][KEY] == key


# --------------------------------------------------------------------------- #
# Behavioural: captured subprocess env                                        #
# --------------------------------------------------------------------------- #

class _Capture:
    def __init__(self):
        self.envs: list[dict] = []
        self.cmds: list = []


@pytest.fixture
def cap(monkeypatch) -> _Capture:
    c = _Capture()

    def _run(cmd, *a, **kw):
        c.cmds.append(cmd)
        c.envs.append(dict(kw.get("env") or {}))
        return subprocess.CompletedProcess(cmd, 0, stdout='{"ok": true}', stderr="")

    class _Popen:
        pid = 424242
        returncode = 0

        def __init__(self, cmd, *a, **kw):
            c.cmds.append(cmd)
            c.envs.append(dict(kw.get("env") or {}))

        def communicate(self, timeout=None):
            return b"", None

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(subprocess, "run", _run)
    monkeypatch.setattr(subprocess, "Popen", _Popen)
    return c


def _assert_scrubbed(env: dict) -> None:
    assert env, "no env captured -- child would inherit the full environment"
    assert KEY not in env
    assert KEY_ID not in env


def _assert_kept(env: dict, key: str) -> None:
    assert env.get(KEY) == key


def test_run_text_default_env_is_scrubbed(cap, key):
    from hydra_core.proc import run_text
    run_text(["git", "status"])
    _assert_scrubbed(cap.envs[-1])
    assert cap.envs[-1]["PYTHONIOENCODING"] == "utf-8"


def test_run_text_explicit_env_is_scrubbed_unless_opted_in(cap, key):
    from hydra_core.proc import run_text
    explicit = {**os.environ, "X": "1"}
    run_text(["x"], env=explicit)
    _assert_scrubbed(cap.envs[-1])
    assert cap.envs[-1]["X"] == "1"
    run_text(["x"], env=explicit, needs_operator_key=True)
    _assert_kept(cap.envs[-1], key)


def test_popen_detached_scrubs_default_and_explicit_env(cap, key):
    from hydra_core.proc import popen_detached
    popen_detached(["x"])
    _assert_scrubbed(cap.envs[-1])
    popen_detached(["x"], env=dict(os.environ))
    _assert_scrubbed(cap.envs[-1])
    popen_detached(["x"], env=dict(os.environ), needs_operator_key=True)
    _assert_kept(cap.envs[-1], key)


def test_kill_process_tree_env_scrubbed(cap, key):
    from hydra_core import proc
    if os.name != "nt":
        pytest.skip("taskkill path is Windows-only")
    proc.kill_process_tree(12345)
    _assert_scrubbed(cap.envs[-1])


def test_claude_engineer_helper_env_is_scrubbed(cap, key, tmp_path):
    from hydra_core import squad_node
    squad_node._run_claude_cli("hi", cwd=str(tmp_path))
    assert cap.cmds[-1][0] == "claude"
    _assert_scrubbed(cap.envs[-1])
    squad_node._run_claude_cli("hi", cwd=str(tmp_path), read_only=True)
    _assert_scrubbed(cap.envs[-1])


def test_squad_node_smoke_env_is_scrubbed(cap, key, tmp_path, monkeypatch):
    from hydra_core import squad_node
    monkeypatch.setattr(squad_node, "_detect_smoke_command_and_cwd",
                        lambda p: (["echo", "x"], str(tmp_path)))
    squad_node._run_smoke(None, project_path=str(tmp_path), stage_id="s1")
    assert cap.cmds[-1] == ["echo", "x"] or cap.cmds[-1] == "echo x"
    _assert_scrubbed(cap.envs[-1])


def test_smoke_job_start_job_env_is_scrubbed(cap, key, tmp_path):
    from hydra_core import smoke_job
    smoke_job.start_job(tmp_path / "cursor.json", project_path=str(tmp_path),
                        stage_id="s1", call_key="ck1")
    assert any("hydra_core.smoke_job" in str(c) for c in cap.cmds)
    _assert_scrubbed(cap.envs[-1])


def test_smoke_job_run_smoke_tracked_env_is_scrubbed(cap, key, tmp_path, monkeypatch):
    from hydra_core import smoke_job, squad_node
    monkeypatch.setattr(squad_node, "_detect_smoke_command_and_cwd",
                        lambda p: (["echo", "x"], str(tmp_path)))
    smoke_job._run_smoke_tracked(str(tmp_path), "s1", 30)
    _assert_scrubbed(cap.envs[-1])


def test_repo_registry_git_probe_env_is_scrubbed(cap, key, monkeypatch):
    from hydra_core import repo_registry
    monkeypatch.delenv("HYDRA_REPO_BASE", raising=False)
    # Fresh cache restored by monkeypatch: the fake subprocess result must not
    # poison the real module-level probe cache for later tests.
    monkeypatch.setattr(repo_registry, "_GIT_PROBE_CACHE", {})
    repo_registry._get_base()
    assert cap.cmds and cap.cmds[-1][0] == "git"
    _assert_scrubbed(cap.envs[-1])


def test_dispatcher_spawn_subprocess_env_is_scrubbed(cap, key):
    from hydra_core.dispatcher import MCPStdioDispatcher
    d = MCPStdioDispatcher(REPO_ROOT)
    d.spawn_subprocess(["python", "-c", "pass"], env=dict(os.environ))
    _assert_scrubbed(cap.envs[-1])


# --- hydra_control ---------------------------------------------------------- #

@pytest.fixture
def control(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location(
        "hydra_control_server_under_test_child_env",
        REPO_ROOT / "mcp_servers" / "hydra_control" / "server.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "_HYDRA_ROOT", tmp_path)
    monkeypatch.delenv("HYDRA_ALLOW_DETACHED", raising=False)
    return mod


WF = str(uuid.uuid4())


def test_run_cli_json_scrubs_by_default_and_keeps_on_request(control, cap, key):
    control._run_cli_json(["x"], timeout_s=5, err_label="x")
    _assert_scrubbed(cap.envs[-1])
    control._run_cli_json(["x"], timeout_s=5, err_label="x", keep_operator_key=True)
    _assert_kept(cap.envs[-1], key)


def test_scrubbed_cli_children_plan_and_sweep(control, cap, key):
    control._run_plan("g", squad=None, budget=None, workflow_id=WF)
    assert "plan" in cap.cmds[-1]
    _assert_scrubbed(cap.envs[-1])
    control._tool_handlers()["hydra.worktree.sweep_status"]({})
    assert "sweep-worktrees" in cap.cmds[-1]
    _assert_scrubbed(cap.envs[-1])


def test_kept_cli_children_step_submit_finalize(control, cap, key):
    control._run_step(WF)
    assert "step" in cap.cmds[-1]
    _assert_kept(cap.envs[-1], key)
    control._run_submit_host_result(WF, "run1", "call1", {"status": "done"})
    assert "submit-host-result" in cap.cmds[-1]
    _assert_kept(cap.envs[-1], key)
    control._run_finalize(WF)
    assert "finalize" in cap.cmds[-1]
    _assert_kept(cap.envs[-1], key)


def test_run_resume_attended_keeps_key(control, cap, key):
    control._run_resume_attended(WF, "approve", None)
    assert "--gate-only" in cap.cmds[-1]
    _assert_kept(cap.envs[-1], key)


def test_launch_resume_keeps_key_attended_and_detached(control, cap, key, monkeypatch):
    control._launch_resume(WF, "approve", None)  # attended route
    _assert_kept(cap.envs[-1], key)
    monkeypatch.setenv("HYDRA_ALLOW_DETACHED", "1")
    control._launch_resume(WF, "approve", None)  # detached route
    assert "--live" in cap.cmds[-1]
    _assert_kept(cap.envs[-1], key)


def test_launch_run_and_ingest_keep_key(control, cap, key, monkeypatch):
    monkeypatch.setenv("HYDRA_ALLOW_DETACHED", "1")
    control._launch_run("goal", squad=None, budget=None, workflow_id=WF)
    assert "run" in cap.cmds[-1]
    _assert_kept(cap.envs[-1], key)
    control._launch_ingest(WF, [{"type": "DECISION_RECORD"}])
    assert "ingest" in cap.cmds[-1]
    _assert_kept(cap.envs[-1], key)


def test_budget_set_keeps_key_and_read_scrubs(control, cap, key):
    h = control._tool_handlers()["hydra.workflow.budget"]
    h({"workflow_id": WF, "set_budget": 5})
    assert "--set" in cap.cmds[-1]
    _assert_kept(cap.envs[-1], key)
    h({"workflow_id": WF})
    assert "--set" not in cap.cmds[-1]
    _assert_scrubbed(cap.envs[-1])


def test_live_setup_resume_route_keeps_key(control, cap, monkeypatch):
    """A hydra_control resume in a process whose only operator vars are
    HYDRA_OPERATOR_KEY and HYDRA_OPERATOR_ID passes the key through unchanged."""
    for name in list(os.environ):
        if name.startswith("HYDRA_OPERATOR"):
            monkeypatch.delenv(name)
    k = secrets.token_hex(16)
    monkeypatch.setenv(KEY, k)
    monkeypatch.setenv("HYDRA_OPERATOR_ID", "op-" + secrets.token_hex(4))
    res = control._tool_handlers()["hydra.workflow.resume"](
        {"workflow_id": WF, "action": "approve"})
    assert res.get("ok") is True, res
    env = cap.envs[-1]
    assert env[KEY] == k
    assert env["HYDRA_OPERATOR_ID"] == os.environ["HYDRA_OPERATOR_ID"]
