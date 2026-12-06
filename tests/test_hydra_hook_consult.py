"""W4.2 s2b (Hydra#100): consult open at Agent PreToolUse, close at PostToolUse."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
from typing import Any

import pytest

from hydra_core import consult, head_registry, native_packs
from hydra_core.head_registry import HeadResolution

REPO = Path(__file__).resolve().parents[1]
HOOK_PATH = REPO / "plugins" / "hydra" / "hooks" / "hydra_hook.py"
HOOKS_JSON = REPO / "plugins" / "hydra" / "hooks" / "hooks.json"
ATYPE = "executive-suite:boardroom"
SENT_P, SENT_A, SENT_C, SENT_G = ("sentP-4f2a", "sentA-91bc", "sentC-77de", "sentG-03aa")


def _load_hook():
    spec = importlib.util.spec_from_file_location("hydra_hook_consult_under_test", HOOK_PATH)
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


def _state(root: Path) -> dict:
    p = root / ".hydra" / "consults" / "state.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {"entries": {}}


def _audit_text(root: Path) -> str:
    p = root / ".hydra" / "hydra_hook.audit.jsonl"
    return p.read_text(encoding="utf-8") if p.exists() else ""


def _flag(args: list[str], name: str) -> str | None:
    return args[args.index(name) + 1] if name in args else None


def _file(arg: str) -> str:
    return Path(arg[1:]).read_text(encoding="utf-8")


def _forwarding_runner(monkeypatch, root: Path, calls: list):
    """Stub _run_cli: forward open/close/attempt in-process to the real consult functions."""
    def runner(args, proot, timeout=None):
        calls.append(list(args))
        if args[0] == "open":
            return consult.open_consult_by_agent_type(
                root, _flag(args, "--agent-type"), _file(_flag(args, "--question")),
                _flag(args, "--spawn-id"))
        if args[0] == "close":
            kw: dict[str, Any] = {}
            if "--model" in args:
                kw = dict(model=_flag(args, "--model"),
                          cache_write_tokens=int(_flag(args, "--cache-write-tokens")),
                          cache_read_tokens=int(_flag(args, "--cache-read-tokens")))
            else:
                kw = dict(usage_missing=True, usage_reason=_flag(args, "--usage-reason"))
            return consult.close_consult(
                root, args[1], _file(_flag(args, "--answer")),
                tokens_in=int(_flag(args, "--tokens-in") or 0),
                tokens_out=int(_flag(args, "--tokens-out") or 0), **kw)
        if args[0] == "attempt":
            cmd = _flag(args, "--command")
            return consult.record_attempt(root, args[1], _flag(args, "--tool"),
                                          None if cmd is None else _file(cmd),
                                          _flag(args, "--tool-use-id"))
        return {"ok": False, "error": "unexpected"}

    monkeypatch.setattr(hook, "_run_cli", runner)


def _canned_runner(monkeypatch, result: Any, calls: list):
    def runner(args, proot, timeout=None):
        calls.append(list(args))
        return result

    monkeypatch.setattr(hook, "_run_cli", runner)


def _run(root: Path, mode: str, payload: dict, capsys) -> tuple[int, dict | None]:
    capsys.readouterr()
    rc = hook.main(["hydra_hook.py", mode], json.dumps(payload),
                   {"CLAUDE_PROJECT_DIR": str(root)})
    out = capsys.readouterr().out
    return rc, (json.loads(out) if out else None)


def _pre_payload(atype: str, tuid: str = "toolu_1", prompt: str = "the question",
                 **extra: Any) -> dict:
    return {"hook_event_name": "PreToolUse", "tool_name": "Agent", "tool_use_id": tuid,
            "tool_input": {"subagent_type": atype, "prompt": prompt,
                           "run_in_background": True, **extra}}


def _post_payload(atype: str, tuid: str = "toolu_1", *, answer: str = "the answer",
                  usage: Any = "default", model: str | None = "claude-sonnet-4-5",
                  status: str = "completed") -> dict:
    resp: dict[str, Any] = {"status": status, "agentId": "a1",
                            "content": [{"type": "text", "text": answer}]}
    if usage == "default":
        usage = {"input_tokens": 100, "output_tokens": 40,
                 "cache_creation_input_tokens": 30, "cache_read_input_tokens": 20}
    if usage is not None:
        resp["usage"] = usage
    if model is not None:
        resp["resolvedModel"] = model
    return {"hook_event_name": "PostToolUse", "tool_name": "Agent", "tool_use_id": tuid,
            "tool_input": {"subagent_type": atype}, "tool_response": resp}


def _decision(out: dict | None) -> tuple[str, str | None]:
    assert out is not None, "expected a permission decision on stdout"
    h = out["hookSpecificOutput"]
    return h["permissionDecision"], h.get("permissionDecisionReason")


OK_OPEN = {"ok": True, "escalate": False, "consult_id": "11111111-2222-3333-4444-555555555555",
           "agent_type": ATYPE, "prompt": "REDACTED PROMPT"}


# ------------------------------- acceptance 2 -------------------------------

BARE = ["engineer", "hydra:engineer", "judge-cross-vendor", "judge-same-vendor", "plan-author"]


def _acceptance_2(tmp_path, capsys, monkeypatch):
    calls: list = []
    _canned_runner(monkeypatch, OK_OPEN, calls)
    for t in BARE:
        rc, out = _run(tmp_path, "pre", _pre_payload(t), capsys)
        assert rc == 0
        d, reason = _decision(out)
        assert d == "deny" and reason is not None and f"ungoverned_spawn:{t}" in reason
    assert calls == []
    assert _state(tmp_path)["entries"] == {}
    assert not (tmp_path / ".hydra" / "consults" / "state.json").exists()


def test_acceptance_2_bare_governed_denied_no_cli(tmp_path, capsys, monkeypatch):
    _acceptance_2(tmp_path, capsys, monkeypatch)


def test_negative_check_disabled_consult_pre_fails_acceptance_2(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(hook, "_consult_pre", lambda *a, **k: 0)
    try:
        _acceptance_2(tmp_path, capsys, monkeypatch)
        failed = False
    except AssertionError:
        failed = True
    assert failed


# ------------------------------- acceptance 3 -------------------------------

def test_acceptance_3_open_allow_then_close(heads, tmp_path, capsys, monkeypatch):
    calls: list = []
    _canned_runner(monkeypatch, dict(OK_OPEN), calls)
    rc, out = _run(tmp_path, "pre", _pre_payload(ATYPE, "toolu_9", extra_key="k"), capsys)
    assert rc == 0
    assert _decision(out)[0] == "allow"
    upd = out["hookSpecificOutput"]["updatedInput"]
    assert upd["prompt"] == "REDACTED PROMPT" and upd["run_in_background"] is False
    assert upd["extra_key"] == "k" and upd["subagent_type"] == ATYPE
    assert len(calls) == 1 and calls[0][0] == "open"
    assert _flag(calls[0], "--spawn-id") == "toolu_9"
    assert _flag(calls[0], "--agent-type") == ATYPE

    # a consult bound to toolu_9 exists in state.json
    cid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    sd = tmp_path / ".hydra" / "consults"
    sd.mkdir(parents=True)
    (sd / "state.json").write_text(json.dumps({"entries": {cid: {
        "consult_id": cid, "status": "open", "spawn_id": "toolu_9",
        "agent_type": ATYPE}}}), encoding="utf-8")
    calls.clear()
    _canned_runner(monkeypatch, {"ok": True, "status": "closed"}, calls)
    rc, out = _run(tmp_path, "post", _post_payload(ATYPE, "toolu_9"), capsys)
    assert rc == 0 and out is None
    assert len(calls) == 1 and calls[0][:2] == ["close", cid]
    assert _flag(calls[0], "--tokens-in") == "150"  # 100 + 30 + 20
    assert _flag(calls[0], "--tokens-out") == "40"
    assert _flag(calls[0], "--cache-write-tokens") == "30"
    assert _flag(calls[0], "--cache-read-tokens") == "20"
    assert _flag(calls[0], "--model") == "claude-sonnet-4-5"
    assert "--tools-used" not in calls[0]


# ------------------------------- lifecycle -------------------------------

def _lifecycle(root: Path, capsys, monkeypatch, *, manual: bool):
    calls: list = []
    _forwarding_runner(monkeypatch, root, calls)
    if manual:
        r = consult.open_consult(root, "executive", "boardroom", "manual q")
        assert r["ok"] is True
        manual_cid = r["consult_id"]
    rc, out = _run(root, "pre", _pre_payload("boardroom", "toolu_L", prompt=f"q {SENT_P}"), capsys)
    assert rc == 0 and _decision(out)[0] == "allow"
    assert out["hookSpecificOutput"]["updatedInput"]["run_in_background"] is False
    entries = _state(root)["entries"]
    assert len(entries) == 1
    (cid, e), = entries.items()
    assert e["spawn_id"] == "toolu_L" and e["squad"] == "executive" and e["head"] == "boardroom"
    if manual:
        assert cid == manual_cid
    rc, out = _run(root, "scope", {
        "hook_event_name": "PreToolUse", "tool_name": "Write", "agent_id": "a1",
        "agent_type": "boardroom", "tool_use_id": "toolu_w",
        "tool_input": {"file_path": "x", "content": "c"}}, capsys)
    assert _decision(out)[0] == "deny"
    rc, out = _run(root, "scope", {
        "hook_event_name": "PreToolUse", "tool_name": "Bash", "agent_id": "a1",
        "agent_type": "boardroom", "tool_use_id": "toolu_b",
        "tool_input": {"command": f"echo {SENT_C}"}}, capsys)
    assert _decision(out)[0] == "deny"
    rc, out = _run(root, "post", _post_payload("boardroom", "toolu_L", answer=SENT_A), capsys)
    assert rc == 0 and out is None
    st = _state(root)
    assert st["entries"][cid]["status"] == "escalated"
    assert st["close_results"][cid]["escalation"]["trigger"] == "write_attempt"
    assert [k for k in st["charged_keys"] if k == f"consult-charge:{cid}"] == [
        f"consult-charge:{cid}"]
    assert len([c for c in calls if c[0] == "open"]) == 1
    assert len([c for c in calls if c[0] == "close"]) == 1
    return cid


@pytest.mark.parametrize("manual", [True, False])
def test_bare_head_lifecycle(heads, tmp_path, capsys, monkeypatch, manual):
    _lifecycle(tmp_path, capsys, monkeypatch, manual=manual)


def test_audit_never_contains_prompt_answer_command_or_goal(heads, tmp_path, capsys, monkeypatch):
    _lifecycle(tmp_path, capsys, monkeypatch, manual=False)
    # also an escalate:true open whose goal carries a sentinel
    _canned_runner(monkeypatch, {"ok": True, "escalate": True, "consult_id": "c",
                                 "escalation": {"goal": f"do {SENT_G}"}}, [])
    _run(tmp_path, "pre", _pre_payload(ATYPE, "toolu_E", prompt=SENT_P), capsys)
    text = _audit_text(tmp_path)
    assert text
    for s in (SENT_P, SENT_A, SENT_C, SENT_G):
        assert s not in text, s
    for line in text.splitlines():
        rec = json.loads(line)
        if rec.get("trigger") in ("pre", "post"):
            assert set(rec) == {"consult_id", "tool_use_id", "agent_type", "decision",
                                "reason", "trigger"}


# ------------------------------- not-a-head / untouched -------------------------------

def test_not_a_head_untouched(tmp_path, capsys, monkeypatch):
    calls: list = []
    _canned_runner(monkeypatch, {"ok": False, "error": "not_a_consult_head"}, calls)
    rc, out = _run(tmp_path, "pre", _pre_payload("my-custom-helper"), capsys)
    assert rc == 0 and out is None
    assert len(calls) == 1
    assert _state(tmp_path)["entries"] == {}


@pytest.mark.parametrize("t", ["general-purpose", "Explore", "Plan", "claude-code-guide",
                               "statusline-setup", "web-fetch", "claude",
                               "other-plugin:helper"])
def test_builtins_and_foreign_plugins_untouched(tmp_path, capsys, monkeypatch, t):
    calls: list = []
    _canned_runner(monkeypatch, OK_OPEN, calls)
    rc, out = _run(tmp_path, "pre", _pre_payload(t), capsys)
    assert rc == 0 and out is None and calls == []


def test_main_session_write_no_output(tmp_path, capsys, monkeypatch):
    calls: list = []
    _canned_runner(monkeypatch, OK_OPEN, calls)
    for mode in ("pre", "scope"):
        rc, out = _run(tmp_path, mode, {"hook_event_name": "PreToolUse", "tool_name": "Write",
                                         "tool_input": {"file_path": "x"}}, capsys)
        assert rc == 0 and out is None
    assert calls == []


# ------------------------------- acceptance 4 -------------------------------

def test_live_ticket_keeps_audit_path(tmp_path, capsys, monkeypatch):
    from datetime import datetime, timedelta, timezone
    d = tmp_path / ".hydra" / "_tickets"
    d.mkdir(parents=True)
    now = datetime.now(timezone.utc)
    (d / "tk1.json").write_text(json.dumps({
        "schema": 1, "mode": "audit", "workflow_id": "wf", "run_id": "r",
        "call_key": "ck", "ticket_id": "tk1", "agent_type": "engineer",
        "prompt_sha256": "0" * 64, "created_at": now.isoformat(),
        "expires_at": (now + timedelta(hours=1)).isoformat()}), encoding="utf-8")
    calls: list = []
    _canned_runner(monkeypatch, OK_OPEN, calls)
    rc, out = _run(tmp_path, "pre", _pre_payload("engineer"), capsys)
    assert rc == 0 and out is None and calls == []
    lines = [json.loads(x) for x in _audit_text(tmp_path).splitlines()]
    assert len(lines) == 1 and lines[0]["event"] == "pre" and lines[0]["decision"] == "found"


# ------------------------------- failures deny -------------------------------

@pytest.mark.parametrize("res", [
    {"ok": False, "error": "cli_timeout"},
    {"ok": False, "error": "cli_nonzero_exit"},
    {"ok": False, "error": "cli_bad_json"},
    {"ok": False, "error": "hydra_core_unavailable"},
])
def test_cli_failures_deny(heads, tmp_path, capsys, monkeypatch, res):
    _canned_runner(monkeypatch, res, [])
    rc, out = _run(tmp_path, "pre", _pre_payload(ATYPE), capsys)
    assert rc == 0
    d, reason = _decision(out)
    assert d == "deny" and res["error"] in reason


def test_real_run_cli_failures_deny(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(hook, "_resolve_hydra_root", lambda environ: None)
    rc, out = _run(tmp_path, "pre", _pre_payload(ATYPE), capsys)
    assert _decision(out)[0] == "deny"


def test_internal_error_denies(tmp_path, capsys, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("boom")
    monkeypatch.setattr(hook, "_run_cli", boom)
    rc, out = _run(tmp_path, "pre", _pre_payload(ATYPE), capsys)
    assert rc == 0 and _decision(out)[0] == "deny"


def test_escalate_denies_with_one_line_goal(tmp_path, capsys, monkeypatch):
    goal = "Escalated consult X:\nline two\n\nline three"
    _canned_runner(monkeypatch, {"ok": True, "escalate": True, "consult_id": "c",
                                 "escalation": {"goal": goal}}, [])
    rc, out = _run(tmp_path, "pre", _pre_payload(ATYPE), capsys)
    d, reason = _decision(out)
    assert d == "deny" and "\n" not in reason and "Escalated consult X: line two line three" in reason


def test_typed_refusals_carry_hints(tmp_path, capsys, monkeypatch):
    _canned_runner(monkeypatch, {
        "ok": False, "error": "agent_type_ambiguous",
        "hint": "pick one with `hydra consult open --squad marketing-ops --head marketing-supervisor`"}, [])
    d, reason = _decision(_run(tmp_path, "pre", _pre_payload("marketbliss:marketing-supervisor"), capsys)[1])
    assert d == "deny" and "--squad" in reason and "marketing-supervisor" in reason
    cid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    _canned_runner(monkeypatch, {
        "ok": False, "error": "stale_bound_consult", "consult_id": cid,
        "hint": f"hydra consult close {cid} --usage-missing --usage-reason abandoned"}, [])
    d, reason = _decision(_run(tmp_path, "pre", _pre_payload(ATYPE), capsys)[1])
    assert d == "deny" and cid in reason and "--usage-reason abandoned" in reason


# ------------------------------- post -------------------------------

def _seed_open(root: Path, spawn: str = "toolu_p",
               cid: str = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee") -> str:
    sd = root / ".hydra" / "consults"
    sd.mkdir(parents=True, exist_ok=True)
    (sd / "state.json").write_text(json.dumps({"entries": {cid: {
        "consult_id": cid, "status": "open", "spawn_id": spawn, "agent_type": ATYPE,
        "opened_at": "2000-01-01T00:00:00+00:00"}}}), encoding="utf-8")
    return cid


def test_post_async_launched_usage_missing(tmp_path, capsys, monkeypatch):
    _seed_open(tmp_path)
    calls: list = []
    _canned_runner(monkeypatch, {"ok": True}, calls)
    _run(tmp_path, "post", _post_payload(ATYPE, "toolu_p", usage=None,
                                         status="async_launched"), capsys)
    assert len(calls) == 1
    assert "--usage-missing" in calls[0]
    assert _flag(calls[0], "--usage-reason") == "async_launched"
    assert "--model" not in calls[0]


def test_post_usage_without_model_passes_empty_model(tmp_path, capsys, monkeypatch):
    _seed_open(tmp_path)
    calls: list = []
    _canned_runner(monkeypatch, {"ok": True}, calls)
    _run(tmp_path, "post", _post_payload(ATYPE, "toolu_p", model=None), capsys)
    assert len(calls) == 1 and _flag(calls[0], "--model") == ""


def test_post_without_matching_spawn_makes_no_call(tmp_path, capsys, monkeypatch):
    _seed_open(tmp_path, spawn="toolu_other")
    calls: list = []
    _canned_runner(monkeypatch, {"ok": True}, calls)
    rc, out = _run(tmp_path, "post", _post_payload(ATYPE, "toolu_p"), capsys)
    assert rc == 0 and out is None and calls == []


def test_post_error_never_raises_or_emits(tmp_path, capsys, monkeypatch):
    _seed_open(tmp_path)

    def boom(*a, **k):
        raise RuntimeError("boom")
    monkeypatch.setattr(hook, "_run_cli", boom)
    rc, out = _run(tmp_path, "post", _post_payload(ATYPE, "toolu_p"), capsys)
    assert rc == 0 and out is None


# ------------------------------- parity + hooks.json -------------------------------

def test_consult_plugins_parity():
    assert hook.CONSULT_PLUGINS == {p.plugin for s, p in native_packs.NATIVE_PACKS.items()
                                    if s != "planning"}


def test_hooks_json_agent_pre_post_entries():
    hooks = json.loads(HOOKS_JSON.read_text(encoding="utf-8"))["hooks"]

    def entries(event: str, matcher: str, suffix: str) -> list[dict]:
        return [h for g in hooks[event] if g.get("matcher") == matcher
                for h in g["hooks"] if h["command"].rstrip().endswith(suffix)]

    (pre,) = entries("PreToolUse", "Agent", "hydra_hook.py\" pre")
    (post,) = entries("PostToolUse", "Agent", "hydra_hook.py\" post")
    (scope,) = entries("PreToolUse", ".*", "hydra_hook.py\" scope")
    assert pre["onFailure"] == "block" and pre["timeout"] >= 30
    assert post["timeout"] >= 30
    assert pre["timeout"] > hook.CLI_TIMEOUT_DEFAULT_S
    assert post["timeout"] > hook.CLI_TIMEOUT_DEFAULT_S
    assert scope["onFailure"] == "block"


# ------------------------------- end to end (real CLI) -------------------------------

def test_end_to_end_real_cli(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("HYDRA_REPO", str(REPO))
    monkeypatch.setenv("HYDRA_TEST_NO_DAEMONS", "1")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path))
    monkeypatch.delenv("HYDRA_HOOK_CLI_TIMEOUT_S", raising=False)
    assert os.environ.get("HYDRA_TEST_NO_DAEMONS") == "1"
    rc, out = _run(tmp_path, "pre", _pre_payload("boardroom", "toolu_E2E"), capsys)
    assert rc == 0
    assert _decision(out)[0] == "allow", out
    assert out["hookSpecificOutput"]["updatedInput"]["run_in_background"] is False
    ((cid, e),) = _state(tmp_path)["entries"].items()
    assert e["spawn_id"] == "toolu_E2E" and e["status"] == "open"
    rc, out = _run(tmp_path, "post", _post_payload("boardroom", "toolu_E2E"), capsys)
    assert rc == 0 and out is None
    st = _state(tmp_path)
    assert len(st["entries"]) == 1 and st["entries"][cid]["status"] == "closed"
    assert st["charged_keys"].count(f"consult-charge:{cid}") == 1
