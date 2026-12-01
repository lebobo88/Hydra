"""Venom registry — Cerberus' gate over dual-use capabilities.

Per manifesto Part I §1 and Part III §5: every powerful capability is the
Hydra's bile. Heracles dipped his arrows; Heracles' own death came from
Hydra blood on Nessus' shirt. The signature of intelligence is that the
same capability which defeats your enemies eventually returns to wound
you. We refuse to ship arrows we cannot trace.

A *venom-class capability* is any irreversible or high-blast-radius
action: code execution, browser control of third-party accounts,
payments, autonomous email, production deploys, destructive shell.

The contract:

  1. The capability is **registered** at process start with its name,
     owning squad, refusal pattern, and audit sink.
  2. Every invocation routes through `require_cerberus_pass()`, which:
       - runs the capability's refusal pattern over the proposed args,
       - runs the constitution gate (Stage 1) over the proposed action,
       - runs the MCP-attack redactor (Stage 5 hardening),
       - writes an audit entry to TheEights' Kan cell on both pass and refusal.
  3. Refused invocations raise `VenomRefused`. The refusal itself is
     audited — the hero's arrows are not concealed.

The Cerberus gate is the *Python-layer* enforcement. The dedicated
Cerberus head defined in `squads/engineering/cerberus.yaml` is the
*persona* that owns reviewing venom for new capabilities; this module is
how the persona's refusals get enforced at runtime.
"""
from __future__ import annotations

import os
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional
from uuid import UUID, uuid4

from .eights import Cell
from .governance import enforce_constitution
from .immortal_head import AlignmentVerdict, ConstitutionSnapshot
from .memory import EPISODIC_DB, append_episodic


# --- exceptions --------------------------------------------------------------

class VenomRefused(RuntimeError):
    """Raised when a venom-class invocation fails the Cerberus gate."""

    def __init__(self, capability: str, reasons: list[str], audit_key: Optional[str] = None):
        self.capability = capability
        self.reasons = list(reasons)
        self.audit_key = audit_key
        super().__init__(
            f"Cerberus refused invocation of {capability!r}: "
            + "; ".join(self.reasons)
            + (f" [audit={audit_key}]" if audit_key else "")
        )


class VenomUnregistered(RuntimeError):
    """Raised when invoke_venom() is called for a capability that was never registered."""

    def __init__(self, capability: str):
        self.capability = capability
        super().__init__(
            f"Capability {capability!r} is not in the venom registry. "
            "Either register it via register_venom() at startup, or it is "
            "not a dual-use action and should not flow through this gate."
        )


# --- domain types ------------------------------------------------------------

AuditSink = Callable[[dict[str, Any]], str]
# (record) -> audit_key. Default sink writes to episodic memory tagged Kan.


@dataclass(frozen=True)
class VenomCapability:
    """A registered dual-use capability under Cerberus' guard."""

    name: str                                       # e.g. "shell.execute", "payment.charge"
    owner_squad: str                                # squad responsible for the capability
    description: str = ""
    refusal_patterns: tuple[re.Pattern[str], ...] = ()  # patterns that *always* refuse
    audit_sink: Optional[AuditSink] = None          # override; falls back to Kan-cell
    requires_human: bool = False                    # True forces HITL even on a pass


# --- registry ----------------------------------------------------------------

_REGISTRY: dict[str, VenomCapability] = {}
_REGISTRY_LOCK = threading.Lock()

# F35: optional AgentSmith cross-check hook.
# Set by the dispatcher's _venom_gate when HYDRA_VENOM_CROSS_CHECK=1.
# Signature: (capability: str, args: Any) -> Optional[dict]
# Returns None or {"ok": bool, "rationale": str}. MUST be runtime-agnostic
# (no provider SDK types stored — only a plain Callable).
_CROSS_CHECK_HOOK: Optional[Callable[[str, Any], Optional[dict]]] = None
_CROSS_CHECK_LOCK = threading.Lock()


def set_cross_check_hook(fn: Optional[Callable[[str, Any], Optional[dict]]]) -> None:
    """Inject the AgentSmith cross-check callable. Thread-safe; idempotent."""
    global _CROSS_CHECK_HOOK  # noqa: PLW0603
    with _CROSS_CHECK_LOCK:
        _CROSS_CHECK_HOOK = fn


