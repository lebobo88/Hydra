"""W3.3 step 3 (Hydra#96): the broker lifecycle inside the gateway's run().

gw.main() is hosted on a background thread through the W3.1 FakeServer seam;
``FakeServer.run`` signals readiness and then blocks on a threading.Event, so
start and stop are event-driven (no sleeps). HYDRA_HOME is tmp_path.
"""
from __future__ import annotations

import asyncio
import os
import threading

import pytest

from hydra_core import gateway_broker as gb
from hydra_core import telemetry
from hydra_core.toolshed import build_default_shed
from mcp_servers.hydra_gateway import server as gw
from tests.test_gateway_governed_parity import FakePool, _FakeStdio

WAIT = 30.0


def _first_catalogued():
    shed = build_default_shed()
    server = sorted(shed._catalog)[0]
    return server, shed._catalog[server][0].name


class _Host:
    """One gateway main() on a background thread."""

    def __init__(self, mp, *, block=True):
        import mcp.server
        self.ready = threading.Event()
        self.stop = threading.Event()
        self.done = threading.Event()
        self.error: list[BaseException] = []
        self.core = None
        self.handler = None
        host = self

        class Srv:
            def __init__(self, *a, **k):
                pass

            def list_tools(self):
                return lambda fn: fn

            def call_tool(self):
                def deco(fn):
                    host.handler = fn
                    return fn
                return deco

            def create_initialization_options(self):
                return None

            async def run(self, *a, **k):
                host.ready.set()
                if block:
                    await asyncio.to_thread(host.stop.wait)

        real_build = gw.build_gateway_core

        def build(*a, **k):
            host.core = real_build(*a, **k)
            return host.core

        mp.setattr(mcp.server, "Server", Srv)
        mp.setattr(gw, "build_gateway_core", build)
        self.thread = threading.Thread(target=self._main, daemon=True)

    def _main(self):
        try:
            gw.main()
        except BaseException as exc:  # surfaced by the test
            self.error.append(exc)
        finally:
            self.ready.set()
            self.done.set()

    def start(self):
        self.thread.start()
        assert self.ready.wait(WAIT), "gateway did not reach server.run"
        assert not self.error, self.error

    def shutdown(self):
        self.stop.set()
        assert self.done.wait(WAIT), "gateway did not exit"
        self.thread.join(WAIT)
        assert not self.error, self.error


class _Env:
    pass


@pytest.fixture
def env(monkeypatch, tmp_path):
    import mcp.server.stdio
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HYDRA_HOME", str(home))
    monkeypatch.delenv("HYDRA_GATEWAY_BROKER", raising=False)
    server, tool = _first_catalogued()
    events: list = []
    monkeypatch.setattr(
        telemetry, "emit",
        lambda root, wid, name, payload=None, *a, **k: events.append((name, payload)))
    monkeypatch.setattr(mcp.server.stdio, "stdio_server", lambda: _FakeStdio())
    monkeypatch.setattr(gw, "_load_backend_registry", lambda: {server: {}})
    monkeypatch.setattr(gw, "_load_schema_cache", lambda: {})
    monkeypatch.setattr(gw, "discover_squads", lambda root: {})
    monkeypatch.setattr(gw, "AsyncBackendPool", FakePool)
    hosts: list[_Host] = []

    e = _Env()
    e.mp, e.tmp, e.home, e.events = monkeypatch, tmp_path, home, events
    e.server, e.tool = server, tool

    def make(**kw):
        h = _Host(monkeypatch, **kw)
        hosts.append(h)
        return h

    e.host = make
    e.files = lambda: (sorted((home / "broker").glob("gw-*.json"))
                       if (home / "broker").exists() else [])
    yield e
    for h in hosts:
        h.stop.set()
        h.done.wait(WAIT)


def _ask(e, op, payload):
    out = asyncio.run(gb.request(op, payload, {"HYDRA_HOME": str(e.home)},
                                 call_timeout=20.0))
    assert out.kind == "ok", out
    return out.response


def _probe(port) -> str:
    return gw._probe_endpoint("127.0.0.1", port, 5.0)


def _own_doc(e):
    (cand,) = gb.read_candidates({"HYDRA_HOME": str(e.home)})
    assert cand.endpoint is not None
    return cand


def test_endpoint_written_after_listen(env):
    order: list[str] = []
    real_serve, real_write = gb.serve, gb.write_endpoint

    async def serve(*a, **k):
        srv = await real_serve(*a, **k)
        order.append("serve")
        return srv

    def write(environ, token, port, instance_id, **k):
        # The listener must already accept connections when the file appears.
        assert order == ["serve"]
        assert _probe(port) == "other"
        order.append("write")
        return real_write(environ, token, port, instance_id, **k)

    env.mp.setattr(gb, "serve", serve)
    env.mp.setattr(gb, "write_endpoint", write)
    h = env.host()
    h.start()
    assert order == ["serve", "write"]
    cand = _own_doc(env)
    assert cand.endpoint.pid == os.getpid() and cand.endpoint.host == "127.0.0.1"
    h.shutdown()


def test_broker_call_equals_dispatch_cli_text(env):
    h = env.host()
    h.start()
    args = {"x": 1}
    text = _ask(env, "call", {"server": env.server, "tool": env.tool, "args": args})
    expected = asyncio.run(h.core.dispatch(f"{env.server}__{env.tool}", dict(args),
                                           route="cli"))
    assert text == expected
    h.shutdown()


