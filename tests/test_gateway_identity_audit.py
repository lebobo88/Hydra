"""W3.2 step 2 (Hydra#95): gateway identity audit wiring.

Drives the gateway's REAL registered ``list_tools`` / ``call_tool`` closures
(same capture seam as test_gateway_governed_parity.py, but on a subclass of the
installed mcp lowlevel ``Server`` so the SDK's own handler and input validation
are exercised). Stamps are signed with ``gateway_identity.sign_stamp`` and a tmp
key because the hook does not stamp yet. Telemetry never reaches the repo.
"""
from __future__ import annotations

import ast
import asyncio
import copy
import importlib.metadata
import inspect
import json
import secrets
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from hydra_core import gateway_identity as gi
from hydra_core import gateway_runtime as gr
from hydra_core import telemetry, venom
from hydra_core.dispatch_seam import TICKET_SCHEMA
from hydra_core.toolshed import build_default_shed
from mcp_servers.hydra_gateway import server as gw
from tests.test_gateway_governed_parity import FakePool, _FakeStdio

# The installed mcp SDK validates tools/call arguments against the advertised
# inputSchema (jsonschema.validate in the lowlevel call_tool handler). Pinned
# next to the version it was observed on; a bump must re-observe it.
PINNED_MCP_VERSION = "1.27.1"
SDK_VALIDATES_CALL_TOOL_INPUT = True

IDENTITY_PREFIX = "gateway.identity."
META_NAMES = list(gw.META_TOOL_SCHEMAS)
TICKET_REASONS = ["unknown_ticket", "bad_ticket_id", "expired", "agent_mismatch",
                  "no_squad", "unknown_squad", "invalid_ticket",
                  "ambiguous_candidates", "orchestrator_agent_type"]
ANOMALIES = ["unstamped", "bad_signature", "stale", "replayed", "tool_mismatch",
             "args_mismatch", *TICKET_REASONS]
ROUTES = ["catalogued", "fallback", "discover", "search"]
BACKEND_ROUTES = ("catalogued", "fallback")


class SpyPool(FakePool):
    order: list | None = None
    probe_inputs: list = []
    server_names = ["s1", "s2"]

    async def list_tools(self, server):
        if SpyPool.order is not None:
            SpyPool.order.append(("probe", server))
            SpyPool.probe_inputs.append(server)
        return []

    async def health(self):
        return {"ok": True}


def _make_cap_server():
    from mcp.server import Server as RealServer

    class CapServer(RealServer):
        last = None
        raw_call = None
        raw_list = None
        calls: list = []

        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            CapServer.last = self

        def list_tools(self):
            deco = super().list_tools()

            def d(fn):
                CapServer.raw_list = fn
                deco(fn)
                return fn
            return d

        def call_tool(self, *, validate_input=True):
            deco = super().call_tool(validate_input=validate_input)

            def d(fn):
                CapServer.raw_call = fn

                async def counted(name, arguments):
                    CapServer.calls.append((name, arguments))
                    return await fn(name, arguments)
                deco(counted)
                return fn
            return d

        async def run(self, *a, **k):
            return None

    CapServer.calls = []
    return CapServer


