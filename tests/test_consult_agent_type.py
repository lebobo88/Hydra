"""W4.2 s1a: agent-type consult open (resolve_agent_type, adoption, TTL)."""
from __future__ import annotations

import contextlib
import io
import json
import shlex
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from hydra_core import cli, consult, head_registry
from hydra_core.head_registry import HeadResolution

MKT = ["marketing-creative", "marketing-ops", "marketing-production",
       "marketing-research", "marketing-strategy"]


def _hr(squad: str, head: str, qualified: str) -> HeadResolution:
    return HeadResolution(squad=squad, head=head, plugin=qualified.split(":")[0],
                          agent_name=qualified.split(":")[-1], qualified_name=qualified,
                          agent_path=None, rule="slug")


def _heads() -> list[HeadResolution]:
    return ([_hr("executive", "boardroom", "executive-suite:boardroom")]
            + [_hr(s, "marketing-supervisor", "marketbliss:marketing-supervisor")
               for s in MKT]
            + [_hr("legal-compliance", "papinian", "hydra:papinian")])


@pytest.fixture
def heads(monkeypatch):
    monkeypatch.setattr(head_registry, "resolve_all_heads", lambda packs, **kw: _heads())

    def one(squad, head, **kw):
        for r in _heads():
            if r.squad == squad and r.head == head:
                return r
        raise AssertionError((squad, head))

    monkeypatch.setattr(head_registry, "resolve_head", one)

    def boom(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("forbidden call")

    monkeypatch.setattr(subprocess, "run", boom)
    monkeypatch.setattr(subprocess, "Popen", boom)


def _cd(root: Path) -> Path:
    return root / ".hydra" / "consults"


def _state(root: Path) -> dict:
    p = _cd(root) / "state.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {"entries": {}}


def _cli(root, capsys, *argv) -> tuple[int, dict]:
    capsys.readouterr()
    rc = cli.main(["--project", str(root), "consult", *argv])
    out = capsys.readouterr().out
    return rc, json.loads(out)


def _q(root, text="what?") -> str:
    p = root / "q.txt"
    p.write_text(text, encoding="utf-8")
    return "@" + str(p)


def _backdate(root, cid, seconds=100, drop=False):
    st = _state(root)
    e = st["entries"][cid]
    if drop:
        e.pop("opened_at", None)
    else:
        e["opened_at"] = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()
    (_cd(root) / "state.json").write_text(json.dumps(st), encoding="utf-8")


def test_resolve_qualified(heads):
    r = consult.resolve_agent_type("executive-suite:boardroom")
    assert r == {"ok": True, "squad": "executive", "head": "boardroom"}
    assert consult.resolve_agent_type("hydra:executive-suite:boardroom")["ok"] is True


def test_resolve_bare(heads):
    assert consult.resolve_agent_type("boardroom") == {
        "ok": True, "squad": "executive", "head": "boardroom"}


def test_resolve_bare_ambiguous_and_unknown(heads):
    r = consult.resolve_agent_type("marketing-supervisor")
    assert r["ok"] is False and r["error"] == "agent_type_ambiguous"
    assert r["squads"] == MKT
    u = consult.resolve_agent_type("my-custom-helper")
    assert u["ok"] is False and u["error"] == "not_a_consult_head"


def test_resolve_squad_not_consultable(monkeypatch):
    class P:
        entrypoint = "stub"
    monkeypatch.setattr(head_registry, "resolve_all_heads",
                        lambda packs, **kw: [_hr("healthcare", "x", "hc:x"),
                                             _hr("planning", "p", "hydra:plan-x")])
    r = consult.resolve_agent_type("hc:x", packs={"healthcare": P()})
    assert r["error"] == "squad_not_consultable"
    r2 = consult.resolve_agent_type("hydra:plan-x", packs={"planning": P()})
    assert r2["error"] == "squad_not_consultable"


def test_type_matches():
    assert consult._type_matches("hydra:papinian", "papinian")
    assert consult._type_matches("papinian", "hydra:papinian")
    assert consult._type_matches("a:b:c", "x:c")
    assert not consult._type_matches("hydra:papinian", "hydra:cicero")


def test_ttl_env(monkeypatch):
    monkeypatch.delenv("HYDRA_CONSULT_TTL_S", raising=False)
    assert consult._ttl_s() == consult.CONSULT_TTL_DEFAULT_S == 1800
    monkeypatch.setenv("HYDRA_CONSULT_TTL_S", "bogus")
    assert consult._ttl_s() == 1800
    monkeypatch.setenv("HYDRA_CONSULT_TTL_S", "5")
    assert consult._ttl_s() == 5


def test_ambiguous_no_state(heads, tmp_path):
    r = consult.open_consult_by_agent_type(
        tmp_path, "marketbliss:marketing-supervisor", "q")
    assert r["ok"] is False and r["error"] == "agent_type_ambiguous"
    assert r["squads"] == MKT
    assert "--squad" in r["hint"] and "--head marketing-supervisor" in r["hint"]
    assert _state(tmp_path)["entries"] == {}


def test_adoption_before_ambiguity(heads, tmp_path, capsys):
    rc, a = _cli(tmp_path, capsys, "open", "--squad", "marketing-strategy",
                 "--head", "marketing-supervisor", "--question", _q(tmp_path))
    assert rc == 0, a
    rc, b = _cli(tmp_path, capsys, "open", "--agent-type",
                 "marketbliss:marketing-supervisor", "--spawn-id", "toolu_M",
                 "--question", _q(tmp_path))
    assert rc == 0, b
    assert b["consult_id"] == a["consult_id"]
    ents = _state(tmp_path)["entries"]
    assert len(ents) == 1 and ents[a["consult_id"]]["spawn_id"] == "toolu_M"


def test_adopt_bare_name(heads, tmp_path):
    a = consult.open_consult(tmp_path, "executive", "boardroom", "q")
    b = consult.open_consult_by_agent_type(tmp_path, "boardroom", "q", "toolu_Y")
    assert b["ok"] and b["consult_id"] == a["consult_id"]
    ents = _state(tmp_path)["entries"]
    assert len(ents) == 1 and ents[a["consult_id"]]["spawn_id"] == "toolu_Y"


def test_adoption_ambiguous(heads, tmp_path):
    consult.open_consult(tmp_path, "executive", "boardroom", "q1")
    consult.open_consult(tmp_path, "executive", "boardroom", "q2")
    r = consult.open_consult_by_agent_type(tmp_path, "boardroom", "q", "toolu_Z")
    assert r["ok"] is False and r["error"] == "adoption_ambiguous"
    assert all("spawn_id" not in e for e in _state(tmp_path)["entries"].values())


@pytest.mark.parametrize("t", ["engineer", "hydra:engineer", "judge-cross-vendor",
                               "judge-same-vendor", "plan-author", "hydra:plan-author"])
def test_ineligible(heads, tmp_path, t):
    r = consult.open_consult_by_agent_type(tmp_path, t, "q", "toolu_1")
    assert r["ok"] is False and r["error"] == "ineligible_agent_type"
    assert _state(tmp_path)["entries"] == {}
    assert not _cd(tmp_path).exists()


def test_cli_open_agent_type(heads, tmp_path, capsys):
    rc, r = _cli(tmp_path, capsys, "open", "--agent-type", "executive-suite:boardroom",
                 "--spawn-id", "toolu_X", "--question", _q(tmp_path))
    assert rc == 0, r
    assert set(r) == {"ok", "escalate", "consult_id", "agent_type", "prompt", "ticket"}
    e = _state(tmp_path)["entries"][r["consult_id"]]
    assert e["spawn_id"] == "toolu_X" and e["attempts"] == []
    dt = datetime.fromisoformat(e["opened_at"])
    assert dt.tzinfo is not None and dt.utcoffset() == timedelta(0)


def test_cli_agent_type_excludes_squad(heads, tmp_path, capsys):
    with contextlib.redirect_stderr(io.StringIO()):
        try:
            _cli(tmp_path, capsys, "open", "--agent-type", "boardroom", "--squad",
                 "executive", "--question", "q")
        except SystemExit as exc:
            assert exc.code != 0
            return
    raise AssertionError("expected argparse exclusion")


def test_unbound_expiry(heads, tmp_path, monkeypatch):
    monkeypatch.setenv("HYDRA_CONSULT_TTL_S", "1")
    a = consult.open_consult(tmp_path, "executive", "boardroom", "q")
    cid = a["consult_id"]
    _backdate(tmp_path, cid)
    assert [c["status"] for c in consult.list_consults(tmp_path)] == ["expired"]
    assert _state(tmp_path)["entries"][cid]["status"] == "open"
    b = consult.open_consult_by_agent_type(tmp_path, "boardroom", "q2", "toolu_N")
    assert b["ok"] and b["consult_id"] != cid
    c1 = consult.close_consult(tmp_path, cid, "ans", 0.05)
    assert c1["ok"] and c1["status"] == "closed"
    c2 = consult.close_consult(tmp_path, cid, "ans", 0.05)
    assert c2 == c1
    assert _state(tmp_path)["spent_usd"] == pytest.approx(0.05)
    assert _state(tmp_path)["charged_keys"] == [f"consult-charge:{cid}"]


def test_missing_opened_at_expired(heads, tmp_path):
    a = consult.open_consult(tmp_path, "executive", "boardroom", "q")
    _backdate(tmp_path, a["consult_id"], drop=True)
    assert consult.list_consults(tmp_path)[0]["status"] == "expired"


def test_stale_bound(heads, tmp_path, monkeypatch):
    monkeypatch.setenv("HYDRA_CONSULT_TTL_S", "1")
    a = consult.open_consult(tmp_path, "executive", "boardroom", "q")
    cid = a["consult_id"]
    consult.open_consult_by_agent_type(tmp_path, "boardroom", "q", "toolu_B")
    _backdate(tmp_path, cid)
    assert consult.list_consults(tmp_path)[0]["status"] == "open"
    r = consult.open_consult_by_agent_type(tmp_path, "boardroom", "q", "toolu_C")
    assert r["ok"] is False and r["error"] == "stale_bound_consult"
    assert r["consult_id"] == cid
    assert "--usage-missing --usage-reason abandoned" in r["hint"]
    assert len(_state(tmp_path)["entries"]) == 1


def test_stale_bound_hint_is_a_runnable_command(heads, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HYDRA_CONSULT_TTL_S", "1")
    a = consult.open_consult(tmp_path, "executive", "boardroom", "q")
    cid = a["consult_id"]
    consult.open_consult_by_agent_type(tmp_path, "boardroom", "q", "toolu_B")
    _backdate(tmp_path, cid)
    r = consult.open_consult_by_agent_type(tmp_path, "boardroom", "q", "toolu_C")
    argv = shlex.split(r["hint"])
    assert argv[:3] == ["hydra", "consult", "close"]
    args = cli.build_parser().parse_args(argv[1:])
    assert args.consult_id == cid and args.answer
    rc, closed = _cli(tmp_path, capsys, *argv[2:])
    assert rc == 0, closed
    assert _state(tmp_path)["entries"][cid]["status"] == "closed"


def test_open_consult_stores_opened_at_attempts(heads, tmp_path):
    a = consult.open_consult(tmp_path, "executive", "boardroom", "q")
    e = _state(tmp_path)["entries"][a["consult_id"]]
    assert e["attempts"] == [] and datetime.fromisoformat(e["opened_at"]).tzinfo
