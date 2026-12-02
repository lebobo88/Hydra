"""W3.3 integration gate 3 (Hydra#96): ``hydra tool list|describe|call``.

The CLI talks to a live in-process gateway broker (the step-4 ``_Host`` harness
from test_gateway_broker_lifecycle.py, reused through its ``env`` fixture).
Tripwires count any stdio backend spawn; a ``_make_stdio_pool`` tripwire hands
back a FakePool so that a (wrong) fallback still finishes and the named
assertion, not an unrelated error, is what fails.
"""
from __future__ import annotations

import asyncio
import io
import json
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from hydra_core import cli, tool_cli
from hydra_core import gateway_broker as gb
from hydra_core.gateway_broker import BrokerOutcome
from tests.test_gateway_broker_lifecycle import env  # noqa: F401  (fixture)
from tests.test_gateway_governed_parity import FakePool


# --------------------------------------------------------------------------- #
# helpers                                                                     #
# --------------------------------------------------------------------------- #

class Tripwires:
    """Counts stdio_client, Popen, create_subprocess_exec and pool builds."""

    def __init__(self, mp) -> None:
        import mcp.client.stdio
        self.counts = {"stdio_client": 0, "popen": 0,
                       "create_subprocess_exec": 0, "make_stdio_pool": 0}
        self.pools: list[FakePool] = []

        def bump(key):
            def raiser(*a, **k):
                self.counts[key] += 1
                raise RuntimeError(f"tripwire: {key}")
            return raiser

        def make_pool(specs):
            self.counts["make_stdio_pool"] += 1
            pool = FakePool(specs)
            self.pools.append(pool)
            return pool

        mp.setattr(mcp.client.stdio, "stdio_client", bump("stdio_client"))
        mp.setattr(subprocess, "Popen", bump("popen"))
        mp.setattr(asyncio, "create_subprocess_exec", bump("create_subprocess_exec"))
        mp.setattr(tool_cli, "_make_stdio_pool", make_pool)

    @property
    def pool_count(self) -> int:
        return self.counts["make_stdio_pool"]


class CustomBroker:
    """A broker with a caller-supplied handler, on its own event-loop thread."""

    def __init__(self, home: Path, handler) -> None:
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.token = gb.new_token()
        self.srv = asyncio.run_coroutine_threadsafe(
            gb.serve(handler, self.token), self.loop).result(10)
        gb.write_endpoint({"HYDRA_HOME": str(home)}, self.token, self.srv.port,
                          secrets.token_hex(8))

    def close(self) -> None:
        asyncio.run_coroutine_threadsafe(self.srv.close(), self.loop).result(10)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(10)
        self.loop.close()


def _run(capsys, argv):
    rc = cli.main(argv)
    cap = capsys.readouterr()
    return rc, cap.out, cap.err


def _fallback_events(env_):
    return [p for (n, p) in env_.events if n == "gateway.cli.fallback"]


# --------------------------------------------------------------------------- #
# goal: no stdio spawn while a broker is up                                   #
# --------------------------------------------------------------------------- #

def test_no_stdio_spawn_with_broker(env, capsys):  # noqa: F811
    env.mp.delenv("HYDRA_TEST_NO_DAEMONS", raising=False)
    host = env.host()
    host.start()
    trip = Tripwires(env.mp)
    rc, out, _err = _run(capsys, ["tool", "call", env.server, env.tool, "{}"])
    assert all(v == 0 for v in trip.counts.values()), "stdio spawn with broker present"
    assert rc == 0
    assert json.loads(out) == {"ok": True, "result": "proxied"}
    assert len(host.core.pool.calls) == 1
    host.shutdown()


# --------------------------------------------------------------------------- #
# indeterminate: never a second execution                                     #
# --------------------------------------------------------------------------- #

def test_indeterminate_no_fallback_side_effect_once(env, capsys):  # noqa: F811
    trip = Tripwires(env.mp)
    env.mp.setattr(tool_cli, "_call_timeout", lambda: 0.2)
    side_effects: list = []
    finished = threading.Event()

    async def handler(op, payload):
        side_effects.append((op, payload))  # the tool "runs" here
        await asyncio.sleep(1.0)            # ... and outlives the client timeout
        finished.set()
        return "{}"

    broker = CustomBroker(env.home, handler)
    try:
        rc, out, _err = _run(capsys, ["tool", "call", env.server, env.tool, "{}"])
        assert finished.wait(15), "handler never finished"
    finally:
        broker.close()
    assert trip.pool_count == 0, "fallback after dispatched request"
    assert len(side_effects) == 1, "side effect ran more than once"
    assert rc == 2
    assert json.loads(out)["error"]["code"] == "gateway.broker_indeterminate"