class Harness:
    def __init__(self, monkeypatch, tmp_path, *, mode="audit", create_key=True,
                 schema_cache=None, backend=True):
        import mcp.server
        import mcp.server.stdio

        self.tmp_path = tmp_path
        self.key_file = tmp_path / "id" / "gateway_identity.key"
        self.ticket_root = tmp_path / "root"
        self.ticket_root.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv(gi.PATH_ENV_NAME, str(self.key_file))
        monkeypatch.setenv(gi.TICKET_ROOT_ENV, str(self.ticket_root))
        monkeypatch.setenv(gi.IDENTITY_MODE_ENV, mode)
        if backend:
            monkeypatch.delenv("HYDRA_TEST_NO_DAEMONS", raising=False)
        monkeypatch.setattr(venom, "_REGISTRY", {})
        monkeypatch.setattr(gw, "_IDENTITY_VERIFIER", None)
        if create_key:
            self.key = gi.ensure_key(self.key_file)
        else:
            self.key = secrets.token_bytes(32)

        self.order: list = []
        SpyPool.order = self.order
        SpyPool.probe_inputs = []
        self.events: list = []

        def rec(root, wid, name, payload=None, *a, **k):
            self.events.append((name, payload))
            self.order.append(("event", name))
        monkeypatch.setattr(telemetry, "emit", rec)

        shed = build_default_shed()
        self.shed = shed
        servers = sorted(shed._catalog)
        self.fb_server = servers[-1]
        assert "__" not in self.fb_server
        self.specs = {s: {} for s in servers if s != self.fb_server}
        self.cat_server = servers[0]
        self.cat_tool = shed._catalog[self.cat_server][0].name
        self.fb_tool = shed._catalog[self.fb_server][0].name
        self.cat_name = f"{self.cat_server}__{self.cat_tool}"
        self.fb_name = f"{self.fb_server}__{self.fb_tool}"
        declared = [f"{self.cat_server}.{self.cat_tool}",
                    f"{self.fb_server}.{self.fb_tool}"]
        self.packs = {
            "sq": SimpleNamespace(name="sq", entrypoint="mcp", tools=tuple(declared)),
            "sq2": SimpleNamespace(name="sq2", entrypoint="mcp", tools=()),
        }

        self.governed: list = []
        real_governed = gr.governed_call

        async def spy_governed(server, tool, args, ctx):
            self.governed.append((server, tool, args, ctx))
            return await real_governed(server, tool, args, ctx)
        monkeypatch.setattr(gw, "governed_call", spy_governed)

        self.built_ctxs: list = []
        real_builder = gw._gateway_call_ctx

        def wrapped(shed_, gw_packs, call_backend, project_root):
            ctx = real_builder(shed_, gw_packs, call_backend, tmp_path)
            self.built_ctxs.append(ctx)
            return ctx
        monkeypatch.setattr(gw, "_gateway_call_ctx", wrapped)

        self.meta_args: list = []
        real_meta = gw._handle_meta_tool

        async def spy_meta(name, args, *a, **k):
            self.meta_args.append((name, args))
            return await real_meta(name, args, *a, **k)
        monkeypatch.setattr(gw, "_handle_meta_tool", spy_meta)

        self.coerce_schemas: list = []
        real_coerce = gw._coerce_args_to_schema

        def spy_coerce(args, schema):
            self.coerce_schemas.append(schema)
            return real_coerce(args, schema)
        monkeypatch.setattr(gw, "_coerce_args_to_schema", spy_coerce)

        self.cap = _make_cap_server()
        monkeypatch.setattr(mcp.server, "Server", self.cap)
        monkeypatch.setattr(mcp.server.stdio, "stdio_server", lambda: _FakeStdio())
        monkeypatch.setattr(gw, "_load_backend_registry", lambda: self.specs)
        monkeypatch.setattr(gw, "_load_schema_cache", lambda: schema_cache or {})
        monkeypatch.setattr(gw, "discover_squads", lambda root: self.packs)
        monkeypatch.setattr(gw, "build_default_shed", lambda: shed)
        monkeypatch.setattr(gw, "AsyncBackendPool", SpyPool)
        SpyPool.instances.clear()
        gw.main()
        self.call = self.cap.raw_call
        self.list = self.cap.raw_list
        self.pool = SpyPool.instances[0]
        assert self.call is not None and self.list is not None
        self.base_ctx = self.built_ctxs[0]

    # -- routes ----------------------------------------------------------- #
    def route(self, key):
        if key == "catalogued":
            return self.cat_name, {"zz_extra": 1, "nested": {"k": 1}}
        if key == "fallback":
            return self.fb_name, {"zz_extra": 2, "nested": {"k": 2}}
        if key == "discover":
            return "gateway.discover", {}
        return "gateway.search", {"query": "memory"}

    # -- stamping --------------------------------------------------------- #
    def sign(self, name, args, *, caller="orchestrator", ticket_id=None,
             agent_type=None, child_session=False, tool=None, iat=None,
             sign_args=None):
        return gi.sign_stamp(
            self.key, caller=caller, ticket_id=ticket_id, agent_type=agent_type,
            agent_id="agent-1", child_session=child_session,
            tool=tool or gi.TOOL_PREFIX + name,
            clean_args=args if sign_args is None else sign_args,
            iat=int(time.time()) if iat is None else iat,
            nonce=secrets.token_hex(16))

    def write_ticket(self, tid, *, agent_type="worker-a", squad="sq",
                     expires_in=3600, schema=TICKET_SCHEMA, wf="wf1"):
        now = datetime.now(timezone.utc)
        data = {
            "schema": schema, "mode": "audit", "workflow_id": wf,
            "run_id": "run1", "call_key": "generate-0", "ticket_id": tid,
            "agent_type": agent_type, "prompt_sha256": "0" * 64,
            "created_at": now.isoformat(),
            "expires_at": (now + timedelta(seconds=expires_in)).isoformat(),
        }
        if squad is not None:
            data["squad_slug"] = squad
        # #226: readers read only .hydra/_tickets
        d = self.ticket_root / ".hydra" / "_tickets"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{tid}.json").write_text(json.dumps(data), encoding="utf-8")

    def build_calls(self, case, name, args, *, child=False):
        def stamped(**kw):
            return dict(args, _hydra_ctx=self.sign(name, args, child_session=child, **kw))

        def sub(tid, **kw):
            return stamped(caller="subagent", ticket_id=tid, agent_type="worker-a", **kw)

        tid = secrets.token_hex(16)
        if case == "unstamped":
            return [dict(args)]
        if case == "orchestrator":
            return [stamped()]
        if case == "bad_signature":
            s = self.sign(name, args, child_session=child)
            s["sig"] = ("0" if s["sig"][0] != "0" else "1") * 64
            return [dict(args, _hydra_ctx=s)]
        if case == "stale":
            return [stamped(iat=int(time.time()) - 10000)]
        if case == "replayed":
            c = stamped()
            return [c, dict(c)]
        if case == "tool_mismatch":
            return [stamped(tool=gi.TOOL_PREFIX + "other__thing")]
        if case == "args_mismatch":
            return [stamped(sign_args={"different": 1})]
        if case == "unknown_ticket":
            return [sub(tid)]
        if case == "bad_ticket_id":
            return [sub("nothex")]
        if case == "expired":
            self.write_ticket(tid, expires_in=-3600)
            return [sub(tid)]
        if case == "agent_mismatch":
            self.write_ticket(tid, agent_type="worker-b")
            return [sub(tid)]
        if case == "no_squad":
            self.write_ticket(tid, squad=None)
            return [sub(tid)]
        if case == "unknown_squad":
            self.write_ticket(tid, squad="ghost")
            return [sub(tid)]
        if case == "invalid_ticket":
            self.write_ticket(tid, schema=99)
            return [sub(tid)]
        if case == "ambiguous_candidates":
            self.write_ticket(tid)
            self.write_ticket(secrets.token_hex(16))
            return [sub(tid)]
        if case == "orchestrator_agent_type":
            return [stamped(agent_type="worker-a")]
        if case == "verified_declared":
            self.write_ticket(tid, squad="sq")
            return [sub(tid)]
        if case == "verified_undeclared":
            self.write_ticket(tid, squad="sq2")
            return [sub(tid)]
        raise AssertionError(case)

    # -- invocation ------------------------------------------------------- #
    def invoke(self, name, arguments):
        out = asyncio.run(self.call(name, arguments))
        return json.loads(out[0].text)

    def identity_events(self):
        return [(n, p) for n, p in self.events if n.startswith(IDENTITY_PREFIX)]

    def call_events(self):
        return [(n, p) for n, p in self.events if n.startswith("gateway.call.")]


