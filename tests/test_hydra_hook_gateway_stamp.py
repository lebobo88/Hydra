"""Gateway identity stamping in ``plugins/hydra/hooks/hydra_hook.py`` (W3.2, Hydra#95).

Hermetic: ``main(argv, stdin_text, environ)`` is called in-process with an
explicit environ, a tmp key path and a tmp ``CLAUDE_PROJECT_DIR``. No real
``~/.hydra`` key is read or written, and no daemon, network or LLM is used.
"""
from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path
from typing import Any, NamedTuple

import pytest

from hydra_core import dispatch_seam, gateway_identity as gi, tool_names

REPO = Path(__file__).resolve().parents[1]
HOOK_PATH = REPO / "plugins" / "hydra" / "hooks" / "hydra_hook.py"
HOOKS_JSON = REPO / "plugins" / "hydra" / "hooks" / "hooks.json"
SETTINGS_JSON = REPO / "plugins" / "hydra" / "settings.json"
FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "hook_payloads"
key_env = "HYDRA_GATEWAY_IDENTITY_KEY_PATH"
sources_env = "HYDRA_GATEWAY_MCP_SOURCES"
mode_env = "HYDRA_GATEWAY_IDENTITY_MODE"
child_env = "CLAUDE_CODE_CHILD_SESSION"
gw_matcher = "^" + tool_names.GATEWAY_PREFIX_FRAGMENT + ".+$"
allowed_expects = {"orchestrator", "subagent", "unbound", "not_gateway"}
FIXTURE_NAMES = sorted(p.stem for p in FIXTURE_DIR.glob("*.json"))
sentinel = "sentinel-7f3a"
forged = {"caller": "orchestrator", "sig": "f" * 64}


def _load_hook():
    spec = importlib.util.spec_from_file_location("hydra_hook_under_test", HOOK_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


hook = _load_hook()


def fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURE_DIR / f"{name}.json").read_text(encoding="utf-8"))


class Result(NamedTuple):
    rc: int
    raw_out: str
    out: dict[str, Any] | None
    err: str
    audit: list[dict[str, Any]]
    audit_text: str

    @property
    def updated(self) -> dict[str, Any] | None:
        if self.out is None:
            return None
        # W4.2 s2b: an Agent-spawn deny carries no updatedInput.
        return self.out["hookSpecificOutput"].get("updatedInput")

    @property
    def stamp(self) -> dict[str, Any] | None:
        upd = self.updated
        return None if upd is None else upd.get(gi.STAMP_FIELD)


def make_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    root = tmp_path / "proj"
    root.mkdir(exist_ok=True)
    env = {"CLAUDE_PROJECT_DIR": str(root),
           key_env: str(tmp_path / "keys" / "gateway_identity.key")}
    env.update(extra)
    return env


def write_ticket(env: dict[str, str], agent_type: str, call_key: str = "ck-1",
                 workflow_id: str = "wf-1") -> str:
    host_action = {"call_key": call_key, "agent_type": agent_type, "prompt": "do it"}
    path = dispatch_seam.write_dispatch_ticket(
        Path(env["CLAUDE_PROJECT_DIR"]), workflow_id, "run-1", host_action,
        kind="engineer", squad_slug="engineering", budget_usd=None,
        budget_remaining_usd=None)
    assert path is not None
    return json.loads(path.read_text(encoding="utf-8"))["ticket_id"]


def run(capsys, payload: dict[str, Any], env: dict[str, str], mode: str = "pre") -> Result:
    capsys.readouterr()
    rc = hook.main(["hydra_hook.py", mode], json.dumps(payload), env)
    cap = capsys.readouterr()
    audit_path = Path(env["CLAUDE_PROJECT_DIR"]) / ".hydra" / "hydra_hook.audit.jsonl"
    text = audit_path.read_text(encoding="utf-8") if audit_path.exists() else ""
    lines = [json.loads(x) for x in text.splitlines() if x.strip()]
    gw_lines = [x for x in lines if x.get("event") == "gateway_stamp"]
    out = json.loads(cap.out) if cap.out.strip() else None
    return Result(rc, cap.out, out, cap.err, gw_lines, text)