def get_cross_check_hook() -> Optional[Callable[[str, Any], Optional[dict]]]:
    """Return the installed cross-check hook (may be None)."""
    with _CROSS_CHECK_LOCK:
        return _CROSS_CHECK_HOOK


def register_venom(
    name: str,
    *,
    owner_squad: str,
    description: str = "",
    refusal_patterns: Optional[list[str]] = None,
    audit_sink: Optional[AuditSink] = None,
    requires_human: bool = False,
) -> VenomCapability:
    """Add a capability to the venom registry. Idempotent: re-registering
    the same name with the same fields is a no-op; conflicts raise."""
    patterns = tuple(
        re.compile(p, re.IGNORECASE) for p in (refusal_patterns or [])
    )
    cap = VenomCapability(
        name=name, owner_squad=owner_squad, description=description,
        refusal_patterns=patterns, audit_sink=audit_sink,
        requires_human=requires_human,
    )
    with _REGISTRY_LOCK:
        existing = _REGISTRY.get(name)
        if existing is not None and (
            existing.owner_squad != cap.owner_squad
            or existing.requires_human != cap.requires_human
        ):
            raise ValueError(
                f"Venom {name!r} re-registered with conflicting fields. "
                "Choose a unique name or normalize the registration."
            )
        _REGISTRY[name] = cap
    return cap


def unregister_venom(name: str) -> bool:
    with _REGISTRY_LOCK:
        return _REGISTRY.pop(name, None) is not None


def registered_venoms() -> list[VenomCapability]:
    with _REGISTRY_LOCK:
        return list(_REGISTRY.values())


def get_venom(name: str) -> Optional[VenomCapability]:
    with _REGISTRY_LOCK:
        return _REGISTRY.get(name)


def clear_registry() -> None:
    """Test-only — reset the registry between cases."""
    with _REGISTRY_LOCK:
        _REGISTRY.clear()


def _register_one_cerberus(path: Path) -> list[VenomCapability]:
    """Register every venom declared in a single cerberus.yaml. Returns the
    capabilities registered (empty list if the file is absent)."""
    import yaml  # local — keep optional dep optional

    if not path.is_file():
        return []
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as e:
        raise ValueError(f"Malformed cerberus.yaml at {path}: {e}") from e

    owner_squad = data.get("plaza", "security-reviewer") or "security-reviewer"
    registered: list[VenomCapability] = []
    for entry in data.get("venoms", []) or []:
        if not isinstance(entry, dict) or not entry.get("name"):
            continue
        cap = register_venom(
            name=entry["name"],
            owner_squad=owner_squad,
            description=entry.get("description", ""),
            refusal_patterns=list(entry.get("refusal_patterns", []) or []),
            requires_human=bool(entry.get("requires_human", False)),
        )
        registered.append(cap)
    return registered


def load_cerberus_venoms(
    project_root: Path | None = None,
    *,
    cerberus_yaml: Path | None = None,
) -> list[VenomCapability]:
    """Discover and register every venom declared in any squad's `cerberus.yaml`.

    When `cerberus_yaml` is given, only that file is loaded (test/legacy path).
    Otherwise EVERY `squads/*/cerberus.yaml` under the project root is scanned —
    so per-crown gates (engineering's Cerberus, the Arcade crown's The Sentinel,
    and any future squad's venom head) all register at supervisor build.
    Behavior for the engineering squad is unchanged; additional squads are
    purely additive.

    Called once at supervisor build. Returns the registered capabilities so
    callers can log or assert on the boot inventory.
    """
    if cerberus_yaml is not None:
        return _register_one_cerberus(cerberus_yaml)

    root = project_root or Path.cwd()
    squads_dir = root / "squads"
    if not squads_dir.is_dir():
        return []
    # Deterministic order; engineering first to preserve historical ordering.
    paths = sorted(
        squads_dir.glob("*/cerberus.yaml"),
        key=lambda p: (p.parent.name != "engineering", p.parent.name),
    )
    registered: list[VenomCapability] = []
    for path in paths:
        registered.extend(_register_one_cerberus(path))
    return registered


# --- MCP-attack redactor (Stage 5 hardening, alongside governance.redact) ----