def _expect(case):
    if case == "unstamped":
        return "gateway.identity.missing", None
    return "gateway.identity.mismatch", case


# ---------------------------------------------------------------------------- #
# stamp never reaches a backend or meta-tool                                    #
# ---------------------------------------------------------------------------- #

@pytest.mark.parametrize("mode", ["off", "audit"])
@pytest.mark.parametrize("route", ["catalogued", "fallback", "meta"])
def test_stamp_never_reaches_backend(monkeypatch, tmp_path, route, mode):
    h = Harness(monkeypatch, tmp_path, mode=mode)
    if route == "meta":
        name = "gateway.search"
        args = {"query": "memory", "nested": {"_hydra_ctx": {"keep": True}}}
    else:
        name, _ = h.route(route)
        args = {"zz_extra": 1, "nested": {"_hydra_ctx": {"keep": True}}}
    stamp = h.sign(name, args)
    h.invoke(name, dict(args, _hydra_ctx=stamp))
    if route == "meta":
        assert len(h.meta_args) == 1
        recorded = h.meta_args[0][1]
    else:
        assert len(h.pool.calls) == 1
        recorded = h.pool.calls[0][2]
    assert "_hydra_ctx" not in recorded
    assert gi.canonical_json(recorded) == gi.canonical_json(args)
    assert recorded["nested"]["_hydra_ctx"] == {"keep": True}