def with_input(payload: dict[str, Any], **tool_input: Any) -> dict[str, Any]:
    p = dict(payload)
    p["tool_input"] = {**payload["tool_input"], **tool_input}
    return p


def verifier(env: dict[str, str]) -> gi.StampVerifier:
    return gi.StampVerifier(lambda: gi.load_key(gi.key_path(env), env))


def effective_sources(env: dict[str, str]) -> set[str]:
    raw = env.get(sources_env)
    if raw is None:
        return {"user", "local"}
    return {x.strip() for x in raw.split(",") if x.strip()}


# --------------------------------------------------------------------------- #
# fixtures                                                                    #
# --------------------------------------------------------------------------- #

def test_every_fixture_declares_provenance():
    assert len(FIXTURE_NAMES) >= 12
    for name in FIXTURE_NAMES:
        d = fixture(name)
        assert d.get("_provenance") in {"synthetic", "captured"}, name
        assert d.get("_expect") in allowed_expects, name
        if str(d.get("tool_name", "")).startswith("mcp__") and name != "gateway_no_mcp_server":
            srv = d.get("mcp_server")
            assert isinstance(srv, dict), name
            assert isinstance(srv.get("name"), str), name
            assert isinstance(srv.get("source"), str), name


@pytest.mark.parametrize("name", FIXTURE_NAMES)
def test_fixture_outcomes(name, tmp_path, capsys):
    env = make_env(tmp_path)
    tid = write_ticket(env, "rlm-creative:calliope")
    payload = fixture(name)
    res = run(capsys, payload, env)
    assert res.rc == 0
    expect = payload["_expect"]
    if expect in ("orchestrator", "subagent"):
        assert res.stamp is not None, name
        assert res.stamp["caller"] == expect
        if expect == "subagent":
            assert res.stamp["ticket_id"] == tid
            assert res.stamp["agent_id"] == payload["agent_id"]
            assert res.stamp["agent_type"] == payload["agent_type"]
        else:
            assert res.stamp["ticket_id"] is None
    else:
        assert res.stamp is None, name
    if name == "main_session_hydra_agent":
        assert res.stamp["caller"] == "orchestrator"


# --------------------------------------------------------------------------- #
# signing parity                                                              #
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("child", [True, False])
def test_signature_parity(child, tmp_path, capsys):
    secret = bytes(range(32))
    kwargs = dict(caller="subagent", ticket_id="a" * 32, agent_type="x:y",
                  agent_id="agent-1", child_session=child,
                  tool="mcp__hydra_gateway__a__b",
                  clean_args={"b": [1, 2], "a": {"z": None}, "u": "é"},
                  iat=1_700_000_000, nonce="0123456789abcdef" * 2)
    mine = hook._sign(secret, **kwargs)
    ref = gi.sign_stamp(secret, **kwargs)
    assert gi.canonical_json(mine) == gi.canonical_json(ref)
    assert hook._canonical_json(kwargs["clean_args"]) == gi.canonical_json(kwargs["clean_args"])

    # A stamp produced by main() verifies in the real verifier.
    env = make_env(tmp_path, **({child_env: "1"} if child else {}))
    p = fixture("main_session_hydra_agent")
    res = run(capsys, p, env)
    clean = {k: v for k, v in res.updated.items() if k != gi.STAMP_FIELD}
    check = verifier(env).verify(res.stamp, p["tool_name"][len(gi.TOOL_PREFIX):], clean)
    assert check.ok, check.reason
    assert res.stamp["child_session"] is child


