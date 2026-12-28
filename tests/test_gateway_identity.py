"""Tests for hydra_core.gateway_identity (W3.2 step 1, Hydra#95)."""
from __future__ import annotations

import copy
import json
import os
import secrets
import stat
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from hydra_core import dispatch_seam, gateway_identity as gi
from hydra_core.spawnable_agents import ORCHESTRATOR_AGENTS
from tests.conftest import HERMETIC_HOME

REPO_ROOT = Path(__file__).resolve().parent.parent
SECRET: bytes = bytes(range(32))
NOW0 = 1_800_000_000
GATEWAY_TOOL = "mcp__hydra_gateway__gateway.health"
TOOL_NAME = "gateway.health"
ARGS: dict = {"q": "x", "n": 1}


def _verifier(key=SECRET, problem=None, clock=None, **kw):
    clk = clock if clock is not None else (lambda: float(NOW0))
    return gi.StampVerifier(lambda: (key, problem), clock=clk, **kw)


def _stamp(key=SECRET, **over):
    fields = dict(caller="orchestrator", ticket_id=None, agent_type=None,
                  agent_id=None, child_session=False, tool=GATEWAY_TOOL,
                  clean_args=ARGS, iat=NOW0, nonce=secrets.token_hex(16))
    fields.update(over)
    return gi.sign_stamp(key, **fields)


# ------------------------------------------------------------------ mode ---

def test_mode_default_is_audit():
    assert gi.identity_mode({}) == "audit"
    assert gi.identity_mode({gi.IDENTITY_MODE_ENV: ""}) == "audit"
    assert gi.identity_mode({gi.IDENTITY_MODE_ENV: "bogus"}) == "audit"
    for m in ("off", "audit", "enforce"):
        assert gi.identity_mode({gi.IDENTITY_MODE_ENV: m}) == m


# ----------------------------------------------------------- strip/canon ---

def test_strip_stamp_top_level_only():
    original = {"q": "x", "opts": {"_hydra_ctx": {"k": 1}},
                "_hydra_ctx": {"sig": "s"}}
    before = copy.deepcopy(original)
    clean, raw = gi.strip_stamp(original)
    assert clean == {"q": "x", "opts": {"_hydra_ctx": {"k": 1}}}
    assert raw == {"sig": "s"}
    assert original == before and "_hydra_ctx" in original
    minus = {k: v for k, v in before.items() if k != "_hydra_ctx"}
    assert gi.canonical_json(clean) == gi.canonical_json(minus)
    assert gi.strip_stamp("notadict") == ("notadict", None)
    assert gi.strip_stamp(None) == (None, None)


def test_canonical_json_matches_capability_settings():
    assert gi.canonical_json({"b": 1, "a": "é"}) == '{"a":"\\u00e9","b":1}'
    with pytest.raises(ValueError):
        gi.canonical_json({"x": float("nan")})


# ------------------------------------------------------------------- key ---

def test_default_key_path_is_hermetic(monkeypatch, tmp_path):
    monkeypatch.delenv(gi.PATH_ENV_NAME, raising=False)
    p = gi.key_path(os.environ).resolve()
    assert HERMETIC_HOME.resolve() in p.parents
    assert Path.home().resolve() / ".hydra" not in p.parents
    target = tmp_path / "k"
    assert gi.key_path({gi.PATH_ENV_NAME: str(target)}) == target


