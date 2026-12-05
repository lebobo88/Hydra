"""W3.4 (Hydra#97): the gate-clearing table covers the whole toolshed catalog."""

from __future__ import annotations

from hydra_core.gate_clearing import (
    GATE_CLEARING,
    GATE_KEYWORDS,
    GateClass,
    classify,
    is_gate_clearing,
)
from hydra_core.toolshed import build_default_shed


def _catalog() -> set[tuple[str, str]]:
    shed = build_default_shed()
    return {(s, e.name) for s, es in shed._catalog.items() for e in es}


def test_every_catalog_tool_is_classified() -> None:
    cat = _catalog()
    table = set(GATE_CLEARING)
    assert not (cat - table), f"missing from table: {sorted(cat - table)}"
    assert not (table - cat), f"stale in table: {sorted(table - cat)}"
    assert table == cat


def test_keyword_tools_are_explicitly_classified() -> None:
    unclassified = [
        (s, t)
        for (s, t) in sorted(_catalog())
        if any(k in t.lower() for k in GATE_KEYWORDS) and classify(s, t) is None
    ]
    assert not unclassified, f"keyword tools unclassified: {unclassified}"


def test_table_entries_are_well_formed() -> None:
    for key, cls in GATE_CLEARING.items():
        assert isinstance(cls, GateClass), key
        assert cls.reason, key
        if cls.kind == "gate_clearing":
            assert cls.verifier in {"gateway", "backend"}, key
        else:
            assert cls.kind == "not_gate_clearing" and cls.verifier is None, key


def test_unknown_tool_is_unclassified_and_not_gate_clearing() -> None:
    assert classify("nope", "nope") is None
    assert is_gate_clearing("nope", "nope") is False


def test_known_gate_clearers() -> None:
    for tool in ("hydra.workflow.resume", "hydra.workflow.budget"):
        cls = classify("hydra_control", tool)
        assert cls is not None and cls.kind == "gate_clearing", tool
        assert cls.verifier == "backend", tool

    cat = _catalog()
    examples = [
        ("eights", "eights.governance.hitl.resolve"),
        ("eights", "eights.evolution.approve"),
        ("eights", "eights.evolution.commit"),
        ("eights", "eights.evolution.reject"),
        ("eights", "eights.evolution.rollback"),
        ("eights", "eights.evolution.unfreeze"),
        ("eights", "eights.governance.breaker.reset"),
        ("agentsmith", "agentsmith.quarantine.release"),
        ("pp_harness", "force_unlock"),
        ("eights", "eights.constitution.attest"),
        ("eights", "eights.constitution.propose_amendment"),
        ("agentsmith", "agentsmith.constitution.attest"),
        ("agentsmith", "agentsmith.constitution.propose_amendment"),
        ("pp_harness", "review_evolution_proposal"),
    ]
    absent = [e for e in examples if e not in cat]
    print("issue examples absent from catalog:", absent)
    for srv, tool in examples:
        if (srv, tool) in cat:
            cls = classify(srv, tool)
            assert is_gate_clearing(srv, tool), (srv, tool)
            assert cls is not None and cls.verifier == "gateway", (srv, tool)

    # every eights / agentsmith gate-clearing entry is gateway-verified
    for (srv, tool), cls in GATE_CLEARING.items():
        if srv in {"eights", "agentsmith"} and cls.kind == "gate_clearing":
            assert cls.verifier == "gateway", (srv, tool)


def test_only_resume_and_budget_are_backend_verified() -> None:
    backend = {k for k, c in GATE_CLEARING.items() if c.verifier == "backend"}
    assert backend == {
        ("hydra_control", "hydra.workflow.resume"),
        ("hydra_control", "hydra.workflow.budget"),
    }, sorted(backend)
