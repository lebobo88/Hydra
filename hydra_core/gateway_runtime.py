"""Governed gateway call runtime (W3.1, Hydra#94).

``governed_call`` is the single governed path for a gateway tool call:

    (a) catalog check -> (b) RBAC -> (c) venom gate -> (d) no-daemons guard
    + injected backend -> (e) telemetry

Every refusal/deny uses ONE shape built by :func:`refusal`:
``{"ok": False, "error": {"code", "server", "tool", "reason"}}`` with code one
of ``gateway.catalog_refused``, ``gateway.rbac_denied``,
``gateway.venom_refused``, ``gateway.no_daemons``, ``gateway.identity_denied``
(the last also carries ``error.message``).

Backend outcome classification: a backend dict is a FAILURE when it has
``status == "failed"``, or ``ok is False``, or an ``error`` key with no
``result`` key; every other dict is a success. A failed dict is returned
unchanged and emits ``gateway.call.error``.

Telemetry: exactly one emission ATTEMPT per call (allow / deny / refuse /
error). Emission is fail-soft: if ``telemetry.emit`` raises, the exception is
swallowed and no second attempt is made, so delivery is not guaranteed in that
case. Any exception from the catalog, RBAC, venom or backend stage
(``asyncio.CancelledError`` included) emits one ``gateway.call.error`` and is
re-raised unchanged.

``boundary`` and ``telemetry`` are called via module attribute lookup so
monkeypatches take effect. No provider SDK or ``mcp`` import lives here.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping, Sequence

from hydra_core import boundary, gateway_baseline, telemetry

CATALOG_REFUSED = "gateway.catalog_refused"
RBAC_DENIED = "gateway.rbac_denied"
VENOM_REFUSED = "gateway.venom_refused"
NO_DAEMONS = "gateway.no_daemons"
IDENTITY_DENIED = "gateway.identity_denied"
OPERATOR_CAPABILITY_REQUIRED = "gateway.operator_capability_required"

EVENT_ALLOW = "gateway.call.allow"
EVENT_DENY = "gateway.call.deny"
EVENT_REFUSE = "gateway.call.refuse"
EVENT_ERROR = "gateway.call.error"
EVENT_WOULD_DENY = "gateway.identity.would_deny"

BackendFn = Callable[[str, str, dict[str, Any]], Awaitable[dict[str, Any]]]


@dataclass
class GatewayCallContext:
    """Per-gateway injected dependencies. ``squad_id=None`` means no identity
    stamping (RBAC is skipped under ``strict=False``)."""

    call_backend: BackendFn
    catalog: Mapping[str, set[str]] = field(default_factory=dict)
    squad_id: str | None = None
    packs: Mapping[str, Any] = field(default_factory=dict)
    handoffs: Sequence[Mapping[str, Any]] = ()
    call_mcp: Callable[..., dict[str, Any]] | None = None
    project_root: Path = field(default_factory=lambda: Path("."))
    workflow_id: str = "gateway"
    # W3.2 (Hydra#95): 'shadow' reports an RBAC deny as gateway.identity.would_deny
    # and continues; 'enforce' (default) denies as before.
    rbac_mode: str = "enforce"
    # W3.2 step 5: set by the gateway in enforce mode to the denial reason
    # (e.g. 'missing', 'bad_signature', 'no_squad'); governed_call refuses
    # before the catalog stage when it is set.
    identity_denial: str | None = None
    # W3.4 (Hydra#97): the operator capability token carried by the caller in
    # the reserved arg '_hydra_operator_capability' (popped by GatewayCore).
    operator_capability: Any = None


def refusal(code: str, server: str, tool: str, reason: str) -> dict[str, Any]:
    """The one shared refusal/deny shape."""
    return {"ok": False,
            "error": {"code": code, "server": server, "tool": tool, "reason": reason}}


#: Ticket-level mismatch reasons (the stamp verified; the ticket did not bind).
TICKET_LEVEL_REASONS: frozenset[str] = frozenset({
    "unknown_ticket", "bad_ticket_id", "expired", "agent_mismatch", "no_squad",
    "unknown_squad", "invalid_ticket", "ambiguous_candidates",
    "orchestrator_agent_type",
})


def identity_denial_message(reason: str) -> str:
    """D6 message for a denial reason."""
    if reason in TICKET_LEVEL_REASONS:
        return f"identity not bound: {reason}"
    return ("no valid identity stamp: the Hydra stamping hook is not active "
            f"(reason: {reason})")


def identity_refusal(server: str, tool: str, reason: str, message: str,
                     ctx: "GatewayCallContext | None" = None) -> dict[str, Any]:
    """Shared refusal shape, code ``gateway.identity_denied``; emits exactly
    one ``gateway.call.deny`` (fail-soft). ``error.reason`` is the machine
    reason; ``error.message`` is the D6 text."""
    out = refusal(IDENTITY_DENIED, server, tool, reason)
    out["error"]["message"] = message
    try:
        if ctx is not None:
            _emit(ctx, EVENT_DENY, server, tool, code=IDENTITY_DENIED,
                  reason=reason)
        else:
            telemetry.emit(Path("."), "gateway", EVENT_DENY,
                           {"server": server, "tool": tool, "squad_id": None,
                            "code": IDENTITY_DENIED, "reason": reason})
    except BaseException:  # noqa: BLE001 - fail-soft like _emit
        pass
    return out


def _is_failure(result: Any) -> bool:
    if not isinstance(result, dict):
        return False
    if result.get("status") == "failed" or result.get("ok") is False:
        return True
    return "error" in result and "result" not in result


def _emit(ctx: GatewayCallContext, name: str, server: str, tool: str, **extra: Any) -> None:
    """One emission attempt; failures are swallowed (fail-soft)."""
    try:
        telemetry.emit(ctx.project_root, ctx.workflow_id, name,
                       {"server": server, "tool": tool,
                        "squad_id": ctx.squad_id, **extra})
    except BaseException:  # noqa: BLE001 - telemetry must never mask the outcome; BaseException so a CancelledError from emit cannot reach governed_call's outer handler (no second emission, no outcome change)
        pass


def emit_event(ctx: GatewayCallContext, name: str, payload: Mapping[str, Any]) -> None:
    """One fail-soft identity-event emission attempt with an exact payload."""
    try:
        telemetry.emit(ctx.project_root, ctx.workflow_id, name, dict(payload))
    except BaseException:  # noqa: BLE001 - same fail-soft contract as _emit
        pass


def _gate_clearing_stage(
    server: str, tool: str, args: dict[str, Any], ctx: GatewayCallContext,
) -> dict[str, Any] | None:
    """Return a refusal dict, or None to continue. Never logs the token."""
    from hydra_core import gate_clearing

    cls = gate_clearing.classify(server, tool)
    if cls is None:
        out = refusal(OPERATOR_CAPABILITY_REQUIRED, server, tool, "unclassified")
        _emit(ctx, EVENT_REFUSE, server, tool, code=OPERATOR_CAPABILITY_REQUIRED)
        return out
    if cls.kind != "gate_clearing":
        return None
    if cls.verifier == "backend":
        _emit(ctx, "gateway.gate_clearing.delegated", server, tool)
        return None
    # verifier == 'gateway' (any other value fails closed through the verifier)
    from hydra_core.auth.capability import (
        operator_key_configured, verify_operator_capability)
    wf = args.get("workflow_id") if isinstance(args, dict) else None
    expected_wf = wf if isinstance(wf, str) else "gateway"
    if not operator_key_configured():
        verdict: dict[str, Any] = {"valid": False, "reason": "no operator key"}
    else:
        verdict = verify_operator_capability(
            ctx.operator_capability,
            expected_capability="gateway.gate_clear",
            expected_workflow_id=expected_wf,
            expected_resource_id=f"{server}/{tool}",
        )
    if cls.verifier != "gateway" or not verdict.get("valid"):
        out = refusal(OPERATOR_CAPABILITY_REQUIRED, server, tool,
                      str(verdict.get("reason") or "invalid capability"))
        _emit(ctx, EVENT_REFUSE, server, tool, code=OPERATOR_CAPABILITY_REQUIRED)
        return out
    _emit(ctx, "gateway.gate_clearing.verified", server, tool,
          actor_id=verdict.get("actor_id"), jti=verdict.get("jti"))
    return None


async def governed_call(
    server: str, tool: str, args: dict[str, Any], ctx: GatewayCallContext,
) -> dict[str, Any]:
    try:
        if ctx.identity_denial is not None:
            return identity_refusal(
                server, tool, ctx.identity_denial,
                identity_denial_message(ctx.identity_denial), ctx)

        if tool not in ctx.catalog.get(server, ()):
            out = refusal(CATALOG_REFUSED, server, tool,
                          f"tool {tool!r} is not in the catalog for server {server!r}")
            _emit(ctx, EVENT_REFUSE, server, tool, code=CATALOG_REFUSED)
            return out

        # W3.4 (Hydra#97): gate-clearing capability stage. Runs after the
        # catalog check and before RBAC / venom / the no-daemons guard.
        gate_refusal = _gate_clearing_stage(server, tool, args, ctx)
        if gate_refusal is not None:
            return gate_refusal

        # W3.2 step 4: centrally granted baseline (read-only memory + own shim)
        # skips check_tool_rbac in both rbac_mode values.
        if ctx.squad_id is not None and gateway_baseline.baseline_allows(
                ctx.squad_id, server, tool):
            reason = None
        else:
            reason = boundary.check_tool_rbac(
                server, tool, ctx.squad_id,
                packs=ctx.packs, handoffs=ctx.handoffs, strict=False,
            )
        if reason is not None:
            if ctx.rbac_mode == "shadow":
                emit_event(ctx, EVENT_WOULD_DENY, {
                    "server": server, "tool": tool,
                    "squad_id": ctx.squad_id, "reason": reason})
            else:
                out = refusal(RBAC_DENIED, server, tool, reason)
                _emit(ctx, EVENT_DENY, server, tool, code=RBAC_DENIED)
                return out

        rejection = boundary.venom_gate(
            server=server, tool=tool, args=args, call_mcp=ctx.call_mcp,
        )
        if rejection is not None:
            out = refusal(VENOM_REFUSED, server, tool,
                          str(rejection.get("error") or "venom gate refused"))
            _emit(ctx, EVENT_REFUSE, server, tool, code=VENOM_REFUSED)
            return out

        if os.environ.get("HYDRA_TEST_NO_DAEMONS") == "1":
            out = refusal(NO_DAEMONS, server, tool,
                          "backend calls are disabled (HYDRA_TEST_NO_DAEMONS=1)")
            _emit(ctx, EVENT_REFUSE, server, tool, code=NO_DAEMONS)
            return out

        result = await ctx.call_backend(server, tool, args)
        if _is_failure(result):
            _emit(ctx, EVENT_ERROR, server, tool, outcome="backend_failed")
        else:
            _emit(ctx, EVENT_ALLOW, server, tool)
        return result
    except BaseException as exc:
        _emit(ctx, EVENT_ERROR, server, tool, outcome="exception",
              exc_type=type(exc).__name__)
        raise