def test_key_path_and_main_agents_parity(tmp_path):
    envs = [
        {key_env: str(tmp_path / "explicit.key"), "HYDRA_HOME": str(tmp_path / "h")},
        {"HYDRA_HOME": str(tmp_path / "h")},
        {},
    ]
    for env in envs:
        assert hook._key_path(env) == gi.key_path(env)
    assert hook._main_agent_types() == gi.main_agent_types(SETTINGS_JSON)
    assert hook._main_agent_types() == {"hydra", "hydra-plaza"}


# --------------------------------------------------------------------------- #
# which tools get stamped                                                     #
# --------------------------------------------------------------------------- #

def test_stamps_only_gateway_tools(tmp_path, capsys):
    env = make_env(tmp_path)
    base = fixture("main_session_no_agent_type")
    srv = {"name": "hydra_gateway", "source": "user"}
    for tool in ("mcp__hydra_gateway__hydra_memory__x", "mcp__hydra_gateway__gateway_search"):
        res = run(capsys, dict(base, tool_name=tool, mcp_server=srv), env)
        assert res.rc == 0
        assert res.stamp is not None and res.stamp["caller"] == "orchestrator"
        assert res.stamp["tool"] == tool
    agent_payload = dict(base, tool_name="Agent",
                         tool_input={"subagent_type": "engineer", "prompt": "p"})
    others = [
        agent_payload,
        dict(base, tool_name="Bash", tool_input={"command": "ls"}),
        dict(base, tool_name="mcp__eights__memory_search", mcp_server={"name": "eights", "source": "user"}),
        dict(base, tool_name="mcp__hydra_gatewayX__y", mcp_server=srv),
    ]
    for p in others:
        res = run(capsys, p, env)
        assert res.rc == 0
        assert res.stamp is None, p["tool_name"]
        assert gi.STAMP_FIELD not in res.raw_out
    # W4.2 s2b: a ticketless governed spawn is now an explicit consult deny (never a stamp).
    agent_res = run(capsys, agent_payload, env)
    assert agent_res.out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert agent_res.stamp is None


@pytest.mark.parametrize("source", ["project", "plugin", "", None])
def test_mcp_server_wrong_source_unbound(source, tmp_path, capsys):
    env = make_env(tmp_path)
    p = with_input(fixture("gateway_wrong_source"), **{gi.STAMP_FIELD: forged})
    p["mcp_server"] = ({"name": "hydra_gateway"} if source is None
                       else {"name": "hydra_gateway", "source": source})
    res = run(capsys, p, env)
    assert res.rc == 0
    assert res.stamp is None
    assert res.updated is not None and gi.STAMP_FIELD not in res.updated
    assert forged["sig"] not in res.raw_out
    assert res.audit[-1]["decision"] == "unbound"
    assert res.audit[-1]["reason"] == "mcp_server_source"


def test_mcp_server_wrong_source_fixture_unbound(tmp_path, capsys):
    env = make_env(tmp_path)
    res = run(capsys, with_input(fixture("gateway_wrong_source"), **{gi.STAMP_FIELD: forged}), env)
    assert res.stamp is None and gi.STAMP_FIELD not in res.updated
    assert res.audit[-1]["decision"] == "unbound"
    assert res.audit[-1]["reason"] == "mcp_server_source"
    assert res.audit[-1]["mcp_source"] == "project"


@pytest.mark.parametrize("server", ["missing", "a string", ["hydra_gateway"], None, {"source": "user"}])
def test_mcp_server_missing_unbound(server, tmp_path, capsys):
    env = make_env(tmp_path)
    p = with_input(fixture("gateway_no_mcp_server"), **{gi.STAMP_FIELD: forged})
    if server != "missing":
        p["mcp_server"] = server
    res = run(capsys, p, env)
    assert res.rc == 0
    assert res.stamp is None
    assert res.updated is not None and gi.STAMP_FIELD not in res.updated
    assert res.audit[-1]["decision"] == "unbound"
    assert res.audit[-1]["reason"] == "no_mcp_server"


