"""Curated CLI verbs for hydra_control tools that have no `hydra` subcommand
(W3.4 step 6, Hydra#97), plus the operator-only `hydra capability mint`.

``CONTROL_TOOL_TO_CLI`` is an explicit table: every key of
``mcp_servers/hydra_control/server.py::_tool_handlers()`` maps to the EXISTING
``hydra_core.cli`` subcommand that already covers it, or to ``None`` when no
subcommand does. Each ``None`` entry gets exactly one thin curated verb below
that calls the SAME ``_tool_handlers()`` closure the MCP tool runs (never a
second implementation) and prints its dict as JSON. No gate-clearing verb is
curated: the gate-clearing tools (resume, budget) keep their existing verbs.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Callable, Optional

# control tool -> existing top-level subcommand (or "group sub"), or None when
# no subcommand covers it. Each mapping was decided from the argparse subparser
# definitions in hydra_core/cli.py main() (line numbers at W3.4 step 6):
#   run (9147) plan (9189) step (9214) submit-host-result (9220)
#   finalize (9230) resume (9266) ingest (9315) budget (9373) squads (9146)
#   sweep-worktrees (9254, dry-run by default) repo list (9492)
CONTROL_TOOL_TO_CLI: dict[str, Optional[str]] = {
    "hydra.control.ping": None,
    "hydra.workflow.launch": "run",
    "hydra.workflow.plan": "plan",
    "hydra.workflow.step": "step",
    "hydra.workflow.submit_host_result": "submit-host-result",
    "hydra.workflow.finalize": "finalize",
    "hydra.workflow.resume": "resume",
    "hydra.workflow.submit_envelopes": "ingest",
    "hydra.workflow.budget": "budget",
    "hydra.cockpit.audit": None,
    "hydra.venom.cross_check": None,
    "hydra.squad.list": "squads",
    "hydra.repo.list": "repo list",
    "hydra.repo.resolve": None,
    "hydra.worktree.sweep_status": "sweep-worktrees",
    "hydra.envelope.record": None,
    "hydra.telemetry.tail": None,
    "hydra.consult.open": "consult open",
    "hydra.consult.close": "consult close",
    "hydra.consult.list": "consult list",
}

# curated verb -> the control tool whose handler it wraps (one per None entry).
CURATED_VERBS: dict[str, str] = {
    "ping": "hydra.control.ping",
    "cockpit-audit": "hydra.cockpit.audit",
    "venom-cross-check": "hydra.venom.cross_check",
    "repo-resolve": "hydra.repo.resolve",
    "envelope-record": "hydra.envelope.record",
    "telemetry-tail": "hydra.telemetry.tail",
}

CAPABILITY_CMD = "capability"
CAPABILITY_TTL_DEFAULT_S = 900


def _control_handlers() -> dict[str, Callable[[dict[str, Any]], dict[str, Any]]]:
    try:
        from mcp_servers.hydra_control import server
    except ImportError:  # run from a cwd where the repo root is not importable
        from pathlib import Path
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from mcp_servers.hydra_control import server
    return server._tool_handlers()


def register(sub: Any) -> None:
    """Add the curated verbs and `capability mint` to the top-level subparsers."""
    sub.add_parser("ping", help="Liveness probe (hydra.control.ping).")

    ca = sub.add_parser("cockpit-audit", help="File a cockpit_write audit envelope (hydra.cockpit.audit).")
    ca.add_argument("--action")
    ca.add_argument("--actor")
    ca.add_argument("--project-name", dest="audit_project",
                    help="Project label (the global --project is the project root).")
    ca.add_argument("--trace-id", dest="trace_id")
    ca.add_argument("--workflow-id", dest="workflow_id")
    ca.add_argument("--option")
    ca.add_argument("--detail")

    vc = sub.add_parser("venom-cross-check", help="Run the Cerberus venom gate (hydra.venom.cross_check).")
    vc.add_argument("--capability")
    vc.add_argument("--args-json", dest="args_json", metavar="JSON",
                    help="JSON value passed as the capability context.")

    rr = sub.add_parser("repo-resolve", help="Resolve an allow-listed repo id to its path (hydra.repo.resolve).")
    rr.add_argument("repo_id")

    er = sub.add_parser("envelope-record", help="Validate and record an envelope (hydra.envelope.record).")
    er.add_argument("--kind")
    er.add_argument("--from-squad", dest="from_squad")
    er.add_argument("--to-squad", dest="to_squad")
    er.add_argument("--workflow-id", dest="workflow_id")
    er.add_argument("--payload-json", dest="payload_json", metavar="JSON")
    er.add_argument("--fields-json", dest="fields_json", metavar="JSON",
                    help="JSON object of extra type-specific envelope fields.")

    tt = sub.add_parser("telemetry-tail", help="Tail workflow trace events (hydra.telemetry.tail).")
    tt.add_argument("--workflow-id", dest="workflow_id")
    tt.add_argument("--limit", type=int)
    tt.add_argument("--since")

    cap_p = sub.add_parser(CAPABILITY_CMD, help="Operator-only capability tooling.")
    cap_sub = cap_p.add_subparsers(dest="capcmd", required=True)
    mint = cap_sub.add_parser("mint", help="Mint a gateway gate-clearing capability token (operator only).")
    mint.add_argument("--server", required=True)
    mint.add_argument("--tool", required=True)
    mint.add_argument("--workflow-id", dest="workflow_id", default=None)
    mint.add_argument("--ttl", type=int, default=CAPABILITY_TTL_DEFAULT_S, metavar="SECONDS")


def _parse_json_flag(raw: Optional[str]) -> tuple[bool, Any]:
    if raw is None:
        return True, None
    try:
        return True, json.loads(raw)
    except (TypeError, ValueError):
        return False, None


def _build_args(cmd: str, ns: argparse.Namespace) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """Translate parsed flags into the handler's args dict (None values dropped)."""
    if cmd == "ping":
        return {}, None
    if cmd == "cockpit-audit":
        raw = {"action": ns.action, "actor": ns.actor, "project": ns.audit_project,
               "trace_id": ns.trace_id, "workflow_id": ns.workflow_id,
               "option": ns.option, "detail": ns.detail}
    elif cmd == "venom-cross-check":
        ok, ctx = _parse_json_flag(ns.args_json)
        if not ok:
            return None, "invalid_json: --args-json"
        raw = {"capability": ns.capability, "args": ctx}
    elif cmd == "repo-resolve":
        raw = {"repo_id": ns.repo_id}
    elif cmd == "envelope-record":
        ok, payload = _parse_json_flag(ns.payload_json)
        if not ok:
            return None, "invalid_json: --payload-json"
        ok, fields = _parse_json_flag(ns.fields_json)
        if not ok or not (fields is None or isinstance(fields, dict)):
            return None, "invalid_json: --fields-json"
        raw = {**(fields or {}), "kind": ns.kind, "from_squad": ns.from_squad,
               "to_squad": ns.to_squad, "workflow_id": ns.workflow_id,
               "payload": payload}
    else:  # telemetry-tail
        raw = {"workflow_id": ns.workflow_id, "limit": ns.limit, "since": ns.since}
    return {k: v for k, v in raw.items() if v is not None}, None