# --------------------------------------------------------------------------- #
# auth_failed / absent / fallback                                             #
# --------------------------------------------------------------------------- #

def test_auth_failed_no_fallback(env, capsys):  # noqa: F811
    trip = Tripwires(env.mp)
    env.mp.setattr(tool_cli, "_try_broker",
                   lambda op, payload, environ: BrokerOutcome(
                       "auth_failed", reason="key_insecure"))
    rc, out, _err = _run(capsys, ["tool", "call", env.server, env.tool, "{}"])
    assert rc == 2
    assert json.loads(out)["error"]["code"] == "gateway.broker_auth_failed"
    assert trip.pool_count == 0


def test_absent_no_fallback_flag(env, capsys):  # noqa: F811
    trip = Tripwires(env.mp)
    rc, out, _err = _run(
        capsys, ["tool", "call", env.server, env.tool, "{}", "--no-fallback"])
    assert rc == 2
    assert json.loads(out)["error"]["code"] == "gateway.broker_unavailable"
    assert trip.pool_count == 0


def test_absent_fallback_env_off(env, capsys):  # noqa: F811
    trip = Tripwires(env.mp)
    env.mp.setenv("HYDRA_TOOL_FALLBACK", "off")
    rc, out, _err = _run(capsys, ["tool", "call", env.server, env.tool, "{}"])
    assert rc == 2
    assert json.loads(out)["error"]["code"] == "gateway.broker_unavailable"
    assert trip.pool_count == 0


def test_absent_default_falls_back(env, capsys):  # noqa: F811
    env.mp.delenv("HYDRA_TEST_NO_DAEMONS", raising=False)
    env.mp.delenv("HYDRA_TOOL_FALLBACK", raising=False)
    env.mp.delenv("CLAUDE_CODE_CHILD_SESSION", raising=False)
    trip = Tripwires(env.mp)
    sentinel = "arg-sentinel-7c1e"
    rc, out, _err = _run(
        capsys, ["tool", "call", env.server, env.tool, json.dumps({"k": sentinel})])
    assert trip.pool_count == 1
    assert rc == 0
    assert json.loads(out) == {"ok": True, "result": "proxied"}
    events = _fallback_events(env)
    assert len(events) == 1
    assert set(events[0]) == {"server", "tool", "identity_mode", "child_session_marker"}
    assert events[0]["server"] == env.server and events[0]["tool"] == env.tool
    assert events[0]["identity_mode"] == "audit"
    assert events[0]["child_session_marker"] is False
    assert sentinel not in repr(env.events), "fallback event leaked the args"
    assert trip.pools[0].calls and trip.pools[0].calls[0][2] == {"k": sentinel}


def test_ok_prints_exactly_and_exit_by_is_failure(env, capsys):  # noqa: F811
    """The 'ok' outcome prints exactly the response text and uses _is_failure."""
    trip = Tripwires(env.mp)
    text = json.dumps({"ok": False, "error": {"code": "x"}})
    env.mp.setattr(tool_cli, "_try_broker",
                   lambda op, payload, environ: BrokerOutcome("ok", response=text))
    rc, out, _err = _run(capsys, ["tool", "call", env.server, env.tool, "{}"])
    assert rc == 1
    assert out == text + "\n"
    assert trip.pool_count == 0


# --------------------------------------------------------------------------- #
# secrets hygiene, list, describe, stdin                                      #
# --------------------------------------------------------------------------- #

def test_cli_secrets_hygiene(env, capsys):  # noqa: F811
    env.mp.delenv("HYDRA_TEST_NO_DAEMONS", raising=False)
    host = env.host()
    host.start()
    (cand,) = gb.read_candidates({"HYDRA_HOME": str(env.home)})
    token = cand.endpoint.token
    sentinel = "arg-sentinel-91ab"
    rc, out, err = _run(
        capsys, ["tool", "call", env.server, env.tool, json.dumps({"k": sentinel})])
    assert rc == 0
    for blob in (out, err, repr(env.events)):
        assert token not in blob, "broker token leaked"
    assert sentinel not in repr(env.events)
    assert token not in repr(cand) and token not in repr(cand.endpoint)
    host.shutdown()


