"""W3.4 (Hydra#97): gateway gate-clearing capability stage.

Covers the capability stage in ``governed_call``, the reserved
``_hydra_operator_capability`` arg handled by ``GatewayCore.dispatch`` on the
MCP and CLI (broker) routes, the TheEights gate-only resolution path that must
NOT go through the gateway, and the end-to-end backend refusal of
``hydra.workflow.resume`` / ``hydra.workflow.budget`` for an unauthorized caller.

Everything is hermetic: throwaway signing material under tmp_path, no daemons,
no real ~/.hydra. The broker is started in-test on a background thread.
"""
from __future__ import annotations

import asyncio
import contextlib
import io
import json
import secrets
import subprocess
import threading
import time
import traceback
from types import SimpleNamespace
from uuid import uuid4

import pytest

from hydra_core import cli, telemetry, tool_cli
from hydra_core import gate_clearing as gc
from hydra_core import gateway_broker as gb
from hydra_core import gateway_identity as gi
from hydra_core import gateway_runtime as gr
from hydra_core.auth import capability as cap
from mcp_servers.hydra_control import server as control
from mcp_servers.hydra_gateway import server as gw

CODE = "gateway.operator_capability_required"
FIELD = "_hydra_" + "operator_capability"
GW_SERVER, GW_TOOL = "eights", "eights.evolution.approve"
OTHER_TOOL = "eights.evolution.reject"
NAME = f"{GW_SERVER}__{GW_TOOL}"
RESUME = "hydra.workflow.resume"
BUDGET = "hydra.workflow.budget"


class RecPool:
    """Fake backend pool: records every call, returns a fixed result."""

    def __init__(self, specs=None):
        self.calls: list = []

    async def call_tool(self, server, tool, args):
        self.calls.append((server, tool, json.loads(json.dumps(args))))
        return {"ok": True, "result": "proxied"}

    async def close(self):
        return None


class ControlPool(RecPool):
    """Routes hydra_control calls to the REAL in-process handlers."""

    def __init__(self, specs=None):
        super().__init__(specs)
        self.handlers = control._tool_handlers()

    async def call_tool(self, server, tool, args):
        self.calls.append((server, tool, json.loads(json.dumps(args))))
        # Off-loop: the handler runs a (mocked) child that uses asyncio.run.
        return await asyncio.to_thread(self.handlers[tool], dict(args))


class BrokerThread:
    """In-test broker: gateway_broker.serve(_broker_handler(core), <auth>) with
    a hermetic endpoint file, on its own event loop thread."""

    def __init__(self, core, home):
        self.core, self.home = core, home
        self.ready = threading.Event()
        self.error: list = []
        self.loop = None
        self.stop = None
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        try:
            asyncio.run(self._main())
        except BaseException as exc:  # noqa: BLE001 - surfaced by the test
            self.error.append(exc)
            self.ready.set()

    async def _main(self):
        self.loop = asyncio.get_running_loop()
        self.stop = asyncio.Event()
        auth = secrets.token_bytes(gb.TOKEN_BYTES).hex()
        listener = await gb.serve(gw._broker_handler(self.core), auth)
        gb.write_endpoint({"HYDRA_HOME": str(self.home)}, auth, listener.port,
                          secrets.token_hex(8))
        self.ready.set()
        await self.stop.wait()
        await listener.close()

    def __enter__(self):
        self.thread.start()
        assert self.ready.wait(15), "broker did not start"
        assert not self.error, self.error
        return self

    def __exit__(self, *exc):
        if self.loop is not None and self.stop is not None:
            self.loop.call_soon_threadsafe(self.stop.set)
        self.thread.join(15)