# ---------------------------------------------------------------------------- #
# SDK behaviour / schema advertisement                                          #
# ---------------------------------------------------------------------------- #

def _sample(p):
    p = p if isinstance(p, dict) else {}
    if p.get("enum"):
        return p["enum"][0]
    typ = p.get("type")
    if isinstance(typ, list):
        typ = next((x for x in typ if x != "null"), None)
    if typ == "object" or (typ is None and p.get("properties")):
        return _required_args(p)
    return {"string": "x", "integer": 1, "number": 1, "boolean": True,
            "array": []}.get(typ, "x")


def _required_args(schema):
    props = schema.get("properties") or {}
    return {key: _sample(props.get(key)) for key in schema.get("required") or []}


def _tool_request(name, arguments):
    import mcp.types as types
    return types.CallToolRequest(
        method="tools/call",
        params=types.CallToolRequestParams(name=name, arguments=arguments))


def test_every_advertised_schema_accepts_stamp(monkeypatch, tmp_path):
    import mcp.types as types
    h = Harness(monkeypatch, tmp_path, mode="audit", backend=False)
    handler = h.cap.last.request_handlers[types.CallToolRequest]
    advertised = asyncio.run(h.list())
    names = {t.name for t in advertised}
    assert names >= set(META_NAMES) and len(names) > len(META_NAMES)
    for tool in advertised:
        before = len(h.cap.calls)
        args = _required_args(tool.inputSchema)
        arguments = dict(args, _hydra_ctx=h.sign(tool.name, args))
        res = asyncio.run(handler(_tool_request(tool.name, arguments)))
        result = res.root
        text = result.content[0].text if result.content else ""
        assert not result.isError, (tool.name, text)
        assert "validation error" not in text.lower(), (tool.name, text)
        assert len(h.cap.calls) == before + 1, tool.name
        assert h.cap.calls[-1][0] == tool.name
    assert len(h.cap.calls) == len(advertised)


def test_sdk_call_tool_input_validation_pinned():
    import mcp.types as types
    from mcp.server import Server
    assert importlib.metadata.version("mcp") == PINNED_MCP_VERSION
    srv = Server("pin")
    schema = {"type": "object", "properties": {"a": {"type": "string"}},
              "required": ["a"], "additionalProperties": False}
    reached: list = []

    @srv.list_tools()
    async def _lt():
        return [types.Tool(name="t", description="d", inputSchema=schema)]

    @srv.call_tool()
    async def _ct(name, arguments):
        reached.append(arguments)
        return [types.TextContent(type="text", text="ok")]

    handler = srv.request_handlers[types.CallToolRequest]

    async def go(arguments):
        res = await handler(_tool_request("t", arguments))
        return bool(res.root.isError)
    missing_rejected = asyncio.run(go({}))
    extra_rejected = asyncio.run(go({"a": "x", "_hydra_ctx": {}}))
    assert missing_rejected == SDK_VALIDATES_CALL_TOOL_INPUT
    assert extra_rejected == SDK_VALIDATES_CALL_TOOL_INPUT
    assert len(reached) == (0 if SDK_VALIDATES_CALL_TOOL_INPUT else 2)