@pytest.mark.parametrize("name", ["hydra-gateway", "Hydra_Gateway", "hydra_gateway ", "hydra_gateway_evil"])
def test_mcp_server_lookalike_name_unbound(name, tmp_path, capsys):
    env = make_env(tmp_path)
    p = with_input(fixture("main_session_hydra_agent"), **{gi.STAMP_FIELD: forged})
    p["mcp_server"] = {"name": name, "source": "user"}
    res = run(capsys, p, env)
    assert res.stamp is None and gi.STAMP_FIELD not in (res.updated or {})
    assert res.audit[-1]["decision"] == "unbound"
    assert res.audit[-1]["reason"] == "mcp_server_name"


def test_mcp_server_lookalike_fixture_unbound(tmp_path, capsys):
    env = make_env(tmp_path)
    fx = fixture("gateway_lookalike_server")
    res = run(capsys, with_input(fx, **{gi.STAMP_FIELD: forged}), env)
    assert res.stamp is None and gi.STAMP_FIELD not in res.updated
    assert res.audit[-1]["reason"] == "mcp_server_name"
    hooks = json.loads(HOOKS_JSON.read_text(encoding="utf-8"))["hooks"]["PreToolUse"]
    matcher = [g for g in hooks if g.get("matcher") == gw_matcher][0]["matcher"]
    # The matcher alone accepts the lookalike; the hook's own name check is the guard.
    assert re.search(matcher, fx["tool_name"])


def test_mcp_sources_override(tmp_path, capsys):
    env = make_env(tmp_path, **{sources_env: "project"})
    res = run(capsys, fixture("gateway_wrong_source"), env)
    assert res.stamp is not None and res.stamp["caller"] == "orchestrator"
    res = run(capsys, fixture("main_session_hydra_agent"), env)
    assert res.stamp is None
    assert res.audit[-1]["reason"] == "mcp_server_source"

    env = make_env(tmp_path, **{sources_env: " , "})
    for name in FIXTURE_NAMES:
        assert run(capsys, fixture(name), env).stamp is None, name

    env = make_env(tmp_path)
    for source in ("user", "local"):
        p = dict(fixture("main_session_hydra_agent"), mcp_server={"name": "hydra_gateway", "source": source})
        assert run(capsys, p, env).stamp is not None, source


def test_never_stamps_other_server(tmp_path, capsys):
    envs = [make_env(tmp_path), make_env(tmp_path, **{sources_env: "project"}),
            make_env(tmp_path, **{sources_env: " , "}),
            make_env(tmp_path, **{sources_env: "user, local ,project"}),
            make_env(tmp_path, **{child_env: sentinel})]
    write_ticket(envs[0], "rlm-creative:calliope")
    variants = [fixture(name) for name in FIXTURE_NAMES]
    base = fixture("main_session_hydra_agent")
    for srv in ({"name": "eights", "source": "user"}, {"name": "hydra_gateway_", "source": "user"},
                {"name": "hydra_gateway", "source": "plugin"}, {"name": "hydra_gateway"}, "x", None):
        variants.append(dict(base, mcp_server=srv))
    stamped = 0
    for env in envs:
        allowed = effective_sources(env)
        for p in variants:
            res = run(capsys, p, env)
            assert res.rc == 0
            if res.stamp is not None:
                stamped += 1
                srv = p.get("mcp_server")
                assert isinstance(srv, dict) and srv.get("name") == "hydra_gateway"
                assert srv.get("source") in allowed
    assert stamped > 0