def test_list_matches_mcp_list_tools(env, capsys):  # noqa: F811
    host = env.host()
    host.start()
    trip = Tripwires(env.mp)
    rc, out, _err = _run(capsys, ["tool", "list"])
    assert rc == 0
    assert json.loads(out) == json.loads(json.dumps(host.core.list_tools_payload()))
    assert trip.pool_count == 0
    host.shutdown()


def test_describe_cli_end_to_end(env, capsys):  # noqa: F811
    host = env.host()
    host.start()
    trip = Tripwires(env.mp)
    rc, out, _err = _run(capsys, ["tool", "describe", env.server, env.tool])
    assert rc == 0
    mcp_text = asyncio.run(host.handler(
        "gateway.describe", {"server": env.server, "tool_name": env.tool}))[0].text
    assert out == mcp_text + "\n"
    described = json.loads(out)
    assert described.get("name") == env.tool
    assert trip.counts == {"stdio_client": 0, "popen": 0,
                           "create_subprocess_exec": 0, "make_stdio_pool": 0}
    # Argument parsing: a missing <tool> is a usage error (exit 2).
    with pytest.raises(SystemExit) as exc:
        cli.main(["tool", "describe", env.server])
    assert exc.value.code == 2
    capsys.readouterr()
    # An unknown tool is a governed failure (exit 1) with the same MCP text.
    rc, out, _err = _run(capsys, ["tool", "describe", env.server, "no_such_tool_zz"])
    mcp_text = asyncio.run(host.handler(
        "gateway.describe", {"server": env.server, "tool_name": "no_such_tool_zz"}
    ))[0].text
    assert rc == 1 and out == mcp_text + "\n"
    host.shutdown()


def test_stdin_args(env, capsys):  # noqa: F811
    env.mp.delenv("HYDRA_TEST_NO_DAEMONS", raising=False)
    host = env.host()
    host.start()
    env.mp.setattr(sys, "stdin", io.StringIO('{"a": 1, "b": "two"}'))
    rc, out, _err = _run(capsys, ["tool", "call", env.server, env.tool, "-"])
    assert rc == 0
    assert host.core.pool.calls[-1][2] == {"a": 1, "b": "two"}
    host.shutdown()


@pytest.mark.parametrize("raw", [
    ['["leak-sentinel-55"]'],
    ['{"leak": "leak-sentinel-55"'],
    ['"leak-sentinel-55"'],
    ['{"leak": NaN, "x": "leak-sentinel-55"}'],
    ['{}', '{"x": "leak-sentinel-55"}'],
])
def test_bad_args_exit_2_without_echo(env, capsys, raw):  # noqa: F811
    calls: list = []
    env.mp.setattr(tool_cli, "_try_broker",
                   lambda *a, **k: calls.append(a) or BrokerOutcome("absent"))
    rc, out, err = _run(capsys, ["tool", "call", env.server, env.tool, *raw])
    assert rc == 2
    assert "leak-sentinel-55" not in out + err
    assert calls == [], "a malformed request reached the broker"


def test_bad_stdin_exit_2_without_echo(env, capsys):  # noqa: F811
    env.mp.setattr(sys, "stdin", io.StringIO("not json leak-sentinel-55"))
    rc, out, err = _run(capsys, ["tool", "call", env.server, env.tool, "-"])
    assert rc == 2
    assert "leak-sentinel-55" not in out + err


# --------------------------------------------------------------------------- #
# live daemon (excluded from the default run)                                 #
# --------------------------------------------------------------------------- #