def test_broker_list_equals_list_tools_payload(env):
    h = env.host()
    h.start()
    assert _ask(env, "list", {}) == h.core.list_tools_payload()
    h.shutdown()


def test_broker_describe_equals_meta_describe(env):
    h = env.host()
    h.start()
    payload = {"server": env.server, "tool_name": env.tool}
    text = _ask(env, "describe", payload)
    expected = asyncio.run(h.core.dispatch("gateway.describe", dict(payload),
                                           route="cli"))
    assert text == expected
    h.shutdown()


def test_shutdown_removes_own_file_and_port_refuses(env):
    h = env.host()
    h.start()
    (path,) = env.files()
    port = _own_doc(env).endpoint.port
    h.shutdown()
    assert not path.exists(), "endpoint file left behind after shutdown"
    assert _probe(port) == "refused"


def test_immediate_exit_leaves_no_file(env):
    h = env.host(block=False)
    h.start()
    h.shutdown()
    assert env.files() == []


def test_broker_off_env_no_file_no_listener(env):
    env.mp.setenv("HYDRA_GATEWAY_BROKER", "off")
    served: list = []
    real_serve = gb.serve

    async def serve(*a, **k):
        served.append(1)
        return await real_serve(*a, **k)

    env.mp.setattr(gb, "serve", serve)
    h = env.host()
    h.start()
    assert env.files() == [] and served == []
    assert not [n for n, _ in env.events if n.startswith("gateway.broker.")]
    assert h.handler is not None
    h.shutdown()


def test_bind_failure_gateway_still_serves_mcp(env):
    async def serve(*a, **k):
        raise OSError("bind boom: secret-detail")

    env.mp.setattr(gb, "serve", serve)
    h = env.host()
    h.start()
    assert h.handler is not None and env.files() == []
    failed = [p for n, p in env.events if n == "gateway.broker.start_failed"]
    assert failed == [{"error_class": "OSError"}]
    assert "secret-detail" not in repr(env.events)
    out = asyncio.run(h.handler(f"{env.server}__{env.tool}", {}))
    assert out and out[0].text
    h.shutdown()


def test_write_failure_closes_listener_and_writes_no_file(env):
    ports: list[int] = []

    def write(environ, token, port, instance_id, **k):
        ports.append(port)
        raise gb.BrokerError("nope")

    env.mp.setattr(gb, "write_endpoint", write)
    h = env.host()
    h.start()
    assert env.files() == [] and len(ports) == 1
    assert _probe(ports[0]) == "refused"
    assert [p for n, p in env.events if n == "gateway.broker.start_failed"] == [
        {"error_class": "BrokerError"}]
    h.shutdown()


def test_two_gateways_two_files_distinct_ports_and_tokens(env):
    h1 = env.host()
    h1.start()
    h2 = env.host()
    h2.start()
    cands = gb.read_candidates({"HYDRA_HOME": str(env.home)})
    assert len(cands) == 2 and len(env.files()) == 2
    eps = [c.endpoint for c in cands]
    assert eps[0].port != eps[1].port
    assert eps[0].token != eps[1].token
    assert eps[0].instance_id != eps[1].instance_id
    h1.shutdown()
    h2.shutdown()
    assert env.files() == []


def _plant(e, pid, port):
    return gb.write_endpoint(
        {"HYDRA_HOME": str(e.home)}, gb.new_token(), port, f"{pid:08x}-planted", pid=pid)


def test_stale_file_swept_live_file_kept(env):
    me = os.getpid()
    stale = _plant(env, me + 1, 1)
    live = _plant(env, me + 2, 2)
    own = _plant(env, me, 3)
    verdicts = {1: "refused", 2: "other", 3: "refused"}
    env.mp.setattr(gw, "_probe_endpoint",
                   lambda host, port, timeout=0.5: verdicts.get(port, "other"))
    h = env.host()
    h.start()
    assert not stale.exists(), "refused file of another pid was not swept"
    assert live.exists(), "live file was swept"
    assert own.exists(), "this pid's file was swept"
    h.shutdown()


def test_stale_sweep_keeps_file_on_timeout(env):
    other = _plant(env, os.getpid() + 1, 1)
    env.mp.setattr(gw, "_probe_endpoint", lambda host, port, timeout=0.5: "timeout")
    h = env.host()
    h.start()
    assert other.exists(), "stale sweep removed a file on timeout"
    h.shutdown()


def test_os_kill_never_called(env):
    _plant(env, os.getpid() + 1, 1)
    calls: list = []
    env.mp.setattr(os, "kill", lambda *a, **k: calls.append(a))
    env.mp.setattr(gw, "_probe_endpoint", lambda host, port, timeout=0.5: "refused")
    h = env.host()
    h.start()
    h.shutdown()
    assert calls == []


def test_broker_token_not_emitted(env, caplog, capsys):
    caplog.set_level("DEBUG")
    h = env.host()
    h.start()
    token = _own_doc(env).endpoint.token
    _ask(env, "list", {})
    h.shutdown()
    started = [p for n, p in env.events if n == "gateway.broker.started"]
    assert len(started) == 1 and set(started[0]) == {"port", "instance_id"}
    out = capsys.readouterr()
    blob = repr(env.events) + caplog.text + out.out + out.err
    assert token not in blob