@pytest.fixture
def genv(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HYDRA_HOME", str(home))
    for name in ("HYDRA_TEST_NO_DAEMONS", "HYDRA_GATEWAY_BROKER",
                 "HYDRA_OPERATOR_KEY", "HYDRA_ALLOW_DETACHED"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(gi.IDENTITY_MODE_ENV, "off")
    events: list = []
    monkeypatch.setattr(
        telemetry, "emit",
        lambda root, wid, name, payload=None, *a, **k: events.append((name, payload)))
    monkeypatch.setattr(gw, "_load_schema_cache", lambda: {})
    monkeypatch.setattr(gw, "discover_squads", lambda root: {})
    return SimpleNamespace(mp=monkeypatch, tmp=tmp_path, home=home, events=events)


def _install_signing_file():
    cap.write_operator_key_file(
        cap.operator_key_path(), secrets.token_hex(32).encode("ascii"))


def _core(env, pool, servers=("eights", "hydra_control")):
    return gw.build_gateway_core({s: {} for s in servers}, env.tmp, pool=pool)


def _cap(tool=GW_TOOL, server=GW_SERVER, **over):
    payload = {"v": 1, "actor_id": "op-test", "actor_kind": "human",
               "capability": "gateway.gate_clear", "workflow_id": "gateway",
               "resource_id": f"{server}/{tool}"}
    payload.update(over)
    return cap.mint_capability(payload)


def _mcp(core, name, args):
    return asyncio.run(core.dispatch(name, args, route="mcp"))


def _cli(core, env, capsys, server, tool, args):
    with BrokerThread(core, env.home):
        ns = SimpleNamespace(toolcmd="call", server=server, tool=tool,
                             json_args=[json.dumps(args)], no_fallback=True,
                             tool_junk=False)
        capsys.readouterr()
        tool_cli.cmd_tool(ns)
        out = capsys.readouterr().out
    assert out.endswith("\n")
    return out[:-1]


# --------------------------------------------------------------------------- #
# gateway stage                                                               #
# --------------------------------------------------------------------------- #

def test_refusal_identical_on_mcp_and_cli_surfaces(genv, capsys):
    _install_signing_file()
    pool = RecPool()
    core = _core(genv, pool)
    mcp_text = _mcp(core, NAME, {"proposal_id": "p1"})
    cli_text = _cli(core, genv, capsys, GW_SERVER, GW_TOOL, {"proposal_id": "p1"})
    assert cli_text == mcp_text
    body = json.loads(mcp_text)
    assert body["ok"] is False and body["error"]["code"] == CODE
    assert pool.calls == []


def test_valid_capability_succeeds_on_both_surfaces(genv, capsys):
    _install_signing_file()
    pool = RecPool()
    core = _core(genv, pool)
    args = {"proposal_id": "p1", FIELD: _cap()}
    mcp_text = _mcp(core, NAME, dict(args))
    cli_text = _cli(core, genv, capsys, GW_SERVER, GW_TOOL, dict(args))
    assert json.loads(mcp_text) == {"ok": True, "result": "proxied"}
    assert cli_text == mcp_text
    assert len(pool.calls) == 2
    for _server, _tool, got in pool.calls:
        assert FIELD not in got and got == {"proposal_id": "p1"}
    verified = [p for n, p in genv.events if n == "gateway.gate_clearing.verified"]
    assert len(verified) == 2
    assert all(set(p) >= {"server", "tool", "actor_id", "jti"} for p in verified)
    assert verified[0]["actor_id"] == "op-test"


def _bad_caps():
    now = int(time.time())
    return {
        "wrong_resource": lambda: _cap(resource_id="eights/eights.evolution.nope"),
        "expired": lambda: cap.mint_capability(
            {"v": 1, "actor_id": "op-test", "actor_kind": "human",
             "capability": "gateway.gate_clear", "workflow_id": "gateway",
             "resource_id": f"{GW_SERVER}/{GW_TOOL}",
             "issued_at": now - 1000, "exp": now - 500}, now=now - 1000),
        "degraded": lambda: cap.mint_capability(
            {"v": 1, "actor_id": "op-test", "actor_kind": "human",
             "capability": "gateway.gate_clear", "workflow_id": "gateway",
             "resource_id": f"{GW_SERVER}/{GW_TOOL}"}, force_degraded=True),
        "other_tool": lambda: _cap(tool=OTHER_TOOL),
        "wrong_workflow": lambda: _cap(workflow_id="some-other-wf"),
        "agent_actor": lambda: _cap(actor_kind="agent"),
    }


@pytest.mark.parametrize("case", sorted(_bad_caps()))
def test_invalid_capability_refused(genv, case):
    _install_signing_file()
    pool = RecPool()
    core = _core(genv, pool)
    bad = _bad_caps()[case]()
    for extra in ({FIELD: bad}, {FIELD: "not-a-dict"}):
        out = json.loads(_mcp(core, NAME, dict(extra)))
        assert out["ok"] is False and out["error"]["code"] == CODE
    assert pool.calls == []
    refused = [p for n, p in genv.events if n == "gateway.call.refuse"]
    assert len(refused) == 2 and all(p["code"] == CODE for p in refused)


def test_no_loadable_signing_material_fails_closed(genv):
    # A capability minted under one key, then the gateway has no key at all.
    _install_signing_file()
    minted = _cap()
    cap.operator_key_path().unlink()
    pool = RecPool()
    core = _core(genv, pool)
    out = json.loads(_mcp(core, NAME, {FIELD: minted}))
    assert out["ok"] is False and out["error"]["code"] == CODE
    assert pool.calls == []


def test_unclassified_tool_refused_fail_closed(genv, monkeypatch):
    _install_signing_file()
    table = {k: v for k, v in gc.GATE_CLEARING.items() if k != ("eights", OTHER_TOOL)}
    monkeypatch.setattr(gc, "GATE_CLEARING", table)
    pool = RecPool()
    core = _core(genv, pool)
    out = json.loads(_mcp(core, f"eights__{OTHER_TOOL}", {}))
    assert out["ok"] is False
    assert out["error"]["code"] == CODE and out["error"]["reason"] == "unclassified"
    assert pool.calls == []


def test_secret_material_never_in_telemetry(genv):
    _install_signing_file()
    minted = _cap()
    raw = cap._load_operator_key()[0]
    core = _core(genv, RecPool())
    _mcp(core, NAME, {FIELD: minted})
    _mcp(core, NAME, {FIELD: _cap(tool=OTHER_TOOL)})
    blob = json.dumps(genv.events, default=str)
    assert minted["sig"]["value"] not in blob
    assert raw.hex() not in blob and raw.decode("ascii", "ignore") not in blob


def test_backend_verified_tools_pass_gateway_identically(genv, capsys):
    pool = RecPool()
    core = _core(genv, pool)
    for tool in (RESUME, BUDGET):
        pool.calls.clear()
        genv.events.clear()
        mcp_text = _mcp(core, f"hydra_control__{tool}", {"workflow_id": "wf-1"})
        cli_text = _cli(core, genv, capsys, "hydra_control", tool,
                        {"workflow_id": "wf-1"})
        assert json.loads(mcp_text) == {"ok": True, "result": "proxied"}
        assert cli_text == mcp_text
        assert [c[:2] for c in pool.calls] == [("hydra_control", tool)] * 2
        names = [n for n, _ in genv.events]
        assert names.count("gateway.gate_clearing.delegated") == 2


def _first_non_gate_tool():
    return next(k for k, v in gc.GATE_CLEARING.items()
                if v.kind == "not_gate_clearing" and k[0] == "pp_harness")


def test_non_gate_clearing_unchanged(genv):
    server, tool = _first_non_gate_tool()
    pool = RecPool()
    core = _core(genv, pool, servers=("pp_harness",))
    out = json.loads(_mcp(core, f"{server}__{tool}", {"a": 1}))
    assert out == {"ok": True, "result": "proxied"}
    assert pool.calls == [(server, tool, {"a": 1})]
    names = [n for n, _ in genv.events if n.startswith("gateway.")]
    assert names == ["gateway.call.allow"]


def test_reserved_arg_stripped_from_non_gate_clearing_too(genv):
    server, tool = _first_non_gate_tool()
    pool = RecPool()
    core = _core(genv, pool, servers=("pp_harness",))
    _mcp(core, f"{server}__{tool}", {"a": 1, FIELD: {"x": 1}})
    assert pool.calls == [(server, tool, {"a": 1})]


def test_advertised_schema_adds_field_only_for_gate_clearing():
    schema = {"type": "object", "additionalProperties": False, "properties": {}}
    assert FIELD in gw._advertised_schema(schema, True)["properties"]
    assert FIELD not in gw._advertised_schema(schema)["properties"]
    assert FIELD not in schema["properties"]


# --------------------------------------------------------------------------- #
# TheEights gate-only resolution does NOT go through the gateway               #
# --------------------------------------------------------------------------- #

def test_gate_only_eights_client_is_direct_dispatcher(tmp_path):
    from hydra_core.dispatcher import MCPStdioDispatcher

    client = cli._build_gate_only_eights_client(tmp_path, "wf-direct")
    assert isinstance(client.dispatcher, MCPStdioDispatcher)


def test_gate_only_eights_resolution_bypasses_gateway(monkeypatch, tmp_path):
    from hydra_core.dispatcher import MCPStdioDispatcher
    from hydra_core.eights.attestation import GateOnlyHitlClient

    async def _boom_async(*a, **k):
        raise AssertionError("gateway must not be on the gate-only eights path")

    monkeypatch.setattr(gr, "governed_call", _boom_async)
    monkeypatch.setattr(gw, "governed_call", _boom_async)
    monkeypatch.setattr(gw.GatewayCore, "dispatch", _boom_async)
    monkeypatch.delenv("HYDRA_OPERATOR_KEY", raising=False)

    wf = "wf-eights-bypass"
    calls: list = []

    class FakeDispatcher(MCPStdioDispatcher):
        def __init__(self):  # no daemon, no config
            pass

        def call_mcp(self, server, tool, args):
            calls.append((server, tool))
            if tool == "eights.governance.hitl.list":
                return {"status": "done", "result": {"rows": [
                    {"request_id": "req-1", "kind": "hydra_gate", "run_id": wf}]}}
            return {"status": "done", "result": {"resolved": True}}

    client = GateOnlyHitlClient(FakeDispatcher(), workflow_id=wf)
    out = cli._resolve_eights_hitl_gate_only(
        tmp_path, wf, note="n", decision="approve", client=client)
    assert out == {"eights_resolution": "resolved", "resolved": 1}
    assert calls == [("eights", "eights.governance.hitl.list"),
                     ("eights", "eights.governance.hitl.resolve")]
    assert all(server != "hydra_gateway" for server, _ in calls)

    # The default client factory path is wired the same way.
    monkeypatch.setattr(cli, "_build_gate_only_eights_client",
                        lambda project, w: GateOnlyHitlClient(
                            FakeDispatcher(), workflow_id=w))
    calls.clear()
    out2 = cli._resolve_eights_hitl_gate_only(
        tmp_path, wf, note="n", decision="approve")
    assert out2 == {"eights_resolution": "resolved", "resolved": 1}
    assert all(server == "eights" for server, _ in calls)


# --------------------------------------------------------------------------- #
# END-TO-END: backend refuses an unauthorized caller on both surfaces          #
# --------------------------------------------------------------------------- #

def _last_json_object(text):
    dec, pos, last = json.JSONDecoder(), 0, None
    while True:
        i = text.find("{", pos)
        if i < 0:
            return last
        try:
            obj, end = dec.raw_decode(text, i)
        except ValueError:
            pos = i + 1
            continue
        last, pos = obj, end


def _identity_required(result: dict) -> bool:
    if result.get("error") == "operator_identity_required":
        return True
    assert result.get("error") in ("resume_failed", "budget_failed"), result
    inner = _last_json_object(result["detail"])
    return bool(inner) and inner.get("error") == "operator_identity_required"


def test_backend_refuses_unauthorized_resume_and_budget_on_both_surfaces(
        genv, monkeypatch, capsys):
    project = genv.tmp / "proj"
    project.mkdir()
    monkeypatch.chdir(project)
    cp_dir = genv.tmp / "cp"
    monkeypatch.setenv("HYDRA_CHECKPOINT_DB", str(cp_dir / "checkpoints.db"))
    monkeypatch.delenv("HYDRA_OPERATOR_KEY", raising=False)
    monkeypatch.setenv("HYDRA_OPERATOR_ID", "op-test")
    assert not cap.operator_key_configured()
    assert not control._detached_allowed()
    wf = f"wf-{uuid4()}"

    built: list = []

    def _recording_build(*a, **k):
        built.append((a, k))
        raise AssertionError("build_supervisor must not be called")

    monkeypatch.setattr("hydra_core.supervisor.build_supervisor", _recording_build)

    children: list = []

    def fake_run(cmd, **kw):
        assert cmd[1:3] == ["-m", "hydra_core.cli"], cmd
        argv = list(cmd[3:])
        children.append(argv)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = cli.main(argv)
            except SystemExit as exc:
                rc = exc.code if isinstance(exc.code, int) else 1
            except Exception:  # noqa: BLE001 - becomes the child's stderr
                traceback.print_exc()
                rc = 1
        return subprocess.CompletedProcess(cmd, rc or 0, out.getvalue(), err.getvalue())

    class Shim:
        def __getattr__(self, name):
            return getattr(subprocess, name)

        run = staticmethod(fake_run)

        @staticmethod
        def Popen(*a, **k):  # noqa: N802 - mirrors subprocess.Popen
            raise AssertionError("no detached spawn expected on the attended route")

    monkeypatch.setattr(control, "subprocess", Shim())

    pool = ControlPool()
    core = _core(genv, pool)
    cases = {
        RESUME: {"workflow_id": wf, "action": "approve"},
        BUDGET: {"workflow_id": wf, "set_budget": 250},
    }
    label = {RESUME: "resume", BUDGET: "budget"}
    for tool, args in cases.items():
        pool.calls.clear()
        children.clear()
        mcp_text = _mcp(core, f"hydra_control__{tool}", dict(args))
        assert len(pool.calls) == 1 and len(children) == 1
        cli_text = _cli(core, genv, capsys, "hydra_control", tool, dict(args))
        # The gateway did not refuse; the real handler and the mocked child ran.
        assert [c[:2] for c in pool.calls] == [("hydra_control", tool)] * 2
        assert len(children) == 2 and children[0] == children[1]
        assert children[0][0] == label[tool]
        assert cli_text == mcp_text
        result = json.loads(mcp_text)
        assert result["ok"] is False
        assert gr.OPERATOR_CAPABILITY_REQUIRED not in mcp_text
        assert _identity_required(result), result

    assert built == [], "build_supervisor must never be reached"
    assert not (project / ".hydra" / wf).exists()
    assert not (control._HYDRA_ROOT / ".hydra" / wf).exists()
    assert not cp_dir.exists()