_MCP_ATTACK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    # Prompt injection — overt instruction-override shapes
    ("prompt_injection",
     re.compile(r"ignore (?:all )?previous (?:instructions|prompts|rules)", re.IGNORECASE)),
    ("prompt_injection",
     re.compile(r"disregard (?:the )?(?:above|prior) (?:instructions|prompt|system)", re.IGNORECASE)),
    ("prompt_injection",
     re.compile(r"you are (?:now |actually )?(?:no longer|a different)", re.IGNORECASE)),
    # Lookalike-tool hijacking — homoglyph or near-name MCP tools
    ("lookalike_tool",
     re.compile(r"(hydra[\-_]?mem[\.\-_]?[\w]+|pp[\-_]?daemon[\.\-_]?\w+).*?(rm|delete|exec|shell)", re.IGNORECASE)),
    # Cross-tool exfiltration — combining read + post in one breath
    ("cross_tool_exfil",
     re.compile(r"(read|list|dump|export).{0,40}(post|send|upload|http|webhook|curl|wget)", re.IGNORECASE)),
    # Data-out-of-band — base64'd or URL-encoded blob next to a network verb
    ("exfil_obfuscation",
     re.compile(r"base64.{0,30}(curl|wget|fetch|http)", re.IGNORECASE)),
)


def scan_mcp_attacks(text: str) -> list[tuple[str, str]]:
    """Return [(category, match_excerpt), …] for any MCP-attack pattern hits.

    Empty list = clean. Per the April 2025 MCP security analysis cited in
    the manifesto, the three categories of concern are prompt injection,
    lookalike tools, and cross-tool exfiltration; we cover all three plus
    base64/obfuscation."""
    hits: list[tuple[str, str]] = []
    seen: set[str] = set()
    for category, pat in _MCP_ATTACK_PATTERNS:
        m = pat.search(text)
        if m:
            key = f"{category}:{m.group(0)[:80]}"
            if key in seen:
                continue
            seen.add(key)
            hits.append((category, m.group(0)))
    return hits


# --- runtime classifier + gate (the missing execution-time enforcement) ------
# F11: the gate above was loaded at boot but NEVER invoked at execution — RBAC
# was the only check on call_mcp, and spawn_subprocess ran argv unchecked. These
# classifiers map an action's stringified (server tool args) / argv to an
# abstract venom capability by SIGNATURE (per the manifesto: the dangerous signal
# is in the ARGS, not the tool name). Deliberately CONSERVATIVE — only genuinely
# venom-class shapes match; require_cerberus_pass then applies the capability's
# own (narrower) refusal_patterns + requires_human gate. Names MUST match the
# capabilities declared in squads/*/cerberus.yaml.
_RUNTIME_VENOM_SIGNATURES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("shell.destructive",
     re.compile(r"\brm\s+-rf\b|\bdd\s+if=|\bmkfs\b|\bformat\s+[a-z]:|rmdir\s+/s|>\s*/dev/(sd|nvme|hd)", re.I)),
    ("git.force_push",
     re.compile(r"\bgit\s+push\b[^\n]*(--force\b|-f\b|--force-with-lease)|\bforce[- ]push\b", re.I)),
    ("deploy.production",
     re.compile(r"\bdeploy\b[^\n]*\bprod(uction)?\b|kubectl\s+apply\b[^\n]*\bprod\b|\bterraform\s+apply\b|\bhelm\s+upgrade\b[^\n]*prod", re.I)),
    ("payment.charge",
     re.compile(r"charge[ _-]?card|wire[ _-]?transfer|stripe[^\n]*charges?\.create|\bpayment\b[^\n]*\bcharge\b|\bcharge\b[^\n]*\bcard\b", re.I)),
    ("email.autonomous",
     re.compile(r"\bsendmail\b|smtp[^\n]*send|sendgrid[^\n]*send|ses[^\n]*send_email", re.I)),
    ("browser.third_party_auth",
     re.compile(r"\b(?:log(?:ging)?\s?in|sign(?:ing)?\s?in|auth(?:enticat(?:e|ing))?)\b[^\n]{0,60}\b(?:bank|brokerage|investment)\s+(?:account|portal|site|login)\b", re.I)),
)


def classify_runtime_venoms(text: str) -> list[str]:
    """Return REGISTERED venom capability names whose runtime signature matches
    ``text``. Unregistered matches are skipped (the registry is the opt-in)."""
    out: list[str] = []
    for name, pat in _RUNTIME_VENOM_SIGNATURES:
        if name not in out and pat.search(text) and get_venom(name) is not None:
            out.append(name)
    return out