def test_advertised_schema_widening_is_advertised_only(monkeypatch, tmp_path):
    meta_before = copy.deepcopy(gw.META_TOOL_SCHEMAS)
    h = Harness(monkeypatch, tmp_path, mode="audit")
    advertised = {t.name: t for t in asyncio.run(h.list())}
    originals = {pt["name"]: pt["inputSchema"]
                 for pt in gw._build_static_tool_list(build_default_shed(), h.specs, {})}
    closed = [n for n, s in originals.items()
              if isinstance(s, dict) and s.get("additionalProperties") is False]
    assert closed, "default catalog is expected to contain additionalProperties:false schemas"
    for n, orig in originals.items():
        adv = advertised[n].inputSchema
        if n in closed:
            assert "_hydra_ctx" in adv["properties"]
            assert "_hydra_ctx" not in (adv.get("required") or [])
            assert "_hydra_ctx" not in orig.get("properties", {})
            stripped = copy.deepcopy(adv)
            del stripped["properties"]["_hydra_ctx"]
            assert stripped == orig
        else:
            assert adv == orig
            assert "_hydra_ctx" not in json.dumps(adv)
    # routing copy and catalog entry are untouched
    name = next(n for n in closed if n.startswith(h.cat_server + "__")) \
        if any(n.startswith(h.cat_server + "__") for n in closed) else closed[0]
    srv, tool = name.split("__", 1)
    h.invoke(name, dict({"zz_extra": 1}))
    routing_schema = h.coerce_schemas[-1]
    assert "_hydra_ctx" not in json.dumps(routing_schema)
    assert routing_schema == originals[name]
    entry = next(e for e in h.shed._catalog[srv] if e.name == tool)
    assert "_hydra_ctx" not in json.dumps(entry.input_schema)
    assert entry.input_schema == originals[name]
    assert gw.META_TOOL_SCHEMAS == meta_before
    for mname in META_NAMES:
        assert "_hydra_ctx" not in json.dumps(gw.META_TOOL_SCHEMAS[mname]["inputSchema"])


def test_advertised_names_unique_under_sanitisation(monkeypatch, tmp_path):
    h = Harness(monkeypatch, tmp_path)
    names = [t.name for t in asyncio.run(h.list())]
    assert len(names) == len(set(names))
    sets = [set(gi.expected_tool_names(n)) for n in names]
    seen: set = set()
    for n, s in zip(names, sets):
        assert not (s & seen), n
        seen |= s


# ---------------------------------------------------------------------------- #
# audit never denies; one event per anomaly                                     #
# ---------------------------------------------------------------------------- #

@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("case", [*ANOMALIES, "verified_undeclared"])
def test_audit_never_denies(monkeypatch, tmp_path, route, case):
    h = Harness(monkeypatch, tmp_path)
    name, args = h.route(route)
    calls = h.build_calls(case, name, args)
    for arguments in calls:
        payload = h.invoke(name, arguments)
        text = json.dumps(payload)
        assert "gateway.rbac_denied" not in text
        assert "gateway.identity_denied" not in text
        assert payload.get("status") != "failed", payload
    if route in BACKEND_ROUTES:
        assert len(h.pool.calls) == len(calls)
    else:
        assert len(h.meta_args) == len(calls)


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("case", [*ANOMALIES, "orchestrator", "verified_declared",
                                  "verified_undeclared"])
