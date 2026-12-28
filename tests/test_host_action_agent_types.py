"""Hydra#272 S3: every agent type the engine asks the host to spawn is the
plugin-qualified ``hydra:<name>`` and resolves to exactly one agent file.

Also pins the neighbours that must not change with it: the pp
``record_attempt`` ledger value, and every consumer that has to treat the
bare and the qualified form alike (cursors persisted before the change hold
the bare form).
"""
from __future__ import annotations

import ast
import importlib.util
import json
import re
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from hydra_core import consult, dispatch_seam, gateway_identity, host_bridge
from hydra_core import spawnable_agents as sa

REPO = Path(__file__).resolve().parents[1]
PLUGIN = REPO / "plugins" / "hydra"
MANIFEST = PLUGIN / ".claude-plugin" / "plugin.json"
HOOK_PATH = PLUGIN / "hooks" / "hydra_hook.py"
EMITTERS = (REPO / "hydra_core" / "host_bridge.py",
            REPO / "hydra_core" / "squad_node.py")

_CONSTANTS = {
    "ENGINEER_AGENT": sa.ENGINEER_AGENT,
    "JUDGE_CROSS_AGENT": sa.JUDGE_CROSS_AGENT,
    "JUDGE_SAME_AGENT": sa.JUDGE_SAME_AGENT,
}


# --------------------------------------------------------------------------- #
# static collection                                                           #
# --------------------------------------------------------------------------- #

def _strings(node: ast.AST) -> list[str]:
    """String literals a value expression can evaluate to."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.IfExp):
        return _strings(node.body) + _strings(node.orelse)
    if isinstance(node, ast.BoolOp):
        return [s for v in node.values for s in _strings(v)]
    return []


def _scan(path: Path) -> list[str]:
    """Literal agent types a module puts in a host_action.

    Covers ``"agent_type": <literal>`` dict entries and literals assigned to
    ``judge_agent`` (which flows into the judge host_action). The pp
    ``record_attempt`` payloads are a ledger contract and are skipped.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    ledger: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and any(
                isinstance(a, ast.Constant) and a.value == "record_attempt"
                for a in node.args):
            ledger.update(id(a) for a in node.args if isinstance(a, ast.Dict))
    out: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict) and id(node) not in ledger:
            for key, value in zip(node.keys, node.values):
                if isinstance(key, ast.Constant) and key.value == "agent_type":
                    out.extend(_strings(value))
        elif isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "judge_agent"
                for t in node.targets):
            out.extend(_strings(node.value))
    return out


def _collected_types() -> set[str]:
    types = set(_CONSTANTS.values())
    for path in EMITTERS:
        types.update(_scan(path))
    return types


def _frontmatter_name(path: Path) -> str | None:
    text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    m = re.match(r"---\n(.*?)\n---\n", text, re.S)
    if not m:
        return None
    name = re.search(r"^name:[ \t]*(\S+)[ \t]*$", m.group(1), re.M)
    return name.group(1).strip("\"'") if name else None


def _repo_agent_files() -> list[Path]:
    skip = {".claude/worktrees", ".harness/worktrees", ".hydra-worktrees",
            "node_modules", ".git", ".tmp-pytest", ".venv"}
    out = []
    for p in REPO.rglob("agents/*.md"):
        rel = "/" + p.relative_to(REPO).as_posix()
        if not any(f"/{s}/" in rel for s in skip):
            out.append(p)
    return out


def _resolution_problems(types: set[str], manifest_files: list[Path],
                         all_files: list[Path]) -> list[str]:
    problems = []
    listed = {p.resolve() for p in manifest_files}
    for t in sorted(types):
        prefix, _, name = t.partition(":")
        if prefix != "hydra" or not name:
            problems.append(f"{t}: not of the form hydra:<name>")
            continue
        in_manifest = [p for p in manifest_files if _frontmatter_name(p) == name]
        if len(in_manifest) != 1:
            problems.append(f"{t}: {len(in_manifest)} manifest agents named {name}")
        others = [p for p in all_files
                  if p.resolve() not in listed and _frontmatter_name(p) == name]
        if others:
            problems.append(f"{t}: also declared by {[str(p) for p in others]}")
    return problems


def _manifest_agent_files() -> list[Path]:
    data = json.loads(MANIFEST.read_text(encoding="utf-8"))
    return [PLUGIN / rel for rel in data["agents"]]


