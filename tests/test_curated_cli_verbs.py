"""W3.4 step 6 (Hydra#97): curated CLI verbs for hydra_control tools that have
no `hydra` subcommand, and the operator-only `hydra capability mint`.

Hermetic: handler internals are monkeypatched; keys are throwaway files under
the conftest-redirected HYDRA_HOME (tmp_path here); no daemons, no network.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import secrets
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from hydra_core import cli, curated_cli, gate_clearing as gc
from hydra_core import gateway_runtime as gr
from hydra_core.auth import capability as cap
from mcp_servers.hydra_control import server as control

GW_SERVER, GW_TOOL = "eights", "eights.evolution.approve"


def _build_parser_and_names(monkeypatch) -> tuple[argparse.ArgumentParser, list[str]]:
    """Run cli.main(['--help']) and capture the parser plus EVERY name passed to
    the top-level add_parser (argparse alone would hide a duplicate)."""
    captured: dict = {}
    names: list[str] = []
    orig_parse = argparse.ArgumentParser.parse_args
    orig_add = argparse._SubParsersAction.add_parser

    def parse_args(self, *a, **k):
        captured.setdefault("ap", self)
        return orig_parse(self, *a, **k)

    def add_parser(self, name, **kw):
        if self.dest == "cmd":
            names.append(name)
        return orig_add(self, name, **kw)

    monkeypatch.setattr(argparse.ArgumentParser, "parse_args", parse_args)
    monkeypatch.setattr(argparse._SubParsersAction, "add_parser", add_parser)
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    return captured["ap"], names


def _subparser_paths(ap: argparse.ArgumentParser) -> set[str]:
    out: set[str] = set()
    for act in ap._actions:
        if isinstance(act, argparse._SubParsersAction):
            for name, child in act.choices.items():
                out.add(name)
                out |= {f"{name} {c}" for c in _subparser_paths(child)}
    return out


def test_every_control_tool_is_mapped(monkeypatch):
    assert set(curated_cli.CONTROL_TOOL_TO_CLI) == set(control._tool_handlers())
    ap, _ = _build_parser_and_names(monkeypatch)
    paths = _subparser_paths(ap)
    for tool, verb in curated_cli.CONTROL_TOOL_TO_CLI.items():
        if verb is not None:
            assert verb in paths, (tool, verb)
    # every None entry has exactly one curated verb, and nothing else does
    nones = {t for t, v in curated_cli.CONTROL_TOOL_TO_CLI.items() if v is None}
    assert set(curated_cli.CURATED_VERBS.values()) == nones
    assert len(curated_cli.CURATED_VERBS) == len(nones)


def test_no_duplicate_subcommands(monkeypatch):
    _, names = _build_parser_and_names(monkeypatch)
    assert len(names) == len(set(names)), sorted(n for n in names if names.count(n) > 1)
    for verb in (*curated_cli.CURATED_VERBS, curated_cli.CAPABILITY_CMD):
        assert names.count(verb) == 1, verb
    # gate-clearing tools get no curated verb of their own
    assert not {"hydra.workflow.resume", "hydra.workflow.budget"} & set(
        curated_cli.CURATED_VERBS.values())


# --------------------------------------------------------------------------- #
# curated verbs: CLI JSON == hydra_control handler dict for the same inputs   #
# --------------------------------------------------------------------------- #

def _patch_audit(mp, tmp):
    mp.setattr(control, "_file_cockpit_audit_envelope",
               lambda **kw: {"ok": True, "spooled": False, "seen": kw})


def _patch_venom(mp, tmp):
    import hydra_core.venom as venom
    mp.setattr(control, "_ensure_venom_registry", lambda: 1)
    mp.setattr(venom, "require_cerberus_pass",
               lambda cap_, ctx, raise_on_refuse=False: SimpleNamespace(
                   allowed=False, refusal_reasons=[f"no:{cap_}:{ctx}"]))


def _patch_resolve(mp, tmp):
    import hydra_core.repo_registry as rr
    mp.setattr(rr, "resolve_repo_path", lambda rid: Path("/fake") / rid)


def _patch_envelope(mp, tmp):
    import hydra_core.memory as memory
    import hydra_core.schemas as schemas
    mp.setattr(control, "uuid", SimpleNamespace(uuid4=lambda: uuid.UUID(int=1)))
    mp.setattr(control, "_get_attestor", lambda: None)
    mp.setattr(schemas, "validate_envelope", lambda env: env)
    mp.setattr(memory, "append_episodic", lambda **kw: None)


def _patch_tail(mp, tmp):
    wf = tmp / ".hydra" / "wf1"
    wf.mkdir(parents=True)
    (wf / "trace.jsonl").write_text(
        "\n".join(json.dumps({"kind": "k", "i": i}) for i in range(5)) + "\n",
        encoding="utf-8")
    mp.setattr(control, "_HYDRA_ROOT", tmp)


def _patch_ping(mp, tmp):
    mp.setattr(control, "time", SimpleNamespace(time=lambda: 123.5))


VERB_CASES = [
    ("ping", [], {}, _patch_ping),
    ("cockpit-audit",
     ["--action", "approve", "--actor", "hydra-cockpit", "--project-name", "p",
      "--trace-id", "t1", "--workflow-id", "wf1", "--option", "o"],
     {"action": "approve", "actor": "hydra-cockpit", "project": "p",
      "trace_id": "t1", "workflow_id": "wf1", "option": "o"}, _patch_audit),
    ("venom-cross-check",
     ["--capability", "cap.x", "--args-json", '{"a": 1}'],
     {"capability": "cap.x", "args": {"a": 1}}, _patch_venom),
    ("repo-resolve", ["myrepo"], {"repo_id": "myrepo"}, _patch_resolve),
    ("envelope-record",
     ["--kind", "DECISION_RECORD", "--from-squad", "s1", "--workflow-id", "wf1",
      "--payload-json", '{"x": 1}', "--fields-json", '{"decision": "d"}'],
     {"kind": "DECISION_RECORD", "from_squad": "s1", "workflow_id": "wf1",
      "payload": {"x": 1}, "decision": "d"}, _patch_envelope),
    ("telemetry-tail", ["--workflow-id", "wf1", "--limit", "3"],
     {"workflow_id": "wf1", "limit": 3}, _patch_tail),
]


def test_curated_verb_table_is_covered():
    assert {c[0] for c in VERB_CASES} == set(curated_cli.CURATED_VERBS)


@pytest.mark.parametrize("verb,argv,handler_args,patch", VERB_CASES,
                         ids=[c[0] for c in VERB_CASES])
def test_curated_verb_matches_control_handler(verb, argv, handler_args, patch,
                                              monkeypatch, tmp_path, capsys):
    patch(monkeypatch, tmp_path)
    expected = control._tool_handlers()[curated_cli.CURATED_VERBS[verb]](dict(handler_args))
    assert expected  # the handler really ran with the patched internals
    capsys.readouterr()
    rc = cli.main([verb, *argv])
    out = capsys.readouterr().out
    assert json.loads(out) == json.loads(json.dumps(expected))
    assert rc == (0 if expected.get("ok", True) else 1)


def test_curated_verb_bad_json_does_not_call_handler(monkeypatch, capsys):
    def boom():
        raise AssertionError("handler must not run")
    monkeypatch.setattr(curated_cli, "_control_handlers", boom)
    rc = cli.main(["venom-cross-check", "--capability", "c", "--args-json", "{nope"])
    assert rc == 1
    assert json.loads(capsys.readouterr().out) == {
        "ok": False, "error": "invalid_json: --args-json"}


# --------------------------------------------------------------------------- #
# capability mint                                                             #
# --------------------------------------------------------------------------- #

@pytest.fixture()
def home(tmp_path, monkeypatch) -> Path:
    h = tmp_path / "hydra-home"
    h.mkdir()
    monkeypatch.setenv("HYDRA_HOME", str(h))
    monkeypatch.delenv("HYDRA_OPERATOR_KEY", raising=False)
    monkeypatch.delenv("HYDRA_OPERATOR_KEY_ID", raising=False)
    monkeypatch.setenv("HYDRA_OPERATOR_ID", "alice")
    cap._reset_env_deprecation_warning()
    return h


def _install_key(home) -> None:
    cap.write_operator_key_file(cap.operator_key_path(), secrets.token_hex(32).encode("ascii"))


def _mint(capsys, server=GW_SERVER, tool=GW_TOOL, *extra):
    capsys.readouterr()
    rc = cli.main(["capability", "mint", "--server", server, "--tool", tool, *extra])
    return rc, capsys.readouterr()


def _ctx(token, server, tool):
    async def backend(s, t, a):  # pragma: no cover - never reached with NO_DAEMONS
        return {"ok": True}
    return gr.GatewayCallContext(
        call_backend=backend, catalog={server: {tool}}, project_root=Path("."),
        operator_capability=token)


def test_capability_mint_roundtrip(home, capsys, monkeypatch, tmp_path):
    _install_key(home)
    rc, cap_out = _mint(capsys)
    assert rc == 0
    token = json.loads(cap_out.out)          # stdout is ONLY the token JSON
    assert len(cap_out.out.strip().splitlines()) == 1
    assert token["capability"] == "gateway.gate_clear"
    assert token["resource_id"] == f"{GW_SERVER}/{GW_TOOL}"
    assert token["workflow_id"] == "gateway" and token["actor_id"] == "alice"

    monkeypatch.chdir(tmp_path)
    ok = asyncio.run(gr.governed_call(GW_SERVER, GW_TOOL, {}, _ctx(token, GW_SERVER, GW_TOOL)))
    assert ok["error"]["code"] != gr.OPERATOR_CAPABILITY_REQUIRED  # passed the capability stage
    # the stage itself accepts it, and a different workflow binding is refused
    assert gr._gate_clearing_stage(GW_SERVER, GW_TOOL, {}, _ctx(token, GW_SERVER, GW_TOOL)) is None
    wrong = gr._gate_clearing_stage(GW_SERVER, GW_TOOL, {"workflow_id": "other"},
                                    _ctx(token, GW_SERVER, GW_TOOL))
    assert wrong["error"]["code"] == gr.OPERATOR_CAPABILITY_REQUIRED
    # without a token the same call is refused
    none = asyncio.run(gr.governed_call(GW_SERVER, GW_TOOL, {}, _ctx(None, GW_SERVER, GW_TOOL)))
    assert none["error"]["code"] == gr.OPERATOR_CAPABILITY_REQUIRED


def test_capability_mint_workflow_id_and_ttl(home, capsys):
    _install_key(home)
    rc, out = _mint(capsys, GW_SERVER, GW_TOOL, "--workflow-id", "wf9", "--ttl", "60")
    assert rc == 0
    token = json.loads(out.out)
    assert token["workflow_id"] == "wf9"
    assert token["exp"] - token["issued_at"] == 60
    ctx = _ctx(token, GW_SERVER, GW_TOOL)
    assert gr._gate_clearing_stage(GW_SERVER, GW_TOOL, {"workflow_id": "wf9"}, ctx) is None


def _backend_verified_tool():
    return next(k for k, v in gc.GATE_CLEARING.items()
                if v.kind == "gate_clearing" and v.verifier == "backend")


def _not_gate_clearing_tool():
    return next(k for k, v in gc.GATE_CLEARING.items() if v.kind == "not_gate_clearing")


@pytest.mark.parametrize("case", ["no_key", "no_operator_id", "backend_verified",
                                  "not_gate_clearing", "unclassified", "bad_ttl"])
def test_capability_mint_refuses_without_token(case, home, capsys, monkeypatch):
    server, tool, extra = GW_SERVER, GW_TOOL, ()
    if case != "no_key":
        _install_key(home)
    if case == "no_operator_id":
        monkeypatch.delenv("HYDRA_OPERATOR_ID")
    elif case == "backend_verified":
        server, tool = _backend_verified_tool()
    elif case == "not_gate_clearing":
        server, tool = _not_gate_clearing_tool()
    elif case == "unclassified":
        server, tool = "nope", "nope.tool"
    elif case == "bad_ttl":
        extra = ("--ttl", "0")
    rc, out = _mint(capsys, server, tool, *extra)
    assert rc != 0
    assert out.out == ""
    assert "{" not in out.err  # a refusal never carries token JSON