@pytest.mark.live_daemon
def test_live_gateway_and_hydra_control(tmp_path, monkeypatch, capsys):
    """A real gateway process with a real hydra_control backend, over the broker."""
    root = Path(cli.__file__).resolve().parents[1]
    home = tmp_path / "home"
    home.mkdir()
    backends = tmp_path / "backends.json"
    import os
    backends.write_text(json.dumps({"hydra_control": {
        "command": sys.executable,
        "args": ["-m", "mcp_servers.hydra_control"],
        "cwd": str(root),
        "env": {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "TEMP", "TMP")
                if k in os.environ} | {"PYTHONPATH": str(root),
                                       "HYDRA_ROOT": str(root)}}}),
        encoding="utf-8")
    child_env = {**os.environ, "HYDRA_HOME": str(home),
                 "HYDRA_BACKENDS": str(backends),
                 "HYDRA_GATEWAY_IDENTITY_MODE": "off"}
    monkeypatch.setenv("HYDRA_HOME", str(home))
    errlog = (tmp_path / "gateway.err").open("wb")
    proc = subprocess.Popen(
        [sys.executable, str(root / "mcp_servers" / "hydra_gateway" / "server.py")],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errlog,
        env=child_env)
    try:
        deadline = time.time() + 60
        while time.time() < deadline and not gb.read_candidates({"HYDRA_HOME": str(home)}):
            time.sleep(0.5)
        rc, out, _err = _run(capsys, ["tool", "call", "hydra_control",
                                      "hydra.squad.list", "{}", "--no-fallback"])
        errlog.flush()
        assert rc == 0, (out, (tmp_path / "gateway.err").read_text(errors="replace")[-1500:])
        body = json.loads(out)["result"]  # the pool wraps the backend reply
        assert body["ok"] is True and body["squads"]
    finally:
        proc.terminate()
        proc.wait(timeout=30)


SENT = "SENTINEL"


@pytest.mark.parametrize("argv", [
    ["tool", "call", "S", "T", "--secret=SENTINEL"],
    ["tool", "call", "S", "T", "{}", "--secret=SENTINEL"],
    ["tool", "call", "--secret=SENTINEL", "S", "T", "{}"],
    ["tool", "call", "S", "T", "-x", "SENTINEL"],
    ["tool", "call", "-x", "SENTINEL", "S", "T", "{}"],
    ["tool", "describe", "S", "T", "--secret=SENTINEL"],
    ["tool", "list", "--secret=SENTINEL"],
    ["tool", "--secret=SENTINEL", "list"],
    ["tool", "SENTINEL"],
    ["tool", "describe", "S", "T", "SENTINEL"],
    ["tool", "list", "SENTINEL"],
    ["tool", "call", "S", "T", "{}", "SENTINEL"],
    ["tool", "call", "S", "T", '{"x": SENTINEL'],
    ["tool", "call", "S", "T", '["SENTINEL"]'],
    ["tool", "call"],
    ["tool", "call", "S"],
    ["tool", "describe", "S"],
    ["tool"],
])
def test_malformed_tool_args_never_echoed(env, capsys, argv):  # noqa: F811
    env.mp.setattr(tool_cli, "_try_broker",
                   lambda *a, **k: BrokerOutcome("absent"))
    try:
        rc = cli.main(argv)
    except SystemExit as exc:
        rc = exc.code
    cap = capsys.readouterr()
    assert rc == 2
    assert SENT not in cap.out + cap.err, "tool argv echoed on parse error"


@pytest.mark.parametrize("argv_tail", [
    ["--no-fallback", "{}"],
    ["{}", "--no-fallback"],
])
def test_no_fallback_either_position(env, capsys, argv_tail):  # noqa: F811
    pools: list = []
    env.mp.setattr(tool_cli, "_try_broker",
                   lambda *a, **k: BrokerOutcome("absent"))
    env.mp.setattr(tool_cli, "_make_stdio_pool",
                   lambda *a, **k: pools.append(1) or FakePool())
    rc, out, _err = _run(capsys, ["tool", "call", env.server, env.tool, *argv_tail])
    assert rc == 2
    assert "gateway.broker_unavailable" in out
    assert pools == []


def test_stdin_dash_with_no_fallback_flag(env, capsys):  # noqa: F811
    env.mp.setattr(tool_cli, "_try_broker",
                   lambda *a, **k: BrokerOutcome("absent"))
    env.mp.setattr(sys, "stdin", io.StringIO('{"a": 1}'))
    rc, out, _err = _run(capsys, ["tool", "call", env.server, env.tool, "-",
                                  "--no-fallback"])
    assert rc == 2
    assert "gateway.broker_unavailable" in out