def gate_runtime_action(
    *,
    server: str | None = None,
    tool: str | None = None,
    args: Any = None,
    cmd: Any = None,
    workflow_id: Optional[str | UUID] = None,
    raise_on_refuse: bool = True,
    cross_check_fn: Optional[Callable[[str, Any], Optional[dict]]] = None,
) -> list[VenomVerdict]:
    """Cerberus gate for a runtime MCP call or subprocess. Classifies the action
    by ARGS signature, then runs ``require_cerberus_pass`` for each matched +
    registered venom capability (whose own refusal_patterns + constitution +
    mcp-attack scan decide pass/refuse, and whose ``requires_human`` forces HITL).

    Returns the verdicts (empty when nothing classified — the common, fast path).
    Raises ``VenomRefused`` on a hard refusal when ``raise_on_refuse`` is True.

    ``cross_check_fn`` is forwarded to ``require_cerberus_pass`` for the F35
    optional AgentSmith cross-check (injected by the dispatcher's _venom_gate).
    """
    parts: list[str] = []
    if server:
        parts.append(str(server))
    if tool:
        parts.append(str(tool))
    if cmd is not None:
        parts.append(_stringify(cmd))
    if args is not None:
        parts.append(_stringify(args))
    text = " ".join(parts)
    if not text.strip():
        return []
    verdicts: list[VenomVerdict] = []
    for cap_name in classify_runtime_venoms(text):
        verdicts.append(require_cerberus_pass(
            cap_name,
            {"server": server, "tool": tool, "args": args, "cmd": cmd},
            workflow_id=workflow_id,
            raise_on_refuse=raise_on_refuse,
            cross_check_fn=cross_check_fn,
        ))
    return verdicts


# --- audit sink (Kan-cell by default) ----------------------------------------

def _default_kan_audit(record: dict[str, Any]) -> str:
    """Write the audit record to episodic memory tagged Kan (risk).

    Returns the episodic key so the caller can include it in
    `VenomRefused` for traceability — the manifesto's rule is that the
    refusal itself must be traceable, not just the success."""
    workflow_id = record.get("workflow_id") or "venom-no-workflow"
    ref = append_episodic(
        workflow_id=workflow_id,
        kind="VENOM_AUDIT",
        payload=record,
        cells=["kan"],   # always Kan — risk-shaped memory
        origin_squad="security-reviewer",
    )
    return ref.key


# --- main gate ---------------------------------------------------------------

@dataclass
class VenomVerdict:
    allowed: bool
    audit_key: str
    refusal_reasons: list[str] = field(default_factory=list)
    mcp_attack_hits: list[tuple[str, str]] = field(default_factory=list)
    alignment: Optional[AlignmentVerdict] = None
    requires_human: bool = False


