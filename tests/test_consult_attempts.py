"""W4.2 s1b: record_attempt, attempts merge at close, priced close."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from hydra_core import cli, consult, head_registry, pricing
from hydra_core.head_registry import HeadResolution

SQUAD = "legal-compliance"


@pytest.fixture
def agent(monkeypatch):
    res = HeadResolution(squad=SQUAD, head="papinian", plugin="hydra",
                         agent_name="papinian", qualified_name="hydra:papinian",
                         agent_path=None, rule="slug")
    monkeypatch.setattr(head_registry, "resolve_head", lambda s, hd, **kw: res)

    def boom(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("forbidden call")

    monkeypatch.setattr(subprocess, "run", boom)
    monkeypatch.setattr(subprocess, "Popen", boom)


def _open(tmp_path: Path) -> str:
    out = consult.open_consult(tmp_path, SQUAD, "papinian", "what is the rule?")
    assert out["ok"] is True
    return out["consult_id"]


def _state(tmp_path: Path) -> dict:
    return json.loads((tmp_path / ".hydra" / "consults" / "state.json")
                      .read_text(encoding="utf-8"))


def _close(tmp_path: Path, cid: str, **kw: Any) -> dict:
    kw.setdefault("cost_usd", 0.01)
    return consult.close_consult(tmp_path, cid, "answer", **kw)


def _cli(tmp_path, capsys, *argv: str) -> tuple[int, dict]:
    rc = cli.main(["--project", str(tmp_path), "consult", *argv])
    return rc, json.loads(capsys.readouterr().out)


def _hook_file(tmp_path: Path, cid: str) -> Path:
    d = tmp_path / ".hydra" / "consults" / cid
    d.mkdir(parents=True, exist_ok=True)
    return d / "hook_attempts.jsonl"


def test_record_attempt_dedups_by_tool_use_id(agent, tmp_path):
    cid = _open(tmp_path)
    assert consult.record_attempt(tmp_path, cid, "Write", tool_use_id="t1")["ok"]
    r = consult.record_attempt(tmp_path, cid, "Write", tool_use_id="t1")
    assert r["ok"] is True and r["recorded"] is False
    assert len(_state(tmp_path)["entries"][cid]["attempts"]) == 1


def test_record_attempt_refusals_are_typed(agent, tmp_path):
    cid = _open(tmp_path)
    assert consult.record_attempt(tmp_path, "nope", "Write")["error"] == "invalid_consult_id"
    unknown = "00000000-0000-4000-8000-000000000000"
    assert consult.record_attempt(tmp_path, unknown, "Write")["error"] == "unknown_consult"
    assert _close(tmp_path, cid)["ok"] is True
    r = consult.record_attempt(tmp_path, cid, "Write", tool_use_id="late")
    assert r["ok"] is False and r["error"] == "consult_closed"


def test_record_attempt_refuses_escalated_at_open(agent, tmp_path, monkeypatch):
    res = HeadResolution(squad=SQUAD, head="papinian", plugin="hydra",
                         agent_name="engineer", qualified_name="hydra:engineer",
                         agent_path=None, rule="slug")
    monkeypatch.setattr(head_registry, "resolve_head", lambda s, hd, **kw: res)
    cid = _open(tmp_path)
    r = consult.record_attempt(tmp_path, cid, "Write")
    assert r["ok"] is False and r["error"] == "escalated_at_open"


def test_cli_attempt_exit0_one_json(agent, tmp_path, capsys):
    cid = _open(tmp_path)
    rc, out = _cli(tmp_path, capsys, "attempt", cid, "--tool", "Read",
                   "--tool-use-id", "u1")
    assert rc == 0 and out["ok"] is True and out["recorded"] is True
    rc, out = _cli(tmp_path, capsys, "attempt", "bad-id", "--tool", "Read")
    assert rc != 0 and out["ok"] is False


def _write_attempt_scenario(tmp_path: Path) -> tuple[dict, dict]:
    cid = _open(tmp_path)
    assert consult.record_attempt(tmp_path, cid, "Write", tool_use_id="t1")["ok"]
    res = consult.close_consult(tmp_path, cid, "ans", 0.01, tools_used=None)
    st = _state(tmp_path)
    assert res["status"] == "escalated"
    assert res["escalation"]["trigger"] == "write_attempt"
    assert st["charged_keys"].count(f"consult-charge:{cid}") == 1
    return res, st


def test_recorded_write_attempt_escalates_at_close(agent, tmp_path):
    _write_attempt_scenario(tmp_path)


def test_negative_check_without_attempts_merge_fails(agent, tmp_path, monkeypatch):
    monkeypatch.setattr(consult, "_merge_attempts", lambda cdir, cid, e: ([], False))
    failed = False
    try:
        _write_attempt_scenario(tmp_path)
    except AssertionError:
        failed = True
    assert failed, "scenario must fail when the attempts merge is removed"


def test_hook_file_line_escalates_without_record_attempt(agent, tmp_path):
    cid = _open(tmp_path)
    _hook_file(tmp_path, cid).write_text(
        json.dumps({"tool": "Write", "tool_use_id": "t1", "ts": "2026-01-01T00:00:00Z"})
        + "\n", encoding="utf-8")
    res = _close(tmp_path, cid)
    assert res["status"] == "escalated"
    assert res["escalation"]["trigger"] == "write_attempt"


def test_corrupt_hook_line_fails_closed(agent, tmp_path):
    cid = _open(tmp_path)
    _hook_file(tmp_path, cid).write_text("{not json\n", encoding="utf-8")
    res = _close(tmp_path, cid)
    assert res["status"] == "escalated"
    assert res["escalation"]["trigger"] == "write_attempt"
    assert res["reason"] == "unreadable hook attempt record"


def test_valid_read_only_hook_lines_and_dedup_do_not_escalate(agent, tmp_path):
    cid = _open(tmp_path)
    consult.record_attempt(tmp_path, cid, "Read", tool_use_id="t1")
    _hook_file(tmp_path, cid).write_text(
        json.dumps({"tool": "Read", "tool_use_id": "t1"}) + "\n", encoding="utf-8")
    res = _close(tmp_path, cid)
    assert res["status"] == "closed"


def _priced_close(tmp_path, capsys, *extra: str) -> tuple[int, dict]:
    cid = _open(tmp_path)
    ans = tmp_path / "a.txt"
    ans.write_text("the answer", encoding="utf-8")
    return _cli(tmp_path, capsys, "close", cid, "--answer", f"@{ans}", *extra)


def test_priced_close_matches_price_call(agent, tmp_path, capsys):
    rc, r = _priced_close(tmp_path, capsys, "--model", "claude-sonnet-5",
                          "--tokens-in", "1500", "--cache-write-tokens", "300",
                          "--cache-read-tokens", "200", "--tokens-out", "1000")
    expected = pricing.price_call("claude-sonnet-5", 1000, 1000,
                                  cache_write_tokens=300, cache_read_tokens=200)
    assert rc == 0 and r["ok"] is True
    assert expected is not None and r["cost_usd"] == expected
    assert r["cost_source"] == "priced"
    entry = _state(tmp_path)["entries"][r["consult_id"]]
    assert entry["cost_source"] == "priced" and entry["cost_usd"] == expected


def test_cache_tokens_over_total_rejected(agent, tmp_path, capsys):
    rc, r = _priced_close(tmp_path, capsys, "--model", "claude-sonnet-5",
                          "--tokens-in", "100", "--cache-write-tokens", "80",
                          "--cache-read-tokens", "40", "--tokens-out", "5")
    assert rc != 0 and r == {"ok": False, "error": "invalid_tokens"}


def test_unknown_model_is_unpriced(agent, tmp_path, capsys):
    rc, r = _priced_close(tmp_path, capsys, "--model", "no-such-model",
                          "--tokens-in", "10", "--tokens-out", "5")
    assert rc == 0 and r["cost_usd"] == 0.0 and r["cost_source"] == "usage_unpriced"


def test_usage_missing_records_reason(agent, tmp_path, capsys):
    rc, r = _priced_close(tmp_path, capsys, "--usage-missing",
                          "--usage-reason", "async_launched")
    assert rc == 0 and r["cost_usd"] == 0.0
    assert r["cost_source"] == "usage_unavailable"
    assert r["usage_reason"] == "async_launched"


def test_usage_missing_default_reason_and_unsafe_reason(agent, tmp_path, capsys):
    rc, r = _priced_close(tmp_path, capsys, "--usage-missing")
    assert rc == 0 and r["usage_reason"] == "no_usage_in_response"
    rc, r = _priced_close(tmp_path, capsys, "--usage-missing",
                          "--usage-reason", "bad reason!")
    assert rc != 0 and r["error"] == "invalid_usage_reason"


def test_cost_usd_with_model_rejected_and_none_rejected(agent, tmp_path, capsys):
    rc, r = _priced_close(tmp_path, capsys, "--cost-usd", "0.01", "--model", "x")
    assert rc != 0 and r["ok"] is False
    rc, r = _priced_close(tmp_path, capsys)
    assert rc != 0 and r["ok"] is False


def test_cache_tokens_over_total_rejected_on_every_path(agent, tmp_path):
    cid = _open(tmp_path)
    bad = {"tokens_in": 10, "cache_write_tokens": 8, "cache_read_tokens": 5}
    r = consult.close_consult(tmp_path, cid, "a", 0.01, **bad)
    assert r == {"ok": False, "error": "invalid_tokens"}
    r = consult.close_consult(tmp_path, cid, "a", None, usage_missing=True, **bad)
    assert r == {"ok": False, "error": "invalid_tokens"}
    assert _state(tmp_path)["entries"][cid]["status"] == "open"


def test_invalid_utf8_inside_json_string_fails_closed(agent, tmp_path):
    cid = _open(tmp_path)
    good = json.dumps({"tool": "Read", "tool_use_id": "ok"}).encode("utf-8")
    badl = b'{"tool": "Read", "tool_use_id": "x\xff"}'
    _hook_file(tmp_path, cid).write_bytes(good + b"\n" + badl + b"\n")
    res = _close(tmp_path, cid)
    assert res["status"] == "escalated"
    assert res["escalation"]["trigger"] == "write_attempt"


def test_cost_usd_path_keeps_key_set(agent, tmp_path):
    res = _close(tmp_path, _open(tmp_path))
    assert "cost_source" not in res and "usage_reason" not in res
