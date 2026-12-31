"""Hydra#285: the submit path reads a ``BudgetLedger`` for the dispatch ticket.

Hermetic: the dispatch-seam harness; no daemons, no network.
"""
from __future__ import annotations

import json

from hydra_core.state import BudgetLedger

from tests.test_dispatch_seam_w1_2 import (
    _eng_env, _eng_state, _install, _run_step, _run_submit, _ticket,
)


def test_ledger_model_snapshot_yields_ticket_budget(
        tmp_path, monkeypatch, capsys):
    state, _task = _eng_state()
    wf = str(state.workflow_id)
    _disp, sup = _install(monkeypatch, state, {})
    root, _target = _eng_env(monkeypatch, tmp_path)
    step = _run_step(root, wf, capsys)
    # The real checkpointer hands back the model, not its dict dump.
    sup.values["budget"] = BudgetLedger(budget_usd=5, spent_usd=3)

    res = _run_submit(root, wf, step["run_id"], "generate-0",
                      {"text": "edited foo.py", "cost_usd": 0.0, "model": "m"},
                      capsys)

    ticket = _ticket(root, wf, res["run_id"], res["host_action"]["call_key"])
    assert ticket["budget_usd"] == 5.0
    assert ticket["budget_remaining_usd"] == 2.0
    trace = (root / ".hydra" / wf / "trace.jsonl").read_text(encoding="utf-8")
    kinds = [json.loads(ln)["kind"] for ln in trace.splitlines() if ln.strip()]
    assert "dispatch.ticket_budget_derivation_failed" not in kinds