def test_ensure_key_atomic_and_idempotent(tmp_path):
    d = tmp_path / "kd"
    path = d / "gateway_identity.key"
    first = gi.ensure_key(path)
    assert len(first) == 32
    assert path.read_bytes() == first
    assert gi.ensure_key(path) == first
    assert sorted(os.listdir(d)) == ["gateway_identity.key"]

    race = tmp_path / "race" / "gateway_identity.key"
    barrier = threading.Barrier(2)
    out: list = []

    def go():
        barrier.wait()
        out.append(gi.ensure_key(race))

    ts = [threading.Thread(target=go) for _ in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert len(out) == 2 and out[0] == out[1] == race.read_bytes()
    assert sorted(os.listdir(race.parent)) == ["gateway_identity.key"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits")
def test_ensure_key_mode_0600(tmp_path):
    p = tmp_path / "gateway_identity.key"
    gi.ensure_key(p)
    assert stat.S_IMODE(p.stat().st_mode) == 0o600


@pytest.mark.parametrize("mode,uid,euid,expected", [
    (0o100600, 1000, 1000, None),
    (0o100644, 1000, 1000, "key_insecure"),
    (0o100640, 1000, 1000, "key_insecure"),
    (0o100604, 1000, 1000, "key_insecure"),
    (0o100600, 1001, 1000, "key_insecure"),
    (0o120777, 1000, 1000, "key_insecure"),
])
def test_key_permission_problem_posix_pure(mode, uid, euid, expected):
    assert gi.key_permission_problem(mode, uid, euid, True) == expected


def test_key_permission_problem_windows_only_regular_file():
    assert gi.key_permission_problem(0o100666, 1, 2, False) is None
    assert gi.key_permission_problem(0o120777, 1, 2, False) == "key_insecure"


def test_load_key_rejects_bad_files(tmp_path):
    good = tmp_path / "good.key"
    material = gi.ensure_key(good)
    os.chmod(good, 0o600)
    assert gi.load_key(good, os.environ) == (material, None)

    short = tmp_path / "short.key"
    short.write_bytes(b"\xab" * 31)
    os.chmod(short, 0o600)
    assert gi.load_key(short, os.environ) == (None, "key_invalid")

    assert gi.load_key(tmp_path / "absent.key", os.environ) == (None, "no_key")

    link = tmp_path / "link.key"
    try:
        os.symlink(good, link)
    except (OSError, NotImplementedError):
        pytest.skip("no symlink privilege")
    key, problem = gi.load_key(link, os.environ)
    assert key is None and problem == "key_insecure"
    for p in (short, link, tmp_path / "absent.key"):
        _, prob = gi.load_key(p, os.environ)
        assert material.hex() not in str(prob)
        assert (b"\xab" * 31).hex() not in str(prob)


# ------------------------------------------------------------ sign/verify ---

@pytest.mark.parametrize("child", [True, False])
def test_sign_verify_roundtrip(child):
    s = _stamp(child_session=child)
    r = _verifier().verify(s, TOOL_NAME, ARGS)
    assert r.ok and r.reason is None and r.claims["child_session"] is child
    sanitised = _stamp(child_session=child,
                       tool="mcp__hydra_gateway__gateway_health")
    r2 = _verifier().verify(sanitised, TOOL_NAME, ARGS)
    assert r2.ok and r2.claims["child_session"] is child
    assert gi.expected_tool_names(TOOL_NAME) == (
        "mcp__hydra_gateway__gateway.health", "mcp__hydra_gateway__gateway_health",
        "mcp__plugin_hydra_hydra_gateway__gateway.health",
        "mcp__plugin_hydra_hydra_gateway__gateway_health")


def _flip(s, **over):
    t = dict(s)
    t.update(over)
    return t


def _case_unsigned():
    s = _stamp()
    s.pop("sig")
    return _verifier(), s, ARGS, "malformed_stamp"


def _case_no_child():
    s = _stamp()
    s.pop("child_session")
    return _verifier(), s, ARGS, "malformed_stamp"


def _case_child_int():
    return _verifier(), _flip(_stamp(), child_session=1), ARGS, "malformed_stamp"


def _case_child_str():
    return _verifier(), _flip(_stamp(), child_session="true"), ARGS, "malformed_stamp"


def _case_wrong_key():
    return _verifier(), _stamp(key=b"\x01" * 32), ARGS, "bad_signature"


def _case_flip_f2t():
    return _verifier(), _flip(_stamp(child_session=False), child_session=True), ARGS, "bad_signature"


def _case_flip_t2f():
    return _verifier(), _flip(_stamp(child_session=True), child_session=False), ARGS, "bad_signature"


def _case_tool():
    return _verifier(), _stamp(), ARGS, "tool_mismatch"


def _case_args_value():
    return _verifier(), _stamp(), {"q": "y", "n": 1}, "args_mismatch"


def _case_args_added():
    return _verifier(), _stamp(), {"q": "x", "n": 1, "z": 2}, "args_mismatch"


def _case_args_int_float():
    return _verifier(), _stamp(clean_args={"v": 1.0}), {"v": 1}, "args_mismatch"


def _case_stale_old():
    return _verifier(), _stamp(iat=NOW0 - 121), ARGS, "stale"


def _case_stale_future():
    return _verifier(), _stamp(iat=NOW0 + 121), ARGS, "stale"


def _case_no_key():
    return _verifier(key=None, problem="no_key"), _stamp(), ARGS, "no_key"


@pytest.mark.parametrize("case", [
    _case_unsigned, _case_no_child, _case_child_int, _case_child_str,
    _case_wrong_key, _case_flip_f2t, _case_flip_t2f, _case_tool,
    _case_args_value, _case_args_added, _case_args_int_float,
    _case_stale_old, _case_stale_future, _case_no_key,
])
def test_verify_rejections(case):
    v, stamp, args, reason = case()
    if reason == "tool_mismatch":
        r = v.verify(stamp, "other.tool", args)
    else:
        r = v.verify(stamp, TOOL_NAME, args)
    assert not r.ok and r.reason == reason
    assert v.nonce_count() == 0


_REQUIRED = ("v", "caller", "ticket_id", "agent_type", "agent_id",
             "child_session", "tool", "args_sha256", "iat", "nonce", "sig")


@pytest.mark.parametrize("field", _REQUIRED)
def test_verify_missing_field_is_malformed_not_raise(field):
    v = _verifier()
    s = _stamp()
    s.pop(field)
    r = v.verify(s, TOOL_NAME, ARGS)
    assert not r.ok and r.reason == "malformed_stamp"
    assert v.nonce_count() == 0


@pytest.mark.parametrize("field", _REQUIRED)
def test_verify_wrong_type_field_is_malformed_not_raise(field):
    v = _verifier()
    r = v.verify(_flip(_stamp(), **{field: ["x"]}), TOOL_NAME, ARGS)
    assert not r.ok and r.reason == "malformed_stamp"
    assert v.nonce_count() == 0


@pytest.mark.parametrize("bad", [None, "stamp", 5, ["a"], (), 1.5, True])
def test_verify_non_dict_stamp_is_malformed(bad):
    r = _verifier().verify(bad, TOOL_NAME, ARGS)
    assert not r.ok and r.reason == "malformed_stamp"


def test_skew_env_rejects_two_second_old_stamp():
    env = {gi.SKEW_ENV: "1"}
    v = _verifier(environ=env)
    r = v.verify(_stamp(iat=NOW0 - 2), TOOL_NAME, ARGS)
    assert not r.ok and r.reason == "stale"


@pytest.mark.parametrize("bad", ["abc", "", "0", "-5", "1.5"])
def test_skew_env_invalid_falls_back_to_120(bad):
    assert gi.effective_skew(None, {gi.SKEW_ENV: bad}) == 120
    v = _verifier(environ={gi.SKEW_ENV: bad})
    assert v.verify(_stamp(iat=NOW0 - 100), TOOL_NAME, ARGS).ok
    assert v.verify(_stamp(iat=NOW0 - 121), TOOL_NAME, ARGS).reason == "stale"


def test_skew_default_without_env(monkeypatch):
    monkeypatch.delenv(gi.SKEW_ENV, raising=False)
    assert gi.effective_skew() == 120


def test_skew_explicit_argument_beats_env():
    v = _verifier(skew_s=300, environ={gi.SKEW_ENV: "1"})
    assert v.verify(_stamp(iat=NOW0 - 200), TOOL_NAME, ARGS).ok


def test_nonce_retention_follows_effective_skew():
    now = [float(NOW0)]
    v = _verifier(clock=lambda: now[0], max_nonces=1, environ={gi.SKEW_ENV: "5"})
    assert v.verify(_stamp(iat=NOW0), TOOL_NAME, ARGS).ok
    now[0] = float(NOW0 + 5)  # expiry NOW0 + 5, not yet evicted
    assert v.verify(_stamp(iat=NOW0 + 5), TOOL_NAME, ARGS).reason == "nonce_cache_full"
    now[0] = float(NOW0 + 6)  # evicted well before the 120 s default
    assert v.verify(_stamp(iat=NOW0 + 6), TOOL_NAME, ARGS).ok


def test_verify_replay_and_full_cache():
    v = _verifier()
    s = _stamp()
    assert v.verify(s, TOOL_NAME, ARGS).ok
    r = v.verify(s, TOOL_NAME, ARGS)
    assert not r.ok and r.reason == "replayed"

    now = [float(NOW0)]
    v2 = _verifier(clock=lambda: now[0], max_nonces=2)
    assert v2.verify(_stamp(), TOOL_NAME, ARGS).ok
    assert v2.verify(_stamp(), TOOL_NAME, ARGS).ok
    r = v2.verify(_stamp(), TOOL_NAME, ARGS)
    assert not r.ok and r.reason == "nonce_cache_full"
    # old expired nonces are evicted rather than blocking
    now[0] = NOW0 + 121.0
    assert v2.verify(_stamp(iat=NOW0 + 121), TOOL_NAME, ARGS).ok
    assert v2.nonce_count() == 1


def test_future_dated_replay_still_rejected():
    now = [float(NOW0)]
    v = _verifier(clock=lambda: now[0])
    s = _stamp(iat=NOW0 + 119)
    assert v.verify(s, TOOL_NAME, ARGS).ok
    now[0] = NOW0 + 200.0  # still within iat + skew (NOW0 + 239)
    r = v.verify(s, TOOL_NAME, ARGS)
    assert not r.ok and r.reason == "replayed"


def test_nonce_evicted_only_after_iat_plus_skew():
    t = NOW0
    now = [float(t)]
    v = _verifier(clock=lambda: now[0])
    s = _stamp(iat=t)
    assert v.verify(s, TOOL_NAME, ARGS).ok
    for clock in range(t, t + 120 + 1):
        now[0] = float(clock)
        r = v.verify(s, TOOL_NAME, ARGS)
        assert r.reason == "replayed", clock
        assert v.nonce_count() == 1
    now[0] = t + 121.0
    r = v.verify(s, TOOL_NAME, ARGS)
    assert not r.ok and r.reason == "stale"
    assert v.verify(_stamp(iat=t + 121), TOOL_NAME, ARGS).ok
    assert v.nonce_count() == 1


def test_nonce_eviction_boundary():
    T, skew = NOW0, 120
    now = [float(T)]
    v = _verifier(clock=lambda: now[0], skew_s=skew, max_nonces=1)
    s = _stamp(iat=T)
    assert v.verify(s, TOOL_NAME, ARGS).ok

    now[0] = float(T + skew - 1)
    assert v.verify(s, TOOL_NAME, ARGS).reason == "replayed"
    assert v.verify(_stamp(iat=T + skew - 1), TOOL_NAME, ARGS).reason == "nonce_cache_full"

    now[0] = float(T + skew)
    assert v.verify(s, TOOL_NAME, ARGS).reason == "replayed"

    now[0] = float(T + skew + 1)
    assert v.verify(s, TOOL_NAME, ARGS).reason == "stale"
    assert v.verify(_stamp(iat=T + skew + 1), TOOL_NAME, ARGS).ok


def test_forged_nonce_not_recorded():
    v = _verifier()
    for _ in range(1000):
        r = v.verify(_stamp(key=b"\x09" * 32), TOOL_NAME, ARGS)
        assert r.reason == "bad_signature"
    assert v.nonce_count() == 0


# --------------------------------------------------------- main agents ---

def test_main_agent_types_matches_orchestrator_agents(tmp_path):
    got = gi.main_agent_types(REPO_ROOT / "plugins" / "hydra" / "settings.json")
    assert got == set(ORCHESTRATOR_AGENTS)
    assert gi.main_agent_types(tmp_path / "missing.json") == {"hydra-plaza"}


# ------------------------------------------------------------ resolution ---

WF = "wf-1"
RUN = "run-1"
KNOWN = {"garland", "senate"}
MAINS = {"hydra", "hydra-plaza"}
NOW_DT = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)


def _ticket(root, call_key="c0", agent_type="rlm-creative:calliope",
            squad="garland", created=NOW_DT):
    p = dispatch_seam.write_dispatch_ticket(
        root, WF, RUN, {"call_key": call_key, "agent_type": agent_type,
                        "prompt": "p"},
        kind="squad", squad_slug=squad, budget_usd=None,
        budget_remaining_usd=None, now=created)
    assert p is not None
    return dispatch_seam.compute_ticket_id(WF, RUN, call_key), p


def _check(caller="subagent", ticket_id=None, agent_type="rlm-creative:calliope",
           agent_id="agent-1", child=False, v=None):
    v = v or _verifier()
    s = _stamp(caller=caller, ticket_id=ticket_id, agent_type=agent_type,
               agent_id=agent_id, child_session=child)
    r = v.verify(s, TOOL_NAME, ARGS)
    assert r.ok, r.reason
    return r


def _resolve(root, check):
    return gi.resolve_identity(check, root, NOW_DT, KNOWN, MAINS)


def test_resolve_identity_cases(tmp_path):
    tid, path = _ticket(tmp_path)
    ok = _resolve(tmp_path, _check(ticket_id=tid))
    assert ok.kind == "verified" and ok.squad_id == "garland"
    assert ok.ticket_id == tid and ok.agent_id == "agent-1"
    # agent_id alone does not matter
    assert _resolve(tmp_path, _check(ticket_id=tid, agent_id="other")).kind == "verified"
    # hook-style prefix difference is normalised
    assert _resolve(tmp_path, _check(ticket_id=tid, agent_type="hydra:rlm-creative:calliope")).kind == "verified"

    def reason(check):
        r = _resolve(tmp_path, check)
        assert r.kind == "mismatch" and r.squad_id is None
        return r.reason

    assert reason(_check(ticket_id="../../etc")) == "bad_ticket_id"
    assert reason(_check(ticket_id="A" * 32)) == "bad_ticket_id"
    assert reason(_check(ticket_id=None)) == "bad_ticket_id"
    assert reason(_check(ticket_id="a" * 64)) == "unknown_ticket"
    assert reason(_check(ticket_id=tid, agent_type="senate:general-counsel")) == "agent_mismatch"

    # invalid_ticket: schema 2
    # #226: readers read only .hydra/_tickets -- mutate the index entry.
    path = tmp_path / ".hydra" / "_tickets" / f"{tid[:32]}.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["schema"] = 2
    path.write_text(json.dumps(data), encoding="utf-8")
    assert reason(_check(ticket_id=tid)) == "invalid_ticket"

    # expired
    t2, _ = _ticket(tmp_path, call_key="c-exp", created=NOW_DT - timedelta(hours=3))
    assert reason(_check(ticket_id=t2)) == "expired"

    # no_squad / unknown_squad
    t3, _ = _ticket(tmp_path, call_key="c-nosq", agent_type="senate:general-counsel", squad=None)
    assert reason(_check(ticket_id=t3, agent_type="senate:general-counsel")) == "no_squad"
    t4, _ = _ticket(tmp_path, call_key="c-unk", agent_type="rlm-gaming:the-director", squad="gaming")
    assert reason(_check(ticket_id=t4, agent_type="rlm-gaming:the-director")) == "unknown_squad"

    # ambiguous
    # #226: readers read only .hydra/_tickets; the writer prunes index entries
    # expired past the grace window (real clock), so create these at real now.
    real_now = datetime.now(timezone.utc)
    a1, _ = _ticket(tmp_path, call_key="amb-1", agent_type="marketbliss:marketing-supervisor", squad="senate", created=real_now)
    _ticket(tmp_path, call_key="amb-2", agent_type="marketbliss:marketing-supervisor", squad="senate", created=real_now)
    assert reason(_check(ticket_id=a1, agent_type="marketbliss:marketing-supervisor")) == "ambiguous_candidates"

    # orchestrator
    assert reason(_check(caller="orchestrator", agent_type="rlm-creative:calliope")) == "orchestrator_agent_type"
    for at in (None, "hydra:hydra", "hydra-plaza"):
        r = _resolve(tmp_path, _check(caller="orchestrator", agent_type=at))
        assert r.kind == "orchestrator" and r.squad_id is None

    assert _resolve(tmp_path, None).kind == "missing"


def test_resolution_child_session_is_report_only(tmp_path):
    tid, _ = _ticket(tmp_path)
    scenarios = {
        "verified": lambda c: _check(ticket_id=tid, child=c),
        "orchestrator": lambda c: _check(caller="orchestrator", agent_type=None, child=c),
        "ticket_mismatch": lambda c: _check(ticket_id="b" * 64, child=c),
    }
    for name, make in scenarios.items():
        rt = _resolve(tmp_path, make(True))
        rf = _resolve(tmp_path, make(False))
        assert (rt.kind, rt.squad_id, rt.reason) == (rf.kind, rf.squad_id, rf.reason), name
        assert rt.child_session is True and rf.child_session is False
    assert _resolve(tmp_path, scenarios["ticket_mismatch"](True)).reason == "unknown_ticket"

    assert _resolve(tmp_path, None).child_session is None
    v = _verifier()
    bad_shape = _flip(_stamp(), child_session="yes")
    malformed = v.verify(bad_shape, TOOL_NAME, ARGS)
    assert malformed.reason == "malformed_stamp"
    forged = v.verify(_stamp(key=b"\x02" * 32, child_session=True), TOOL_NAME, ARGS)
    assert forged.reason == "bad_signature"
    for chk in (malformed, forged):
        r = _resolve(tmp_path, chk)
        assert r.kind == "mismatch" and r.reason == chk.reason
        assert r.child_session is None


def test_resolver_is_read_only(tmp_path):
    tid, _ = _ticket(tmp_path)
    _ticket(tmp_path, call_key="c9", created=NOW_DT - timedelta(hours=3))

    def snapshot():
        return sorted((str(p), p.stat().st_size, p.stat().st_mtime_ns)
                      for p in tmp_path.rglob("*"))

    before = snapshot()
    checks = [_check(ticket_id=tid), _check(ticket_id="c" * 64),
              _check(caller="orchestrator", agent_type=None), None]
    for i in range(30):
        _resolve(tmp_path, checks[i % len(checks)])
    assert snapshot() == before


def test_resolve_never_raises_on_bad_root(tmp_path):
    r = gi.resolve_identity(_check(ticket_id="d" * 64), tmp_path / "nope",
                            NOW_DT, KNOWN, MAINS)
    assert r.kind == "mismatch" and r.reason == "unknown_ticket"


def test_ticket_root_precedence(tmp_path):
    d = tmp_path / "d"
    assert gi.ticket_root({}, d) == d
    assert gi.ticket_root({"CLAUDE_PROJECT_DIR": "/p"}, d) == Path("/p")
    assert gi.ticket_root({"CLAUDE_PROJECT_DIR": "/p",
                           gi.TICKET_ROOT_ENV: "/g"}, d) == Path("/g")


def test_docstring_states_binding_and_residual_risk():
    doc = gi.__doc__
    for needle in ("agent_id is carried for audit only",
                   "not a hard security boundary against a shell-capable agent",
                   "Read(~/.hydra/gateway_identity.key)", "speed bump",
                   "native Windows", "sandbox.filesystem.denyRead"):
        assert needle in doc, needle