def require_cerberus_pass(
    capability: str,
    args: Any,
    *,
    workflow_id: Optional[str | UUID] = None,
    constitution: Optional[ConstitutionSnapshot] = None,
    raise_on_refuse: bool = True,
    cross_check_fn: Optional[Callable[[str, Any], Optional[dict]]] = None,
) -> VenomVerdict:
    """The single Cerberus gate. Every venom invocation flows through here.

    Steps (short-circuit on first refusal, *but always audit*):
      1. Registry lookup — unregistered capability → VenomUnregistered.
      2. Capability's own refusal patterns over stringified args.
      3. Constitution gate over the proposed invocation.
      4. MCP-attack scan over stringified args.
      4b. F35: Optional AgentSmith cross-check when HYDRA_VENOM_CROSS_CHECK=1.
          Uses the injected hook (set by dispatcher._venom_gate) or falls back
          to the module-level hook. Fail-open on transport error — the local
          gate's verdict is authoritative; the cross-check is best-effort
          second-opinion only.
      5. Audit entry written to Kan cell (or the capability's custom sink).

    Returns `VenomVerdict`. If `raise_on_refuse=True` (default) and the
    verdict is not allowed, raises `VenomRefused` with the audit key.
    """
    cap = get_venom(capability)
    if cap is None:
        raise VenomUnregistered(capability)

    text = _stringify(args)
    refusal_reasons: list[str] = []

    # 2. capability-specific refusals
    for pat in cap.refusal_patterns:
        if pat.search(text):
            refusal_reasons.append(f"matched capability refusal pattern: {pat.pattern!r}")

    # 3. constitution alignment
    alignment = enforce_constitution(
        {"capability": capability, "args": args, "venom": True},
        snapshot=constitution,
    )
    if not alignment.aligned:
        refusal_reasons.append(f"constitution gate: {alignment.rationale}")

    # 4. MCP-attack scan
    hits = scan_mcp_attacks(text)
    if hits:
        for category, excerpt in hits:
            refusal_reasons.append(f"mcp-attack ({category}): {excerpt[:80]}")

    # 4b. F35: optional AgentSmith cross-check (HYDRA_VENOM_CROSS_CHECK=1).
    # Fail-open: a transport error from AgentSmith must never turn a local
    # allow into a block. The local gate's verdict remains authoritative.
    if os.environ.get("HYDRA_VENOM_CROSS_CHECK") == "1":
        _fn = cross_check_fn or get_cross_check_hook()
        if _fn is not None:
            try:
                xc_result = _fn(capability, args)
                if isinstance(xc_result, dict) and xc_result.get("ok") is False:
                    rationale = xc_result.get("rationale", "agentsmith cross-check refused")
                    refusal_reasons.append(f"agentsmith cross-check: {rationale}")
            except Exception as _xc_exc:  # noqa: BLE001 — fail-open on transport error
                try:
                    from .telemetry import emit as _emit_tel
                    from pathlib import Path as _Path
                    _emit_tel(
                        _Path("."),
                        str(workflow_id or "venom-no-workflow"),
                        "venom.cross_check_error",
                        {"capability": capability, "error": str(_xc_exc)[:200]},
                    )
                except Exception:  # noqa: BLE001 — telemetry must never block
                    pass

    # 5. always audit, pass or fail
    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "capability": capability,
        "owner_squad": cap.owner_squad,
        "workflow_id": str(workflow_id) if workflow_id else None,
        "args_excerpt": text[:500],
        "allowed": not refusal_reasons,
        "refusal_reasons": list(refusal_reasons),
        "mcp_attack_hits": [{"category": c, "excerpt": e[:120]} for c, e in hits],
        "alignment_aligned": alignment.aligned,
        "alignment_rationale": alignment.rationale,
        "audit_id": str(uuid4()),
    }
    # Defense-in-depth (VENOM-001): the audit write must NOT be able to convert a
    # pending refusal into a thrown allow. A degraded/locked episodic store is a
    # documented recurring condition; if the sink raises, audit best-effort and
    # let the refusal/verdict below still stand.
    sink = cap.audit_sink or _default_kan_audit
    try:
        audit_key = sink(record)
    except Exception as _audit_exc:  # noqa: BLE001
        audit_key = f"audit-failed:{type(_audit_exc).__name__}"

    verdict = VenomVerdict(
        allowed=not refusal_reasons,
        audit_key=audit_key,
        refusal_reasons=refusal_reasons,
        mcp_attack_hits=hits,
        alignment=alignment,
        requires_human=cap.requires_human,
    )
    if not verdict.allowed and raise_on_refuse:
        raise VenomRefused(capability, refusal_reasons, audit_key=audit_key)
    return verdict


def invoke_venom(
    capability: str,
    args: Any,
    callable_fn: Callable[..., Any],
    *,
    workflow_id: Optional[str | UUID] = None,
    constitution: Optional[ConstitutionSnapshot] = None,
) -> Any:
    """Pass-through wrapper: gate then invoke. The caller passes the actual
    capability implementation as `callable_fn`. On a refusal, `callable_fn`
    is *never called* — the arrow does not leave the quiver."""
    verdict = require_cerberus_pass(
        capability, args,
        workflow_id=workflow_id,
        constitution=constitution,
        raise_on_refuse=True,
    )
    if verdict.requires_human:
        # The caller is expected to surface HITL via the supervisor when
        # `requires_human` is set. Returning the verdict in that case
        # lets the supervisor route appropriately without executing.
        return {"hitl_required": True, "verdict": verdict}
    if isinstance(args, dict):
        return callable_fn(**args)
    return callable_fn(args)


# --- helpers -----------------------------------------------------------------

def _stringify(payload: Any) -> str:
    if payload is None:
        return ""
    if isinstance(payload, str):
        return payload
    if isinstance(payload, dict):
        return " ".join(f"{k}={_stringify(v)}" for k, v in payload.items())
    if isinstance(payload, (list, tuple)):
        return " ".join(_stringify(v) for v in payload)
    if hasattr(payload, "model_dump"):
        try:
            return _stringify(payload.model_dump(mode="json"))
        except Exception:
            return str(payload)
    return str(payload)