def test_audit_one_event_per_anomaly(monkeypatch, tmp_path, route, case):
    # base: gateway.call.* count for an unstamped call with identity off
    base = Harness(monkeypatch, tmp_path / "base", mode="off")
    bname, bargs = base.route(route)
    base.invoke(bname, dict(bargs))
    base_calls = len(base.call_events())
    assert base_calls == (1 if route in BACKEND_ROUTES else 0)

    h2 = Harness(monkeypatch, tmp_path / "main", mode="audit")
    name, args = h2.route(route)
    calls = h2.build_calls(case, name, args)
    for arguments in calls[:-1]:
        h2.invoke(name, arguments)
    h2.events.clear()
    h2.invoke(name, calls[-1])
    ident = h2.identity_events()
    if case == "orchestrator":
        assert ident == []
    elif case in ("verified_declared", "verified_undeclared"):
        kinds = [n for n, _ in ident]
        assert kinds.count("gateway.identity.verified") == 1
        want_deny = 1 if (case == "verified_undeclared" and route in BACKEND_ROUTES) else 0
        assert kinds.count("gateway.identity.would_deny") == want_deny
        assert len(ident) == 1 + want_deny
        v = next(p for n, p in ident if n == "gateway.identity.verified")
        assert v["squad_id"] == ("sq" if case == "verified_declared" else "sq2")
        assert v["agent_id"] == "agent-1" and v["child_session"] is False
        assert set(v) == {"server", "tool", "squad_id", "agent_id", "child_session"}
    else:
        ev, reason = _expect(case)
        assert len(ident) == 1, ident
        assert ident[0][0] == ev
        if ev == "gateway.identity.missing":
            assert ident[0][1] == {"child_session": None}
        else:
            assert ident[0][1]["reason"] == reason
            assert set(ident[0][1]) == {"reason", "ticket_id", "child_session"}
    assert len(h2.call_events()) == base_calls
    if route in BACKEND_ROUTES and case == "verified_undeclared":
        assert [n for n, _ in h2.call_events()] == ["gateway.call.allow"]


@pytest.mark.parametrize("route", ["catalogued", "discover"])
@pytest.mark.parametrize("child", [True, False])
def test_identity_telemetry_carries_child_session(monkeypatch, tmp_path, route, child):
    results = {}
    for tag, cs in (("a", child), ("b", not child)):
        h = Harness(monkeypatch, tmp_path / tag, mode="audit")
        name, args = h.route(route)
        for case in ("verified_declared", "stale", "bad_signature", "unstamped"):
            for arguments in h.build_calls(case, name, args, child=cs):
                h.events.clear()
                h.pool.calls.clear()
                resp = h.invoke(name, arguments)
            ident = h.identity_events()
            assert len(ident) == 1
            payload = ident[0][1]
            if case in ("verified_declared", "stale"):
                assert payload["child_session"] is cs
            else:
                assert payload["child_session"] is None
            results[(tag, case)] = (len(h.pool.calls), resp)
    for case in ("verified_declared", "stale", "bad_signature", "unstamped"):
        assert results[("a", case)] == results[("b", case)]


@pytest.mark.parametrize("route", BACKEND_ROUTES)
def test_unstamped_audit_patching_only_telemetry_emit(monkeypatch, tmp_path, route):
    """Regression: only telemetry.emit is patched; identity + outcome both seen."""
    h = Harness(monkeypatch, tmp_path, mode="audit")
    name, args = h.route(route)
    h.invoke(name, dict(args))
    kinds = [n for n, _ in h.events]
    assert kinds.count("gateway.identity.missing") == 1
    assert len([k for k in kinds if k.startswith("gateway.call.")]) == 1


def test_meta_discover_identity_covered(monkeypatch, tmp_path):
    h = Harness(monkeypatch, tmp_path)
    name = "gateway.discover"
    forged = h.sign(name, {})
    forged["sig"] = ("0" if forged["sig"][0] != "0" else "1") * 64
    h.invoke(name, {"_hydra_ctx": forged})
    kinds = [(k, v) for k, v in h.order]
    first_mismatch = kinds.index(("event", "gateway.identity.mismatch"))
    probes = [i for i, (k, _) in enumerate(kinds) if k == "probe"]
    assert probes and first_mismatch < min(probes)
    assert len(h.meta_args) == 1 and "_hydra_ctx" not in h.meta_args[0][1]
    assert SpyPool.probe_inputs, "probe must have been recorded"
    assert not any("_hydra_ctx" in json.dumps(p, default=str)
                   for p in SpyPool.probe_inputs)