def test_every_host_action_agent_type_resolves_to_exactly_one_agent():
    types = _collected_types()
    assert set(_CONSTANTS.values()) <= types
    assert _resolution_problems(
        types, _manifest_agent_files(), _repo_agent_files()) == []


def test_duplicate_agent_name_is_reported(tmp_path):
    copy = tmp_path / "agents"
    shutil.copytree(PLUGIN / "agents", copy)
    manifest = [copy / p.name for p in _manifest_agent_files()]
    types = _collected_types()
    assert _resolution_problems(types, manifest, list(copy.glob("*.md"))) == []

    shutil.copyfile(copy / "engineer.md", copy / "engineer-duplicate.md")
    problems = _resolution_problems(types, manifest, list(copy.glob("*.md")))
    assert len(problems) == 1 and problems[0].startswith("hydra:engineer: also declared")


def test_scan_skips_only_record_attempt_payloads(tmp_path):
    src = tmp_path / "m.py"
    src.write_text(
        'cm("pp_harness", "record_attempt", {"agent_type": "ledger"})\n'
        'x = {"agent_type": "emitted"}\n'
        'judge_agent = "cross" if y else "same"\n',
        encoding="utf-8")
    assert sorted(_scan(src)) == ["cross", "emitted", "same"]


# --------------------------------------------------------------------------- #
# driven cursor                                                               #
# --------------------------------------------------------------------------- #

class FakeDispatcher:
    def __init__(self, *, required_cross: bool = True, verdicts=()):
        self.calls: list[tuple[str, dict]] = []
        self._required_cross = required_cross
        self._attempts = 0

    def call_mcp(self, server, tool, args, squad_id=None):
        self.calls.append((tool, dict(args)))
        if tool == "start_stage":
            return {"status": "done", "result": {"stage_id": "stage-1"}}
        if tool == "record_attempt":
            self._attempts += 1
            return {"status": "done",
                    "result": {"attempt_id": f"att-{self._attempts}"}}
        if tool == "gate_eligible_judges":
            return {"status": "done", "result": {
                "required_cross_vendor": self._required_cross,
                "rubric_id": "rfc-2119-normative"}}
        if tool == "get_stage_finalize_readiness":
            return {"status": "done", "result": {"can_pass": True}}
        if tool == "finalize_run":
            return {"status": "done", "result": {
                "effective_status": "complete", "downgraded": False}}
        return {"status": "done", "result": {}}

    def payloads(self, tool: str) -> list[dict]:
        return [a for t, a in self.calls if t == tool]


@pytest.fixture(autouse=True)
def _smoke_passes(monkeypatch):
    monkeypatch.setenv("HYDRA_ATTENDED_SMOKE_MODE", "sync")
    monkeypatch.setattr(host_bridge, "_run_smoke",
                        lambda *a, **k: ("pass", "fake smoke pass"))


def _begin(disp, tmp_path):
    return host_bridge.begin_stage(
        disp, workflow_id="wf-1", run_id="run-1",
        project_path=str(tmp_path), request_text="implement the thing",
        project_root=str(tmp_path))


def _submit(disp, res, **result):
    return host_bridge.submit_host_result(
        disp, cursor_file=res["cursor_path"],
        call_key=res["host_action"]["call_key"], result=result)


@pytest.mark.parametrize("required_cross,judge", [
    (True, "hydra:judge-cross-vendor"),
    (False, "hydra:judge-same-vendor"),
])
def test_cursor_emits_qualified_types(tmp_path, required_cross, judge):
    disp = FakeDispatcher(required_cross=required_cross)
    res = _begin(disp, tmp_path)
    assert res["host_action"]["call_key"] == "generate-0"
    assert res["host_action"]["agent_type"] == "hydra:engineer"
    assert "`hydra:engineer`" in res["host_action"]["instructions"]

    res = _submit(disp, res, text="edited foo.py")
    assert res["host_action"]["agent_type"] == judge
    assert f"`{judge}`" in res["host_action"]["instructions"]

    res = _submit(disp, res, outcome="revise", critique_md="fix it",
                  judge_producer="codex" if required_cross
                  else "claude-same-vendor-host")
    assert res["host_action"]["call_key"] == "generate-1"
    assert res["host_action"]["agent_type"] == "hydra:engineer"
    assert "`hydra:engineer`" in res["host_action"]["instructions"]


