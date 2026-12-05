"""Hydra#226 step 2: the ticket readers (hook ``resolve_ticket`` and
``gateway_identity`` lookup) read ONLY ``<project>/.hydra/_tickets/*.json``
and never list ``.hydra`` itself or any ``.hydra/<workflow>/...`` path.

Hermetic: ``tmp_path_factory`` only, never the real ``~/.hydra``.
"""
from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import secrets
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from hydra_core import dispatch_seam, gateway_identity as gi

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOK_PATH = REPO_ROOT / "plugins" / "hydra" / "hooks" / "hydra_hook.py"
SECRET: bytes = bytes(range(32))
NOW0 = 1_800_000_000
GATEWAY_TOOL = "mcp__hydra_gateway__gateway.health"
TOOL_NAME = "gateway.health"
ARGS: dict = {"q": "x", "n": 1}
N_DIRS = 5000
LIVE_WF = "wf-live-226"
LIVE_RUN = "run-live"
LIVE_CALL = "generate-0"
LIVE_AGENT = "rlm-creative:calliope"
KNOWN = {"garland"}
MAINS = {"hydra", "hydra-plaza"}


def _norm(p: object) -> str:
    return os.path.normcase(os.path.abspath(os.fspath(p) if p else os.getcwd()))


def _load_hook():
    spec = importlib.util.spec_from_file_location("hydra_hook_226", HOOK_PATH)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def big_root(tmp_path_factory):
    root = tmp_path_factory.mktemp("readers226")
    now = datetime.now(timezone.utc)
    expired = now - timedelta(days=3)
    for _ in range(N_DIRS):
        wf = "wf-" + secrets.token_hex(8)
        d = root / ".hydra" / wf / "attended" / "tickets"
        d.mkdir(parents=True)
        (d / "t.json").write_text(json.dumps({
            "schema": 1, "mode": "audit", "workflow_id": wf, "run_id": "r",
            "call_key": "c", "ticket_id": secrets.token_hex(16),
            "agent_type": "engineer", "prompt_sha256": "0" * 64,
            "created_at": expired.isoformat(),
            "expires_at": (expired + timedelta(hours=1)).isoformat(),
        }), encoding="utf-8")
    path = dispatch_seam.write_dispatch_ticket(
        root, LIVE_WF, LIVE_RUN,
        {"call_key": LIVE_CALL, "agent_type": LIVE_AGENT, "prompt": "p"},
        kind="squad", squad_slug="garland", budget_usd=None,
        budget_remaining_usd=None, now=now)
    assert path is not None
    return root


def _tid() -> str:
    return dispatch_seam.compute_ticket_id(LIVE_WF, LIVE_RUN, LIVE_CALL)


def _hook_reader(root: Path):
    hook = _load_hook()
    decision, reason, ticket, live = hook.resolve_ticket(
        root, LIVE_AGENT, datetime.now(timezone.utc))
    assert decision == "found" and reason is None, (decision, reason)
    assert ticket is not None and ticket["ticket_id"] == _tid()
    return ticket


def _gateway_reader(root: Path):
    v = gi.StampVerifier(lambda: (SECRET, None), clock=lambda: float(NOW0))
    stamp = gi.sign_stamp(
        SECRET, caller="subagent", ticket_id=_tid(), agent_type=LIVE_AGENT,
        agent_id="agent-1", child_session=False, tool=GATEWAY_TOOL,
        clean_args=ARGS, iat=NOW0, nonce=secrets.token_hex(16))
    check = v.verify(stamp, TOOL_NAME, ARGS)
    assert check.ok, check.reason
    res = gi.resolve_identity(check, root, datetime.now(timezone.utc),
                              KNOWN, MAINS)
    assert res.kind == "verified" and res.ticket_id == _tid(), res
    return res


READERS = {"hook": _hook_reader, "gateway_identity": _gateway_reader}


@pytest.fixture
def recorder(monkeypatch):
    """Wrap every directory-listing primitive; each wrapper records the
    directory it lists and delegates faithfully to the original."""
    state: dict = {"on": False, "listings": []}

    def rec(p) -> None:
        if state["on"]:
            state["listings"].append(_norm(p))

    o_glob, o_rglob, o_iterdir = (pathlib.Path.glob, pathlib.Path.rglob,
                                  pathlib.Path.iterdir)
    o_scandir, o_listdir = os.scandir, os.listdir

    def glob(self, *a, **k):
        rec(self)
        return o_glob(self, *a, **k)

    def rglob(self, *a, **k):
        rec(self)
        return o_rglob(self, *a, **k)

    def iterdir(self, *a, **k):
        rec(self)
        return o_iterdir(self, *a, **k)

    def scandir(path=None, *a, **k):
        rec(path)
        return o_scandir(*((path,) if path is not None else ()), *a, **k)

    def listdir(path=None, *a, **k):
        rec(path)
        return o_listdir(*((path,) if path is not None else ()), *a, **k)

    monkeypatch.setattr(pathlib.Path, "glob", glob)
    monkeypatch.setattr(pathlib.Path, "rglob", rglob)
    monkeypatch.setattr(pathlib.Path, "iterdir", iterdir)
    monkeypatch.setattr(os, "scandir", scandir)
    monkeypatch.setattr(os, "listdir", listdir)
    return state


@pytest.mark.parametrize("name", sorted(READERS))
def test_reader_lists_only_ticket_index(big_root, recorder, name):
    hydra = _norm(big_root / ".hydra")
    index = _norm(big_root / ".hydra" / "_tickets")
    recorder["listings"].clear()
    recorder["on"] = True
    try:
        READERS[name](big_root)  # (i) returns the live ticket
    finally:
        recorder["on"] = False
    under = [p for p in recorder["listings"]
             if p == hydra or p.startswith(hydra + os.sep)]
    # (iii) every listing at or under .hydra equals .hydra/_tickets
    for p in under:
        assert p == index, f"{name}: listed {p!r}, expected only {index!r}"
    # (iv) none equals .hydra itself
    for p in recorder["listings"]:
        assert p != hydra, f"{name}: listed the .hydra dir itself: {p!r}"
    # (v) none lies under a .hydra/<workflow> dir
    for p in recorder["listings"]:
        assert not (p.startswith(hydra + os.sep) and p != index
                    and not p.startswith(index + os.sep)), (
            f"{name}: listed workflow-history path {p!r}")
    # (ii) at least one listing equals .hydra/_tickets
    assert index in recorder["listings"], (
        f"{name}: never listed {index!r}; saw {under!r}")


@pytest.mark.parametrize("name", sorted(READERS))
def test_reader_timing_advisory(big_root, record_property, name):
    """ADVISORY: measures and prints resolve time over the 5,000-dir
    fixture. There is deliberately no assertion on the timing."""
    t0 = time.perf_counter()
    READERS[name](big_root)
    dt = time.perf_counter() - t0
    record_property(f"resolve_seconds_{name}", f"{dt:.4f}")
    print(f"\n[#226 advisory] {name} resolve over {N_DIRS} workflow dirs: "
          f"{dt:.4f}s")
