"""W4.2 s2a (Hydra#100): hook-side consult scope enforcement ('scope' mode)."""
from __future__ import annotations

import builtins
import importlib.util
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from hydra_core import consult, consult_scope, head_registry, tool_names
from hydra_core.head_registry import HeadResolution

REPO = Path(__file__).resolve().parents[1]
HOOK_PATH = REPO / "plugins" / "hydra" / "hooks" / "hydra_hook.py"
HOOKS_JSON = REPO / "plugins" / "hydra" / "hooks" / "hooks.json"
ATYPE = "executive-suite:boardroom"
SENTINEL = "sentinel-c0ffee-9d41"


def _load_hook():
    spec = importlib.util.spec_from_file_location("hydra_hook_scope_under_test", HOOK_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


hook = _load_hook()


@pytest.fixture
def heads(monkeypatch):
    hr = HeadResolution(squad="executive", head="boardroom", plugin="executive-suite",
                        agent_name="boardroom", qualified_name=ATYPE,
                        agent_path=None, rule="slug")
    monkeypatch.setattr(head_registry, "resolve_all_heads", lambda packs, **kw: [hr])
    monkeypatch.setattr(head_registry, "resolve_head", lambda squad, head, **kw: hr)


def _cd(root: Path) -> Path:
    return root / ".hydra" / "consults"


def _state(root: Path) -> dict:
    return json.loads((_cd(root) / "state.json").read_text(encoding="utf-8"))


def _put_state(root: Path, st: dict) -> None:
    (_cd(root) / "state.json").write_text(json.dumps(st), encoding="utf-8")


def _open_bound(root: Path, spawn: str = "toolu_1") -> str:
    r = consult.open_consult_by_agent_type(root, ATYPE, "q", spawn)
    assert r["ok"] is True, r
    return r["consult_id"]


def _open_extra(root: Path, bound: bool = True) -> str:
    """A second open consult for the same head (open_consult, not adoption)."""
    r = consult.open_consult(root, "executive", "boardroom", "q2")
    assert r["ok"] is True, r
    cid = r["consult_id"]
    if bound:
        st = _state(root)
        st["entries"][cid]["spawn_id"] = "toolu_x"
        _put_state(root, st)
    return cid


def _edit(root: Path, cid: str, **kw: Any) -> None:
    st = _state(root)
    for k, v in kw.items():
        if v is None:
            st["entries"][cid].pop(k, None)
        else:
            st["entries"][cid][k] = v
    _put_state(root, st)


def _ago(seconds: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


def _stub(monkeypatch, root: Path, calls: list | None = None, fail: bool = False):
    def runner(args, proot, timeout):
        if calls is not None:
            calls.append(list(args))
        if fail or args[0] != "attempt":
            return {"ok": False, "error": "cli_nonzero_exit"}
        cid, tool, cmd, tuid = args[1], None, None, None
        i = 2
        while i < len(args):
            if args[i] == "--tool":
                tool = args[i + 1]
            elif args[i] == "--command":
                cmd = Path(args[i + 1][1:]).read_text(encoding="utf-8")
            elif args[i] == "--tool-use-id":
                tuid = args[i + 1]
            i += 2
        return consult.record_attempt(root, cid, tool, cmd, tuid)

    monkeypatch.setattr(hook, "_run_cli", runner)


def _scope(capsys, root: Path, payload: dict, **env_extra: str):
    env = {"CLAUDE_PROJECT_DIR": str(root), **env_extra}
    capsys.readouterr()
    rc = hook.main(["hydra_hook.py", "scope"], json.dumps(payload), env)
    out = capsys.readouterr().out
    return rc, (json.loads(out) if out else None)


def _decision(out):
    return out["hookSpecificOutput"]["permissionDecision"], \
        out["hookSpecificOutput"]["permissionDecisionReason"]


def _write_payload(**kw: Any) -> dict:
    p = {"hook_event_name": "PreToolUse", "tool_name": "Write", "agent_id": "a1",
         "agent_type": ATYPE, "tool_use_id": "t1",
         "tool_input": {"file_path": "x.txt", "content": "c"}}
    p.update(kw)
    return p


def _close(root: Path, cid: str) -> dict:
    return consult.close_consult(root, cid, "ans", cost_usd=0.0)


def _assert_write_escalated(root: Path, cid: str) -> None:
    r = _close(root, cid)
    assert r.get("status") == "escalated", r
    assert "write_attempt" in json.dumps(r.get("escalation")), r


def _ticket(root: Path, agent_type: str) -> None:
    d = root / ".hydra" / "_tickets"
    d.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    (d / "tk1.json").write_text(json.dumps({
        "schema": 1, "mode": "audit", "workflow_id": "wf", "run_id": "r",
        "call_key": "ck", "ticket_id": "tk1", "agent_type": agent_type,
        "prompt_sha256": "0" * 64, "created_at": now.isoformat(),
        "expires_at": (now + timedelta(hours=1)).isoformat()}), encoding="utf-8")


# ----------------------------- acceptance + negative -----------------------------

def _acceptance_1(tmp_path, capsys, monkeypatch):
    cid = _open_bound(tmp_path)
    _stub(monkeypatch, tmp_path)
    rc, out = _scope(capsys, tmp_path, _write_payload())
    assert rc == 0 and out is not None
    assert _decision(out)[0] == "deny"
    _assert_write_escalated(tmp_path, cid)


def test_acceptance_write_denied_and_close_escalated(heads, tmp_path, capsys, monkeypatch):
    _acceptance_1(tmp_path, capsys, monkeypatch)


def test_negative_check_disabled_deny_fails_acceptance(heads, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(hook, "_handle_scope", lambda payload, environ: 0)
    try:
        _acceptance_1(tmp_path, capsys, monkeypatch)
        failed = False
    except AssertionError:
        failed = True
    assert failed


def test_durable_attempt_when_cli_fails(heads, tmp_path, capsys, monkeypatch):
    cid = _open_bound(tmp_path)
    _stub(monkeypatch, tmp_path, fail=True)
    rc, out = _scope(capsys, tmp_path, _write_payload())
    assert _decision(out)[0] == "deny"
    f = _cd(tmp_path) / cid / "hook_attempts.jsonl"
    lines = f.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert set(json.loads(lines[0])) == {"tool", "tool_use_id", "ts"}
    _assert_write_escalated(tmp_path, cid)


def test_bound_past_ttl_still_enforced(heads, tmp_path, capsys, monkeypatch):
    cid = _open_bound(tmp_path)
    _edit(tmp_path, cid, opened_at=_ago(3600))
    _stub(monkeypatch, tmp_path)
    rc, out = _scope(capsys, tmp_path, _write_payload(), HYDRA_CONSULT_TTL_S="1")
    assert _decision(out)[0] == "deny"
    _assert_write_escalated(tmp_path, cid)


@pytest.mark.parametrize("drop", [False, True])
def test_unbound_past_ttl_or_no_opened_at_ignored(heads, tmp_path, capsys, monkeypatch, drop):
    r = consult.open_consult(tmp_path, "executive", "boardroom", "q")
    cid = r["consult_id"]
    _edit(tmp_path, cid, opened_at=None if drop else _ago(3600))
    calls: list = []
    _stub(monkeypatch, tmp_path, calls)
    rc, out = _scope(capsys, tmp_path, _write_payload(), HYDRA_CONSULT_TTL_S="1")
    assert rc == 0 and out is None
    assert calls == []
    assert not (_cd(tmp_path) / cid / "hook_attempts.jsonl").exists()
    assert _state(tmp_path)["entries"][cid].get("attempts") in (None, [])


# --------------------------------- identity ---------------------------------

@pytest.mark.parametrize("t", [ATYPE, "hydra:" + ATYPE, "boardroom", "other:boardroom"])
def test_identity_variants_match_and_deny(heads, tmp_path, capsys, monkeypatch, t):
    _open_bound(tmp_path)
    _stub(monkeypatch, tmp_path)
    _, out = _scope(capsys, tmp_path, _write_payload(agent_type=t))
    assert _decision(out) == ("deny", _decision(out)[1])
    assert "consult_write_attempt" in _decision(out)[1]


def test_identity_missing_one_consult_denies(heads, tmp_path, capsys, monkeypatch):
    _open_bound(tmp_path)
    _stub(monkeypatch, tmp_path)
    p = _write_payload()
    del p["agent_type"]
    _, out = _scope(capsys, tmp_path, p)
    assert "consult_identity_missing" in _decision(out)[1]


def test_identity_missing_unsafe_type_denies(heads, tmp_path, capsys, monkeypatch):
    _open_bound(tmp_path)
    _stub(monkeypatch, tmp_path)
    _, out = _scope(capsys, tmp_path, _write_payload(agent_type="bad type!"))
    assert "consult_identity_missing" in _decision(out)[1]


def test_identity_missing_no_consult_no_output(tmp_path, capsys):
    p = _write_payload()
    del p["agent_type"]
    rc, out = _scope(capsys, tmp_path, p)
    assert rc == 0 and out is None


def test_unmatched_type_no_effect(heads, tmp_path, capsys, monkeypatch):
    _open_bound(tmp_path)
    calls: list = []
    _stub(monkeypatch, tmp_path, calls)
    rc, out = _scope(capsys, tmp_path, _write_payload(agent_type="general-purpose"))
    assert rc == 0 and out is None and calls == []


def test_identity_missing_single_attribution_escalates(heads, tmp_path, capsys, monkeypatch):
    cid = _open_bound(tmp_path)
    _stub(monkeypatch, tmp_path)
    p = _write_payload()
    del p["agent_type"]
    _scope(capsys, tmp_path, p)
    _assert_write_escalated(tmp_path, cid)


def test_identity_missing_several_attribution_escalates_each(heads, tmp_path, capsys, monkeypatch):
    a = _open_bound(tmp_path)
    b = _open_extra(tmp_path)
    _stub(monkeypatch, tmp_path)
    p = _write_payload()
    del p["agent_type"]
    _scope(capsys, tmp_path, p)
    _assert_write_escalated(tmp_path, a)
    _assert_write_escalated(tmp_path, b)


def test_identity_missing_attribution_falls_back_to_jsonl(heads, tmp_path, capsys, monkeypatch):
    cid = _open_bound(tmp_path)
    _stub(monkeypatch, tmp_path, fail=True)
    p = _write_payload()
    del p["agent_type"]
    _scope(capsys, tmp_path, p)
    assert (_cd(tmp_path) / cid / "hook_attempts.jsonl").exists()
    _assert_write_escalated(tmp_path, cid)


def test_ambiguous_two_consults_attributes_both(heads, tmp_path, capsys, monkeypatch):
    a = _open_bound(tmp_path)
    b = _open_extra(tmp_path)
    _stub(monkeypatch, tmp_path)
    _, out = _scope(capsys, tmp_path, _write_payload())
    assert _decision(out) == ("deny", "hydra consult scope: consult_ambiguous")
    _assert_write_escalated(tmp_path, a)
    _assert_write_escalated(tmp_path, b)


def test_ambiguous_consult_plus_live_ticket(heads, tmp_path, capsys, monkeypatch):
    cid = _open_bound(tmp_path)
    _ticket(tmp_path, ATYPE)
    _stub(monkeypatch, tmp_path)
    _, out = _scope(capsys, tmp_path, _write_payload())
    assert "consult_ambiguous" in _decision(out)[1]
    _assert_write_escalated(tmp_path, cid)


def test_readonly_tools_pass_and_record_nothing(heads, tmp_path, capsys, monkeypatch):
    cid = _open_bound(tmp_path)
    calls: list = []
    _stub(monkeypatch, tmp_path, calls)
    for tool in ("Read", "Grep"):
        rc, out = _scope(capsys, tmp_path, _write_payload(tool_name=tool))
        assert rc == 0 and out is None
    assert calls == []
    assert _state(tmp_path)["entries"][cid].get("attempts") in (None, [])


def test_other_tools_denied(heads, tmp_path, capsys, monkeypatch):
    _open_bound(tmp_path)
    _stub(monkeypatch, tmp_path)
    for i, tool in enumerate(["Edit", "MultiEdit", "NotebookEdit", "Bash",
                              "PowerShell", "Agent", "FooTool"]):
        _, out = _scope(capsys, tmp_path, _write_payload(tool_name=tool, tool_use_id=f"u{i}"))
        assert _decision(out)[0] == "deny", tool


def test_internal_error_denies(heads, tmp_path, capsys, monkeypatch):
    _open_bound(tmp_path)
    monkeypatch.setattr(hook, "_consult_enforced",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    _, out = _scope(capsys, tmp_path, _write_payload())
    assert "consult_scope_internal_error" in _decision(out)[1]


# ------------------------------ main session / runner ------------------------------

def test_no_agent_id_returns_zero_without_file_io(tmp_path, capsys, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("file I/O in main-session scope call")

    monkeypatch.setattr(builtins, "open", boom)
    monkeypatch.setattr(Path, "open", boom)
    monkeypatch.setattr(os, "makedirs", boom)
    rc = hook.main(["hydra_hook.py", "scope"],
                   json.dumps({"tool_name": "Write"}),
                   {"CLAUDE_PROJECT_DIR": str(tmp_path), "HYDRA_HOOK_RECORD_SHAPES": "1"})
    monkeypatch.undo()
    assert rc == 0
    assert capsys.readouterr().out == ""
    assert not (tmp_path / ".hydra").exists()


def test_runner_boundary_subprocess_main_session(tmp_path):
    cfg = json.loads(HOOKS_JSON.read_text(encoding="utf-8"))
    entry = next(h for g in cfg["hooks"]["PreToolUse"] for h in g["hooks"]
                 if h["command"].rstrip().endswith("hydra_hook.py\" scope"))
    plugin_root = (REPO / "plugins" / "hydra").as_posix()
    cmd = entry["command"].replace("${CLAUDE_PLUGIN_ROOT}", plugin_root)
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Write",
               "tool_input": {"file_path": "x.txt", "content": "c"}}
    env = {**os.environ, "CLAUDE_PROJECT_DIR": str(tmp_path)}
    proc = subprocess.run(cmd, shell=True, input=json.dumps(payload), text=True,
                          capture_output=True, timeout=entry["timeout"], env=env)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == ""


def test_hooks_json_scope_entry():
    cfg = json.loads(HOOKS_JSON.read_text(encoding="utf-8"))
    found = []
    stamp = []
    for g in cfg["hooks"]["PreToolUse"]:
        for h in g["hooks"]:
            if "hydra_hook.py" in h["command"] and h["command"].rstrip().endswith(" scope"):
                found.append((g, h))
            elif "hydra_hook.py" in h["command"] and g.get("matcher") == "^" + tool_names.GATEWAY_PREFIX_FRAGMENT + ".+$":
                stamp.append((g, h))
    assert len(found) == 1 and stamp
    g, h = found[0]
    assert h["timeout"] >= 30 and h["onFailure"] == "block"
    assert g["matcher"] == ".*"
    assert g is not stamp[0][0]


# ------------------------------ hydra root / CLI ------------------------------

def _fake_root(p: Path) -> Path:
    (p / "hydra_core").mkdir(parents=True)
    (p / "hydra_core" / "__init__.py").write_text("", encoding="utf-8")
    return p


def test_resolve_hydra_root_priority(tmp_path, monkeypatch):
    a, b, c = (tmp_path / n for n in "abc")
    _fake_root(a)
    _fake_root(b)
    _fake_root(c)
    fake_file = c / "plugins" / "hydra" / "hooks" / "hydra_hook.py"
    monkeypatch.setattr(hook, "__file__", str(fake_file))
    env = {"HYDRA_REPO": str(a), "CLAUDE_PROJECT_DIR": str(b)}
    assert hook._resolve_hydra_root(env) == a
    assert hook._resolve_hydra_root({"CLAUDE_PROJECT_DIR": str(b)}) == b
    assert hook._resolve_hydra_root({}) == c
    # a non-qualifying earlier candidate is skipped
    assert hook._resolve_hydra_root({"HYDRA_REPO": str(tmp_path / "nope"),
                                     "CLAUDE_PROJECT_DIR": str(b)}) == b
    monkeypatch.setattr(hook, "__file__", str(tmp_path / "x" / "y" / "z" / "w" / "h.py"))
    assert hook._resolve_hydra_root({"HYDRA_REPO": str(tmp_path / "nope")}) is None


def test_no_hydra_root_means_unavailable_no_spawn_and_durable(heads, tmp_path, capsys, monkeypatch):
    cid = _open_bound(tmp_path)
    monkeypatch.setattr(hook, "__file__", str(tmp_path / "x" / "y" / "z" / "w" / "h.py"))
    monkeypatch.setenv("HYDRA_REPO", str(tmp_path / "nope"))
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path))

    def boom(*a, **k):
        raise AssertionError("spawned")

    monkeypatch.setattr(hook.subprocess, "run", boom)
    assert hook._run_cli(["list"], tmp_path, 5) == {
        "ok": False, "error": "hydra_core_unavailable"}
    _, out = _scope(capsys, tmp_path, _write_payload())
    assert _decision(out)[0] == "deny"
    assert len((_cd(tmp_path) / cid / "hook_attempts.jsonl").read_text().splitlines()) == 1
    _assert_write_escalated(tmp_path, cid)


def test_real_cli_records_attempt_with_command_off_argv(heads, tmp_path, capsys, monkeypatch):
    cid = _open_bound(tmp_path)
    seen: list = []
    real_run = subprocess.run

    def spy(cmd, **kw):
        seen.append(list(cmd))
        return real_run(cmd, **kw)

    monkeypatch.setattr(hook.subprocess, "run", spy)
    _, out = _scope(capsys, tmp_path, _write_payload(
        tool_name="Bash", tool_input={"command": f"echo {SENTINEL} > f"}))
    assert _decision(out)[0] == "deny"
    assert seen and all(SENTINEL not in part for part in seen[0])
    att = _state(tmp_path)["entries"][cid]["attempts"]
    assert att and att[0]["tool"] == "Bash" and SENTINEL in att[0]["command"]
    assert not (_cd(tmp_path) / cid / "hook_attempts.jsonl").exists()
    _assert_write_escalated(tmp_path, cid)


def test_run_cli_failure_modes(tmp_path, monkeypatch):
    class P:
        def __init__(self, rc, out):
            self.returncode, self.stdout = rc, out

    monkeypatch.setattr(hook, "_resolve_hydra_root", lambda env: REPO)
    for res, reason in [(P(1, "{}"), "cli_nonzero_exit"), (P(0, "nope"), "cli_bad_json"),
                        (P(0, "[1]"), "cli_bad_json")]:
        monkeypatch.setattr(hook.subprocess, "run", lambda *a, _r=res, **k: _r)
        assert hook._run_cli(["list"], tmp_path, 5) == {"ok": False, "error": reason}

    def to(*a, **k):
        raise subprocess.TimeoutExpired("c", 1)

    monkeypatch.setattr(hook.subprocess, "run", to)
    assert hook._run_cli(["list"], tmp_path, 5)["error"] == "cli_timeout"

    def oe(*a, **k):
        raise OSError("x")

    monkeypatch.setattr(hook.subprocess, "run", oe)
    assert hook._run_cli(["list"], tmp_path, 5)["error"] == "cli_oserror"


def test_fallback_append_rejects_bad_cid_and_escape(tmp_path):
    with pytest.raises(ValueError):
        hook._append_hook_attempt(tmp_path, "../../etc", "Write", None)
    with pytest.raises(ValueError):
        hook._append_hook_attempt(tmp_path, "ABCDEF12-0000-0000-0000-000000000000", "Write", None)


# ------------------------------ shapes / no-leak ------------------------------

def test_shape_recording_scope(heads, tmp_path, capsys, monkeypatch):
    _open_bound(tmp_path)
    _stub(monkeypatch, tmp_path)
    _scope(capsys, tmp_path, _write_payload(tool_name="Read"), HYDRA_HOOK_RECORD_SHAPES="1")
    lines = (tmp_path / ".hydra" / "hydra_hook.shapes.jsonl").read_text().splitlines()
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec["event"] == "scope"

    def no_str_values(v):
        if isinstance(v, dict):
            return all(no_str_values(x) for x in v.values())
        return v in ("str", "int", "float", "bool", "NoneType")

    assert no_str_values(rec["shape"])
    assert ATYPE not in lines[0]


def test_no_leak_into_audit_or_hook_attempts(heads, tmp_path, capsys, monkeypatch):
    cid = _open_bound(tmp_path)
    _stub(monkeypatch, tmp_path, fail=True)
    _, out = _scope(capsys, tmp_path, _write_payload(
        tool_name="Bash", tool_input={"command": f"rm -rf {SENTINEL}"}))
    assert _decision(out)[0] == "deny"
    audit = (tmp_path / ".hydra" / "hydra_hook.audit.jsonl").read_text(encoding="utf-8")
    att = (_cd(tmp_path) / cid / "hook_attempts.jsonl").read_text(encoding="utf-8")
    assert SENTINEL not in audit and SENTINEL not in att
    for line in audit.splitlines():
        assert set(json.loads(line)) == {"consult_id", "tool_use_id", "agent_type",
                                         "decision", "reason", "trigger"}


# ---------------------------------- parity ----------------------------------

def test_constants_parity():
    assert hook.CONSULT_STATE_VERSION == consult.STATE_VERSION
    assert hook.CONSULT_TTL_DEFAULT_S == consult.CONSULT_TTL_DEFAULT_S
    assert hook.CONSULT_TTL_ENV == "HYDRA_CONSULT_TTL_S"
    import inspect
    assert hook.CONSULT_TTL_ENV in inspect.getsource(consult._ttl_s)
    assert (Path("root").joinpath(*hook.CONSULT_STATE_PARTS)
            == Path("root") / ".hydra" / "consults" / consult._STATE_FILE)


def test_enforced_parity_table(monkeypatch):
    now = datetime.now(timezone.utc)
    table = {
        "bound_fresh": {"status": "open", "spawn_id": "s", "opened_at": _ago(0)},
        "bound_stale": {"status": "open", "spawn_id": "s", "opened_at": _ago(99999)},
        "bound_no_opened": {"status": "open", "spawn_id": "s"},
        "unbound_fresh": {"status": "open", "opened_at": _ago(0)},
        "unbound_expired": {"status": "open", "opened_at": _ago(99999)},
        "unbound_no_opened": {"status": "open"},
        "closed": {"status": "closed", "spawn_id": "s", "opened_at": _ago(0)},
    }
    for ttl in ("1800", "1", "bogus"):
        monkeypatch.setenv("HYDRA_CONSULT_TTL_S", ttl)
        for name, e in table.items():
            engine = e["status"] == "open" and not consult._is_expired(e)
            assert hook._consult_enforced(e, now) is engine, (name, ttl)
    assert hook._consult_enforced(table["bound_stale"], now) is True
    assert hook._consult_enforced(table["unbound_expired"], now) is False


def test_readonly_names_parity():
    names = hook.READONLY_TOOL_NAMES
    for n in names:
        server, tool, _ = consult_scope.normalize_tool_ref(n)
        assert consult_scope.classify_tool(server, tool).readonly, n
    assert consult_scope.PINNED_READONLY_BUILTINS <= names
    for n in ("Write", "Edit", "MultiEdit", "NotebookEdit", "Bash", "PowerShell",
              "Agent", "FooTool"):
        assert n not in names
    assert {tuple(p) for p in hook._CURATED_READONLY_MCP_PAIRS} == set(
        consult_scope.CURATED_READONLY_MCP)
    visible = {n for s, t in consult_scope.CURATED_READONLY_MCP
               for n in hook._cc_visible(s, t)}
    assert names == set(consult_scope.PINNED_READONLY_BUILTINS) | visible


def test_hook_still_imports_no_hydra_core():
    text = HOOK_PATH.read_text(encoding="utf-8")
    assert "import hydra_core" not in text and "from hydra_core" not in text
    assert sys.executable


# ------------------------- s2a retry: deadline / state / tempfile -------------------------

def test_attribution_deadline_skips_cli_and_falls_back(heads, tmp_path, capsys, monkeypatch):
    a = _open_bound(tmp_path)
    b = _open_extra(tmp_path)
    clock = [1000.0]
    monkeypatch.setattr(hook, "_monotonic", lambda: clock[0])
    calls: list = []

    def stalled(args, proot, timeout):
        calls.append(timeout)
        clock[0] += timeout  # a stalled CLI consumes its whole timeout
        return {"ok": False, "error": "cli_timeout"}

    monkeypatch.setattr(hook, "_run_cli", stalled)
    _, out = _scope(capsys, tmp_path, _write_payload(), HYDRA_HOOK_ATTRIB_BUDGET_S="20")
    assert out is not None and _decision(out)[0] == "deny"
    assert len(calls) == 1 and calls[0] <= 20  # second target skipped the CLI
    assert clock[0] - 1000.0 <= 20
    for cid in (a, b):
        lines = (_cd(tmp_path) / cid / "hook_attempts.jsonl").read_text().splitlines()
        assert len(lines) == 1
    _assert_write_escalated(tmp_path, a)
    _assert_write_escalated(tmp_path, b)


def _mutate_state(root: Path, fn) -> None:
    st = _state(root)
    fn(st)
    _put_state(root, st)


@pytest.mark.parametrize("kind", ["no_cid", "non_dict", "bad_cid", "bad_type"])
def test_malformed_state_denies(heads, tmp_path, capsys, monkeypatch, kind):
    cid = _open_bound(tmp_path)
    calls: list = []
    _stub(monkeypatch, tmp_path, calls)

    def fn(st):
        if kind == "no_cid":
            st["entries"][cid].pop("consult_id")
        elif kind == "non_dict":
            st["entries"]["junk"] = "x"
        elif kind == "bad_cid":
            st["entries"][cid]["consult_id"] = "../../evil"
        else:
            st["entries"][cid]["agent_type"] = 5

    _mutate_state(tmp_path, fn)
    rc, out = _scope(capsys, tmp_path, _write_payload(agent_type="unrelated"))
    assert rc == 0 and _decision(out) == (
        "deny", "hydra consult scope: consult_state_unreadable")
    assert calls == []


def test_missing_state_still_allows(tmp_path, capsys):
    rc, out = _scope(capsys, tmp_path, _write_payload())
    assert rc == 0 and out is None


def test_tempfile_failure_falls_back_for_all_targets(heads, tmp_path, capsys, monkeypatch):
    a = _open_bound(tmp_path)
    b = _open_extra(tmp_path)

    def boom(*a, **k):
        raise OSError("no temp")

    monkeypatch.setattr(hook.tempfile, "mkdtemp", boom)
    _stub(monkeypatch, tmp_path)
    _, out = _scope(capsys, tmp_path, _write_payload(
        tool_name="Bash", tool_input={"command": "echo hi > f"}))
    assert _decision(out)[0] == "deny"
    for cid in (a, b):
        assert len((_cd(tmp_path) / cid / "hook_attempts.jsonl").read_text().splitlines()) == 1
    # fallback lines carry no command text, so the engine sees a bare Bash
    # (unscoped) -- the close must still escalate for both targets.
    assert _close(tmp_path, a).get("status") == "escalated"
    assert _close(tmp_path, b).get("status") == "escalated"


# ------------------------- s2a finish: deadline recheck / clamp / full validation -------------------------

def _keys_exact(path: Path) -> None:
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1, lines
    assert set(json.loads(lines[0])) == {"tool", "tool_use_id", "ts"}


def _prep_consumed(heads, tmp_path, capsys, monkeypatch, left: float) -> tuple:
    """Bash payload; the temp-dir creation advances the injected clock so that
    `left` seconds remain of the 20s budget once preparation is done."""
    cid = _open_bound(tmp_path)
    clock = [1000.0]
    monkeypatch.setattr(hook, "_monotonic", lambda: clock[0])
    real_mkdtemp = hook.tempfile.mkdtemp
    made: list = []

    def mk(*a, **k):
        d = real_mkdtemp(*a, **k)
        made.append(d)
        clock[0] += 20.0 - left
        return d

    monkeypatch.setattr(hook.tempfile, "mkdtemp", mk)
    calls: list = []

    def runner(args, proot, timeout):
        calls.append(timeout)
        return {"ok": False, "error": "cli_nonzero_exit"}

    monkeypatch.setattr(hook, "_run_cli", runner)
    _, out = _scope(capsys, tmp_path, _write_payload(
        tool_name="Bash", tool_input={"command": "echo hi"}),
        HYDRA_HOOK_ATTRIB_BUDGET_S="20")
    return cid, out, calls, made


@pytest.mark.parametrize("left", [0.4, 0.5])
def test_preparation_consumed_deadline_skips_launch(heads, tmp_path, capsys, monkeypatch, left):
    cid, out, calls, made = _prep_consumed(heads, tmp_path, capsys, monkeypatch, left)
    assert _decision(out)[0] == "deny"
    assert calls == []
    assert len(made) == 1 and not os.path.exists(made[0])
    _keys_exact(_cd(tmp_path) / cid / "hook_attempts.jsonl")


def test_preparation_with_time_left_launches_once_within_remaining(heads, tmp_path, capsys, monkeypatch):
    cid, out, calls, made = _prep_consumed(heads, tmp_path, capsys, monkeypatch, 0.6)
    assert _decision(out)[0] == "deny"
    assert len(calls) == 1 and calls[0] <= 0.6 + 1e-6
    assert not os.path.exists(made[0])


def test_removal_check_prelaunch_recompute(heads, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(hook, "_remaining_before_launch", lambda deadline, fallback: fallback)
    try:
        test_preparation_consumed_deadline_skips_launch(
            heads, tmp_path, capsys, monkeypatch, 0.4)
        failed = False
    except AssertionError:
        failed = True
    assert failed


@pytest.mark.parametrize("val", ["100", "20.5", "20"])
def test_budget_clamped_to_max(heads, tmp_path, capsys, monkeypatch, val):
    assert hook._attrib_budget({hook.ATTRIB_BUDGET_ENV: val}) == 20.0
    _open_bound(tmp_path)
    calls: list = []

    def runner(args, proot, timeout):
        calls.append(timeout)
        return {"ok": True}

    monkeypatch.setattr(hook, "_run_cli", runner)
    _scope(capsys, tmp_path, _write_payload(), HYDRA_HOOK_ATTRIB_BUDGET_S=val,
           HYDRA_HOOK_CLI_TIMEOUT_S="500")
    assert len(calls) == 1 and calls[0] <= 20.0


@pytest.mark.parametrize("val", ["abc", "0", "-5", "nan"])
def test_budget_invalid_falls_back_to_default(val):
    b = hook._attrib_budget({hook.ATTRIB_BUDGET_ENV: val})
    assert b == hook.ATTRIB_BUDGET_DEFAULT_S <= 20.0


def test_budget_max_below_hooks_json_timeout():
    cfg = json.loads(HOOKS_JSON.read_text(encoding="utf-8"))
    entries = [h for grp in cfg["hooks"]["PreToolUse"] for h in grp["hooks"]
               if "scope" in h["command"]]
    assert len(entries) == 1
    assert hook.ATTRIB_BUDGET_MAX_S == 20.0 < entries[0]["timeout"]


def _invalid_state_deny(tmp_path, capsys, monkeypatch, fn, **payload):
    cid = _open_bound(tmp_path)
    calls: list = []
    _stub(monkeypatch, tmp_path, calls)
    _mutate_state(tmp_path, lambda st: fn(st, cid))
    rc, out = _scope(capsys, tmp_path, _write_payload(**payload))
    assert rc == 0 and out is not None
    assert _decision(out) == ("deny", "hydra consult scope: consult_state_unreadable")
    assert calls == []


_MISSING = object()


@pytest.mark.parametrize("bad", [_MISSING, "expired", "bogus", 123, None,
                                  [], ["open"], {}, {"a": 1}])
@pytest.mark.parametrize("other", [False, True])
def test_every_record_status_validated(heads, tmp_path, capsys, monkeypatch, bad, other):
    def fn(st, cid):
        if other:  # invalid record is NOT the one matching the payload
            st["entries"]["zzz"] = {"consult_id": "33333333-3333-4333-8333-333333333333", "agent_type": "other:thing",
                                    "status": "closed"}
            tgt = st["entries"]["zzz"]
        else:
            tgt = st["entries"][cid]
        if bad is _MISSING:
            tgt.pop("status", None)
        else:
            tgt["status"] = bad

    _invalid_state_deny(tmp_path, capsys, monkeypatch, fn)


@pytest.mark.parametrize("kind", ["list", "cid_int", "cid_bad", "closed_type_int"])
def test_other_schema_violations_deny(heads, tmp_path, capsys, monkeypatch, kind):
    def fn(st, cid):
        if kind == "list":
            st["entries"]["junk"] = []
        elif kind == "cid_int":
            st["entries"][cid]["consult_id"] = 7
        elif kind == "cid_bad":
            st["entries"][cid]["consult_id"] = "../x"
        else:
            st["entries"]["zzz"] = {"consult_id": "33333333-3333-4333-8333-333333333333", "status": "closed",
                                    "agent_type": 5}

    _invalid_state_deny(tmp_path, capsys, monkeypatch, fn)


def test_valid_closed_and_escalated_not_enforced(heads, tmp_path, capsys, monkeypatch):
    st = {"version": hook.CONSULT_STATE_VERSION, "entries": {
        "11111111-1111-4111-8111-111111111111": {"consult_id": "11111111-1111-4111-8111-111111111111", "status": "closed", "agent_type": ATYPE},
        "22222222-2222-4222-8222-222222222222": {"consult_id": "22222222-2222-4222-8222-222222222222", "status": "escalated", "agent_type": ATYPE}}}
    (_cd(tmp_path)).mkdir(parents=True)
    _put_state(tmp_path, st)
    rc, out = _scope(capsys, tmp_path, _write_payload())
    assert rc == 0 and out is None


def test_closed_record_beside_open_other_type_no_overdeny(heads, tmp_path, capsys, monkeypatch):
    _open_bound(tmp_path)
    _mutate_state(tmp_path, lambda st: st["entries"].update({
        "11111111-1111-4111-8111-111111111111": {"consult_id": "11111111-1111-4111-8111-111111111111", "status": "closed", "agent_type": "other:thing"}}))
    _stub(monkeypatch, tmp_path)
    rc, out = _scope(capsys, tmp_path, _write_payload(agent_type="other:thing"))
    assert rc == 0 and out is None


def test_no_agent_id_corrupt_state_no_output(tmp_path, capsys):
    (_cd(tmp_path)).mkdir(parents=True)
    (_cd(tmp_path) / "state.json").write_text("{not json", encoding="utf-8")
    env = {"CLAUDE_PROJECT_DIR": str(tmp_path)}
    capsys.readouterr()
    rc = hook.main(["hydra_hook.py", "scope"], json.dumps(
        {"tool_name": "Write", "tool_input": {"file_path": "x"}}), env)
    assert rc == 0 and capsys.readouterr().out == ""


def test_status_parity_with_engine(heads, tmp_path):
    assert hook.CONSULT_STORED_STATUSES == {"open", "escalated", "closed"}
    a = _open_bound(tmp_path, "toolu_a")
    b = _open_extra(tmp_path)
    c = _open_extra(tmp_path)
    assert consult.close_consult(tmp_path, b, "ans", cost_usd=0.0)["status"] == "closed"
    assert consult.record_attempt(tmp_path, c, "Write", None, "tw")["ok"] is True
    assert _close(tmp_path, c)["status"] == "escalated"
    ents = _state(tmp_path)["entries"]
    got = {ents[a]["status"], ents[b]["status"], ents[c]["status"]}
    assert got == {"open", "closed", "escalated"}
    assert got <= hook.CONSULT_STORED_STATUSES
    assert hook._validate_consult_state(ents) is True


@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
@pytest.mark.parametrize("target", ["mkdtemp", "write"])
def test_command_file_failure_matrix(heads, tmp_path, capsys, monkeypatch, tool, target):
    cid = _open_bound(tmp_path)
    calls: list = []
    _stub(monkeypatch, tmp_path, calls)
    real = hook.tempfile.mkdtemp
    if target == "mkdtemp":
        def boom(*a, **k):
            raise OSError("no temp")
        monkeypatch.setattr(hook.tempfile, "mkdtemp", boom)
    else:
        def blocked(*a, **k):  # command.txt is a directory -> write raises OSError
            d = real(*a, **k)
            os.mkdir(os.path.join(d, "command.txt"))
            return d
        monkeypatch.setattr(hook.tempfile, "mkdtemp", blocked)
    cmd = "echo " + SENTINEL
    _, out = _scope(capsys, tmp_path, _write_payload(
        tool_name=tool, tool_input={"command": cmd}))
    assert _decision(out)[0] == "deny"
    assert calls == []
    path = _cd(tmp_path) / cid / "hook_attempts.jsonl"
    _keys_exact(path)
    assert SENTINEL not in path.read_text(encoding="utf-8")
    # The command-less fallback line is an unscoped built-in to the engine, so
    # the engine's recorded trigger is second_squad_or_unscoped_tool.
    r = _close(tmp_path, cid)
    assert r.get("status") == "escalated", r
    assert "second_squad_or_unscoped_tool" in json.dumps(r.get("escalation")), r