def _print(payload: Any) -> None:
    from .cli import _cli_json_dumps
    print(_cli_json_dumps(payload, indent=2))


def _cmd_curated(ns: argparse.Namespace) -> int:
    args, err = _build_args(ns.cmd, ns)
    if err is not None:
        _print({"ok": False, "error": err})
        return 1
    result = _control_handlers()[CURATED_VERBS[ns.cmd]](args or {})
    _print(result)
    return 0 if result.get("ok", True) else 1


def _refuse(code: str) -> int:
    print(f"capability mint: refused ({code}); no token issued.", file=sys.stderr)
    return 1


def _cmd_capability_mint(ns: argparse.Namespace) -> int:
    """Print ONLY the token JSON for `_hydra_operator_capability`, else refuse
    (non-zero exit, nothing on stdout)."""
    from . import gate_clearing
    from .auth import capability as cap

    operator = os.environ.get("HYDRA_OPERATOR_ID", "")
    if not operator or operator == "unknown":
        return _refuse("operator_identity_required")
    if not cap.operator_key_configured():
        return _refuse("no_operator_key")
    cls = gate_clearing.classify(ns.server, ns.tool)
    if cls is None or cls.kind != "gate_clearing" or cls.verifier != "gateway":
        return _refuse("not_gateway_gate_clearing")
    if ns.ttl <= 0:
        return _refuse("invalid_ttl")
    token = cap.mint_capability({
        "v": 1,
        "actor_id": operator,
        "actor_kind": "human",
        "capability": "gateway.gate_clear",
        "resource_id": f"{ns.server}/{ns.tool}",
        "workflow_id": ns.workflow_id or "gateway",
        "ttl_seconds": ns.ttl,
    })
    sig = token.get("sig") or {}
    if sig.get("degraded") or not sig.get("value"):
        return _refuse("degraded_signature")
    from .strict_json import dumps_strict
    print(dumps_strict(token, label="capability_mint"))
    return 0


def handles(cmd: str) -> bool:
    return cmd in CURATED_VERBS or cmd == CAPABILITY_CMD


def run(ns: argparse.Namespace) -> int:
    if ns.cmd == CAPABILITY_CMD:
        return _cmd_capability_mint(ns)
    return _cmd_curated(ns)