def test_no_meta_tool_calls_backend_call_tool(monkeypatch, tmp_path):
    tree = ast.parse(inspect.getsource(gw._handle_meta_tool))
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            assert node.attr != "call_tool"
        if isinstance(node, ast.Call):
            f = node.func
            fname = f.id if isinstance(f, ast.Name) else getattr(f, "attr", None)
            assert fname != "governed_call"
    h = Harness(monkeypatch, tmp_path)
    metas = {"gateway.discover": {}, "gateway.search": {"query": "memory"},
             "gateway.describe": {"server": h.cat_server, "tool_name": h.cat_tool},
             "gateway.navigate": {}, "gateway.scope": {"goal": "x"},
             "gateway.health": {}}
    assert set(metas) == set(META_NAMES)
    for n, a in metas.items():
        h.invoke(n, dict(a))
    assert h.pool.calls == []
    assert h.governed == []
    assert len(h.meta_args) == 6


def test_verified_applies_squad_id_shadow(monkeypatch, tmp_path):
    for case, verified in (("verified_declared", True), ("verified_undeclared", True),
                           ("unstamped", False), ("orchestrator", False),
                           ("bad_signature", False)):
        h = Harness(monkeypatch, tmp_path / case)
        name, args = h.route("catalogued")
        for arguments in h.build_calls(case, name, args):
            h.invoke(name, arguments)
        assert len(h.governed) == 1
        ctx = h.governed[0][3]
        if verified:
            want = "sq" if case == "verified_declared" else "sq2"
            assert ctx.squad_id == want and ctx.rbac_mode == "shadow"
        else:
            assert ctx is h.base_ctx
            assert ctx.squad_id is None and ctx.rbac_mode == "enforce"
        assert h.base_ctx.squad_id is None and h.base_ctx.rbac_mode == "enforce"
        assert h.base_ctx.identity_denial is None


def test_mode_off_no_resolution(monkeypatch, tmp_path):
    h = Harness(monkeypatch, tmp_path, mode="off", create_key=False)
    counts = {"verify": 0, "resolve": 0}
    real_verify = gi.StampVerifier.verify
    real_resolve = gi.resolve_identity

    def verify(self, *a, **k):
        counts["verify"] += 1
        return real_verify(self, *a, **k)

    def resolve(*a, **k):
        counts["resolve"] += 1
        return real_resolve(*a, **k)
    monkeypatch.setattr(gi.StampVerifier, "verify", verify)
    monkeypatch.setattr(gi, "resolve_identity", resolve)
    for route in ("catalogued", "fallback"):
        name, args = h.route(route)
        h.invoke(name, dict(args, _hydra_ctx=h.sign(name, args)))
        h.invoke(name, dict(args))
    assert counts == {"verify": 0, "resolve": 0}
    assert h.identity_events() == []
    assert not h.key_file.exists()
    assert not h.key_file.parent.exists()
    assert len(h.pool.calls) == 4
    assert all("_hydra_ctx" not in c[2] for c in h.pool.calls)


@pytest.mark.parametrize("route", ["catalogued", "discover"])
def test_key_never_emitted(monkeypatch, tmp_path, route):
    haystack: list[str] = []
    for case in [*ANOMALIES, "orchestrator", "verified_declared", "verified_undeclared"]:
        h = Harness(monkeypatch, tmp_path / case, mode="audit")
        name, args = h.route(route)
        for arguments in h.build_calls(case, name, args):
            haystack.append(json.dumps(h.invoke(name, arguments), default=str))
        haystack.append(json.dumps(h.events, default=str))
        haystack.append(repr(h.events))
        assert h.key == gi.load_key(h.key_file)[0]
        blob = "\n".join(haystack)
        assert h.key.hex() not in blob
        assert repr(h.key) not in blob and h.key.decode("latin-1") not in blob
        haystack.clear()