# --------------------------------------------------------------------------- #
# child_session                                                               #
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("name", ["main_session_hydra_agent", "main_session_other_agent", "subagent_gateway"])
def test_child_session_presence_only(name, tmp_path, capsys):
    seen = []
    for i, (value, expected) in enumerate(((sentinel, True), ("", True), (None, False))):
        sub = tmp_path / f"case{i}"
        sub.mkdir()
        env = make_env(sub, **({} if value is None else {child_env: value}))
        write_ticket(env, "rlm-creative:calliope")
        res = run(capsys, fixture(name), env)
        assert res.rc == 0
        assert sentinel not in res.raw_out + res.err + res.audit_text
        assert res.audit[-1]["child_session"] is expected
        if res.stamp is not None:
            assert res.stamp["child_session"] is expected
        seen.append((res.audit[-1]["decision"], res.audit[-1].get("reason")))
    assert len(set(seen)) == 1, seen


@pytest.mark.parametrize("child", [True, False])
def test_child_session_claim_is_signed(child, tmp_path, capsys):
    env = make_env(tmp_path, **({child_env: "1"} if child else {}))
    p = fixture("main_session_hydra_agent")
    res = run(capsys, p, env)
    stamp = dict(res.stamp)
    clean = {k: v for k, v in res.updated.items() if k != gi.STAMP_FIELD}
    bare = p["tool_name"][len(gi.TOOL_PREFIX):]
    assert verifier(env).verify(dict(stamp), bare, clean).ok
    stamp["child_session"] = not child
    check = verifier(env).verify(stamp, bare, clean)
    assert not check.ok and check.reason == "bad_signature"


# --------------------------------------------------------------------------- #
# forged / nested stamps                                                      #
# --------------------------------------------------------------------------- #

def test_forged_ctx_replaced_or_removed(tmp_path, capsys):
    env = make_env(tmp_path)
    write_ticket(env, "rlm-creative:calliope")
    for name in ("main_session_hydra_agent", "subagent_gateway"):
        res = run(capsys, with_input(fixture(name), **{gi.STAMP_FIELD: forged}), env)
        assert res.stamp is not None and res.stamp["sig"] != forged["sig"]
        assert forged["sig"] not in res.raw_out
    unbound = ["main_session_other_agent", "subagent_no_agent_type", "subagent_unknown_type",
               "gateway_wrong_source", "gateway_no_mcp_server", "gateway_lookalike_server"]
    for name in unbound:
        res = run(capsys, with_input(fixture(name), **{gi.STAMP_FIELD: forged}), env)
        assert res.out is not None, name
        assert gi.STAMP_FIELD not in res.updated, name
        assert forged["sig"] not in res.raw_out, name
    for srv in (None, "x", {"name": "other", "source": "user"}, {"name": "hydra_gateway", "source": "project"}):
        p = with_input(fixture("main_session_hydra_agent"), **{gi.STAMP_FIELD: forged})
        p["mcp_server"] = srv
        res = run(capsys, p, env)
        assert gi.STAMP_FIELD not in res.updated and forged["sig"] not in res.raw_out


def test_two_live_tickets_same_type_unbound(tmp_path, capsys):
    env = make_env(tmp_path)
    write_ticket(env, "rlm-creative:calliope", call_key="ck-1", workflow_id="wf-1")
    write_ticket(env, "rlm-creative:calliope", call_key="ck-2", workflow_id="wf-2")
    res = run(capsys, fixture("subagent_gateway"), env)
    assert res.rc == 0 and res.stamp is None
    assert res.audit[-1]["decision"] == "unbound"
    assert res.audit[-1]["reason"] == "ambiguous_candidates"


def test_top_level_only(tmp_path, capsys):
    env = make_env(tmp_path)
    write_ticket(env, "rlm-creative:calliope")
    nested = {"opts": {gi.STAMP_FIELD: {"k": 1}}, "query": "x"}
    for name in ("main_session_hydra_agent", "subagent_gateway", "main_session_other_agent"):
        for extra in ({}, {gi.STAMP_FIELD: forged}):
            p = dict(fixture(name), tool_input={**nested, **extra})
            res = run(capsys, p, env)
            if res.updated is not None:
                assert gi.canonical_json(res.updated["opts"]) == gi.canonical_json(nested["opts"]), name
                assert res.updated["query"] == "x"
            else:
                assert not extra, name