def test_record_attempt_keeps_the_bare_ledger_value(tmp_path):
    """pp's ledger ``agent_type`` is a sibling contract, not a spawn name."""
    disp = FakeDispatcher()
    res = _begin(disp, tmp_path)
    res = _submit(disp, res, text="edited foo.py")
    res = _submit(disp, res, outcome="revise", critique_md="fix it",
                  judge_producer="codex")
    _submit(disp, res, text="revised foo.py")
    assert [p["agent_type"] for p in disp.payloads("record_attempt")] == [
        "engineer", "engineer"]


@pytest.mark.parametrize("persisted", ["engineer", "hydra:engineer"])
def test_resume_accepts_persisted_pending_action(tmp_path, persisted):
    """A cursor written before the change holds the bare name; reading it
    back and submitting against it must advance exactly as a new one does."""
    disp = FakeDispatcher()
    res = _begin(disp, tmp_path)
    cfile = Path(res["cursor_path"])
    cursor = host_bridge.load_cursor(cfile)
    cursor["pending_action"]["agent_type"] = persisted
    host_bridge.save_cursor(cfile, cursor)

    # A stale submit re-serves the persisted action unchanged (replay).
    replay = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key="generate-9", result={"text": "x"})
    assert replay["host_action"]["agent_type"] == persisted
    assert disp.payloads("record_attempt") == []

    out = host_bridge.submit_host_result(
        disp, cursor_file=cfile, call_key="generate-0",
        result={"text": "edited foo.py"})
    assert out["state"] == "await_judge"
    assert out["host_action"]["agent_type"] == "hydra:judge-cross-vendor"
    assert len(disp.payloads("record_attempt")) == 1


# --------------------------------------------------------------------------- #
# consumers: bare and qualified must get the same verdict                     #
# --------------------------------------------------------------------------- #

PAIRS = [("engineer", "hydra:engineer"),
         ("judge-cross-vendor", "hydra:judge-cross-vendor"),
         ("judge-same-vendor", "hydra:judge-same-vendor")]


def _hook():
    spec = importlib.util.spec_from_file_location("hydra_hook_s3", HOOK_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _ticket(root: Path, agent_type: str, kind: str) -> dict:
    path = dispatch_seam.write_dispatch_ticket(
        root, "wf-1", "run-1",
        {"call_key": "ck-1", "agent_type": agent_type, "prompt": "p"},
        kind=kind, squad_slug="engineering", budget_usd=None,
        budget_remaining_usd=None)
    assert path is not None
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("bare,qualified", PAIRS)
def test_consult_verdict_is_form_independent(tmp_path, bare, qualified):
    assert consult._is_engineer_or_judge(bare)
    assert consult._is_engineer_or_judge(qualified)
    a = consult.open_consult_by_agent_type(tmp_path, bare, "q", "toolu_a")
    b = consult.open_consult_by_agent_type(tmp_path, qualified, "q", "toolu_b")
    assert (a["ok"], a["error"]) == (b["ok"], b["error"]) == (
        False, "ineligible_agent_type")


@pytest.mark.parametrize("bare,qualified", PAIRS)
@pytest.mark.parametrize("ticket_form", [0, 1])
@pytest.mark.parametrize("spawn_form", [0, 1])
def test_ticket_and_stamp_verdict_is_form_independent(
        tmp_path, bare, qualified, ticket_form, spawn_form):
    forms = (bare, qualified)
    kind = "engineer" if bare == "engineer" else "judge"
    ticket = _ticket(tmp_path, forms[ticket_form], kind)
    assert ticket["head"] == forms[ticket_form]
    now = datetime.now(timezone.utc) + timedelta(seconds=1)

    decision, reason, found, live = _hook().resolve_ticket(
        tmp_path, forms[spawn_form], now)
    assert (decision, reason, live) == ("found", None, 1)
    assert found["ticket_id"] == ticket["ticket_id"]

    check = gateway_identity.StampCheck(True, None, {
        "caller": "subagent", "ticket_id": ticket["ticket_id"],
        "agent_type": forms[spawn_form], "agent_id": "a1",
        "child_session": True})
    identity = gateway_identity.resolve_identity(
        check, tmp_path, now, {"engineering"}, set())
    assert (identity.kind, identity.squad_id) == ("verified", "engineering")