def test_output_never_grants_permission(tmp_path, capsys):
    env = make_env(tmp_path)
    write_ticket(env, "rlm-creative:calliope")
    seen = 0
    for name in FIXTURE_NAMES:
        for extra in ({}, {gi.STAMP_FIELD: forged}):
            res = run(capsys, with_input(fixture(name), **extra), env)
            if fixture(name).get("tool_name") != "Agent":  # W4.2 s2b: Agent pre may deny
                assert "permissionDecision" not in res.raw_out
            if res.out is not None:
                seen += 1
                assert res.out["hookSpecificOutput"]["hookEventName"] == "PreToolUse"
    assert seen > 0


# --------------------------------------------------------------------------- #
# failure modes                                                               #
# --------------------------------------------------------------------------- #

def test_gateway_branch_internal_error_exits_2(tmp_path, capsys, monkeypatch):
    env = make_env(tmp_path)

    def boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(hook, "_sign", boom)
    res = run(capsys, fixture("main_session_hydra_agent"), env)
    assert res.rc == 2
    assert "gateway stamp failed: RuntimeError" in res.err
    assert res.raw_out == ""
    key_file = Path(env[key_env])
    assert key_file.exists()
    assert key_file.read_bytes().hex() not in res.err
    res = run(capsys, fixture("subagent_agent_tool"), env)
    assert res.rc == 0


def test_unwritable_key_dir_exits_2(tmp_path, capsys):
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    env = make_env(tmp_path, **{key_env: str(blocker / "sub" / "gateway_identity.key")})
    res = run(capsys, fixture("main_session_hydra_agent"), env)
    assert res.rc == 2
    assert "gateway stamp failed" in res.err
    assert res.raw_out == ""


def test_mode_off_strips_only(tmp_path, capsys):
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    env = make_env(tmp_path, **{key_env: str(blocker / "sub" / "k"), mode_env: "off"})
    res = run(capsys, with_input(fixture("main_session_hydra_agent"), **{gi.STAMP_FIELD: forged}), env)
    assert res.rc == 0
    assert res.stamp is None
    assert res.updated is not None and gi.STAMP_FIELD not in res.updated
    assert res.updated["query"] == "status"
    res = run(capsys, fixture("main_session_hydra_agent"), env)
    assert res.rc == 0 and res.raw_out == ""


# --------------------------------------------------------------------------- #
# hooks.json                                                                  #
# --------------------------------------------------------------------------- #

def test_hooks_json_gateway_entry_fail_closed():
    hooks = json.loads(HOOKS_JSON.read_text(encoding="utf-8"))["hooks"]
    entries = [g for g in hooks["PreToolUse"] if g.get("matcher") == gw_matcher]
    assert len(entries) == 1
    group = entries[0]
    assert len(group["hooks"]) == 1
    h = group["hooks"][0]
    assert h["onFailure"] == "block"
    assert h["timeout"] == 10
    assert "hydra_hook.py" in h["command"] and h["command"].rstrip().endswith(" pre")
    assert re.search(gw_matcher, "mcp__hydra_gateway__eights__memory_search")
    assert not re.search(gw_matcher, "mcp__eights__memory_search")
    for event, groups in hooks.items():
        for g in groups:
            if g is group:
                continue
            if g.get("matcher") == "Agent" and event == "PreToolUse":
                continue  # W4.2 s2b (Hydra#100): the Agent consult-open pre hook is fail-closed
            assert "onFailure" not in g, (event, g.get("matcher"))
            for other in g["hooks"]:
                if "hydra_gate_shell.py" in other["command"]:
                    continue  # W3.4 (Hydra#97): the gate-clearing shell guard is fail-closed too
                if other["command"].rstrip().endswith("hydra_hook.py\" scope"):
                    continue  # W4.2 s2a (Hydra#100): the consult scope entry is fail-closed too
                assert "onFailure" not in other, (event, g.get("matcher"))
