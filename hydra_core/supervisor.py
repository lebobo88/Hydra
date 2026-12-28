"""LangGraph supervisor graph for Hydra.

Phase machine (8 nodes):
    intake → planner → approval(?) → dispatch → judge_per_squad → synthesis → judge_synthesis → postcheck → done

`interrupt_before` is set on approval, synthesis, and judge_synthesis,
so HITL via Claude Code's `/hydra:approve <workflow_id>` resumes the run.

The graph is built lazily — discovers squads from the registry and adds one
squad-node per pack so the graph is self-describing.
"""
from __future__ import annotations

import os
import re
import threading
import weakref
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Literal, Optional
from uuid import uuid4

from . import boundary as _boundary
from .eights.attestation import EightsAttestor
from .governance import (
    charge_and_gate,
    charge_and_gate_repo,
    enforce_governance,
    GovernanceVerdict,
    record_cost,
    redact_for_squad_boundary,
    should_block_for_budget,
    should_downgrade_model,
)
from .heads import cathedral_name, crown_label_for_squad, heads_in_crown
from .immortal_head import load_constitution
from .judge import dispatch_judge, dispatch_judge_with_fallback, route_judge, load_policy
from .judge.dispatcher import (
    CritiqueClient, JudgeDispatchError, NoOpCritiqueClient, _unjudgeable_verdict,
)
from .judge.policy import JudgePolicy
from .judge.reflexion import MAX_RETRY_INDEX, effective_max_retry_index, package_retry
from .judge.registry import get_rubric
from .judge.schemas import JudgeVerdict
from .strict_json import find_non_finite_field
from .plan_artifact import sum_finite_budgets
from .plan_triage import triage_plan
from .router import RESERVED_META_SQUADS, RoutingDecision, classify_intent, compute_tool_scope
from .telemetry import emit as emit_trace
from .venom import load_cerberus_venoms
from .schemas import (
    CSuiteDecisionPacket,
    DecisionRecord,
    HITLRequest,
    HydraEnvelope,
    Plan,
    ProposedTask,
    validate_envelope,
)
from .squad_loader import SquadPack, discover_squads
from .fleet import dispatch_fleet
from .squad_node import (
    Dispatcher,
    SquadResult,
    coerce_untrusted_cost,
    coerce_untrusted_count,
    execute_squad,
)
from .state import (
    BudgetLedger,
    HydraState,
    TaskState,
    make_checkpoint_serde,
    plan_barrier_active,
    plan_gate_approve_evidence,
    plan_max_revisions,
    plan_revision_ceiling_reached,
    plan_deps_satisfied,
    task_eligible_for_dispatch,
)


# --- LangGraph is an optional runtime dependency. If missing we still expose
# --- the pure-function graph so unit tests run.
try:
    from langgraph.graph import StateGraph, END  # type: ignore
    from langgraph.checkpoint.sqlite import SqliteSaver  # type: ignore
    _HAS_LANGGRAPH = True
except ImportError:                                                        # pragma: no cover
    StateGraph = None                                                       # type: ignore
    SqliteSaver = None                                                      # type: ignore
    END = "__END__"                                                         # type: ignore
    _HAS_LANGGRAPH = False


def _plan_phase_enabled() -> bool:
    """HYDRA_PLAN_PHASE feature flag. Default ON (P5b flip).

    P5a/P5b (graph topology + planner seeding + ingest PLAN materialisation +
    CLI --rigor/--modify-plan surfaces) now ship ON by default: the plan
    phase is the standard path unless explicitly disabled. Disable spelling
    is "0" (mirrors the disable value tests already use for opt-out; "0" is
    unambiguous and cannot be produced by an accidental truthy string the way
    an empty-string or "false"-vs-"False" convention could). Any other value,
    INCLUDING AN UNSET/EMPTY VAR, means on -- the flag must be explicitly and
    deliberately disabled, not silently defaulted off by an unset shell
    variable, so an operator (or a stale CI job) cannot accidentally regress
    to legacy behaviour just by forgetting to export something.
    """
    return os.environ.get("HYDRA_PLAN_PHASE") != "0"


# D3 (Hydra#69 part 3): plan-gate verdict critique max length before
# `plan_detail["verdict_critique"]` is cut with a trailing marker. Keeps
# `plan_detail`'s JSON size bounded (checkpoint/trace/MCP-visible) the same
# way every other truncated field in this module is, while still giving the
# operator/downstream renderers real critique text instead of nothing.
_PLAN_CRITIQUE_MAX_CHARS = 2000
_PLAN_CRITIQUE_TRUNCATION_MARKER = "\n...[truncated]"


def _truncate_plan_critique(critique_md: Any) -> Optional[str]:
    """D3: bound `verdict_critique` for `plan_detail`. Never returns a
    non-string (strict-JSON safety) -- `None` in, `None` out.
    """
    if not isinstance(critique_md, str) or not critique_md:
        return None
    if len(critique_md) <= _PLAN_CRITIQUE_MAX_CHARS:
        return critique_md
    cut_at = _PLAN_CRITIQUE_MAX_CHARS - len(_PLAN_CRITIQUE_TRUNCATION_MARKER)
    cut_at = max(0, cut_at)
    return critique_md[:cut_at] + _PLAN_CRITIQUE_TRUNCATION_MARKER


# RC1 — delegation routing: which squad consumes each emitted envelope type
# when the producing orchestrator (e.g. rlm-gaming) does not name an explicit
# target_squad. DEV_TASK/PRD/ARCH_RFC -> engineering (pair-programmer);
# CREATIVE_BRIEF/SHOT_LIST/ASSET_JOB -> garland (RLM-Creative / Helios).
#
# P5b: PLAN is deliberately ABSENT from this map. A PLAN does not forward to
# a squad -- it is consumed by the graph itself (node_plan_judge / node_plan_
# gate). `hydra_core.ingest.dispatch_ingested_envelopes`'s PLAN branch
# returns before it ever reaches `_resolve_forward_target`, so an entry here
# would never be read. Do not add one "for completeness" -- an unread map
# entry is exactly the kind of fiction this feature exists to close.
# CONSULT_NOTE is deliberately absent: it is a read-only consult ledger note, never forwarded to a squad.
_FORWARD_TARGET_BY_TYPE: dict[str, str] = {
    "DEV_TASK": "engineering",
    "PRD": "engineering",
    "ARCH_RFC": "engineering",
    "CREATIVE_BRIEF": "garland",
    "SHOT_LIST": "garland",
    "ASSET_JOB": "garland",
}


def _env_positive_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "")
    if not raw:
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _resolve_forward_target(env: "Any", producer_slug: str) -> "str | None":
    """Resolve the squad an emitted delegation envelope should forward to.

    An explicit ``target_squad`` (when it names a real, non-producer squad) wins;
    otherwise fall back to the type map. Returns None for a self-forward
    (target == producer) so the single forwarding sweep cannot loop.
    """
    explicit = getattr(env, "target_squad", None)
    etype = getattr(env, "type", None)
    valid_targets = set(_FORWARD_TARGET_BY_TYPE.values())
    # Honor an explicit target only when it is a recognised delegation target;
    # otherwise fall back to the type map (a stray target_squad like "hydra"
    # must not suppress the correct default).
    if explicit in valid_targets and explicit != producer_slug:
        return explicit
    target = _FORWARD_TARGET_BY_TYPE.get(etype)
    if not target or target == producer_slug:
        return None
    return target


def _extract_squad_cost(result: "Any") -> tuple[float, int, str]:
    """FS-4 — extract cost from a SquadResult.

    _via_mcp stores artifacts as:
        {"kind": "pp_run", "ref": run_id, "raw": <outer_mcp_envelope>, ...}

    The outer MCP envelope returned by MCPStdioDispatcher is:
        {"status": "done", "tool": "start_run", "result": {"cost_usd": ..., ...}}

    So the cost fields live under raw["result"], NOT in raw itself. We unwrap
    raw -> inner = raw.get("result", raw) and read from inner. This covers
    both the real dispatcher (which wraps in "result") and test stubs that
    put cost fields at the top level (raw == inner in that case).

    Fields (in priority order):
      - cost_usd  (float) — preferred
      - cost      (float) — alias used by some pp versions
      - tokens_in + tokens_out (int) — preferred token counts
      - tokens    (int) — aggregate alias

    Defaults to (0.0, 0, "unmeasured") when no cost field is found (or every
    cost field found was non-finite/unparseable -- see below); caller emits
    "cost_unavailable" trace. Always call record_cost even on 0/0 so
    the ledger is monotonically updated on every squad invocation.

    Cross-vendor judge finding (this round, HIGH): `inner["cost_usd"]` and
    `drive_loop["cost_usd"]` are BOTH vendor-controlled (pp_harness's own
    `start_run` response, and the headless drive loop's accumulated total,
    which is itself built from Claude/Codex/Agy reports) -- the same class
    of exposure as every other vendor cost entry in this thread. Both are
    coerced through `squad_node.coerce_untrusted_cost`/`coerce_untrusted_count`
    (coerce-then-check, so a hostile JSON STRING like `"NaN"` is caught the
    same way a real non-finite float is), and the returned THIRD element,
    `cost_source`, is `"measured"` only if at least one contributing report
    coerced to a genuine finite value; `"unmeasured"` if NONE did -- so a
    stage whose only cost reports were rejected is never silently charged
    (and ledgered) as a measured $0.00. Every caller of this function must
    forward `cost_source` to `charge_and_gate`/`charge_and_gate_repo`'s
    `source=` parameter (never leave it at the "measured" default) so
    `state.budget.unmeasured_stages` -- the auditable signal this whole fix
    exists to keep truthful -- actually increments.
    """
    usd: float = 0.0
    tokens: int = 0
    any_measured_inner = False
    drive_loop_present = False
    drive_loop_measured = False
    for artifact in getattr(result, "artifacts", []):
        if not isinstance(artifact, dict):
            continue
        if artifact.get("kind") != "pp_run":
            continue
        raw = artifact.get("raw") or {}
        if not isinstance(raw, dict):
            continue
        # Fix 3: unwrap the outer MCP envelope — cost fields live under "result".
        inner = raw.get("result", raw)
        if not isinstance(inner, dict):
            inner = raw
        # Prefer cost_usd; fall back to cost
        if "cost_usd" in inner:
            c, src = coerce_untrusted_cost(inner["cost_usd"])
            usd = max(usd, c)
            any_measured_inner = any_measured_inner or src == "measured"
        elif "cost" in inner:
            c, src = coerce_untrusted_cost(inner["cost"])
            usd = max(usd, c)
            any_measured_inner = any_measured_inner or src == "measured"
        # Token counts
        tok_raw = 0
        if "tokens_in" in inner or "tokens_out" in inner:
            tok_raw = (coerce_untrusted_count(inner.get("tokens_in"))
                       + coerce_untrusted_count(inner.get("tokens_out")))
        elif "tokens" in inner:
            tok_raw = coerce_untrusted_count(inner["tokens"])
        tokens = max(tokens, tok_raw)

        # F6: a DRIVEN engineering run captures the real codegen + critique cost
        # inside the headless drive loop (start_run, read above, only SCAFFOLDS at
        # cost 0). That total is surfaced on the artifact as `drive_loop`. Without
        # this, charge_and_gate received 0.0 for every engineering dispatch and
        # the 80% tier-downgrade / 100% HITL-block tripwires never armed.
        dl = artifact.get("drive_loop")
        if isinstance(dl, dict) and (
            "cost_usd" in dl or "tokens_in" in dl or "tokens_out" in dl
        ):
            drive_loop_present = True
            c, src = coerce_untrusted_cost(dl.get("cost_usd"))
            # `dl["cost_usd"]` is the drive loop's ALREADY-coerced running
            # total (see `squad_node.coerce_untrusted_cost`'s per-candidate
            # use) -- a genuine positive amount always means real measured
            # money. But `dl["cost_usd"] == 0.0` is AMBIGUOUS on its own: it
            # is indistinguishable between "nothing was spent" and "every
            # contributing vendor report was rejected as non-finite" (both
            # sum to 0.0). `unmeasured_count` (bumped by `squad_node`'s
            # accumulators whenever a report was rejected) resolves that
            # ambiguity -- a $0.00 total with at least one rejected report
            # is "unmeasured", never a false "measured $0.00".
            if c == 0.0 and src == "measured" and (dl.get("unmeasured_count") or 0) > 0:
                src = "unmeasured"
            usd = max(usd, c)
            drive_loop_measured = drive_loop_measured or src == "measured"
            dl_tok = (coerce_untrusted_count(dl.get("tokens_in"))
                      + coerce_untrusted_count(dl.get("tokens_out")))
            tokens = max(tokens, dl_tok)
    # Cross-vendor judge finding (follow-up round, MEDIUM): `start_run`'s
    # own scaffold-only response ALWAYS reports a finite `cost_usd` (`0.0`
    # when it merely scaffolds -- see the F6 comment above), which
    # `coerce_untrusted_cost` correctly resolves as "measured" (it IS a
    # genuine, if uninformative, number). OR-ing that into a single
    # `any_measured` flag meant a driven stage whose REAL cost (the drive
    # loop's, reconciled above) was entirely rejected still got labeled
    # "measured" overall, because the scaffold placeholder alone was always
    # enough to satisfy the OR -- exactly the outcome this whole provenance
    # thread exists to prevent. Once a drive loop is present, IT is the
    # authoritative source for whether this stage's real cost was measured
    # (the inner scaffold value never represents the driven work's actual
    # spend); only fall back to the inner-only flag for the legacy
    # scaffold-only (non-driven) dispatch path, where inner IS the whole
    # story.
    if drive_loop_present:
        cost_source = "measured" if drive_loop_measured else "unmeasured"
    else:
        cost_source = "measured" if any_measured_inner else "unmeasured"
    return usd, tokens, cost_source


_NON_FINITE_FIELD_RE = re.compile(r"non-finite value at (\S+?);")


def _unjudgeable_field_path(critique_md: str | None) -> str:
    """Pull the offending field path out of an unjudgeable verdict's
    `critique_md` (which threads `strict_json.dumps_strict`'s ValueError
    message — see `judge.dispatcher._unjudgeable_verdict`'s docstring) so an
    unjudgeable HITL summary can name the field directly instead of forcing
    the operator to read a 200-char critique excerpt. Falls back to
    `"<unknown field>"` if the pattern is not found (e.g. a future failure
    mode that isn't a non-finite value at all).

    Cross-vendor judge finding (this round, item 2 MEDIUM): both unjudgeable
    HITL sites (`node_judge_per_squad`, `node_judge_synthesis`) need the same
    remediation message — "fix it at source and re-ingest / start a new
    run" — and both need to name the field so that message is actionable.
    """
    text = critique_md or ""
    m = _NON_FINITE_FIELD_RE.search(text)
    return m.group(1) if m else "<unknown field>"


def _verdict_outcome(record: dict) -> object:
    """Read a verdict's `outcome`, checked at the top level first and then
    inside a nested `payload` dict (some transports wrap verdict fields in a
    `payload` envelope rather than flattening them). Returns `None` if
    neither location carries the field, which is intentionally distinct from
    any real outcome string so it never accidentally compares equal to
    `"unjudgeable"`.

    Cross-vendor judge finding (this round, item 1 HIGH): the id-collision
    guard below must never miss an unjudgeable outcome just because a caller
    nested it under `payload`.
    """
    outcome = record.get("outcome")
    if outcome is not None:
        return outcome
    payload = record.get("payload")
    if isinstance(payload, dict):
        return payload.get("outcome")
    return None


# Matched at the start only: the gate's own opening words name what it showed.
# The same words quoted later, inside a model-written critique, name nothing.
_LEGACY_GATE_RUBRIC_RE = re.compile(
    r"(Per-squad judge|Judge verdict) FAIL on rubric (\S+?)\.(?:\s|$)")
_LEGACY_GATE_OPENING = {"judge_per_squad": "Per-squad judge",
                        "judge_synthesis": "Judge verdict"}


def _verdict_id(value: object) -> str | None:
    """A verdict id that can identify one verdict, else None. A missing id
    must never become the string "None" and match another missing id."""
    text = "" if value is None else str(value)
    return text if text.strip() and text != "None" else None


def _fail_must_gate(verdict: dict[str, Any], policy: JudgePolicy) -> bool:
    """The one severity check for judge gates.

    A `fail` gates when its rubric is HITL-severity, or cannot be classified:
    not a non-empty stripped string, or unknown to the rubric registry. A
    registered rubric outside `hitl_on_fail` does not gate.
    """
    if verdict.get("outcome") != "fail":
        return False
    rubric = verdict.get("rubric_id")
    if not isinstance(rubric, str) or not rubric or rubric != rubric.strip():
        return True
    if policy.is_hitl_severity(rubric):
        return True
    try:
        get_rubric(rubric)
    except KeyError:
        return True
    return False


def _reject_only_if_uncoverable(gate: dict[str, Any]) -> None:
    """A judge gate that covers no verdict cannot be overridden: approving it
    would cover nothing and the same gate would open again."""
    if gate["verdict_ids"]:
        return
    gate["options"] = ["reject"]
    gate["default_option"] = "reject"
    gate["summary"] = (
        "Malformed verdict record; it cannot be overridden. Reject this run "
        "and re-run it. " + gate["summary"])


def _legacy_gate_coverage(
    entry: dict[str, Any], verdicts: list[dict[str, Any]],
) -> list[str]:
    """Hydra#103: what a gate filed without `verdict_ids` had shown.

    Such a gate named one `fail` verdict, by rubric only: the first on that
    rubric for `judge_per_squad`, the newest for `judge_synthesis`. Only
    verdicts that already existed when the gate was filed are eligible, so a
    later failure is never covered. Anything unreadable covers nothing: the
    filing time is the gate's own `created_at` (never the resolution time),
    and a same-rubric failure of unknown age makes "which one" unanswerable.
    """
    def _when(value: object) -> datetime | None:
        try:
            when = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
        return when if when.tzinfo is not None else None

    named = _LEGACY_GATE_RUBRIC_RE.match(str(entry.get("summary") or ""))
    filed = _when(entry.get("created_at"))
    if (named is None or filed is None
            or named.group(1) != _LEGACY_GATE_OPENING.get(str(entry.get("gate_node")))):
        return []
    matches: list[dict[str, Any]] = []
    for v in verdicts:
        if v.get("outcome") != "fail" or v.get("rubric_id") != named.group(2):
            continue
        made = _when(v.get("created_at"))
        if made is None:
            return []
        if made <= filed:
            matches.append(v)
    shown = matches[-1:] if entry.get("gate_node") == "judge_synthesis" else matches[:1]
    # Sliced first: an id-less shown verdict never passes coverage to the next.
    return [vid for v in shown if (vid := _verdict_id(v.get("id")))]


def _overridden_verdict_ids(
    hitl_history: list[dict[str, Any]], verdicts: list[dict[str, Any]],
) -> set[str]:
    """Hydra#103: ids of the judge verdicts an operator already overrode.

    A judge `policy_breach` gate names the verdicts it covers (`verdict_ids`);
    the resume path spreads that gate into its `hitl_history` entry. Approving
    the gate (with `approve_override` or no option, as /hydra:approve sends)
    or force-dispatching past it overrides exactly those verdicts, so a later
    judge pass does not open the same gate again. Reject, abort, any other
    option and an entry that records no option override nothing. A gate filed
    before `verdict_ids` existed is read through `_legacy_gate_coverage`.
    """
    ids: set[str] = set()
    for entry in hitl_history or []:
        if (isinstance(entry, dict)
                and entry.get("reason") == "policy_breach"
                and entry.get("gate_node") in ("judge_per_squad", "judge_synthesis")
                and entry.get("resolution") in ("approve", "force-dispatch")
                and "option" in entry
                and entry["option"] in (None, "approve_override")):
            if "verdict_ids" not in entry:
                ids.update(_legacy_gate_coverage(entry, verdicts))
            elif isinstance(entry["verdict_ids"], list):
                ids.update(vid for i in entry["verdict_ids"]
                           if (vid := _verdict_id(i)))
    return ids


# Map an envelope's ORIGIN to the real model vendor that produced it (NOT the
# squad slug — the slug is not a vendor). Squads routed through Hydra's host
# (executive impersonation, claude-skill packs, best-of-N candidates) are
# Claude-produced; engineering's driven DecisionRecords carry an explicit
# `generator_vendor` (claude|codex) from the drive loop (and skip this plane via
# pp_loop_terminal anyway). Used to enforce the cross_vendor distinctness rule
# (judge must differ from generator) at the judge plane — without this the old
# code compared the judge vendor against a squad slug, which is trivially
# distinct and never caught a same-vendor collision.
def _resolve_generator_vendor(env: dict) -> str:
    explicit = env.get("generator_vendor")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip().lower()
    return "claude"


def materialise_plan_steps(
    state: HydraState, *, approved_resolution: bool = False
) -> dict[str, Any]:
    """Hydra#69 defect A/B/E/H: the ONE decision function that turns an
    approved plan's `PlanStep`s into `TaskState`s. `node_plan_gate` (below)
    is a thin wrapper around this pure function — it is the in-graph caller,
    invoked only when `sup.invoke` actually resumes the graph past the
    `plan_gate` interrupt. `hydra_core.cli`'s attended `--gate-only` resume
    handler is the SECOND caller: under `--gate-only`, `sup.invoke` is never
    called at all (see that module's docstring on RESOLVE-GATE-ONLY), so
    without a second caller here, an approved plan's steps would never
    materialise and the checkpoint would wedge at `plan_status="judged"`
    forever. Both callers get the exact same patch from the exact same
    function — no hand-duplicated second copy of this logic.

    Idempotent PER STEP, not per call: `existing_by_step_id` covers tasks
    already materialised THIS revision (from either caller), so calling this
    twice for the same approval (e.g. once from the CLI, once again when
    `sup.invoke` subsequently replays through `plan_gate` on the
    non-`--gate-only` route) converges on exactly one task per step per
    revision rather than duplicating.

    Defect H: returns a no-op patch (`{}`) when `state.plan_status ==
    "bypassed"` — a detached `--force-dispatch` past `plan_gate` already
    wrote `plan_status="bypassed"` (see `hydra_core.cli`'s force-dispatch
    handler); overwriting that with "approved" here would silently discard
    the bypass audit trail and make `--force-dispatch` and `--approve`
    indistinguishable on replay.

    Each materialised task is stamped with `plan_revision=state.plan_revision`
    so `task_eligible_for_dispatch` (state.py) skips a step task from an
    older revision exactly the way it skips any other stale-revision task.

    Defect E: each task also carries the PlanStep's own `acceptance_criteria`
    and `envelope_type` — previously dropped on the floor (TaskState had no
    `envelope_type` field at all, and `acceptance_criteria` was never copied
    from the step), so the attended engineering `start_run` request text and
    `_attended_task_gate_type` could never see them.

    Defect B: on approval, supersedes the whole-goal placeholder tasks
    `node_planner` synthesised while the plan gate was active
    (`state.plan_placeholder_task_ids`) by copying them into the
    replace-channel `plan_superseded_task_ids` field. `task_eligible_for_
    dispatch` excludes any task_id in that set from ever being selected
    again — this is what stops the placeholder (materialised at
    `plan_revision=0`, invisible to a revision-only stale check) from
    dispatching once the plan's real step tasks take over.

    Hydra#69 follow-up defect 2 (revision): this function itself must refuse
    to materialise while a `plan_gate` `pending_hitl` is STILL OPEN on the
    given `state`, unless the caller explicitly proves an approval happened
    via `approved_resolution=True`. Previously the only guard here rejected
    a DIFFERENT open gate (`gate_node not in (None, "plan_gate")`) and
    silently treated an open `plan_gate` itself as "fine, proceed" — so any
    caller that reached this function with the gate still pending (not just
    the one legitimate `cli.py` approve path) would approve+materialise
    regardless of what action was actually requested. `cli.py`'s
    `--gate-only` approve handler is the ONLY caller that legitimately hands
    this function a state whose `pending_hitl` is still the open `plan_gate`
    dict (it calls this against `_pre_state`, the PRE-patch checkpoint
    snapshot, precisely because the post-patch view with the gate cleared
    and the approve resolution appended doesn't exist as a real checkpoint
    row yet) — and it does so only after confirming `action == "approve"`
    and `option != "abort"`, so it passes `approved_resolution=True`
    explicitly. `node_plan_gate` (the in-graph wrapper below) never needs to
    pass it: by construction the graph only re-enters `plan_gate` after
    `cli.py`'s resume handler has ALREADY written `pending_hitl=None` via
    `sup.update_state` in the same atomic patch that appends the approve
    resolution — every real graph invocation of this node therefore already
    sees a cleared gate and materialises via the `cur is None` path below,
    the same as it always has.
    """
    # H: a bypassed plan is not an approval — never touch it here.
    if state.plan_status == "bypassed":
        return {}

    cur = state.pending_hitl
    if isinstance(cur, dict) and cur.get("gate_node") not in (None, "plan_gate"):
        return {"phase": "approval"}
    if isinstance(cur, dict) and cur.get("gate_node") == "plan_gate" and not approved_resolution:
        # Defect 2: an open plan_gate with no proven approval is a no-op,
        # not an implicit approve. Return {} (not {"phase": "approval"}) —
        # this is indistinguishable, from the checkpoint's point of view,
        # from never having been called at all: no tasks, no plan_status
        # flip, no pending_hitl mutation, no placeholder supersession.
        return {}

    # Hydra#69 round 5 defect 1c: `cur is None` is reachable from TWO very
    # different histories -- (1) the genuine post-approve graph re-entry
    # (cli.py already wrote pending_hitl=None + the approve resolution in
    # ONE atomic patch, `sup.invoke` now re-runs `node_plan_gate` against
    # that already-cleared state), and (2) a terminal abort/reject that ALSO
    # cleared pending_hitl in its own atomic park write (defect 1a/1b), where
    # a stale/duplicate resume later reaches this function with `cur is
    # None` too. `approved_resolution=True` (cli.py's own `--gate-only`
    # approve caller, passing the PRE-patch snapshot whose `pending_hitl` is
    # still the open dict) already proves case (1) explicitly and skips this
    # block entirely. Every OTHER caller -- specifically `node_plan_gate`
    # itself, called with no `approved_resolution` argument on every real
    # graph re-entry -- must prove case (1) here, from durable state, before
    # materialising: an already-parked workflow (phase=="surfaced") or an
    # explicitly rejected plan (plan_status=="rejected") is refused
    # immediately; otherwise the latest plan_gate entry recorded in
    # `hitl_history` must itself be a genuine approve (not an abort) for the
    # gate to have legitimately cleared.
    if not approved_resolution:
        if state.phase == "surfaced" or state.plan_status == "rejected":
            return {}
        # Hydra#69 round 5 follow-up: the latest plan_gate entry must be
        # evidence for THIS revision, not merely the latest plan_gate entry
        # of any age. An approve recorded against an older `plan_revision`
        # (e.g. the operator approved revision 1, then the planner produced
        # a revised, as-yet-unapproved revision 2) must never authorise
        # materialising a newer revision's steps -- that would silently
        # promote an unreviewed plan using stale consent. So: scan
        # `hitl_history` in reverse for the latest plan_gate entry whose own
        # `plan_revision` equals `state.plan_revision` exactly.
        #
        # Legacy-entry policy: entries written before this stamp existed
        # carry no `plan_revision` key at all. Treat a legacy (unstamped)
        # entry as evidence ONLY when `state.plan_revision <= 1` AND no
        # entry in the whole history carries an explicit `plan_revision` --
        # i.e. this checkpoint predates revisioning entirely and is still on
        # its first (only) plan. The instant any entry in the history is
        # revision-stamped, the checkpoint is revision-aware and an
        # unstamped entry can no longer be trusted to mean "revision 1"; it
        # is treated as not-evidence and materialisation is refused. This
        # keeps the legacy fallback narrowly scoped to genuinely pre-
        # revisioning checkpoints instead of silently laundering a stale
        # approval on a mixed-history checkpoint.
        # Hydra#69 round 6 defect 4 (LOW): this predicate now lives in ONE
        # shared place (`state.plan_gate_approve_evidence`) so `cli.py`'s
        # `_cmd_attended_step` wedge-terminal can never disagree with this
        # function about whether a `plan_gate` approve is genuine -- see
        # that helper's docstring for the full policy.
        if plan_gate_approve_evidence(state) is None:
            return {}

    plan_ref = state.plan_ref if isinstance(state.plan_ref, dict) else {}
    valid_steps = [s for s in (plan_ref.get("steps") or []) if isinstance(s, dict)]

    # Steps already materialised THIS revision (a replay, a re-raised gate
    # re-running this node, or the second caller above) must not be
    # re-created.
    existing_by_step_id: dict[str, TaskState] = {
        str(t.plan_step_id): t
        for t in (getattr(state, "tasks", None) or [])
        if t.plan_step_id and t.plan_revision == state.plan_revision
    }

    new_tasks_by_step_id: dict[str, TaskState] = {}
    for step in valid_steps:
        step_id = str(step.get("step_id") or "")
        if (not step_id or step_id in existing_by_step_id
                or step_id in new_tasks_by_step_id):
            # Already materialised this revision, or a defensive skip of
            # a duplicate step_id (Plan._validate_dag already rejects
            # duplicates at construction; this is belt-and-suspenders).
            continue
        _step_ac = [c for c in (step.get("acceptance_criteria") or []) if isinstance(c, str)]
        new_tasks_by_step_id[step_id] = TaskState(
            owner_squad=step.get("target_squad") or "engineering",
            description=step.get("description") or "",
            priority=step.get("priority") or "P2",
            model_tier=step.get("model_tier"),
            target_repo_id=step.get("target_repo_id"),
            target_repo_subpath=step.get("target_repo_subpath"),
            plan_step_id=step_id,
            plan_revision=state.plan_revision,
            # E: propagate the step's own acceptance criteria + envelope
            # type onto the materialised task.
            acceptance_criteria=_step_ac or None,
            envelope_type=step.get("envelope_type"),
            heads=[h for h in (step.get('heads') or []) if isinstance(h, str)],
            expects_no_changes=bool(step.get('expects_no_changes')),  # Hydra#114
            target_branch=step.get('target_branch') or None,  # Hydra#230
            base_sha=step.get('base_sha') or None,  # Hydra#230
        )

    # Second pass: translate each PlanStep's step_id-keyed `depends_on`
    # into the task_id-keyed `depends_on` TaskState/plan_deps_satisfied
    # actually read. The lookup map covers BOTH already-existing
    # (this-revision) tasks and the newly created ones — a new step's
    # dependency on an already-materialised step must resolve to the
    # EXISTING task's id, not be silently dropped (dropping it would
    # release the new step with its prerequisite unsatisfied, which is
    # worse than the duplicate this idempotency guard fixes). Only newly
    # created tasks need their `depends_on` set here — an existing task's
    # `depends_on` was already resolved and stamped when IT was first
    # materialised, and it is not re-emitted in this patch.
    task_id_by_step_id: dict[str, str] = {
        sid: str(t.task_id) for sid, t in existing_by_step_id.items()
    }
    task_id_by_step_id.update(
        {sid: str(t.task_id) for sid, t in new_tasks_by_step_id.items()}
    )
    for step in valid_steps:
        step_id = str(step.get("step_id") or "")
        task = new_tasks_by_step_id.get(step_id)
        if task is None:
            continue
        task.depends_on = [
            task_id_by_step_id[str(dep)]
            for dep in (step.get("depends_on") or [])
            # Belt-and-braces, not a reachable case: Plan._validate_dag
            # already rejects a dangling `depends_on` (an id naming no
            # step in the plan) at construction, for every plan_ref this
            # dict came from a validated Plan. This filter's only live
            # purpose is dropping a dependency on a step this SAME call
            # skipped as a defensive duplicate, above.
            if str(dep) in task_id_by_step_id
        ]

    patch: dict[str, Any] = {
        "pending_hitl": None,
        # Explicit write, not an omission — see node_planner's P5a
        # seeding comment on why an omitted plan_status key here would
        # RETAIN "judged" on the checkpoint channel instead of releasing
        # the barrier.
        "plan_status": "approved",
        "phase": "dispatch",
        # B: explicit on every approval pass (even an idempotent replay with
        # nothing new to materialise) — see node_planner's identical
        # LastValue-clear rationale.
        "plan_superseded_task_ids": list(
            getattr(state, "plan_placeholder_task_ids", None) or []
        ),
    }
    if new_tasks_by_step_id:
        patch["tasks"] = list(new_tasks_by_step_id.values())
    return patch


# Checkpoint savers whose sqlite connection build_supervisor opened and nobody
# has closed yet (Hydra#220), mapped to the id of the thread that built them.
# sqlite3.Connection is not weak-referenceable, so the SqliteSaver (which owns
# it as ``.conn``) is what we track. Every read and write of the registry is
# guarded by ``_OPEN_SAVERS_LOCK``; the lock is never held across conn.close().
_OPEN_SAVERS: "weakref.WeakKeyDictionary[Any, int]" = weakref.WeakKeyDictionary()
_OPEN_SAVERS_LOCK = threading.Lock()


def _register_saver(saver: Any) -> None:
    with _OPEN_SAVERS_LOCK:
        _OPEN_SAVERS[saver] = threading.get_ident()


def open_checkpoint_savers() -> list[Any]:
    """Snapshot of savers built by ``build_supervisor`` and not yet closed."""
    with _OPEN_SAVERS_LOCK:
        return list(_OPEN_SAVERS.keys())


def _close_conn_quietly(conn: Any) -> None:
    try:
        conn.close()
    except Exception:  # noqa: BLE001 — idempotent, best-effort
        pass


def _close_saver(saver: Any) -> None:
    with _OPEN_SAVERS_LOCK:
        _OPEN_SAVERS.pop(saver, None)
    conn = getattr(saver, "conn", None)
    if conn is not None:
        _close_conn_quietly(conn)


def close_supervisor(sup: Any) -> None:
    """Close the checkpoint sqlite connection owned by a built supervisor.

    Explicit and unconditional: closes whatever the caller hands it, regardless
    of which thread built it. Idempotent; a no-op for the pure-python runner
    (no checkpointer).
    """
    saver = getattr(sup, "checkpointer", None)
    if saver is not None:
        _close_saver(saver)


def close_supervisors_opened_since(before: list[Any]) -> None:
    """Close savers opened after the ``open_checkpoint_savers()`` snapshot.

    Ownership rule: only savers that were created after the snapshot AND by the
    calling thread are closed. A saver built by another thread (another
    invocation or background task) may still be in use and is left alone; its
    owner closes it via ``close_supervisor`` or the weakref finalizer.
    """
    keep = {id(x) for x in before}
    me = threading.get_ident()
    with _OPEN_SAVERS_LOCK:
        mine = [s for s, owner in list(_OPEN_SAVERS.items())
                if owner == me and id(s) not in keep]
    for saver in mine:
        _close_saver(saver)


def build_supervisor(
    *,
    project_root: Path | None = None,
    dispatcher: Dispatcher,
    classify_callable: Optional[Callable] = None,
    checkpoint_path: Path | None = None,
    critique_client: Optional[CritiqueClient] = None,
    profile: Optional[str] = None,
    force_pure_python: bool = False,
    plan_only: bool = False,
    force_trivial_plan_rigor: bool = False,
    execution_mode: Literal["attended", "detached"] = "attended",
):
    """Build a compiled supervisor. Returns the compiled graph if LangGraph is
    installed; otherwise returns a callable that runs the graph step-by-step
    in pure Python (suitable for headless tests).

    `execution_mode` says who drives the engineering (pp) stage loop on a
    ``live_execution`` dispatcher. ``"attended"`` (the default, so a caller can
    never go headless silently) leaves it to the host: the mcp pack is marked
    ``deferred_to_host``, the fleet path is skipped and ``drive_pp_loop`` is
    not set. ``"detached"`` runs it in-graph. The real critique client is
    auto-wired in both modes. Any other value raises ``ValueError``.

    `force_trivial_plan_rigor` forces `node_planner`'s HYDRA_PLAN_PHASE rigor
    result to "trivial" regardless of triage/override, so no planning task is
    ever seeded. The planning squad is claude-native (see
    squads/planning/squad.yaml) and therefore attended-only -- it
    unconditionally defers to a host cursor that does not exist on a hostless
    path, so a run that seeded one would park forever. `cli.py`'s `hydra run`
    passes this only for `--no-checkpoint` (the pure-python runner, which has
    no interrupt/host-bridge semantics), and `hydra replay` passes it always
    -- it is deliberately an explicit caller signal, not implied by
    `force_pure_python` alone, since other pure-python callers (tests
    included) use that runner without implying "no host is available".

    Detached runs (`hydra run --live`, i.e. `hydra.workflow.launch`) no longer
    force trivial (Hydra#102). With `execution_mode="detached"`, the plan phase
    on, a non-trivial rigor and no approved (or bypassed) plan, `node_planner`
    surfaces a `plan_required` HITL and nothing is dispatched.

    `plan_only` adds ``"dispatch"`` to the graph's ``interrupt_before`` set so a
    run halts after ``planner`` (before any squad executes). It is the engine
    behind the non-detaching ``hydra plan`` surface / ``hydra.workflow.plan`` MCP
    tool used by attended (host-bridged) execution: the host gets routing + the
    planner's TaskState plan back in-band without launching dispatch. When the
    planner sets ``requires_human_approval`` the run still halts at the existing
    ``approval`` interrupt instead (with ``pending_hitl`` populated) — either way
    nothing dispatches. Requires the LangGraph/checkpoint path (the pure-Python
    runner has no interrupt semantics)."""
    if execution_mode not in ("attended", "detached"):
        raise ValueError(
            f"execution_mode must be 'attended' or 'detached', got {execution_mode!r}"
        )
    _attended = execution_mode == "attended"

    packs = discover_squads(project_root)
    if not packs:
        raise RuntimeError("No squads discovered. Expected `squads/<name>/squad.yaml`.")

    # The immortal head is loaded once per supervisor build. Every postcheck
    # uses this snapshot; a hash change means the law changed and the
    # supervisor must be rebuilt (typically on next workflow run).
    constitution = load_constitution(project_root)
    judge_policy = load_policy(project_root)
    judge_trace_root = Path(project_root) if project_root else Path.cwd()
    # Best-effort attestation to the eights-daemon. No-ops cleanly when the
    # daemon is not registered at user scope (~/.claude.json mcpServers).
    # B8: durable payloads (attest / envelope_record / hitl_request /
    # evolution.propose) that fail transport are spooled to disk via the
    # shared PendingSpool; `node_intake` calls `replay_pending()` once per
    # workflow start so the spool drains the next time eights is healthy.
    eights = EightsAttestor(dispatcher=dispatcher)

    # RC3/RC4 — autonomous codegen + real judge on real-dispatcher runs.
    # Historically only the cli `--live` path set drive_pp_loop and wired
    # MCPCritiqueClient; other paths left them unset, so engineering dispatch
    # only scaffolded and the judge fell back to the NoOp skeleton (every
    # verdict downgraded to "revise"). Both key off the dispatcher's
    # `live_execution` marker (set by MCPStdioDispatcher); stub/test
    # dispatchers lack it and keep their dry behaviour. Explicit
    # caller-supplied values win (we only fill in when unset).

    # Headless codegen: DETACHED runs only. In attended mode the host drives
    # the pp stage loop, so the engine must never drive it itself.
    if execution_mode == "detached" and getattr(dispatcher, "live_execution", False):
        if not getattr(dispatcher, "drive_pp_loop", False):
            try:
                dispatcher.drive_pp_loop = True
            except Exception:  # noqa: BLE001 — never crash build on a frozen dispatcher
                pass

    # Real cross-vendor judge: BOTH modes. The attended finalize/synthesis
    # judge needs it as much as a detached run does.
    if critique_client is None and getattr(dispatcher, "live_execution", False):
        try:
            from .judge import MCPCritiqueClient
            critique_client = MCPCritiqueClient(
                dispatcher=dispatcher, cwd=judge_trace_root,
            )
        except Exception:  # noqa: BLE001 — degrade to skeleton (traced at judge time)
            critique_client = None

    # Cerberus' venom registry is hydrated from cerberus.yaml at boot.
    # Capabilities not pre-registered raise VenomUnregistered when invoked
    # through `require_cerberus_pass`, so a missing file means *no* venom
    # is callable — the safe default per the manifesto.
    load_cerberus_venoms(project_root)

    # Inject squad packs into dispatcher for RBAC enforcement.
    if hasattr(dispatcher, "set_squad_packs"):
        dispatcher.set_squad_packs(packs)

    # Build the toolshed (meta-tool facade for large MCP servers).
    from .toolshed import build_default_shed
    toolshed = build_default_shed(dispatcher=dispatcher)

    # Node-scoped context trimming.
    from .node_context import build_node_context

    # Tool usage analytics (Phase D1).
    from .tool_analytics import ToolUsageTracker, analytics_path
    tool_tracker = ToolUsageTracker(packs=packs)
    if hasattr(dispatcher, "_tool_tracker"):
        dispatcher._tool_tracker = tool_tracker

    # ----- boundary enforcement helpers -----

    def _validate_and_redact_envelope(
        env_dict: dict,
        *,
        direction: str,
        squad_id: str | None = None,
    ) -> dict:
        """Validate envelope schema and redact text at a squad boundary.

        Called at dispatch (outbound to squad) and synthesis (inbound from squad).
        Invalid envelopes raise ValueError — caller decides whether to fail the
        task or surface to HITL.
        """
        return _boundary.validate_and_redact_envelope(
            env_dict,
            direction=direction,
            squad_id=squad_id,
            trace_root=judge_trace_root,
            validate_fn=validate_envelope,
            redact_fn=redact_for_squad_boundary,
            emit_fn=emit_trace,
        )

    # ----- node implementations -----

    def _first_quoted_token(msg: str) -> str:
        """Pull the first single-quoted token out of a repr-formatted
        ValueError message (e.g. "--repo 'foo' is not an allow-listed
        repo_id"). Used only to enrich unknown-repo HITL payloads with the
        attempted id for difflib suggestions — never touches parse_repo_arg /
        parse_repos_arg themselves, which stay unchanged per WS1-B."""
        m = re.search(r"'([^']*)'", msg)
        return m.group(1) if m else ""

    def _emit_node_context(state: HydraState, node_name: str) -> None:
        """Emit node context to the trace for debugging/audit."""
        ctx = build_node_context(
            node_name,
            selected_squads=getattr(state, "selected_squads", []),
            packs=packs,
            toolshed=toolshed,
        )
        emit_trace(judge_trace_root, state.workflow_id, "node_context", {
            "node": node_name,
            "tool_categories": ctx.tool_categories,
            "relevant_squads": ctx.relevant_squads,
            "instructions_len": len(ctx.instructions),
        })

    def node_intake(state: HydraState) -> dict:
        # WS1-E: snapshot BEFORE any repo-arg parsing mutates state, so the
        # target_repo_source assignments below can tell "pre-seeded onto
        # state before this node ran" (explicit_param, e.g. CLI --repos /
        # hydra.workflow.plan repos=) apart from "found while parsing goal
        # text in THIS node" (goal_text_flag).
        _preseed_had_target_repo_ids = bool(state.target_repo_ids)
        state.phase = "intake"
        _emit_node_context(state, "intake")
        state.bump_iteration()
        # B8: thread the workflow_id onto the attestor so any newly-spooled
        # payloads from this turn carry it, then drain any prior-workflow
        # spool entries while we have the dispatcher in scope. Replay is
        # best-effort — if the daemon is still down, the spool stays and
        # the next workflow will retry.
        eights.workflow_id = str(state.workflow_id)
        replay_cap = _env_positive_int("HYDRA_EIGHTS_REPLAY_MAX_REPLAYS", 1)
        try:
            eights.replay_pending_async(
                max_replays=replay_cap,
                on_complete=lambda replay_summary: (
                    emit_trace(
                        judge_trace_root,
                        state.workflow_id,
                        "supervisor.eights_replay",
                        replay_summary,
                    )
                    if any(replay_summary.values())
                    else None
                ),
            )
        except Exception:  # noqa: BLE001 — never crash intake on replay
            pass

        # --repo <id> extraction: parse an optional --repo token from the goal
        # text and set state.target_repo_id. An unknown id is a user error —
        # surface immediately via HITL rather than silently ignoring it. On
        # success, target_repo_id is set (or left unchanged if already set by
        # the caller, e.g. a test that pre-seeds HydraState). root_goal is
        # NOT mutated so the router and planner see the original text.
        from hydra_core.repo_registry import parse_repo_arg, RepoFlagIgnored
        try:
            _repo_id, _cleaned = parse_repo_arg(state.root_goal)
        except RepoFlagIgnored as _prose_token:
            # P3: --repo token looks like prose (e.g. "improve how the --repo flag
            # works") — not an explicit CLI flag. Emit a trace for diagnostics and
            # continue without HITL; no target_repo_id is set.
            emit_trace(
                judge_trace_root,
                state.workflow_id,
                "intake.repo_flag_like_token_ignored",
                {"token": str(_prose_token.token)},
            )
            _repo_id = None
        except ValueError as _repo_err:
            # Unknown --repo id at tail position: surface immediately so the
            # operator sees the problem rather than silently targeting the wrong repo.
            from hydra_core.repo_registry import unknown_repo_hitl_fields
            state.phase = "surfaced"
            _hitl_payload: dict[str, Any] = {
                "workflow_id": str(state.workflow_id),
                "reason": "high_risk",
                "gate_node": "intake",
                "summary": f"--repo argument rejected: {_repo_err}",
                "options": ["abort"],
                "default_option": "abort",
                **unknown_repo_hitl_fields(_first_quoted_token(str(_repo_err))),
            }
            emit_trace(
                judge_trace_root,
                state.workflow_id,
                "supervisor.bad_repo_arg",
                {"error": str(_repo_err)},
            )
            return {
                "phase": "surfaced",
                "pending_hitl": _hitl_payload,
                "last_event": f"bad --repo arg: {_repo_err}",
            }
        # Only set target_repo_id from the goal text if the caller has not
        # already injected one (e.g. via direct HydraState construction in
        # tests or a future structured API path).
        if _repo_id is not None and not state.target_repo_id:
            state.target_repo_id = _repo_id
            if not state.target_repo_source:
                state.target_repo_source = "goal_text_flag"

        # --repos / --fleet <id,id,...> extraction: parse an optional multi-repo
        # token and wire fleet mode when >=2 distinct valid repos are named.
        # root_goal is NOT mutated so the router and planner see the original text.
        from hydra_core.repo_registry import parse_repos_arg
        try:
            _fleet_repo_ids, _fleet_cleaned = parse_repos_arg(state.root_goal)
        except RepoFlagIgnored as _prose_repos_token:
            # P3: --repos/--fleet token looks like prose rather than an explicit
            # CLI flag (mid-prose in a long goal). Mirror the single --repo path:
            # emit a diagnostic trace and continue without HITL — no fleet wiring.
            # RepoFlagIgnored subclasses ValueError, so this MUST precede the
            # generic handler below or the prose-safe raise would surface HITL.
            emit_trace(
                judge_trace_root,
                state.workflow_id,
                "intake.repo_flag_like_token_ignored",
                {"token": str(_prose_repos_token.token)},
            )
            _fleet_repo_ids, _fleet_cleaned = [], state.root_goal
        except ValueError as _repos_err:
            from hydra_core.repo_registry import unknown_repo_hitl_fields
            state.phase = "surfaced"
            _repos_hitl: dict[str, Any] = {
                "workflow_id": str(state.workflow_id),
                "reason": "high_risk",
                "gate_node": "intake",
                "summary": f"--repos argument rejected: {_repos_err}",
                "options": ["abort"],
                "default_option": "abort",
                **unknown_repo_hitl_fields(_first_quoted_token(str(_repos_err))),
            }
            emit_trace(
                judge_trace_root,
                state.workflow_id,
                "supervisor.bad_repos_arg",
                {"error": str(_repos_err)},
            )
            return {
                "phase": "surfaced",
                "pending_hitl": _repos_hitl,
                "last_event": f"bad --repos arg: {_repos_err}",
            }

        # Ambiguity guard: --repo AND --repos together is an error.
        if _repo_id is not None and len(_fleet_repo_ids) >= 1:
            state.phase = "surfaced"
            _ambig_hitl: dict[str, Any] = {
                "workflow_id": str(state.workflow_id),
                "reason": "high_risk",
                "gate_node": "intake",
                "summary": "ambiguous: use --repo OR --repos/--fleet, not both",
                "options": ["abort"],
                "default_option": "abort",
            }
            emit_trace(
                judge_trace_root,
                state.workflow_id,
                "supervisor.ambiguous_repo_args",
                {"single": _repo_id, "multi": _fleet_repo_ids},
            )
            return {
                "phase": "surfaced",
                "pending_hitl": _ambig_hitl,
                "last_event": "bad --repo/--repos: ambiguous (both set)",
            }

        # WS1 retry-2 (finding B): the ambiguity guard above only compares ids
        # parsed OUT of goal text (_repo_id / _fleet_repo_ids). It does not
        # see a structured pre-seed of BOTH state.target_repo_id and
        # state.target_repo_ids (e.g. a caller that set both directly, or a
        # transport bug that pre-seeds both) -- that combination would
        # otherwise sail through here and be silently resolved by whichever
        # branch runs later, instead of being rejected like the goal-text
        # case. Surface the identical HITL shape for this path too.
        if state.target_repo_id and state.target_repo_ids:
            state.phase = "surfaced"
            _preseed_ambig_hitl: dict[str, Any] = {
                "workflow_id": str(state.workflow_id),
                "reason": "high_risk",
                "gate_node": "intake",
                "summary": "ambiguous: pre-seeded target_repo_id AND target_repo_ids both set",
                "options": ["abort"],
                "default_option": "abort",
            }
            emit_trace(
                judge_trace_root,
                state.workflow_id,
                "supervisor.ambiguous_preseeded_repo_args",
                {"single": state.target_repo_id, "multi": list(state.target_repo_ids)},
            )
            return {
                "phase": "surfaced",
                "pending_hitl": _preseed_ambig_hitl,
                "last_event": "bad pre-seeded target_repo_id/target_repo_ids: ambiguous (both set)",
            }

        # Optional repo-relative engineering subdir, shared across the targeted
        # repo(s). This stays scoped to engineering repo targeting only; it
        # never retargets non-engineering squads.
        from hydra_core.repo_registry import parse_repo_subpath_arg
        try:
            _repo_subpath, _subdir_cleaned = parse_repo_subpath_arg(state.root_goal)
        except ValueError as _subdir_err:
            state.phase = "surfaced"
            _subdir_hitl: dict[str, Any] = {
                "workflow_id": str(state.workflow_id),
                "reason": "high_risk",
                "gate_node": "intake",
                "summary": f"--subdir/--repo-subpath argument rejected: {_subdir_err}",
                "options": ["abort"],
                "default_option": "abort",
            }
            emit_trace(
                judge_trace_root,
                state.workflow_id,
                "supervisor.bad_repo_subpath_arg",
                {"error": str(_subdir_err)},
            )
            return {
                "phase": "surfaced",
                "pending_hitl": _subdir_hitl,
                "last_event": f"bad --subdir arg: {_subdir_err}",
            }
        if _repo_subpath is not None and not state.target_repo_subpath:
            state.target_repo_subpath = _repo_subpath

        # WS1 retry (finding 3): precedence between a pre-seeded structured
        # field (CLI --repos / hydra.workflow.plan repos=, set directly on
        # state before intake runs) and a --repos/--fleet token found in the
        # goal text must match the single-repo rule immediately above (line
        # ~447: `if _repo_id is not None and not state.target_repo_id`) —
        # PRE-SEEDED WINS. Goal text is operator prose (can be pasted from a
        # prior session, carry stale flags, or be LLM-composed); the
        # structured field is the caller's explicit, current intent. Before
        # this fix the fleet path inverted that rule (`if not _fleet_repo_ids
        # and state.target_repo_ids`, i.e. goal text won whenever present) —
        # the same conflict resolved in opposite directions depending only on
        # whether one or two repo ids were involved. Unify: when a pre-seeded
        # target_repo_ids is present, it is authoritative and goal-text
        # --repos/--fleet is ignored outright (matching the single-id rule,
        # which likewise never lets goal text overwrite an already-set
        # target_repo_id).
        if state.target_repo_ids:
            _fleet_repo_ids = list(dict.fromkeys(
                str(r).strip().lower() for r in state.target_repo_ids if str(r).strip()
            ))

        # WS1-B: validate EVERY target_repo_id regardless of how it arrived --
        # goal text (already validated above by parse_repo_arg/parse_repos_arg)
        # or pre-seeded directly on state via the structured API path, which
        # skips that validation entirely. Without this, a pre-seeded unknown id
        # sails past intake and raises deep inside _resolve_task_project_path as
        # a bare exception instead of surfacing this HITL.
        from hydra_core.repo_registry import (
            is_known_repo as _is_known_repo,
            unknown_repo_hitl_fields as _unknown_repo_hitl_fields,
        )
        _preseed_bad: list[str] = []
        if state.target_repo_id and not _is_known_repo(state.target_repo_id):
            _preseed_bad.append(state.target_repo_id)
        for _rid in _fleet_repo_ids:
            if not _is_known_repo(_rid) and _rid not in _preseed_bad:
                _preseed_bad.append(_rid)
        if _preseed_bad:
            state.phase = "surfaced"
            _preseed_hitl: dict[str, Any] = {
                "workflow_id": str(state.workflow_id),
                "reason": "high_risk",
                "gate_node": "intake",
                "summary": f"unknown target_repo_id(s) on pre-seeded state: {_preseed_bad}",
                "options": ["abort"],
                "default_option": "abort",
                **_unknown_repo_hitl_fields(_preseed_bad[0]),
            }
            emit_trace(
                judge_trace_root,
                state.workflow_id,
                "supervisor.bad_preseeded_repo_id",
                {"attempted": _preseed_bad},
            )
            return {
                "phase": "surfaced",
                "pending_hitl": _preseed_hitl,
                "last_event": f"bad pre-seeded target_repo_id: {_preseed_bad}",
            }

        # Fleet wiring based on how many distinct repos --repos/--fleet provided.
        _fleet_tasks: list[TaskState] = []
        # Set below when --repos/--fleet degrades to single-repo mode; folded
        # into the routing last_event assignment further down so the notice
        # survives rather than being silently overwritten.
        _fleet_degrade_note: str | None = None
        if len(_fleet_repo_ids) >= 2:
            # FLEET MODE: seed one engineering TaskState per distinct repo.
            # state.fleet_parallel = True signals node_dispatch to call dispatch_fleet.
            # selected_squads locked to ["engineering"] — fleet is engineering-only.
            # The planner preserves pre-seeded tasks (they already appear in
            # state.tasks via the append reducer); node_dispatch's fleet predicate
            # (fleet_parallel + >=2 distinct mcp/engineering tasks) routes to
            # dispatch_fleet; node_synthesis aggregates fleet results.
            state.fleet_parallel = True
            state.selected_squads = ["engineering"]
            if not state.target_repo_source:
                state.target_repo_source = (
                    "explicit_param" if _preseed_had_target_repo_ids
                    else "goal_text_flag"
                )
            for _rid in _fleet_repo_ids:
                _fleet_tasks.append(TaskState(
                    owner_squad="engineering",
                    description=state.root_goal,
                    target_repo_id=_rid,
                    target_repo_subpath=state.target_repo_subpath,
                    priority="P2",
                ))
            # WS8 SLICE 4 — allocate per-repo budget shares at fleet setup time.
            # Equal-split: each repo gets budget_usd / len(distinct repos).
            # Done here (once, deterministically) so charge_and_gate_repo can
            # compare per-repo spend against repo_budgets at charge time.
            state.budget.allocate_repos(_fleet_repo_ids)
            emit_trace(
                judge_trace_root,
                state.workflow_id,
                "supervisor.fleet_mode_activated",
                {
                    "repos": _fleet_repo_ids,
                    "task_count": len(_fleet_tasks),
                    "repo_budgets": dict(state.budget.repo_budgets),
                },
            )
        elif len(_fleet_repo_ids) == 1:
            # Single-target: treat identically to --repo (set target_repo_id,
            # no fleet, no per-repo task seeding).
            # Explicitly clear fleet_parallel — a caller that pre-seeded
            # fleet_parallel=True must NOT remain in fleet mode for a single-repo run.
            #
            # WS1 retry (finding 2): the ">=2 distinct ids" rule documented for
            # --repos/--fleet (CLAUDE.md, cli.py help text) is intentionally NOT
            # enforced as a hard rejection here — test_fleet_not_used_with_single_distinct_repo
            # and test_single_repo_clears_pre_seeded_fleet_parallel already pin
            # single-id --repos degrading to single-repo mode as correct behavior
            # (e.g. a caller that computed a repo list which happened to dedupe to
            # one id shouldn't have to retry with --repo instead). What was missing
            # was VISIBILITY: state.last_event previously stayed whatever it was
            # before intake, so an operator checking `/hydra:status` had no signal
            # that fleet mode didn't happen. The naive fix (assigning
            # state.last_event here) was itself dead: node_intake unconditionally
            # overwrites state.last_event later with the routing decision
            # ("intake: chose [...] (...)"), so the degrade note never survived to
            # what an operator actually sees. Stash it in _fleet_degrade_note and
            # fold it into that later assignment instead of losing it.
            state.fleet_parallel = False
            if not state.target_repo_id:
                state.target_repo_id = _fleet_repo_ids[0]
                if not state.target_repo_source:
                    # _fleet_repo_ids is either the pre-seeded structured
                    # target_repo_ids (explicit_param) or a goal-text
                    # --repos/--fleet token (goal_text_flag); state.target_repo_ids
                    # was truthy before this branch iff the caller pre-seeded it
                    # (the goal-text precedence override above only fires then).
                    state.target_repo_source = (
                        "explicit_param" if _preseed_had_target_repo_ids
                        else "goal_text_flag"
                    )
            # WS1 retry-2 (finding B follow-up): collapse the multi-repo field
            # once we've degraded to single-repo mode. Leaving a pre-seeded
            # single-element target_repo_ids set here would make BOTH
            # target_repo_id (just set above) and target_repo_ids truthy, which
            # the finding-A persist block below then writes to the checkpoint
            # together. On replay _cmd_replay re-seeds both, and the finding-B
            # pre-seed ambiguity guard (above) would falsely surface an
            # "ambiguous" HITL for what is a legitimate single-repo run. It is
            # also semantically correct: a single-repo run is not a fleet, so
            # the fleet id list must not survive into the persisted state.
            state.target_repo_ids = []
            _fleet_degrade_note = (
                f"--repos/--fleet named a single distinct repo "
                f"({_fleet_repo_ids[0]!r}) — running single-repo, not fleet mode"
            )
            state.last_event = _fleet_degrade_note
            emit_trace(
                judge_trace_root,
                state.workflow_id,
                "supervisor.single_repo_from_fleet_arg",
                {"repo": _fleet_repo_ids[0]},
            )
        # 0 repos from --repos/--fleet: nothing changes.

        # MU5 — conservative goal-prose repo inference.
        # After all explicit-flag handling, if no target was set, scan the goal
        # text for known repo ids mentioned near one of the recognised cue phrases:
        #   "repo:", "repository", "in repo", "monorepo"
        # A match is "cued" when the id appears within ~40 chars AFTER a cue phrase
        # (case-insensitive, word-boundary matched). Exactly one cued id → infer;
        # any other situation (multiple cued ids, or uncued mentions) → warn only.
        # Never overrides an explicit --repo/--repos flag.
        if not state.target_repo_id:
            from hydra_core.repo_registry import known_repo_ids as _known_repo_ids
            _all_known_ids = _known_repo_ids()
            _goal_lower = (state.root_goal or "").lower()
            _matched_ids: set[str] = set()
            for _rid in _all_known_ids:
                if re.search(r"\b" + re.escape(_rid) + r"\b", _goal_lower):
                    _matched_ids.add(_rid)
            if _matched_ids:
                _CUE_PAT = r"(?:repo:|repository|in repo|monorepo)"
                _cued_ids: set[str] = set()
                for _rid in _matched_ids:
                    _id_pat = r"\b" + re.escape(_rid) + r"\b"
                    if re.search(_CUE_PAT + r".{0,40}" + _id_pat, _goal_lower, re.DOTALL):
                        _cued_ids.add(_rid)
                if len(_cued_ids) == 1:
                    _inferred_id = next(iter(_cued_ids))
                    state.target_repo_id = _inferred_id
                    if not state.target_repo_source:
                        state.target_repo_source = "goal_text_inferred"
                    emit_trace(
                        judge_trace_root, state.workflow_id,
                        "intake.repo_inferred_from_goal",
                        {"repo_id": _inferred_id},
                    )
                else:
                    # Multiple cued ids, or uncued mentions only — warn, don't infer.
                    emit_trace(
                        judge_trace_root, state.workflow_id,
                        "intake.repo_mention_without_target",
                        {"mentioned": sorted(_matched_ids)},
                    )

        # RA-10: --squad <slug>[,slug...] goal-text extraction.
        # Mirrors the MU5/P3 prose-safe --repo-flag rule for a TAIL-POSITION
        # --squad token: only matches in the last 120 chars of the goal are
        # treated as explicit CLI flags. Mid-prose occurrences (not at tail)
        # are traced and ignored. Only processes when no selected_squads are
        # pre-seeded (CLI --squad path already sets them).
        _SQUAD_FLAG_RE = re.compile(
            r"(?:^|(?<=\s))(--squad(?:=(\S+)|\s+(\S+)))(?=\s|$)",
            re.IGNORECASE,
        )
        _squad_goal = state.root_goal or ""
        _squad_goal_len = len(_squad_goal)
        _squad_tail_thresh = max(0, _squad_goal_len - 120)
        _squad_all_ms = list(_SQUAD_FLAG_RE.finditer(_squad_goal))
        # Outer-scope flag: set to True when we successfully strip + force-select
        # from goal text; used later to persist root_goal in the update dict.
        _squad_goal_stripped: bool = False
        if not state.selected_squads:
            # Find the rightmost match that is at tail position.
            _squad_tail_m = next(
                (m for m in reversed(_squad_all_ms) if m.start(1) >= _squad_tail_thresh),
                None,
            )
            if _squad_tail_m is not None:
                _squad_raw = (
                    (_squad_tail_m.group(2) or "") + (_squad_tail_m.group(3) or "")
                ).strip()
                if _squad_raw:
                    _squad_tokens = [
                        t.strip().lower() for t in _squad_raw.split(",") if t.strip()
                    ]
                    # RESERVED_META_SQUADS (e.g. "planning") are treated the same
                    # as an unknown slug here: they exist in `packs` but must never
                    # be reachable via force-selection, so they are rejected with
                    # the same explicit error rather than silently dropped later.
                    _squad_unknown = [
                        t for t in _squad_tokens
                        if t not in packs or t in RESERVED_META_SQUADS
                    ]
                    _squad_valid = [
                        t for t in _squad_tokens
                        if t in packs and t not in RESERVED_META_SQUADS
                    ]
                    if _squad_unknown:
                        # Unknown slug at tail position: error like unknown --repo.
                        state.phase = "surfaced"
                        _squad_hitl: dict[str, Any] = {
                            "workflow_id": str(state.workflow_id),
                            "reason": "high_risk",
                            "gate_node": "intake",
                            "summary": (
                                f"--squad argument rejected: unknown squad slug(s) "
                                f"{_squad_unknown!r}; known: {sorted(packs)}"
                            ),
                            "options": ["abort"],
                            "default_option": "abort",
                        }
                        emit_trace(
                            judge_trace_root, state.workflow_id,
                            "supervisor.bad_squad_arg",
                            {"unknown": _squad_unknown, "known": sorted(packs)},
                        )
                        return {
                            "phase": "surfaced",
                            "pending_hitl": _squad_hitl,
                            "last_event": f"bad --squad arg: unknown {_squad_unknown}",
                        }
                    if _squad_valid:
                        # All slugs valid at tail: force-select + strip from goal.
                        _squad_stripped = (
                            _squad_goal[: _squad_tail_m.start(1)].rstrip()
                            + " " + _squad_goal[_squad_tail_m.end(1):].lstrip()
                        ).strip()
                        _squad_stripped = re.sub(r"  +", " ", _squad_stripped)
                        state.root_goal = _squad_stripped
                        state.selected_squads = _squad_valid
                        _squad_goal_stripped = True
                        emit_trace(
                            judge_trace_root, state.workflow_id,
                            "intake.squad_flag_selected",
                            {"squads": _squad_valid, "stripped_goal": _squad_stripped},
                        )
            elif _squad_all_ms:
                # Mid-prose occurrences only (no tail match): ignore + trace.
                _prose_raw = (
                    (_squad_all_ms[0].group(2) or "") + (_squad_all_ms[0].group(3) or "")
                ).strip()
                emit_trace(
                    judge_trace_root, state.workflow_id,
                    "intake.squad_flag_like_token_ignored",
                    {"token": _prose_raw, "reason": "mid_prose"},
                )

        # Route the goal text. A pre-seeded non-empty `selected_squads`
        # (CLI `hydra run --squad ...` / operator force-select / RA-10 goal-text
        # --squad) wins over the intent router: validate slugs against discovered
        # packs and skip classification. Unknown slugs are dropped with a trace
        # event; if nothing valid survives, fall back to the router.
        # RESERVED_META_SQUADS (e.g. "planning") are rejected here exactly like
        # an unknown slug: covers CLI `hydra run --squad planning`, a resumed
        # workflow with `selected_squads` pre-seeded to a reserved slug, and any
        # other path that lands a slug in state.selected_squads before this
        # point. Unlike a stub (which an operator may knowingly force-select,
        # below), a reserved meta-squad has NO explicit-selection bypass.
        forced = [
            s for s in state.selected_squads
            if s in packs and s not in RESERVED_META_SQUADS
        ]
        unknown = [
            s for s in state.selected_squads
            if s not in packs or s in RESERVED_META_SQUADS
        ]
        if unknown:
            emit_trace(
                judge_trace_root,
                state.workflow_id,
                "supervisor.force_select_unknown_squads",
                {"unknown": unknown, "known": sorted(packs)},
            )
        if forced:
            # MU9a: if any explicitly-selected squads are stubs, emit a trace event
            # but proceed — the operator knowingly force-selected them (e.g. for a
            # dry-run or a squad that will become active soon).  Automatic selection
            # excludes stubs inside classify_intent; this path is the explicit bypass.
            _stub_forced = [s for s in forced if packs[s].entrypoint == "stub"]
            if _stub_forced:
                emit_trace(
                    judge_trace_root,
                    state.workflow_id,
                    "supervisor.stub_squad_explicitly_selected",
                    {"stub_squads": _stub_forced},
                )
            decision = RoutingDecision(
                squads=forced,
                confidence=1.0,
                rationale=f"operator force-select: {forced}",
            )
        else:
            decision = classify_intent(
                state.root_goal,
                packs,
                industries=tuple(getattr(state.budget, "industries", []) or []),
                classify_callable=classify_callable,
            )
        state.selected_squads = decision.squads

        tool_scope = compute_tool_scope(
            state.root_goal, decision.squads, packs, toolshed=toolshed,
        )
        emit_trace(judge_trace_root, state.workflow_id, "tool_scope", {
            "relevant_tools": list(tool_scope.relevant_tools)[:20],
            "relevant_categories": list(tool_scope.relevant_categories),
            "intent_keywords": list(tool_scope.intent_keywords),
            "tool_count": tool_scope.tool_count,
        })

        _routing_event = f"intake: chose {decision.squads} ({decision.rationale})"
        if _fleet_degrade_note:
            # Fold the degrade note in rather than losing it — this assignment
            # is the last write to last_event before intake returns, so any
            # earlier notice not carried forward here would never reach an
            # operator checking /hydra:status.
            state.last_event = f"{_fleet_degrade_note}; {_routing_event}"
        else:
            state.last_event = _routing_event

        # Eights attestation: stamp the constitution hash into state and
        # record the receipt for audit. The local immortal_head check is
        # still the authoritative refusal gate; this is the shared-ledger
        # attestation. Falls through if the daemon is offline.
        update: dict[str, Any] = {
            "selected_squads": decision.squads,
            "phase": "planning",
            "last_event": state.last_event,
            "iteration_count": state.iteration_count,
            "constitution_hash": constitution.sha256,
        }
        # RA-10: persist stripped goal when --squad was extracted from goal text.
        # state.root_goal was mutated in-place; include in update so LangGraph
        # persists the clean version (without the --squad token).
        if _squad_goal_stripped:
            update["root_goal"] = state.root_goal

        # Propagate repo targeting and fleet mode into the state update dict.
        # These are replace-by-default scalars; they must appear in the return
        # dict (not just be set on state) for LangGraph to persist them.
        if state.target_repo_id is not None:
            update["target_repo_id"] = state.target_repo_id
        if state.target_repo_source is not None:
            update["target_repo_source"] = state.target_repo_source
        if state.target_repo_subpath is not None:
            update["target_repo_subpath"] = state.target_repo_subpath
        if state.target_repo_ids:
            # Fleet path: persist the resolved id list into the LangGraph
            # checkpoint too, mirroring target_repo_id/target_repo_subpath
            # above. Without this, _cmd_replay's read of
            # values.get("target_repo_ids") always sees an empty/absent
            # field for real fleet runs -- node_intake normalizes and
            # validates the ids onto state.target_repo_ids (see the
            # WS1-B block above) but never returned them, so the reader
            # the replay fix relies on was structurally unreachable.
            update["target_repo_ids"] = list(state.target_repo_ids)
        elif len(_fleet_repo_ids) == 1:
            # WS1 retry-2 (finding B follow-up, corrected): single-repo degrade
            # from --repos/--fleet. The degrade branch above cleared
            # state.target_repo_ids to [], but target_repo_ids is a LastValue
            # channel -- OMITTING the key from this patch does NOT clear the
            # checkpoint, it RETAINS whatever was pre-seeded onto the channel
            # (e.g. `hydra run --repos hydra` pre-seeds target_repo_ids=["hydra"]
            # via cli.py). _cmd_replay reads snap.values (the merged channel,
            # not this delta) and would then re-seed BOTH target_repo_id and a
            # surviving target_repo_ids=["hydra"], falsely tripping the finding-B
            # ambiguity guard on replay of a legitimate single-repo run. Persist
            # the empty list explicitly so the channel is overwritten. (Same
            # LastValue rule the "must appear in the return dict" note above
            # states for the write direction -- it applies to clears too.)
            update["target_repo_ids"] = []
        if state.fleet_parallel:
            update["fleet_parallel"] = True
            update["selected_squads"] = ["engineering"]
        elif len(_fleet_repo_ids) == 1:
            # Single-repo via --repos/--fleet: explicitly persist fleet_parallel=False
            # so a pre-seeded True is overwritten — the state object was already set
            # to False in the branch above; this makes it durable in the LangGraph patch.
            update["fleet_parallel"] = False
        # Pre-seeded per-repo tasks for fleet mode.  The append reducer in
        # HydraState.tasks (_append in state.py) adds these to any existing tasks;
        # the planner preserves pre-seeded tasks (dedup path) and emits only
        # synthesised-only so no task_id is ever duplicated.
        if _fleet_tasks:
            update["tasks"] = _fleet_tasks
        receipt = eights.constitution_attest(constitution)
        if isinstance(receipt, dict):
            if isinstance(receipt.get("version"), str):
                update["constitution_version"] = receipt["version"]
            if isinstance(receipt.get("receipt"), str):
                update["constitution_receipt"] = receipt["receipt"]
        eights.ceiling_tick(workflow_id=str(state.workflow_id), node="intake")
        return update

    def node_planner(state: HydraState) -> dict:
        state.phase = "planning"

        # -----------------------------------------------------------------------
        # TASK-LIST LIFECYCLE (holistic — read this before editing):
        #
        # HydraState.tasks uses an APPEND reducer (_append in state.py line 15).
        # That means every dict key "tasks" in a node's return value is APPENDED
        # onto the existing state list by LangGraph — it is NOT a replace.
        #
        # Therefore node_planner must return ONLY net-new synthesised tasks in
        # its output dict (the fresh defaults added for squads with no pre-seeded
        # tasks).  Pre-seeded tasks are already in state.tasks and must NOT be
        # re-emitted; doing so doubles them.
        #
        # The gate evaluation (AC gate + high_risk) uses the FULL logical set:
        #   full_tasks = existing_tasks (already in state) + synthesised_tasks (new)
        # but only synthesised_tasks goes into the return dict["tasks"].
        #
        # Invariants enforced here:
        #   (i)  One source of truth: full_tasks = existing + synthesised (no dups).
        #   (ii) One shared per-task risk helper (_task_is_high_risk) drives BOTH
        #        requires_human_approval and the AC qualifying check.
        #   (iii) No task is duplicated: synthesised set covers only squads not
        #         already in pre_seeded_squads, deduped by task_id before return.
        #   (iv)  No task dropped: every pre-seeded task is in full_tasks; every
        #         selected squad without a pre-seeded task gets exactly one default.
        #   (v)   Gates evaluate full_tasks; only net-new go into return["tasks"].
        # -----------------------------------------------------------------------

        existing_tasks: list[TaskState] = list(state.tasks or [])
        # Dedup existing by task_id (guard against earlier double-commit).
        seen_ids: set[str] = set()
        deduped_existing: list[TaskState] = []
        for t in existing_tasks:
            tid = str(t.task_id)
            if tid not in seen_ids:
                seen_ids.add(tid)
                deduped_existing.append(t)
        existing_tasks = deduped_existing

        pre_seeded_squads: set[str] = {t.owner_squad for t in existing_tasks}

        # synthesised_tasks: ONLY the fresh defaults added by this planner run.
        # These are the tasks returned to the graph (append reducer).
        synthesised_tasks: list[TaskState] = []
        new_envelopes: list[dict] = []

        if "executive" in state.selected_squads:
            packet = CSuiteDecisionPacket(
                workflow_id=state.workflow_id,
                origin_squad="hydra",
                target_squad="executive",
                origin="BOARDROOM",
                objective=state.root_goal,
                proposed_tasks=[
                    ProposedTask(target_squad=s, description=state.root_goal)
                    for s in state.selected_squads
                ],
            )
            new_envelopes.append(packet.model_dump(mode="json"))

            # If NO executive task was pre-seeded, synthesise the decompose task.
            # Pre-seeded executive tasks are already in existing_tasks — do NOT
            # re-emit them (append reducer would duplicate).
            if "executive" not in pre_seeded_squads:
                synthesised_tasks.append(TaskState(
                    owner_squad="executive",
                    description="Decompose goal + budget split",
                    envelope_id=packet.id,
                ))

            # Fresh defaults for selected non-executive squads with no pre-seeded tasks.
            for s in state.selected_squads:
                if s == "executive" or s in pre_seeded_squads:
                    continue
                synthesised_tasks.append(TaskState(
                    owner_squad=s,
                    description=state.root_goal,
                ))
        else:
            # Non-executive branch: fresh defaults only for squads not already seeded.
            for s in state.selected_squads:
                if s in pre_seeded_squads:
                    continue
                synthesised_tasks.append(TaskState(
                    owner_squad=s,
                    description=state.root_goal,
                ))

        # Full logical task set for gate evaluation.
        # Pre-seeded are authoritative; synthesised are appended after.
        full_tasks: list[TaskState] = existing_tasks + synthesised_tasks

        # ---------------------------------------------------------------
        # WS1-E: engineering dispatch must not proceed without an explicit,
        # resolved target repo. Checked HERE — after routing/task synthesis,
        # before approval or dispatch — because only now do we know whether
        # "engineering" was actually selected; node_intake cannot see that.
        # Fleet tasks always carry a per-task target_repo_id (seeded above by
        # node_intake), so this only fires for a non-fleet engineering task
        # with neither task.target_repo_id nor the workflow-level
        # state.target_repo_id set — precisely the previously-silent cwd
        # fallback in `_resolve_task_project_path` / `_via_mcp`. A misdirected
        # goal now dies HERE, before any worktree is cut or pp stage started,
        # instead of surfacing later as a wrong-repo diff.
        # ---------------------------------------------------------------
        _missing_target_squads = sorted({
            t.owner_squad for t in full_tasks
            if t.owner_squad == "engineering"
            and not (getattr(t, "target_repo_id", None) or state.target_repo_id)
        })
        if _missing_target_squads:
            from hydra_core.repo_registry import unknown_repo_hitl_fields
            state.phase = "surfaced"
            _no_target_hitl: dict[str, Any] = {
                "workflow_id": str(state.workflow_id),
                "reason": "missing_engineering_target",
                "gate_node": "planner",
                "summary": (
                    "Engineering dispatch requires an explicit target repo — "
                    "none was given (no --repo/--repos, and no target_repo_id "
                    f"resolved). Goal: {state.root_goal!r}"
                ),
                "options": ["abort"],
                "default_option": "abort",
                # Reuse the exact WS1-D unknown-repo-id shape (remediation
                # command + known_ids) rather than inventing a second error
                # shape for "no target" vs. "bad target".
                **unknown_repo_hitl_fields("<repo-id>"),
            }
            emit_trace(
                judge_trace_root,
                state.workflow_id,
                "supervisor.missing_engineering_target",
                {"goal": state.root_goal},
            )
            eights.hitl_request(_no_target_hitl, gate_node="planner")
            return {
                "phase": "surfaced",
                "pending_hitl": _no_target_hitl,
                "last_event": "engineering dispatch surfaced: no target repo resolved",
            }

        # -----------------------------------------------------------------------
        # SHARED PER-TASK RISK HELPER
        # Used by BOTH (a) requires_human_approval / high_risk HITL and
        # (b) AC qualifying check.  Evaluates the task's OWN squad against packs
        # so tasks outside selected_squads are covered (e.g. a pre-seeded security
        # task whose squad was not in selected_squads still triggers HITL if its
        # pack has hitl_required=True).
        # Non-blanket: P2/P3 tasks whose squad has no hitl_required gate → False.
        # -----------------------------------------------------------------------
        def _task_has_valid_criteria(t: TaskState) -> bool:
            crit = t.acceptance_criteria
            return bool(crit and any(c.strip() for c in crit))

        def _task_is_high_risk(t: TaskState) -> bool:
            """True when the task is major (P0/P1) OR its squad has an hitl_required gate."""
            if t.priority in {"P0", "P1"}:
                return True
            squad_pack = packs.get(t.owner_squad)
            return (
                squad_pack is not None
                and squad_pack.entrypoint != "stub"
                and any(g.hitl_required for g in squad_pack.gates)
            )

        # -----------------------------------------------------------------------
        # P3/P5a: plan-rigor triage. Moved AHEAD of the high_risk/AC gates below
        # so (i) a P5a-seeded planning task can join full_tasks before those
        # gates evaluate it, and (ii) the HYDRA_PLAN_PHASE stand-down further
        # down has plan_rigor in hand. Placed HERE: after selected_squads/
        # full_tasks are final, and after the WS1-E missing-engineering-target
        # surface has already returned above (a surfaced planner must not pay
        # for triage).
        # -----------------------------------------------------------------------
        _repo_count = len(state.target_repo_ids) if state.target_repo_ids else 1
        _computed_rigor, _rigor_reason = triage_plan(
            goal=state.root_goal,
            selected_squads=state.selected_squads,
            task_priorities=[t.priority for t in full_tasks],
            budget_usd=state.budget.budget_usd,
            risk_tolerance=state.risk_tolerance,
            packs=packs,
            repo_count=_repo_count,
        )
        _rigor_rank = {"trivial": 0, "standard": 1, "major": 2}
        _override = state.plan_rigor_override
        _new_hitl_history: list[dict[str, Any]] = []
        if _override is not None:
            plan_rigor = _override
            plan_rigor_source = "operator_flag"
            if _rigor_rank[_override] < _rigor_rank[_computed_rigor]:
                # A downgrade is a governance decision, not a preference --
                # recorded verbatim (both values) rather than silently applied.
                _new_hitl_history.append({
                    "event": "plan_rigor_override_downgrade",
                    "workflow_id": str(state.workflow_id),
                    "computed_rigor": _computed_rigor,
                    "computed_reason": _rigor_reason,
                    "override_rigor": _override,
                })
        else:
            plan_rigor = _computed_rigor
            plan_rigor_source = "triage"

        _plan_phase_on = _plan_phase_enabled()
        if _plan_phase_on and force_trivial_plan_rigor and plan_rigor != "trivial":
            # See build_supervisor's docstring: `force_trivial_plan_rigor` is
            # an explicit caller signal (in cli.py only `--no-checkpoint` and
            # `hydra replay` set it) that there is no attended host cursor for
            # the claude-native planning squad to defer to -- seeding a
            # planning task would park the run forever.
            # Deliberately NOT keyed off `force_pure_python` alone: plenty of
            # callers (tests included) use the pure-python runner without
            # implying "no host", and this must stay an explicit opt-in.
            # Forced AFTER the override/downgrade bookkeeping above so a
            # would-be downgrade is still recorded honestly. Gated on the
            # flag itself: when HYDRA_PLAN_PHASE is off, plan_rigor is a
            # RECORDING-ONLY telemetry value (nothing reads it to seed
            # anything), so it must not be silently rewritten for callers that
            # inspect it independent of the plan phase (e.g. plan_triage tests
            # exercising node_planner via the pure-python fallback).
            plan_rigor = "trivial"
            plan_rigor_source = "forced_trivial_no_host"

        # Hydra#102: a detached run has no host to answer a planning task, and
        # must not execute non-trivial work unplanned. Surface before seeding.
        if (_plan_phase_on and not _attended and plan_rigor != "trivial"
                and str(getattr(state, "plan_status", "none"))
                not in ("approved", "bypassed")):
            _next_action = (
                f"Abort this run (/hydra:resume {state.workflow_id} --reject), "
                "plan the goal attended (/hydra:run) up to plan_gate and do not "
                "approve it there, then approve and execute it detached with "
                "`hydra resume <planned_wf> --action approve --live` "
                "(HYDRA_ALLOW_DETACHED=1)."
            )
            _reason_text = (
                _rigor_reason if plan_rigor_source == "triage"
                else f"operator --rigor override; triage: {_rigor_reason}"
            )
            _plan_req = HITLRequest(
                workflow_id=state.workflow_id,
                origin_squad="hydra",
                target_squad="human",
                reason="plan_required",
                summary=(
                    f"Detached run needs an approved plan. Goal: {state.root_goal!r}. "
                    f"Rigor: {plan_rigor} ({_reason_text}). {_next_action}"
                ),
                options=["abort"],
                default_option="abort",
            ).model_dump(mode="json")
            _plan_req.update({
                "gate_node": "planner",
                "plan_rigor": plan_rigor,
                "plan_rigor_source": plan_rigor_source,
                "next_action": _next_action,
            })
            eights.hitl_request(_plan_req, gate_node="planner")
            emit_trace(
                judge_trace_root,
                state.workflow_id,
                "supervisor.plan_required",
                {"goal": state.root_goal, "rigor": plan_rigor,
                 "reason": _reason_text, "execution_mode": execution_mode},
            )
            # Explicit writes (LastValue channels retain omitted keys). No
            # "tasks"/"envelopes": nothing is seeded on a parked run.
            _parked: dict = {
                "phase": "surfaced",
                "pending_hitl": _plan_req,
                "plan_rigor": plan_rigor,
                "plan_rigor_source": plan_rigor_source,
                "plan_status": "none",
                "plan_placeholder_task_ids": [],
                "last_event": "detached run surfaced: plan_required",
            }
            if _new_hitl_history:
                _parked["hitl_history"] = _new_hitl_history
            return _parked

        # -----------------------------------------------------------------------
        # P5a: HYDRA_PLAN_PHASE seeding. Default OFF (see _plan_phase_enabled).
        # When on and the workflow is not trivial-rigor, seed exactly ONE
        # planning task (owner_squad="planning") at priority P2 -- never P0/P1,
        # because a P0/P1 task trips _task_is_high_risk by itself, which would
        # re-introduce the sight-unseen high_risk approval this phase exists to
        # replace. Planning is claude-native (squads/planning/squad.yaml) so
        # this task always defers to the attended host cursor; it never
        # fabricates a plan in-graph. full_tasks is refreshed immediately so
        # the gates below (and any later consumer of full_tasks) see it.
        # -----------------------------------------------------------------------
        _plan_gate_active = _plan_phase_on and plan_rigor != "trivial"
        # Hydra#69 defect B: snapshot the whole-goal tasks THIS pass already
        # synthesised (lines above, before the planning task itself is
        # appended) -- these are the placeholders `materialise_plan_steps`
        # supersedes on plan approval. Campaign/ingest pre-seeded tasks
        # (`existing_tasks`) are NEVER placeholders (they predate this
        # planner pass and must survive approval untouched), so only
        # `synthesised_tasks` is captured here.
        _whole_goal_placeholder_ids: list[str] = [
            str(t.task_id) for t in synthesised_tasks
        ]
        if _plan_gate_active and "planning" not in pre_seeded_squads:
            synthesised_tasks.append(TaskState(
                owner_squad="planning",
                description=f"Author a {plan_rigor}-rigor plan for: {state.root_goal}",
                priority="P2",
            ))
            full_tasks = existing_tasks + synthesised_tasks

        # (a) requires_human_approval: any high-risk task anywhere in full_tasks.
        high_risk = any(_task_is_high_risk(t) for t in full_tasks)
        # E2-32: an UNFUNDED workflow (budget_usd == 0) is not a risk signal.
        # `is_over_budget()` is `spent >= budget`, which is trivially True for
        # budget_usd == 0.0 at spent 0.0 -- so the identical goal/squad/risk
        # required approval at --budget 0 and did not at --budget 0.1. Budget
        # exhaustion is the dispatch-time gate (`budget.pre_dispatch_block` in
        # node_dispatch, which fires on the same `spent >= budget` predicate
        # and includes the zero-budget case); the approval gate stays purely
        # risk-driven. A funded workflow that is genuinely over budget before
        # dispatch still requires approval, exactly as before.
        budget_exhausted = state.budget.budget_usd > 0 and state.is_over_budget()
        # P5a: while the plan gate is active (flag on, non-trivial rigor),
        # high_risk stands down here -- plan_gate (fed by node_plan_judge /
        # node_plan_gate) becomes the single informed approval instead of a
        # sight-unseen approve/reject of a squad list. budget_exhausted is
        # DELIBERATELY excluded from the stand-down (see the E2-32 note
        # above): an unfunded workflow is not a risk signal, but a funded
        # over-budget one still requires approval, and it must still surface
        # HERE (reason="over_budget", gate_node="approval") rather than
        # falling through to node_dispatch's pre_dispatch_block
        # (reason="over_budget", gate_node="dispatch") -- same reason string,
        # different gate and different consumer semantics. Precedence for
        # trivial rigor, for legacy checkpoints, and whenever the flag is off
        # is byte-for-byte unchanged: _plan_gate_active is False in all three
        # cases, so this collapses to the original `high_risk or
        # budget_exhausted`.
        if _plan_gate_active:
            state.requires_human_approval = budget_exhausted
        else:
            state.requires_human_approval = high_risk or budget_exhausted

        # squad_gate_high_risk: True when any task's squad has an explicit
        # hitl_required gate (independent of task priority).  This is the
        # "frozen contract" discriminator: reason="high_risk" is the canonical
        # value keyed by the mesh console, and it must be preserved whenever a
        # squad-level HITL gate would have fired regardless of AC.
        # P0/P1 priority alone does NOT set this flag — those tasks qualify the
        # AC gate as "high-risk qualifying" but do not set the frozen-contract
        # squad-gate reason.
        def _squad_has_hitl_gate(t: "TaskState") -> bool:
            sp = packs.get(t.owner_squad)
            return (
                sp is not None
                and sp.entrypoint != "stub"
                and any(g.hitl_required for g in sp.gates)
            )

        squad_gate_high_risk = any(_squad_has_hitl_gate(t) for t in full_tasks)

        # (b) AC gate: any HIGH-RISK task (qualifying) is MISSING valid criteria.
        needs_ac_hitl = any(
            _task_is_high_risk(t) and not _task_has_valid_criteria(t)
            for t in full_tasks
        )

        # Merge: AC gate folds into a single pause. P5a: stands down alongside
        # high_risk when the plan gate is active -- acceptance-criteria
        # soundness is the plan judge/gate's job now, not a sight-unseen
        # approval here. Unchanged (folds in unconditionally) whenever the
        # plan gate is inactive, matching the pre-P5a behaviour exactly.
        if needs_ac_hitl and not _plan_gate_active:
            state.requires_human_approval = True

        out: dict = {
            # APPEND REDUCER: emit only synthesised_tasks (not existing_tasks).
            # Pre-seeded tasks are already in state.tasks; re-emitting them
            # would duplicate every task_id.
            "tasks": synthesised_tasks,
            "envelopes": new_envelopes,
            "requires_human_approval": state.requires_human_approval,
            "phase": "approval" if state.requires_human_approval else "dispatch",
            "plan_rigor": plan_rigor,
            "plan_rigor_source": plan_rigor_source,
            # Hydra#69 defect B: explicit on EVERY planner pass (including
            # `[]` when the plan gate is not active this pass) -- an omitted
            # key on a LangGraph patch RETAINS the prior channel value
            # instead of clearing it (LastValue-clear trap), which would
            # leave a stale placeholder list from an earlier pass in place.
            #
            # Hydra#69 follow-up defect 5 (MED): a SECOND `node_planner`
            # pass over the SAME checkpoint (a replay, or any re-invoke that
            # re-runs this node rather than advancing past it) synthesises
            # NOTHING new when every selected squad — including "planning"
            # itself — is already in `pre_seeded_squads` from the first
            # pass, so `_whole_goal_placeholder_ids` is `[]` on that second
            # pass even though `_plan_gate_active` is still True. Writing
            # `[]` here unconditionally (the LastValue-clear rule taken too
            # literally) wiped out the FIRST pass's real placeholder ids,
            # so a later approval's `materialise_plan_steps` had nothing
            # left to supersede and the whole-goal placeholder kept
            # dispatching alongside the plan's real step tasks. Only write
            # a NEW value when this pass actually synthesised placeholders;
            # otherwise explicitly carry the existing channel value forward
            # (still an explicit write, not an omission — this is NOT the
            # LastValue-clear trap, because the "intended value" on a no-op
            # pass IS whatever was already recorded, not empty).
            "plan_placeholder_task_ids": (
                [] if not _plan_gate_active
                else (
                    _whole_goal_placeholder_ids if _whole_goal_placeholder_ids
                    else list(getattr(state, "plan_placeholder_task_ids", None) or [])
                )
            ),
        }
        if _new_hitl_history:
            out["hitl_history"] = _new_hitl_history
        if _plan_gate_active:
            # Explicit write, not an omission: plan_barrier_active reads
            # plan_status on every dispatch pass, and an omitted key on a
            # LangGraph patch RETAINS the prior channel value rather than
            # clearing it -- a stale value here would wedge or falsely
            # un-wedge the barrier (see the LangGraph LastValue-clear note in
            # hydra_core/state.py's plan_barrier_active docstring history).
            out["plan_status"] = "authoring"

        if state.requires_human_approval:
            # C2 (mesh-console-unification): the graph interrupts BEFORE the
            # `approval` node, so the HITL request must be built and filed
            # HERE (pre-interrupt) for the paused state to carry pending_hitl
            # and for TheEights' hitl_queue to see the gate. Previously the
            # request was only rendered inside node_approval — i.e. AFTER the
            # operator had already resumed — so the approval gate was
            # invisible to both /hydra:status state and the mesh HITL Center.
            if _plan_gate_active:
                # P5a: high_risk and needs_ac_hitl both stood down above, so
                # the only possible driver left is budget_exhausted.
                hitl = HITLRequest(
                    workflow_id=state.workflow_id,
                    origin_squad="hydra",
                    target_squad="human",
                    reason="over_budget",
                    summary=(
                        f"Budget exhausted before dispatch: "
                        f"${state.budget.spent_usd:.4f} of "
                        f"${state.budget.budget_usd:.2f} spent. "
                        f"Goal: {state.root_goal!r}"
                    ),
                    options=["approve_override", "reject", "modify-budget"],
                    default_option="reject",
                )
            #
            # REASON PRECEDENCE (WS9 regression fix):
            # The canonical `reason` field is a FROZEN CONTRACT keyed by
            # mesh-console consumers and test_mesh_console_surface.py:80.
            # Rule: `reason="high_risk"` whenever a squad-level hitl_required
            # gate is present (squad_gate_high_risk=True) — this is the frozen
            # contract the mesh console and approval gate consumers key off of.
            # `reason="acceptance_criteria"` is used ONLY when the gate fires
            # SOLELY because a major (P0/P1) task on a squad WITHOUT a
            # hitl_required gate is missing criteria — i.e. squad_gate_high_risk
            # is False (no squad gate independently demands the pause).
            # Missing-criteria information is always surfaced in the summary
            # regardless of which reason wins, so the operator is never blind
            # to missing AC even when `reason="high_risk"`.
            elif needs_ac_hitl and not squad_gate_high_risk:
                # Pure AC gate: a major (P0/P1) task on a squad without a
                # hitl_required gate is missing acceptance criteria.
                # No frozen-contract reason to preserve — use the WS9 reason.
                hitl_summary = (
                    f"Major task dispatching to {state.selected_squads} "
                    f"for goal: {state.root_goal!r} — no structured acceptance criteria "
                    f"provided. Please confirm or supply acceptance criteria before "
                    f"dispatch proceeds."
                )
                hitl = HITLRequest(
                    workflow_id=state.workflow_id,
                    origin_squad="hydra",
                    target_squad="human",
                    reason="acceptance_criteria",
                    summary=hitl_summary,
                    options=["approve_with_criteria", "reject", "modify-budget"],
                    default_option="reject",
                )
            else:
                # Squad-level hitl_required gate is present (squad_gate_high_risk).
                # reason="high_risk" is the canonical frozen-contract value.
                # When the AC gate also contributed (needs_ac_hitl=True), append
                # missing-criteria info to the summary so the operator is still
                # informed even though the reason label stays "high_risk".
                base_summary = (
                    f"Approve dispatch of: {state.selected_squads} "
                    f"for goal: {state.root_goal}"
                )
                if needs_ac_hitl:
                    # Identify which tasks are qualifying and missing criteria.
                    missing_squads = [
                        t.owner_squad for t in full_tasks
                        if _task_is_high_risk(t) and not _task_has_valid_criteria(t)
                    ]
                    base_summary += (
                        f"; acceptance criteria missing for: {missing_squads}"
                    )
                hitl = HITLRequest(
                    workflow_id=state.workflow_id,
                    origin_squad="hydra",
                    target_squad="human",
                    reason="high_risk",
                    summary=base_summary,
                    options=["approve", "reject", "modify-budget"],
                    default_option="reject",
                )
            hitl_dict = hitl.model_dump(mode="json")
            hitl_dict["gate_node"] = "approval"  # C2: dedupe key half (workflow_id+gate_node)
            # Required-with-spool: transport failures land in
            # ~/.hydra/eights-pending/ and replay at the next node_intake.
            eights.hitl_request(hitl_dict, gate_node="approval")
            out["pending_hitl"] = hitl_dict

        return out

    def node_approval(state: HydraState) -> dict:
        # Runs only AFTER the operator resumes past the interrupt — the gate
        # itself is rendered+filed by node_planner (see above). This node is
        # post-resume bookkeeping: clear the pending gate (idempotent with
        # `hydra resume`, which also clears it before re-invoking).
        #
        # Clobber guard (Codex verdict_ZCsp2WBc3e item 2): only clear a gate
        # this node owns. If pending_hitl carries a DIFFERENT gate_node (a
        # foreign gate landed via replay/update_state between the operator's
        # clear and this continuation), leave it untouched so the newer gate
        # is never silently discarded.
        cur = state.pending_hitl
        if isinstance(cur, dict) and cur.get("gate_node") not in (None, "approval"):
            return {"phase": "approval"}
        return {
            "pending_hitl": None,
            "phase": "approval",
        }

    def _judge_envelope(
        state: HydraState,
        env: dict,
        *,
        is_post_synthesis: bool = False,
        skeleton_ids: list[str] | None = None,
    ) -> list[dict]:
        """Apply route_judge + dispatch_judge to one envelope.

        `skeleton_ids`, when given, collects the ids of verdicts produced by
        the engine's NoOp skeleton (Hydra#103).

        Returns the list of JudgeVerdict dicts produced (empty if route=skip).
        Errors are caught and surfaced as a synthetic 'fail' verdict so the
        supervisor never silently swallows a judge failure.

        Policy gating: squads not in `policy.enabled_squads` fall back to the
        NoOp client (skeleton verdict) — useful for Phase-2 staged rollout.
        """
        origin = env.get("origin_squad")
        route = route_judge(
            env,
            origin_squad=origin,
            profile=profile,
            is_post_synthesis=is_post_synthesis,
            # B5: policy-driven vendor ordering, not router.py's own hardcoded
            # default (`judge_policy` is already loaded above from
            # policy.yaml / the project's .hydra/judge_policy.yaml override).
            preferred_judge_vendors=list(judge_policy.preferred_judge_vendors),
        )
        if route.tier == "skip" or not route.rubric_ids:
            emit_trace(judge_trace_root, state.workflow_id, "judge.skipped", {
                "envelope_id": env.get("id"),
                "envelope_type": env.get("type"),
                "rationale": route.rationale,
            })
            return []

        # Squad gating: use NoOp for squads not yet rolled out.
        squad_enabled = judge_policy.squad_enabled(origin if not is_post_synthesis else None)
        if squad_enabled and critique_client is not None:
            use_client = critique_client
        else:
            # RC4 fail-loud: a skeleton verdict is NOT a real evaluation. When the
            # squad IS enabled but no real critique client is wired (dry run, or
            # pp_codex/pp_agy unconfigured on a live run), surface that the
            # verdict is a no-op skeleton rather than silently downgrading to
            # "revise" and churning Reflexion. On a real dispatcher run RC3/RC4
            # auto-wiring means critique_client is never None here.
            use_client = NoOpCritiqueClient()
            if squad_enabled and critique_client is None:
                emit_trace(judge_trace_root, state.workflow_id, "judge.skeleton_fallback", {
                    "envelope_id": env.get("id"),
                    "envelope_type": env.get("type"),
                    "rationale": (
                        "squad enabled but no real critique client wired — verdict is a "
                        "NoOp skeleton, not a real evaluation. Wire MCPCritiqueClient "
                        "(real dispatcher) or expect Reflexion churn."
                    ),
                })

        out: list[dict] = []
        judge_vendors = list(route.preferred_judge_vendors or ["codex"])
        gen_vendor = _resolve_generator_vendor(env)
        for rubric_id in route.rubric_ids:
            emit_trace(judge_trace_root, state.workflow_id, "judge.invoked", {
                "envelope_id": env.get("id"),
                "envelope_type": env.get("type"),
                "rubric_id": rubric_id,
                "judge_vendor": judge_vendors[0],
                "judge_vendors": judge_vendors,
                "tier": route.tier,
                "squad_enabled": squad_enabled,
                "is_post_synthesis": is_post_synthesis,
            })
            try:
                verdict, attempts = dispatch_judge_with_fallback(
                    envelope=env,
                    rubric_id=rubric_id,
                    judge_vendors=judge_vendors,
                    workflow_id=state.workflow_id,
                    generator_vendor=gen_vendor,
                    client=use_client,
                )
            except Exception as e:
                # JUDGE-004: `dispatch_judge_with_fallback` ALREADY converts every
                # vendor/infra failure (JudgeDispatchError) to an honest `skip`
                # internally and never re-raises it. So anything escaping here is a
                # GENUINE bug (e.g. an unknown rubric_id → KeyError, a Pydantic
                # ValidationError), NOT an infra outage. The old code fabricated a
                # `skip` for it — and because `skip` is excluded from both Borda and
                # fail-triggered HITL, that SILENTLY removed a judge from the
                # governance plane while the run reported success. Surface the bug
                # loudly instead of masking it: trace `judge.bug` then re-raise.
                emit_trace(judge_trace_root, state.workflow_id, "judge.bug", {
                    "envelope_id": env.get("id"),
                    "rubric_id": rubric_id,
                    "error": str(e),
                    "error_type": type(e).__name__,
                })
                raise
            # Per-attempt traces: which vendor was tried, and why we fell through.
            for att in attempts:
                emit_trace(
                    judge_trace_root, state.workflow_id,
                    "judge.attempt" if att.get("ok") else "judge.fallback", {
                        "envelope_id": env.get("id"),
                        "rubric_id": rubric_id,
                        "vendor": att.get("vendor"),
                        "ok": att.get("ok", False),
                        "reason": att.get("reason"),
                        "retryable": att.get("retryable"),
                    },
                )
            # Cross-vendor distinctness: on a cross_vendor gate the judge MUST be
            # a different vendor than the GENERATOR (resolved real vendor, not the
            # squad slug). If they collide (e.g. a future misconfig), the gate is
            # not actually cross-vendor — surface it and mark the verdict degraded.
            if (route.tier == "cross_vendor"
                    and not judge_policy.cross_vendor_distinct(gen_vendor, verdict.judge_vendor)):
                verdict = verdict.model_copy(update={
                    "score_json": {**(verdict.score_json or {}),
                                   "_judge_degraded": True, "_vendor_violation": True},
                })
                emit_trace(judge_trace_root, state.workflow_id, "judge.vendor_violation", {
                    "envelope_id": env.get("id"),
                    "rubric_id": rubric_id,
                    "generator_vendor": gen_vendor,
                    "judge_vendor": verdict.judge_vendor,
                    "tier": route.tier,
                })
            # Also flag a disallowed (generator, judge) pair when a policy is set.
            elif not judge_policy.vendor_pair_allowed(gen_vendor, verdict.judge_vendor):
                emit_trace(judge_trace_root, state.workflow_id, "judge.vendor_pair_unlisted", {
                    "envelope_id": env.get("id"),
                    "generator_vendor": gen_vendor,
                    "judge_vendor": verdict.judge_vendor,
                })
            out.append(verdict.model_dump(mode="json"))
            if skeleton_ids is not None and isinstance(use_client, NoOpCritiqueClient):
                skeleton_ids.append(str(verdict.id))
            emit_trace(judge_trace_root, state.workflow_id, "judge.verdict", {
                "envelope_id": env.get("id"),
                "rubric_id": rubric_id,
                "outcome": verdict.outcome,
                "judge_vendor": verdict.judge_vendor,
                "degraded": bool((verdict.score_json or {}).get("_judge_degraded")),
                "score_json": verdict.score_json,
            })
        return out

    def _decision_packet_task_fields(task: Any) -> dict[str, Any]:
        """Hydra#69 round 5 defect 4: the SINGLE source for the fields every
        `CSuiteDecisionPacket` constructed for a `TaskState` must carry.

        Previously only `node_dispatch`'s sequential-loop `_build_payload`
        threaded `acceptance_criteria`/`envelope_type` onto the packet
        (Hydra#69 follow-up defect 6) — `_dispatch_best_of_n`'s per-candidate
        packet and `_reflexion_retry`'s retry packet each hand-built their
        own `CSuiteDecisionPacket` with neither field, so a best-of-N
        candidate or a reflexion retry silently reverted to the DEFAULT
        judge gate/rubric instead of the task's own acceptance criteria and
        envelope type. Every `CSuiteDecisionPacket` constructor for a task
        (`_build_payload`, `_dispatch_best_of_n`, `_reflexion_retry`) now
        spreads this helper's output into its own packet instead of
        hand-duplicating the field derivation a second/third time.
        """
        return {
            "acceptance_criteria": (
                list(getattr(task, "acceptance_criteria", None) or []) or None
            ),
            "envelope_type": getattr(task, "envelope_type", None),
        }

    def _dispatch_best_of_n(
        state: HydraState,
        pack,
        task,
        artifacts: list[dict],
        verdicts_out: list[dict],
    ) -> list[dict]:
        """Produce N candidate outputs from a squad and Borda-rank them.

        Only invoked when pack.best_of_n >= 2 AND the squad is in
        policy.enabled_squads (real judging gated by Phase-2 allowlist —
        otherwise N>=2 would burn judge calls for no gain).

        Returns the WINNING envelopes (loser envelopes archived in artifacts).
        Falls back to single-shot dispatch if anything goes wrong.
        """
        from .judge.best_of_n import (
            judge_and_rank,
            NoRankableVerdictsError,
            UnjudgeableEnvelopeError,
        )

        n = pack.best_of_n
        squad_enabled = judge_policy.squad_enabled(pack.slug)
        client_for_bon = critique_client if squad_enabled else NoOpCritiqueClient()

        candidates: list[dict] = []
        per_candidate_winners: list[dict] = []
        for i in range(n):
            # WS9 Fix 2: thread task.model_tier onto best-of-N packets.
            payload = CSuiteDecisionPacket(
                workflow_id=state.workflow_id,
                origin_squad="hydra",
                target_squad=pack.slug,
                origin="BOARDROOM",
                # Vary the objective slightly per candidate so a deterministic
                # squad still produces N traceable artifacts. Real diversity
                # comes from the underlying responder's temperature/seed.
                objective=f"{task.description}\n\n[bon-candidate {i+1}/{n}]",
                target_repo_id=state.target_repo_id,
                target_repo_subpath=getattr(task, "target_repo_subpath", None) or state.target_repo_subpath,
                model_tier=getattr(task, "model_tier", None),
                # Hydra#69 round 5 defect 4: single shared source — see
                # `_decision_packet_task_fields`'s docstring.
                **_decision_packet_task_fields(task),
            )
            try:
                result = execute_squad(state, pack, payload, dispatcher)
            except Exception as e:
                emit_trace(judge_trace_root, state.workflow_id, "judge.bon_candidate_error", {
                    "candidate": i, "error": str(e),
                })
                continue
            # Fix 2b: charge + gate after every best-of-N candidate.
            _cost_usd, _cost_tok, _cost_src = _extract_squad_cost(result)
            _block, _downgrade = charge_and_gate(state, _cost_usd, _cost_tok, source=_cost_src)
            # F34: budget_charge to eights (fail-soft; never blocks local work).
            eights.budget_charge(
                workflow_id=str(state.workflow_id),
                usd=_cost_usd, tokens=_cost_tok,
                purpose=f"best_of_n candidate {i}",
            )
            if _cost_usd == 0.0 and _cost_tok == 0:
                emit_trace(judge_trace_root, state.workflow_id, "budget.cost_unavailable", {
                    "site": "best_of_n", "candidate": i, "squad": pack.slug,
                })
            if _downgrade and not state.budget_downgrade_active:
                state.budget_downgrade_active = True
                emit_trace(judge_trace_root, state.workflow_id, "budget.downgrade_tripwire", {
                    "site": "best_of_n", "candidate": i, "squad": pack.slug,
                    "percent_consumed": state.budget.percent_consumed,
                })
            if _block:
                # Budget exhausted mid best-of-N — surface to HITL immediately.
                # Fix 2a: must set state.phase + pending_hitl so that
                # node_dispatch (the caller) detects the surfaced condition and
                # returns the surface payload rather than continuing to dispatch
                # more tasks. A bare `break` was silently swallowed — the state
                # machine never halted and further squads could still be dispatched.
                state.budget_downgrade_active = True
                _bon_hitl: dict[str, Any] = {
                    "workflow_id": str(state.workflow_id),
                    "reason": "over_budget",
                    "gate_node": "dispatch",
                    "summary": (
                        f"Budget exhausted mid best-of-N candidate {i+1}/{n} "
                        f"for squad {pack.slug}: "
                        f"${state.budget.spent_usd:.4f} of "
                        f"${state.budget.budget_usd:.2f} spent."
                    ),
                    "options": ["approve_override", "abort"],
                    "default_option": "abort",
                    "spent_usd": state.budget.spent_usd,
                    "budget_usd": state.budget.budget_usd,
                }
                state.phase = "surfaced"
                state.pending_hitl = _bon_hitl
                # F9: set hitl_return_node so node_dispatch's return (below)
                # carries it through to after_dispatch routing.
                state.hitl_return_node = "dispatch"
                eights.hitl_request(_bon_hitl, gate_node="dispatch")
                emit_trace(judge_trace_root, state.workflow_id, "budget.over_budget_surface", {
                    "site": "best_of_n", "candidate": i, "squad": pack.slug,
                    "spent_usd": state.budget.spent_usd,
                    "budget_usd": state.budget.budget_usd,
                })
                artifacts.extend(result.artifacts)
                break  # node_dispatch will check state.phase == "surfaced"
            artifacts.extend(result.artifacts)
            # Use the first envelope as the candidate the judge will score.
            if not result.envelopes:
                continue
            primary = result.envelopes[0].model_dump(mode="json")
            primary["_bon_candidate_index"] = i
            if result.host_pickup_pending:
                primary["_host_pickup_pending"] = True
            if getattr(result, "pp_loop_terminal", False):
                primary["_pp_loop_terminal"] = True
            # Fix 2 (best-of-N _task_id): stamp originating task_id so
            # _reflexion_retry can resolve the exact task and source its
            # model_tier rather than falling back to first-same-squad.
            primary["_task_id"] = str(task.task_id)
            candidates.append(primary)
            per_candidate_winners.append(primary)

        # If every candidate is host-pickup-pending, skip ranking entirely —
        # there's nothing substantive to score yet. Return them all so the
        # downstream host fulfils each one.
        if candidates and all(c.get("_host_pickup_pending") for c in candidates):
            emit_trace(judge_trace_root, state.workflow_id, "judge.bon_all_pending", {
                "squad": pack.slug, "n": len(candidates),
            })
            return candidates

        if len(candidates) < 2:
            # Not enough candidates to rank — fall back to single output.
            emit_trace(judge_trace_root, state.workflow_id, "judge.bon_fallback", {
                "produced": len(candidates),
            })
            return candidates

        # Pick rubrics by envelope type. Cross-domain + a squad-fit one.
        bon_rubrics = ["constitution-alignment@1"]
        if pack.slug == "executive":
            bon_rubrics.append("board-decision-quality@1")
        elif pack.slug == "garland":
            bon_rubrics.extend(["brand-consistency@1", "audience-fit@1"])

        try:
            # agy is enabled by default (PP_DISABLE_AGY=0); codex is the primary
            # cross-vendor judge. Pass the full preferred-vendor list so a vendor
            # outage degrades to an honest `skip` (excluded from Borda) rather than
            # wedging best-of-N.
            outcome = judge_and_rank(
                candidates,
                rubric_ids=bon_rubrics,
                workflow_id=state.workflow_id,
                judge_vendors=["codex"],
                client=client_for_bon,
                # Real generator vendor (best-of-N candidates are Claude-produced
                # by the executive/garland squads), not the squad slug — so codex
                # judging them is genuinely cross-vendor.
                generator_vendor="claude",
            )
        except NoRankableVerdictsError as e:
            # JUDGE-001: every candidate verdict was `skip` (judge vendor outage).
            # Do NOT anoint a lexicographically-arbitrary winner. Surface it
            # distinctly (judge_unavailable) and return the candidates unranked so
            # downstream can route a human review rather than trust a phantom pick.
            emit_trace(judge_trace_root, state.workflow_id, "judge.bon_no_rankable_verdicts", {
                "squad": pack.slug, "n": len(candidates), "reason": "judge_unavailable",
                "error": str(e),
            })
            try:
                state.error_counters["judge_unavailable"] = (
                    state.error_counters.get("judge_unavailable", 0) + 1
                )
            except Exception:  # noqa: BLE001
                pass
            return candidates
        except UnjudgeableEnvelopeError as e:
            # Cross-vendor judge finding (item 1/6, CRITICAL): unlike a vendor
            # outage, this means at least one candidate's envelope itself is
            # broken (failed strict serialization). Do NOT anoint a winner
            # from a pool that may include it — return the un-ranked
            # candidates unchanged. Every returned envelope still passes
            # through `node_judge_per_squad`'s normal per-envelope judging
            # (this function's callers never tag winners as pre-judged), so
            # the SAME serialization failure is caught there and hard-blocks
            # the workflow (surfaced, never synthesis/done) rather than this
            # best-of-N helper silently working around it.
            emit_trace(judge_trace_root, state.workflow_id, "judge.bon_unjudgeable", {
                "squad": pack.slug, "n": len(candidates), "error": str(e),
            })
            try:
                state.error_counters["unjudgeable_envelope"] = (
                    state.error_counters.get("unjudgeable_envelope", 0) + 1
                )
            except Exception:  # noqa: BLE001
                pass
            return candidates
        except Exception as e:
            emit_trace(judge_trace_root, state.workflow_id, "judge.bon_rank_error", {
                "error": str(e),
            })
            return candidates

        emit_trace(judge_trace_root, state.workflow_id, "judge.borda", {
            "winner_id": outcome.winner_id,
            "leaderboard": outcome.leaderboard,
            "squad": pack.slug,
            "n": len(candidates),
        })
        # Persist the internal verdicts to state so audit + HITL escalation can
        # see them (best_of_n verdicts otherwise live only inside this branch).
        verdicts_out.extend(v.model_dump(mode="json") for v in outcome.verdicts)
        # Archive the loser envelopes to artifacts (episodic-memory ready).
        if outcome.losers:
            artifacts.append({
                "kind": "bon_losers",
                "squad": pack.slug,
                "loser_envelope_ids": [str(e.get("id")) for e in outcome.losers],
                "rationale": "Borda-ranked below winner; preserved per TheEights Kan-cell convention.",
            })
        # Tag the winner so the judge node knows it was already evaluated.
        winner = dict(outcome.winner_envelope)
        winner["_bon_winner"] = True
        return [winner]

    def node_dispatch(state: HydraState) -> dict:
        _emit_node_context(state, "dispatch")
        # Preemptive envelope-ceiling guard. The Claude Code sub-agent that
        # hosts this supervisor is one-shot-per-turn; if the planner emitted
        # too many envelopes for a single dispatch round, surface to HITL
        # before the dispatch loop burns the remaining context. The operator
        # then re-spawns the supervisor per phase_batch (planner contract) or
        # uses direct parallel Agent() fanout.
        if state.is_over_envelope_ceiling():
            state.phase = "surfaced"
            # F9: set hitl_return_node so after_dispatch routes to hitl_gate_dispatch
            # (interrupt_before pause) instead of postcheck/halt. The operator can
            # then acknowledge + resume; the graph re-enters dispatch.
            state.hitl_return_node = "dispatch"
            state.pending_hitl = {
                "workflow_id": str(state.workflow_id),
                "reason": "envelope_ceiling",
                "gate_node": "dispatch",  # C2 dedupe key half
                "summary": (
                    f"Envelope ceiling hit: {len(state.envelopes)} envelopes "
                    f"(ceiling {state.envelope_ceiling})"
                ),
                # F10: "split_phase" had no engine-side behaviour; "acknowledge"
                # maps to "clear gate + continue" in the option dispatch table.
                "options": ["acknowledge", "abort"],
                "remediation": (
                    "Acknowledge to continue dispatch with the current envelope set, "
                    "or abort to park the workflow. "
                    "To split the phase, re-invoke with a raised envelope_ceiling."
                ),
                "envelope_count": len(state.envelopes),
                "envelope_ceiling": state.envelope_ceiling,
            }
            # C2: file the ceiling gate into TheEights' hitl_queue too
            eights.hitl_request(state.pending_hitl, gate_node="dispatch")
            emit_trace(
                judge_trace_root,
                state.workflow_id,
                "supervisor.envelope_ceiling_surface",
                {"count": len(state.envelopes), "ceiling": state.envelope_ceiling},
            )
            return {}
        # Fix 2c — pre-dispatch budget check. If we are already at or over
        # budget before dispatching any task this turn, surface immediately
        # rather than dispatching a squad that would push us further over.
        if should_block_for_budget(state):
            state.budget_downgrade_active = True
            _pre_hitl: dict[str, Any] = {
                "workflow_id": str(state.workflow_id),
                "reason": "over_budget",
                "gate_node": "dispatch",
                "summary": (
                    f"Pre-dispatch budget check: already at/over budget "
                    f"(${state.budget.spent_usd:.4f} of ${state.budget.budget_usd:.2f})."
                ),
                "options": ["approve_override", "abort"],
                "default_option": "abort",
                "spent_usd": state.budget.spent_usd,
                "budget_usd": state.budget.budget_usd,
            }
            eights.hitl_request(_pre_hitl, gate_node="dispatch")
            emit_trace(judge_trace_root, state.workflow_id, "budget.pre_dispatch_block", {
                "spent_usd": state.budget.spent_usd,
                "budget_usd": state.budget.budget_usd,
            })
            return {
                "phase": "surfaced",
                "pending_hitl": _pre_hitl,
                "budget_downgrade_active": True,
                # F9: signal after_dispatch to route to hitl_gate_dispatch
                "hitl_return_node": "dispatch",
            }

        state.phase = "executing"
        # For each pending task, drive the squad. The dispatcher is responsible
        # for actually invoking MCP / skills / subprocesses.
        new_decisions: list[dict] = []
        artifacts: list[dict] = []
        bon_verdicts: list[dict] = []

        # Belt-and-suspenders dedup at the dispatch point: state.tasks uses an
        # append reducer (_append in state.py), so re-plan passes or replay can
        # accumulate duplicate task_ids. Dispatching the same task_id twice would
        # double-charge budget and produce redundant envelopes. Keep first
        # occurrence per task_id (preserves order and all identity fields).
        _seen_dispatch_ids: set[str] = set()
        _dispatch_tasks: list[TaskState] = []
        for _t in state.tasks:
            _tid = str(_t.task_id)
            if _tid not in _seen_dispatch_ids:
                _seen_dispatch_ids.add(_tid)
                _dispatch_tasks.append(_t)

        # RA-12a: skip tasks the attended host already drove to a terminal
        # "complete" outcome. attended_done_task_ids is a replace-by-default list
        # populated by _cmd_attended_submit when final_status="complete" (a subset
        # of attended_completed_task_ids). Marking these tasks "done" here — before
        # _all_task_payloads and the fleet/sequential dispatch — excludes them from
        # ALL dispatch paths without ever calling execute_squad or the drive loop.
        # We do NOT flip task.status via the _append reducer (which would duplicate
        # the task); we mutate in-place so the sequential loop's `status != "pending"`
        # guard naturally skips them.
        _attended_done_set: frozenset[str] = frozenset(
            getattr(state, "attended_done_task_ids", None) or []
        )
        for _adt in _dispatch_tasks:
            if _adt.status == "pending" and str(_adt.task_id) in _attended_done_set:
                _adt.status = "done"
                emit_trace(
                    judge_trace_root,
                    state.workflow_id,
                    "dispatch.attended_already_complete",
                    {"task_id": str(_adt.task_id), "squad": _adt.owner_squad},
                )

        # WS8 SLICE 1 — shared payload factory used by BOTH the sequential loop
        # and the fleet path so construction is never duplicated.
        # WS9 Fix 2: thread task.model_tier onto the dispatch packet so
        # _via_mcp can route to the correct pp team/profile.
        def _build_payload(task: TaskState) -> CSuiteDecisionPacket:
            # WS8 SLICE 1: per-task repo wins over workflow-level target_repo_id.
            # task.target_repo_id is set by the planner (or /hydra:run --repo) to
            # enable distinct-repo fleet dispatch.  Falls back to the workflow root.
            pack_for_task = packs.get(task.owner_squad)
            _task_repo_id = getattr(task, "target_repo_id", None)
            _task_repo_subpath = getattr(task, "target_repo_subpath", None)
            return CSuiteDecisionPacket(
                workflow_id=state.workflow_id,
                origin_squad="hydra",
                target_squad=pack_for_task.slug if pack_for_task else task.owner_squad,
                origin="BOARDROOM",
                objective=task.description,
                target_repo_id=_task_repo_id if _task_repo_id is not None else state.target_repo_id,
                target_repo_subpath=(
                    _task_repo_subpath
                    if _task_repo_subpath is not None
                    else state.target_repo_subpath
                ),
                model_tier=getattr(task, "model_tier", None),
                pp_team=getattr(task, "pp_team", None),
                pp_profile=getattr(task, "pp_profile", None),
                # Hydra#69 follow-up defect 6 / round 5 defect 4: same fields
                # the attended request text folds in (cli.py, defect E) —
                # carried through here (via the single shared helper) so the
                # detached/fleet leg, best-of-N candidates, and reflexion
                # retries all get them too.
                **_decision_packet_task_fields(task),
            )

        # WS8 Fix 5: build EVERY pending task's payload EXACTLY ONCE, up-front,
        # before the fleet/sequential branch decision. Both paths consume
        # _all_task_payloads; _build_payload is never called a second time.
        # A build failure for a task produces None in the map; that task falls
        # to the sequential path and fails there (pack missing or exception).
        _all_task_payloads: dict[int, Any] = {}
        for _pt in _dispatch_tasks:
            if _pt.status == "pending":
                try:
                    _all_task_payloads[id(_pt)] = _build_payload(_pt)
                except Exception:
                    pass  # None entry; sequential loop will mark task failed

        # WS8 SLICE 1: fleet gating predicate.
        # Eligibility: fleet_parallel flag AND >=2 pending tasks that are:
        #   (a) NOT best-of-N, (b) pack.entrypoint == "mcp" (engineering only),
        #   (c) have DISTINCT non-None task.target_repo_id values.
        # Non-mcp tasks (impersonation/claude-skill/stub) are never fleet-eligible
        # because they race on state.error_counters and ignore target_repo_id
        # (fleet.py engineering-only eligibility). They remain on the sequential path.
        # Hydra#69 defect F: filter out stale-revision/superseded/deps-unmet
        # tasks BEFORE fleet selection — otherwise a superseded plan
        # placeholder or step task could be fanned out to the fleet even
        # though the sequential loop above would have skipped it.
        _fleet_candidate_tasks: list[TaskState] = [
            t for t in _dispatch_tasks
            if t.status == "pending"
            and packs.get(t.owner_squad) is not None
            and not (packs[t.owner_squad].best_of_n and packs[t.owner_squad].best_of_n >= 2)
            and packs[t.owner_squad].entrypoint == "mcp"  # Fix 3+4: mcp-only
            and id(t) in _all_task_payloads  # skip tasks whose payload build failed
            and task_eligible_for_dispatch(state, t)
        ]
        # Alias: fleet candidates share the already-built payloads.
        _fleet_candidate_payloads: dict[int, Any] = {
            id(t): _all_task_payloads[id(t)] for t in _fleet_candidate_tasks
        }

        _distinct_non_none_repo_ids: set[str] = {
            str(_fleet_candidate_payloads[id(t)].target_repo_id)
            for t in _fleet_candidate_tasks
            if id(t) in _fleet_candidate_payloads
            and _fleet_candidate_payloads[id(t)].target_repo_id is not None
        }

        _use_fleet = (
            state.fleet_parallel
            and len(_fleet_candidate_tasks) >= 2
            and len(_distinct_non_none_repo_ids) >= 2
            # P1: never race a parallel fleet against an active plan barrier.
            and not plan_barrier_active(state)
            # Hydra#88: the fleet runs mcp tasks in-graph, so an attended live
            # supervisor must take the sequential path, which defers them.
            and not (_attended and getattr(dispatcher, "live_execution", False))
        )

        if _use_fleet:
            # WS8 SLICE 1: parallel fleet path.
            # Dispatcher factory: each worker gets a FRESH dispatcher with its OWN
            # asyncio event loop (Fix 2 -- no shared loop race).
            # MCPStdioDispatcher._run calls run_until_complete on self._loop; two
            # threads sharing one loop would raise "This event loop is already running".
            # Constructing per-worker MCPStdioDispatcher instances (same project_root
            # + verbose setting) gives each worker an independent _loop=None baseline.
            if hasattr(dispatcher, "project_root"):
                _pr = dispatcher.project_root
                _vb = getattr(dispatcher, "verbose", False)
                _dcls = dispatcher.__class__
                # RBAC: capture the allow-list map and active handoffs from the
                # original (already-configured) dispatcher so each worker dispatcher
                # enforces IDENTICAL tool allow-lists. A blank _squad_packs={} would
                # let fleet MCP calls bypass per-squad RBAC entirely.
                _squad_packs_snapshot: dict[str, Any] = dict(
                    getattr(dispatcher, "_squad_packs", {}) or {}
                )
                _handoffs_snapshot: list[dict[str, Any]] = list(
                    getattr(dispatcher, "_active_handoffs", []) or []
                )
                # _tool_tracker is MUTATED on every MCP call (appends to _calls
                # list on each invocation) so it MUST NOT be shared across worker
                # threads.  Each worker gets a FRESH tracker; the original tracker
                # is only referenced here to copy its _packs config (read-only).
                _orig_tracker: Any = getattr(dispatcher, "_tool_tracker", None)
                _tracker_packs: Any = (
                    getattr(_orig_tracker, "_packs", {}) if _orig_tracker is not None else {}
                )
                # Propagate the live drive flag so fleet workers also drive pp to
                # real codegen (not just scaffold) on each target repo.
                _drive_pp: bool = bool(getattr(dispatcher, "drive_pp_loop", False))

                def _dispatcher_factory(
                    _cls: type = _dcls,
                    _root: Any = _pr,
                    _v: bool = _vb,
                    _sp: dict[str, Any] = _squad_packs_snapshot,
                    _ho: list[dict[str, Any]] = _handoffs_snapshot,
                    _tp: Any = _tracker_packs,
                    _drive: bool = _drive_pp,
                ) -> Dispatcher:
                    d = _cls(project_root=_root, verbose=_v)
                    # RBAC: shared read-only state (packs + handoffs are not mutated
                    # during dispatch — only read by _check_tool_rbac).
                    if hasattr(d, "set_squad_packs"):
                        d.set_squad_packs(_sp)
                    if hasattr(d, "_active_handoffs"):
                        d._active_handoffs = list(_ho)
                    if _drive:
                        d.drive_pp_loop = True
                    # Tool tracker: FRESH instance per worker (not the shared ref)
                    # so concurrent .record() calls never race on one list.
                    # The factory does NOT append to any shared list — pure
                    # construct+configure+return (no side effects on shared state).
                    if hasattr(d, "_tool_tracker") and _orig_tracker is not None:
                        from .tool_analytics import ToolUsageTracker
                        d._tool_tracker = ToolUsageTracker(packs=_tp)
                    return d
            else:
                # Stub/mock dispatchers have no asyncio loop; safe to share.
                def _dispatcher_factory(_d: Dispatcher = dispatcher) -> Dispatcher:  # type: ignore[misc]
                    return _d

            # Wrap stored payloads so dispatch_fleet never calls build_payload again.
            def _stored_payload_builder(task: TaskState) -> Any:
                return _fleet_candidate_payloads[id(task)]

            # WS8 SLICE 2: cancel-on-surfaced policy.
            # A "surfaced" result means the task requires HITL or has aborted;
            # continuing to spend on remaining tasks is wasteful.  Set the
            # cancel_event so not-yet-started workers skip dispatch immediately.
            # In-flight workers that already passed their entry-check complete
            # naturally (threads cannot be force-killed; this is documented).
            # Note: over-budget cancellation is handled by the post-join pass-2
            # budget gate (which fires after ALL results are available).  The
            # cancel-on-surfaced policy is a proactive guard that fires as soon
            # as any result comes back surfaced — before all workers are done.
            def _cancel_on_surfaced(result: SquadResult) -> bool:
                return result.status == "surfaced"

            _fleet_results, _fleet_worker_trackers = dispatch_fleet(
                state,
                _fleet_candidate_tasks,
                _dispatcher_factory,
                build_payload=_stored_payload_builder,
                packs=packs,
                max_concurrency=getattr(state, "fleet_max_concurrency", None),
                should_cancel=_cancel_on_surfaced,
            )
            # WS8 SLICE 2 Fix 4: mark that the fleet path actually ran so
            # node_synthesis can gate on this flag (not just distinct repo count).
            state.fleet_dispatched = True
            # Merge per-worker tool tracker calls into the original tracker.
            # Iterate in INPUT INDEX ORDER (0..n-1) so the merge is deterministic
            # regardless of thread completion order.  Writing to a distinct
            # pre-allocated slot (in dispatch_fleet) means no shared list.append
            # ever ran from a worker thread — race-free by design.
            _orig_tt = getattr(dispatcher, "_tool_tracker", None)
            if _orig_tt is not None:
                for _wt in _fleet_worker_trackers:
                    if _wt is not None:
                        _orig_tt._calls.extend(_wt._calls)
                        _wt._calls = []  # free memory; worker is done

            # Fix 6 (two-pass fleet merge):
            # PASS 1 -- charge ALL fleet results before making any budget decision.
            # Since all workers have already joined, every result is available.
            # Charging them one at a time (sequentially in the main thread) keeps
            # the ledger monotonic. We record which tasks blocked and which
            # triggered downgrade, but we do NOT surface HITL until pass 2.
            #
            # WS8 SLICE 4 — per-repo fleet budget isolation:
            # charge_and_gate_repo returns (repo_over, global_block, downgrade).
            # ISOLATION: repo_over does NOT set _fleet_any_block — only global_block
            # triggers the fleet-wide HITL. Per-repo over is FLAGGED (collected in
            # _fleet_repos_over) for the operator breakdown; it is NOT a stop.
            # The HITL payload includes a per-repo breakdown so the operator can see
            # which repo(s) exceeded their allocation even when the global budget
            # was not exhausted.
            _fleet_any_block = False
            _fleet_last_blocking_squad = ""
            _fleet_repos_over: set[str] = set()  # repos that exceeded per-repo alloc
            for fleet_task, result in zip(_fleet_candidate_tasks, _fleet_results):
                pack = packs.get(fleet_task.owner_squad)
                # Always extract and charge cost for EVERY result — even failed ones.
                # A failed paid MCP call may still have incurred spend; skipping the
                # charge produces ledger undercount and makes the HITL budget summary
                # inaccurate (Fix 6 gap: failed results must be charged before continue).
                _cost_usd, _cost_tok, _cost_src = _extract_squad_cost(result)
                if pack is not None:
                    _repo_over, _block, _downgrade = charge_and_gate_repo(
                        state, fleet_task.target_repo_id, _cost_usd, _cost_tok,
                        source=_cost_src,
                    )
                    if _cost_usd == 0.0 and _cost_tok == 0:
                        emit_trace(judge_trace_root, state.workflow_id, "budget.cost_unavailable", {
                            "site": "dispatch_fleet", "squad": pack.slug,
                        })
                    if _downgrade and not state.budget_downgrade_active:
                        state.budget_downgrade_active = True
                        emit_trace(judge_trace_root, state.workflow_id, "budget.downgrade_tripwire", {
                            "percent_consumed": state.budget.percent_consumed,
                            "spent_usd": state.budget.spent_usd,
                            "budget_usd": state.budget.budget_usd,
                            "squad": pack.slug,
                        })
                    # ISOLATION: repo_over is flagged but does NOT block the fleet.
                    # Only global_block (spent >= budget_usd) triggers a fleet stop.
                    if _repo_over and fleet_task.target_repo_id is not None:
                        _fleet_repos_over.add(fleet_task.target_repo_id)
                        emit_trace(
                            judge_trace_root,
                            state.workflow_id,
                            "budget.repo_over_allocation",
                            {
                                "repo_id": fleet_task.target_repo_id,
                                "repo_spent": state.budget.repo_spend.get(
                                    fleet_task.target_repo_id, 0.0
                                ),
                                "repo_alloc": state.budget.repo_budgets.get(
                                    fleet_task.target_repo_id, 0.0
                                ),
                                "global_spent": state.budget.spent_usd,
                                "global_budget": state.budget.budget_usd,
                            },
                        )
                    if _block:
                        _fleet_any_block = True
                        _fleet_last_blocking_squad = pack.slug
                # ── Unconditional artifact + envelope collection (BEFORE any continue) ──
                # Artifacts are collected from EVERY result — done, failed, AND
                # cancelled — so no task's artifacts are dropped from state before
                # synthesis can list them.  A failed task may have produced artifacts
                # worth surfacing; a cancelled worker produces none but extend([]) is
                # harmless.  Envelopes are collected here too (when pack is known) so
                # the task_id tag and eights record are always written regardless of
                # the status branch below.
                artifacts.extend(result.artifacts)
                if pack is not None:
                    for produced in result.envelopes:
                        d = produced.model_dump(mode="json")
                        try:
                            d = _validate_and_redact_envelope(
                                d, direction="inbound_from_squad",
                                squad_id=pack.slug,
                            )
                        except (ValueError, Exception):
                            fleet_task.status = "failed"
                            state.error_counters[fleet_task.owner_squad] = (
                                state.error_counters.get(fleet_task.owner_squad, 0) + 1
                            )
                            continue
                        if result.host_pickup_pending:
                            d["_host_pickup_pending"] = True
                        if getattr(result, "pp_loop_terminal", False):
                            d["_pp_loop_terminal"] = True
                        d["_task_id"] = str(fleet_task.task_id)
                        new_decisions.append(d)
                        eights.envelope_record(d)

                # ── Status-based handling (continues are safe now that artifacts/
                #    envelopes are already collected above) ──
                # Invariant: a "failed" set by envelope validation above must
                # never be overwritten by ANY branch here — cancelled, failed,
                # or done/surfaced.  Apply the guard at EVERY assignment so the
                # rule is uniform and impossible to accidentally violate in a
                # future edit.
                if result.status == "cancelled":
                    # Cancelled tasks (WS8 SLICE 2): the worker never dispatched,
                    # so there are no envelopes or artifacts to collect.  Do NOT
                    # increment error_counters — cancellation is not an error.
                    if fleet_task.status != "failed":
                        fleet_task.status = "cancelled"
                    continue
                if pack is None or result.status == "failed":
                    if fleet_task.status != "failed":
                        fleet_task.status = "failed"
                    if pack is not None:
                        state.error_counters[fleet_task.owner_squad] = (
                            state.error_counters.get(fleet_task.owner_squad, 0) + 1
                        )
                    continue
                # Record the task status for done/surfaced/running results.
                # Do NOT clobber a "failed" status set by envelope validation.
                if fleet_task.status != "failed":
                    fleet_task.status = result.status

            # PASS 2 -- budget block decision, now that ALL spend is charged.
            # The ledger reflects the full fleet spend; the HITL summary is accurate.
            #
            # WS8 SLICE 4 — per-repo breakdown in the HITL payload.
            # Build breakdown even when no block (the trace above already emitted
            # repo_over events); include in the HITL payload when global block fires
            # so the operator can see which repos overspent their allocation.
            # Per-repo breakdown: iterate allocated repos first, then append
            # the "(unattributed)" reconciliation bucket when it holds any spend.
            # This lets the operator see which repos overspent AND verify that
            # sum(breakdown[*].spent) == global spent_usd (full reconciliation).
            _fleet_repo_breakdown: list[dict[str, Any]] = [
                {
                    "repo_id": rid,
                    "allocation": state.budget.repo_budgets.get(rid, 0.0),
                    "spent": state.budget.repo_spend.get(rid, 0.0),
                    "over": rid in _fleet_repos_over,
                }
                for rid in state.budget.repo_budgets
            ]
            _unattributed_spend = state.budget.repo_spend.get("(unattributed)", 0.0)
            if _unattributed_spend > 0.0:
                _fleet_repo_breakdown.append({
                    "repo_id": "(unattributed)",
                    "allocation": None,
                    "spent": _unattributed_spend,
                    "over": False,
                })
            if _fleet_any_block:
                state.budget_downgrade_active = True
                emit_trace(judge_trace_root, state.workflow_id, "budget.over_budget_surface", {
                    "spent_usd": state.budget.spent_usd,
                    "budget_usd": state.budget.budget_usd,
                    "site": "dispatch_fleet",
                    "squad": _fleet_last_blocking_squad,
                    "repos_over": list(_fleet_repos_over),
                })
                _hitl_fleet_budget: dict[str, Any] = {
                    "workflow_id": str(state.workflow_id),
                    "reason": "over_budget",
                    "gate_node": "dispatch",
                    "summary": (
                        f"Budget exhausted (fleet): ${state.budget.spent_usd:.4f} of "
                        f"${state.budget.budget_usd:.2f} (all {len(_fleet_results)} "
                        f"fleet results charged before surface)."
                    ),
                    "options": ["approve_override", "abort"],
                    "default_option": "abort",
                    "spent_usd": state.budget.spent_usd,
                    "budget_usd": state.budget.budget_usd,
                    # WS8 SLICE 4 — per-repo breakdown so the operator can see
                    # which repos overspent their allocation even when the global
                    # budget was the proximate trigger.
                    "repo_breakdown": _fleet_repo_breakdown,
                }
                eights.hitl_request(_hitl_fleet_budget, gate_node="dispatch")
                return {
                    "envelopes": new_decisions,
                    "artifacts": artifacts,
                    "verdicts": bon_verdicts,
                    "phase": "surfaced",
                    "pending_hitl": _hitl_fleet_budget,
                    "budget_downgrade_active": True,
                    "open_pp_runs": state.open_pp_runs,
                    # F9: signal after_dispatch to route to hitl_gate_dispatch.
                    "hitl_return_node": "dispatch",
                }
            # Fleet tasks now have status != "pending"; the sequential loop
            # below skips them. Non-mcp and best-of-N tasks are still pending.

        # --- Original sequential dispatch path (default; unchanged) ----------
        # RC1: delegation envelopes emitted by an orchestrator squad during this
        # loop are collected here and forwarded to their target squad in a single
        # sweep after the loop. Each entry: (envelope_obj, producer_slug, target_slug).
        _forward_queue: list[tuple[Any, str, str]] = []
        # P1 plan-barrier: while a plan is mid-authoring/judging/rejected,
        # only the planning task itself may dispatch. No-op today (nothing
        # ever sets plan_status away from "none").
        _barrier_active = plan_barrier_active(state)
        for task in _dispatch_tasks:
            if task.status != "pending":
                continue
            if _barrier_active and task.owner_squad != "planning":
                continue
            # Hydra#69 defect F: one shared predicate — stale-revision,
            # explicitly-superseded (the revision-0 placeholder case), and
            # unmet plan_deps_satisfied. tasks is append-only, so a
            # superseded plan's step tasks (or a supplanted whole-goal
            # placeholder) would otherwise execute after a replan/approval.
            if not task_eligible_for_dispatch(state, task):
                continue
            pack = packs.get(task.owner_squad)
            if pack is None:
                task.status = "failed"
                continue

            # Fix B: the deterministic live engine cannot run non-mcp squads
            # (agent-impersonation / claude-skill) — the live dispatcher only
            # returns host_pickup_required placeholders, which strand work and
            # emit misleading judge.bon_all_pending / RBAC / cost noise. Defer
            # them to the host (mirrors ingest.py policy); the host runs the
            # skill and re-injects emitted envelopes via the continuation
            # transport (hydra.workflow.submit_envelopes -> ingest). Stub/test
            # dispatchers (live_execution=False) keep the legacy in-graph path.
            #
            # Native Claude Code plugins are *always* attended: even a
            # deterministic/test dispatcher must not fabricate a best-of-N
            # execution path for them. Other non-MCP packs keep their legacy
            # in-graph behavior unless the dispatcher is live.
            # RA-5: stub squads are EXCLUDED from this live-defer pre-filter.
            # A stub squad has a real in-graph path (_stub) that returns a
            # canned [STUB] DecisionRecord with status="surfaced" — deferring
            # it to the host strands the task as deferred_to_host instead of
            # surfacing the honest stub signal. Only agent-impersonation and
            # claude-skill (which genuinely need a host executor) are deferred.
            # E2-22: the mirror case. An attended `hydra approve` pass re-enters
            # this node with a NON-live dispatcher (cli's `_NullDispatcher`).
            # Letting the mcp engineering pack through there scaffolded a
            # skeleton pp "run" from the stub response, emitted a placeholder
            # DECISION_RECORD, and let the NoOp judge score it (`_skeleton:true`
            # verdicts + a Reflexion retry) for work the host had not driven
            # yet. Defer it exactly like the native packs; the attended host
            # drives the real stage loop through host_bridge afterwards.
            # Offline callers that genuinely want the in-graph mcp path (unit
            # tests with a scripted pp dispatcher) opt in explicitly by setting
            # `allow_offline_mcp_dispatch = True` on their dispatcher.
            _live_dispatch = getattr(dispatcher, "live_execution", False)
            _offline_mcp_ok = getattr(
                dispatcher, "allow_offline_mcp_dispatch", False) is True
            if (pack.entrypoint == "claude-native"
                    or (_live_dispatch
                        and pack.entrypoint not in ("mcp", "stub"))
                    or (not _live_dispatch
                        and pack.entrypoint == "mcp"
                        and not _offline_mcp_ok)
                    # Hydra#88: attended mode never runs engineering in-graph,
                    # even live -- the host drives the pp stage loop.
                    or (_attended and _live_dispatch
                        and pack.entrypoint == "mcp")):
                emit_trace(judge_trace_root, state.workflow_id, "dispatch.deferred_to_host", {
                    "squad": pack.slug,
                    "entrypoint": pack.entrypoint,
                    "task_id": str(task.task_id),
                    "execution_mode": execution_mode,
                })
                # Detached-path deferral for non-mcp packs is intentional: the
                # attended path handles these squads via host_bridge.begin_squad_stage
                # squad cursors; detached launch is automation-only and must not
                # try to inline a skill/impersonation dispatch it cannot execute.
                task.status = "deferred_to_host"
                continue

            # Best-of-N branch (pack opt-in via squad.yaml `best_of_n: N`).
            if pack.best_of_n and pack.best_of_n >= 2:
                winners = _dispatch_best_of_n(
                    state, pack, task, artifacts, bon_verdicts
                )
                # Fix 2a: _dispatch_best_of_n sets state.phase="surfaced" when
                # budget is exhausted mid-N. Detect this and return the surface
                # payload immediately rather than continuing to dispatch tasks.
                if state.phase == "surfaced":
                    return {
                        "envelopes": new_decisions,
                        "artifacts": artifacts,
                        "verdicts": bon_verdicts,
                        "phase": "surfaced",
                        "pending_hitl": state.pending_hitl,
                        "budget_downgrade_active": state.budget_downgrade_active,
                        "open_pp_runs": state.open_pp_runs,
                        # F9: propagate hitl_return_node so after_dispatch can
                        # route to hitl_gate_dispatch instead of postcheck/halt.
                        "hitl_return_node": state.hitl_return_node,
                    }
                if winners:
                    new_decisions.extend(winners)
                    # F11: propagate honest deferred_to_host status when EVERY
                    # best-of-N candidate came back as a host_pickup placeholder.
                    # _via_claude_skill already maps host_pickup_required →
                    # deferred_to_host on the single-shot path; the best-of-N
                    # path must honour the same contract so a non-live dispatcher
                    # that actually invokes the skill in-process (unlike Fix B's
                    # live-defer pre-filter) still surfaces the honest status.
                    if all(w.get("_host_pickup_pending") for w in winners):
                        task.status = "deferred_to_host"
                    else:
                        task.status = "done"
                else:
                    task.status = "failed"
                continue

            # Standard single-shot dispatch.
            # Fix 5: consume the pre-built payload; never call _build_payload again.
            payload = _all_task_payloads.get(id(task))
            if payload is None:
                # Payload build failed up-front; fail the task now.
                task.status = "failed"
                state.error_counters[task.owner_squad] = (
                    state.error_counters.get(task.owner_squad, 0) + 1
                )
                continue
            try:
                result = execute_squad(state, pack, payload, dispatcher)
            except Exception as e:
                task.status = "failed"
                state.error_counters[task.owner_squad] = (
                    state.error_counters.get(task.owner_squad, 0) + 1
                )
                continue
            # Fix 2b: charge + gate via centralized helper.
            _cost_usd, _cost_tok, _cost_src = _extract_squad_cost(result)
            _block, _downgrade = charge_and_gate(state, _cost_usd, _cost_tok, source=_cost_src)
            # F34: budget_charge to eights (fail-soft; never blocks local work).
            eights.budget_charge(
                workflow_id=str(state.workflow_id),
                usd=_cost_usd, tokens=_cost_tok,
                purpose="sequential_dispatch",
            )
            if _cost_usd == 0.0 and _cost_tok == 0:
                emit_trace(judge_trace_root, state.workflow_id, "budget.cost_unavailable", {
                    "site": "dispatch", "squad": pack.slug,
                })
            if _downgrade and not state.budget_downgrade_active:
                state.budget_downgrade_active = True
                emit_trace(judge_trace_root, state.workflow_id, "budget.downgrade_tripwire", {
                    "percent_consumed": state.budget.percent_consumed,
                    "spent_usd": state.budget.spent_usd,
                    "budget_usd": state.budget.budget_usd,
                    "squad": pack.slug,
                })
            if _block:
                # >= 100%: surface to HITL, stop dispatching further tasks.
                state.budget_downgrade_active = True
                emit_trace(judge_trace_root, state.workflow_id, "budget.over_budget_surface", {
                    "spent_usd": state.budget.spent_usd,
                    "budget_usd": state.budget.budget_usd,
                    "squad": pack.slug,
                })
                task.status = result.status
                _hitl_over_budget: dict[str, Any] = {
                    "workflow_id": str(state.workflow_id),
                    "reason": "over_budget",
                    "gate_node": "dispatch",
                    "summary": (
                        f"Budget exhausted: ${state.budget.spent_usd:.4f} of "
                        f"${state.budget.budget_usd:.2f} spent after {pack.slug} dispatch."
                    ),
                    "options": ["approve_override", "abort"],
                    "default_option": "abort",
                    "spent_usd": state.budget.spent_usd,
                    "budget_usd": state.budget.budget_usd,
                }
                eights.hitl_request(_hitl_over_budget, gate_node="dispatch")
                return {
                    "envelopes": new_decisions,
                    "artifacts": artifacts,
                    "verdicts": bon_verdicts,
                    "phase": "surfaced",
                    "pending_hitl": _hitl_over_budget,
                    "budget_downgrade_active": True,
                    "open_pp_runs": state.open_pp_runs,
                    # F9: signal after_dispatch to route to hitl_gate_dispatch.
                    "hitl_return_node": "dispatch",
                }
            # M2: coerce unknown/out-of-contract statuses to 'surfaced' so a
            # misbehaving squad pack cannot forge a 'done' when it returned
            # something unrecognisable.  Known-good set mirrors TaskState.status.
            _KNOWN_TASK_STATUSES: frozenset[str] = frozenset({
                "pending", "running", "blocked", "done", "failed",
                "surfaced", "cancelled", "deferred_to_host",
            })
            task.status = (result.status
                           if result.status in _KNOWN_TASK_STATUSES
                           else "surfaced")
            # Validate and redact envelopes crossing the squad boundary back
            # into the supervisor. Invalid envelopes fail the task.
            for produced in result.envelopes:
                d = produced.model_dump(mode="json")
                try:
                    d = _validate_and_redact_envelope(
                        d, direction="inbound_from_squad",
                        squad_id=pack.slug,
                    )
                except (ValueError, Exception):
                    task.status = "failed"
                    state.error_counters[task.owner_squad] = (
                        state.error_counters.get(task.owner_squad, 0) + 1
                    )
                    continue
                if result.host_pickup_pending:
                    d["_host_pickup_pending"] = True
                if getattr(result, "pp_loop_terminal", False):
                    d["_pp_loop_terminal"] = True
                # WS9 Fix 2: tag the envelope with the originating task_id so
                # _reflexion_retry can source model_tier from the EXACT task,
                # not just the first same-squad task.
                d["_task_id"] = str(task.task_id)
                new_decisions.append(d)
                eights.envelope_record(d)
                # RC1: queue delegation envelopes (DEV_TASK/PRD -> engineering,
                # CREATIVE_BRIEF/SHOT_LIST/ASSET_JOB -> garland) emitted by an
                # orchestrator squad (e.g. rlm-gaming) for an in-pass forward to
                # the target squad. Skip self-forwards (target == producer) and
                # already-forwarded envelopes so the single sweep cannot recurse.
                if (
                    getattr(produced, "type", None) in _FORWARD_TARGET_BY_TYPE
                    and not d.get("_forwarded")
                ):
                    _fwd_target = _resolve_forward_target(produced, pack.slug)
                    if _fwd_target is not None:
                        _forward_queue.append((produced, pack.slug, _fwd_target))
            artifacts.extend(result.artifacts)

        # RC1 — single forwarding sweep. Execute each queued delegation envelope
        # against its target squad (engineering/garland) IN THIS dispatch pass so
        # rlm-gaming's design work actually reaches pair-programmer / Helios. The
        # forwarded inbound IS the emitted DEV_TASK/PRD/brief, so _via_mcp reads
        # its instructions + pp_team and auto-defaults the game team off
        # origin_squad="rlm-gaming". Forwarded results are tagged `_forwarded`
        # and never re-queued (no recursion). Budget is charged per forward; a
        # block surfaces exactly like the main loop.
        _seen_forward_ids: set[str] = set()
        # New tasks are returned in the patch (the `tasks` channel has an append
        # reducer) rather than mutated in-place, so they persist in both the
        # LangGraph and pure-python runners.
        _forwarded_tasks: list[TaskState] = []
        for _src_env, _producer, _target in _forward_queue:
            _eid = str(getattr(_src_env, "id", ""))
            if _eid in _seen_forward_ids:
                continue
            _seen_forward_ids.add(_eid)
            _target_pack = packs.get(_target)
            if _target_pack is None:
                continue
            _fwd_task = TaskState(
                owner_squad=_target,
                description=(
                    getattr(_src_env, "instructions", None)
                    or getattr(_src_env, "objective", None)
                    or getattr(_src_env, "summary", None)
                    or f"forwarded {getattr(_src_env, 'type', '?')} from {_producer}"
                ),
                envelope_id=getattr(_src_env, "id", None),
                target_repo_id=getattr(_src_env, "target_repo_id", None) or state.target_repo_id,
                target_repo_subpath=(
                    getattr(_src_env, "target_repo_subpath", None)
                    or state.target_repo_subpath
                ),
                expects_no_changes=bool(getattr(_src_env, 'expects_no_changes', False)),  # Hydra#114
                target_branch=getattr(_src_env, 'target_branch', None) or None,  # Hydra#230
                base_sha=getattr(_src_env, 'base_sha', None) or None,  # Hydra#230
            )
            _forwarded_tasks.append(_fwd_task)
            # Redact at the squad boundary BEFORE engineering/garland sees it —
            # the emitted envelope is semi-trusted skill output, so PII/PHI/
            # financial data + MCP-injection strings must be neutralised here
            # (mirrors the inbound-from-squad redaction). Pass the reconstructed,
            # redacted envelope object to execute_squad, not the raw original.
            try:
                _src_safe_dict = _validate_and_redact_envelope(
                    _src_env.model_dump(mode="json"),
                    direction="outbound_to_squad", squad_id=_target,
                )
                _src_env_safe = validate_envelope(_src_safe_dict)
            except (ValueError, Exception):
                _fwd_task.status = "failed"
                state.error_counters[_target] = state.error_counters.get(_target, 0) + 1
                continue
            try:
                _fwd_result = execute_squad(state, _target_pack, _src_env_safe, dispatcher)
            except Exception:  # noqa: BLE001
                _fwd_task.status = "failed"
                state.error_counters[_target] = state.error_counters.get(_target, 0) + 1
                continue
            _fc_usd, _fc_tok, _fc_src = _extract_squad_cost(_fwd_result)
            _fblock, _fdown = charge_and_gate(state, _fc_usd, _fc_tok, source=_fc_src)
            # F34: budget_charge to eights (fail-soft; never blocks local work).
            eights.budget_charge(
                workflow_id=str(state.workflow_id),
                usd=_fc_usd, tokens=_fc_tok,
                purpose="forwarded_dispatch",
            )
            if _fdown and not state.budget_downgrade_active:
                state.budget_downgrade_active = True
            emit_trace(judge_trace_root, state.workflow_id, "dispatch.forwarded", {
                "from_squad": _producer,
                "to_squad": _target,
                "envelope_type": getattr(_src_env, "type", None),
                "status": _fwd_result.status,
            })
            # _via_mcp already registered any pp run on state.open_pp_runs.
            _fwd_task.status = _fwd_result.status
            for _produced in _fwd_result.envelopes:
                _fd = _produced.model_dump(mode="json")
                try:
                    _fd = _validate_and_redact_envelope(
                        _fd, direction="inbound_from_squad", squad_id=_target,
                    )
                except (ValueError, Exception):
                    _fwd_task.status = "failed"
                    state.error_counters[_target] = state.error_counters.get(_target, 0) + 1
                    continue
                _fd["_forwarded"] = True
                _fd["_task_id"] = str(_fwd_task.task_id)
                if _fwd_result.host_pickup_pending:
                    _fd["_host_pickup_pending"] = True
                if getattr(_fwd_result, "pp_loop_terminal", False):
                    _fd["_pp_loop_terminal"] = True
                new_decisions.append(_fd)
                eights.envelope_record(_fd)
            artifacts.extend(_fwd_result.artifacts)
            if _fblock:
                state.budget_downgrade_active = True
                _hitl_fwd_budget: dict[str, Any] = {
                    "workflow_id": str(state.workflow_id),
                    "reason": "over_budget",
                    "gate_node": "dispatch",
                    "summary": (
                        f"Budget exhausted: ${state.budget.spent_usd:.4f} of "
                        f"${state.budget.budget_usd:.2f} spent after forwarded "
                        f"{getattr(_src_env, 'type', '?')} -> {_target}."
                    ),
                    "options": ["approve_override", "abort"],
                    "default_option": "abort",
                    "spent_usd": state.budget.spent_usd,
                    "budget_usd": state.budget.budget_usd,
                }
                eights.hitl_request(_hitl_fwd_budget, gate_node="dispatch")
                return {
                    "envelopes": new_decisions,
                    "artifacts": artifacts,
                    "verdicts": bon_verdicts,
                    "tasks": _forwarded_tasks,
                    "phase": "surfaced",
                    "pending_hitl": _hitl_fwd_budget,
                    "budget_downgrade_active": True,
                    "open_pp_runs": state.open_pp_runs,
                    # F9: signal after_dispatch to route to hitl_gate_dispatch.
                    "hitl_return_node": "dispatch",
                }

        # P5a: this key pre-declares the node the graph is about to enter, the
        # same discipline E2-22 established for the deferred-to-host case
        # below. `state.plan_status`/`plan_barrier_active` reflect the value
        # going INTO this dispatch pass (this node never writes plan_status),
        # so these checks are safe to run against `state` directly.
        if state.plan_status == "drafted":
            # after_dispatch routes this straight to plan_judge.
            _dispatch_phase = "planning"
        elif _plan_authoring_parked(state):
            # The plan barrier held every non-planning task this pass (the
            # plan is still authoring/awaiting the plan_gate decision/sent
            # back for rework) -- after_dispatch routes to await_host. Report
            # "planning" rather than the E2-22 "executing" default so a
            # status read mid-pass does not claim work that never ran.
            _dispatch_phase = "planning"
        elif _all_tasks_deferred_to_host(state, packs):
            # E2-22: this key pre-declares the node the graph is about to
            # enter. When every task was parked for the attended host there is
            # no next node — after_dispatch ends the pass — so hold the honest
            # "executing" instead of claiming a judge pass that will not run.
            _dispatch_phase = "executing"
        else:
            _dispatch_phase = "judge_per_squad"

        return {
            "envelopes": new_decisions,
            "artifacts": artifacts,
            "verdicts": bon_verdicts,
            "tasks": _forwarded_tasks,
            "phase": _dispatch_phase,
        }

    def _reflexion_retry(
        state: HydraState,
        original_env: dict,
        revise_verdict: dict,
        prior_retry_index: int,
    ) -> tuple[list[dict], list[dict]]:
        """Re-dispatch the source squad once with the critique appended.

        Returns (new_envelope_dicts, new_verdict_dicts). Empty when retry
        is not possible (unknown squad, missing pack, exec failure).
        """
        origin = original_env.get("origin_squad")
        # The envelope's origin_squad is the *producer* (e.g., "executive").
        # Hydra-built initial envelopes have origin_squad="hydra"; in that case
        # nothing meaningful to retry against.
        if not origin or origin in {"hydra", "hydra-judge"}:
            return [], []
        pack = packs.get(origin)
        if pack is None:
            return [], []

        verdict_obj = JudgeVerdict.model_validate(revise_verdict)
        # R3-tail post-mortem: per-workflow ceiling raise after operator HITL
        # approval of a `reflexion_override` request. Default 0 ⇒ no raise ⇒
        # the ×1 invariant default still applies.
        packet = package_retry(
            original_env, verdict_obj,
            prior_retry_index=prior_retry_index,
            max_retry_override=state.reflexion_override_granted_until or None,
        )
        if packet is None:
            return [], []

        # Build a Reflexion-augmented inbound. Embed the critique in the
        # objective so any squad executor sees it via the standard
        # `getattr(inbound, "objective", ...)` path.
        prior_objective = (
            original_env.get("objective")
            or original_env.get("summary")
            or state.root_goal
            or "(retry)"
        )
        retry_obj = (
            f"{prior_objective}\n\n"
            f"=== REFLEXION RETRY #{packet.retry_index} ===\n"
            f"Prior verdict on rubric {revise_verdict.get('rubric_id')}: revise.\n"
            f"Critique to address:\n{revise_verdict.get('critique_md', '')}\n"
        )
        # WS9 Fix 2 (multi-task-per-squad): source model_tier from the EXACT
        # originating task identified by _task_id, not just any same-squad task.
        # Fix A sourced from state.tasks by owner_squad — wrong when a squad has
        # multiple tasks with different tiers.  The dispatch loop now stamps
        # `_task_id` onto each produced envelope so we can look up the precise
        # TaskState here.  Fall back to owner_squad match if _task_id is absent
        # (e.g. envelopes produced by older code paths), then to None.
        _tagged_task_id = original_env.get("_task_id")
        if _tagged_task_id:
            _retry_task = next(
                (t for t in state.tasks if str(t.task_id) == _tagged_task_id),
                None,
            )
        else:
            # Legacy fallback: first same-squad task (pre-_task_id envelopes).
            _retry_task = next(
                (t for t in state.tasks if t.owner_squad == origin),
                None,
            )
        _retry_model_tier = getattr(_retry_task, "model_tier", None)
        retry_envelope = CSuiteDecisionPacket(
            workflow_id=state.workflow_id,
            origin_squad="hydra",
            target_squad=pack.slug,
            origin="BOARDROOM",
            objective=retry_obj,
            parent_id=original_env.get("id"),
            target_repo_id=state.target_repo_id,
            target_repo_subpath=(
                getattr(_retry_task, "target_repo_subpath", None) or state.target_repo_subpath
            ),
            model_tier=_retry_model_tier,
            # Hydra#69 round 5 defect 4: single shared source — see
            # `_decision_packet_task_fields`'s docstring. `_retry_task` may
            # be None (legacy-envelope fallback exhausted); the helper
            # tolerates that via `getattr(None, ..., None)`.
            **_decision_packet_task_fields(_retry_task),
        )

        try:
            result = execute_squad(state, pack, retry_envelope, dispatcher)
        except Exception as e:
            emit_trace(judge_trace_root, state.workflow_id, "judge.reflexion_error", {
                "origin": origin, "error": str(e),
            })
            return [], []
        # Fix 2b: charge + gate for reflexion retries.
        _cost_usd, _cost_tok, _cost_src = _extract_squad_cost(result)
        _block, _downgrade = charge_and_gate(state, _cost_usd, _cost_tok, source=_cost_src)
        # F34: budget_charge to eights (fail-soft; never blocks local work).
        eights.budget_charge(
            workflow_id=str(state.workflow_id),
            usd=_cost_usd, tokens=_cost_tok,
            purpose="reflexion_retry",
        )
        if _cost_usd == 0.0 and _cost_tok == 0:
            emit_trace(judge_trace_root, state.workflow_id, "budget.cost_unavailable", {
                "site": "reflexion", "origin": origin,
            })
        if _downgrade and not state.budget_downgrade_active:
            state.budget_downgrade_active = True
            emit_trace(judge_trace_root, state.workflow_id, "budget.downgrade_tripwire", {
                "site": "reflexion", "origin": origin,
                "percent_consumed": state.budget.percent_consumed,
            })
        if _block:
            # Budget hit during reflexion — surface to HITL immediately.
            # Fix 2b: must set state.phase + pending_hitl so after_judge_per_squad
            # routes to "hitl_gate_judge" (F9) or "postcheck" (halt) rather than
            # continuing to synthesis. A bare `return [], []` was silently swallowed.
            state.budget_downgrade_active = True
            _reflexion_hitl: dict[str, Any] = {
                "workflow_id": str(state.workflow_id),
                "reason": "over_budget",
                "gate_node": "judge_per_squad",
                "summary": (
                    f"Budget exhausted during reflexion retry for squad {origin}: "
                    f"${state.budget.spent_usd:.4f} of "
                    f"${state.budget.budget_usd:.2f} spent."
                ),
                "options": ["approve_override", "abort"],
                "default_option": "abort",
                "spent_usd": state.budget.spent_usd,
                "budget_usd": state.budget.budget_usd,
            }
            state.phase = "surfaced"
            state.pending_hitl = _reflexion_hitl
            # F9: signal after_judge_per_squad to route to hitl_gate_judge.
            state.hitl_return_node = "judge_per_squad"
            eights.hitl_request(_reflexion_hitl, gate_node="judge_per_squad")
            emit_trace(judge_trace_root, state.workflow_id, "budget.reflexion_blocked", {
                "origin": origin, "spent_usd": state.budget.spent_usd,
            })
            return [], []

        new_env_dicts: list[dict] = []
        for produced in result.envelopes:
            d = produced.model_dump(mode="json")
            try:
                d = _validate_and_redact_envelope(
                    d, direction="reflexion_retry_inbound",
                    squad_id=origin,
                )
            except (ValueError, Exception):
                continue
            d["_retry_index"] = packet.retry_index
            # Propagate _task_id through every retry generation so that a
            # retry-of-retry still resolves the exact originating task for
            # tier lookup (not the first-same-squad fallback).
            if _tagged_task_id:
                d["_task_id"] = _tagged_task_id
            new_env_dicts.append(d)

        emit_trace(judge_trace_root, state.workflow_id, "judge.reflexion", {
            "original_envelope_id": original_env.get("id"),
            "retry_index": packet.retry_index,
            "origin_squad": origin,
            "rubric_id": revise_verdict.get("rubric_id"),
            "new_envelope_count": len(new_env_dicts),
        })

        # Re-judge the retry output. Loop ceiling: MAX_RETRY_INDEX caps depth.
        new_verdicts: list[dict] = []
        for new_env in new_env_dicts:
            new_verdicts.extend(_judge_envelope(state, new_env, is_post_synthesis=False))
        return new_env_dicts, new_verdicts

    def node_judge_per_squad(state: HydraState) -> dict:
        """Judge each squad-produced envelope from the most recent dispatch.

        Four responsibilities:
          1. Score each unjudged envelope against its rubrics.
          2. On `revise` (Phase 3): package_retry → re-dispatch source squad
             once, then re-judge. Bounded by Reflexion ×N (default ×1; raised
             per-workflow only via operator-approved `reflexion_override` HITL).
          3. On `fail` with a HITL-severity rubric: surface to HITL.
          4. On `revise` BUT ceiling exhausted (R3-tail post-mortem,
             2026-05-21): surface a `reflexion_override` HITL instead of
             silently advancing. The operator can either approve the raise
             (sets `state.reflexion_override_granted_until` for next pass)
             or accept the partial output.
        """
        state.phase = "judge_per_squad"
        _emit_node_context(state, "judge_per_squad")
        already_judged = {v.get("target_envelope_id") for v in state.verdicts}
        # Cross-vendor judge finding (this round, item 1 HIGH): `state.verdicts`
        # is not the only place an unjudgeable verdict can live -- a persisted
        # JUDGE_VERDICT envelope can also carry outcome="unjudgeable" (e.g. an
        # imported checkpoint, or a replay that reconstructs `state.envelopes`
        # without reconstructing `state.verdicts` in lockstep). `persisted_verdicts_by_id`
        # lets the loop below tell "already folded into state.verdicts this
        # pass, as the SAME record" apart from "only exists as a raw envelope,
        # or shares an id with an unrelated verdict" so neither a replay nor
        # an import can bypass the hard block by omitting the verdict from
        # `state.verdicts` while still shipping it as an envelope, and an id
        # collision with an unrelated verdict can never suppress a genuine
        # unjudgeable hit. Keyed only by non-None ids -- a missing/None id
        # must never collide with another missing/None id.
        persisted_verdicts_by_id = {
            v.get("id"): v for v in state.verdicts if v.get("id") is not None
        }
        new_verdicts: list[dict] = []
        retry_envelopes: list[dict] = []
        retry_verdicts: list[dict] = []
        breach: dict | None = None
        # Cross-vendor judge finding (item 1/6, CRITICAL): the FIRST verdict
        # with outcome="unjudgeable" (envelope failed strict serialization —
        # a data defect, not an infra outage or a quality judgment) HARD
        # BLOCKS this node's advance to synthesis, checked and honored ahead
        # of `breach`/`ceiling_blocked` below. Distinct from a legitimately
        # routed `skip` (`route.tier == "skip"` / no rubric ids at
        # `_judge_envelope` ~line 1543), which still returns `[]` and is
        # correctly excluded from every gate exactly as before.
        unjudgeable_hit: dict | None = None
        # R3-tail: envelopes whose `revise` verdict could not be retried
        # because the active Reflexion ceiling is exhausted. Collected here
        # and surfaced as one `reflexion_override` HITL at the end of the
        # node so a single workflow with multiple ceiling-bound envelopes
        # gets one HITL prompt, not N.
        ceiling_blocked: list[tuple[dict, dict]] = []  # (envelope, revise_verdict)
        # Hydra#103: `revise` on a host-produced (`_attended`) envelope. The
        # engine never re-dispatches that work; it asks the operator.
        attended_revise: list[tuple[dict, dict]] = []
        overridden = _overridden_verdict_ids(state.hitl_history, state.verdicts)
        skeleton_ids: list[str] = []  # this pass's NoOp skeleton verdicts
        earlier_skeletons = {
            vid for i in state.skeleton_verdict_ids if (vid := _verdict_id(i))}

        def _substantive_revises(env: dict, verdicts: list[dict]) -> list[dict]:
            """`revise` verdicts on an attended envelope that must gate.

            A squad with no real judge, and a skeleton verdict the engine
            itself produced (downgraded by the pragmatic-pass guard), gate
            nothing. ALL verdicts on the envelope are inspected.
            """
            if not (env.get("_attended")
                    and judge_policy.squad_enabled(env.get("origin_squad"))):
                return []
            return [
                v for v in verdicts
                if str(v.get("target_envelope_id")) == str(env.get("id"))
                and v.get("outcome") == "revise"
                and str(v.get("id")) not in earlier_skeletons
                and str(v.get("id")) not in skeleton_ids
                and str(v.get("id")) not in overridden
            ]

        active_ceiling = effective_max_retry_index(
            max_retry_override=state.reflexion_override_granted_until or None
        )

        # First: scan best_of_n verdicts already in state for HITL-severity
        # fails, and for an unjudgeable verdict (checked first — a broken
        # candidate outranks a policy-quality breach). These were emitted
        # during dispatch on candidate envelopes before this node ran.
        # Cross-vendor judge finding (this round, item 1 CRITICAL, read-side
        # backstop): a verdict already sitting in an OLD checkpoint
        # (persisted before `judge.dispatcher.dispatch_judge`'s write-side
        # guard existed, or restored from an import that bypassed it) can
        # carry a NaN/Infinity `score_json` under an ordinary "pass"/
        # "revise" outcome. `_verdict_outcome(prior) == "unjudgeable"` below
        # only catches a verdict already TAGGED unjudgeable; it says nothing
        # about a normal-looking verdict whose payload is itself poisoned.
        # Recorded here but only applied as `unjudgeable_hit` AFTER the
        # envelope loop below has had a chance to run: if the SAME poisoned
        # payload also exists as a `state.envelopes` entry (the common case
        # -- a persisted JUDGE_VERDICT envelope alongside its `state.verdicts`
        # copy), the envelope loop's scan constructs the richer, freshly
        # emitted `unjudgeable` verdict (with full `_judge_attempts`
        # bookkeeping); this scan is the fallback for a verdict that exists
        # ONLY in `state.verdicts` (e.g. a best-of-N internal verdict that
        # was never also persisted as an envelope) with no such counterpart.
        verdict_only_unjudgeable_hit: dict | None = None
        for prior in state.verdicts:
            bad_verdict_field = find_non_finite_field(prior)
            if bad_verdict_field is not None and verdict_only_unjudgeable_hit is None:
                emit_trace(judge_trace_root, state.workflow_id, "judge.unjudgeable_verdict_scan", {
                    "verdict_id": prior.get("id"),
                    "target_envelope_id": prior.get("target_envelope_id"),
                    "field": bad_verdict_field,
                })
                # Synthesize a critique_md matching `_NON_FINITE_FIELD_RE` so
                # `_unjudgeable_field_path` (used by the HITL summary below)
                # names the actual offending field instead of falling back to
                # "<unknown field>" — this prior verdict never went through
                # `_unjudgeable_verdict` (it may predate the write-side
                # guard), so it has no such message of its own.
                verdict_only_unjudgeable_hit = {
                    **prior,
                    "critique_md": (
                        "[UNJUDGEABLE — persisted verdict contains a "
                        f"non-finite value at {bad_verdict_field}; refusing "
                        "to write invalid JSON]"
                    ),
                }
                continue
            if _verdict_outcome(prior) == "unjudgeable" and unjudgeable_hit is None:
                unjudgeable_hit = prior
            if (_fail_must_gate(prior, judge_policy)
                    and str(prior.get("id")) not in overridden):
                breach = prior
                break

        for env in state.envelopes:
            # Cross-vendor judge finding (this round, item 1 HIGH,
            # STRUCTURAL FIX): scan EVERY envelope of every type for a
            # non-finite value as the FIRST statement in this loop body,
            # before any type-specific branch, `continue`, or shortcut can
            # skip past it. The previous placement (after the JUDGE_VERDICT
            # branch's own unconditional `continue`, further down) let a
            # persisted JUDGE_VERDICT envelope with a normal outcome (e.g.
            # "pass") but a NaN-poisoned `score_json` reach synthesis
            # untouched: the JUDGE_VERDICT branch's `continue` fired first,
            # so the scan below never ran for that envelope, even though its
            # finite source envelope was already judged. Running the scan
            # unconditionally, ahead of every other branch, removes this
            # whole class of bug -- no future type-specific branch can
            # reintroduce it by adding another early `continue` ahead of the
            # scan. `already_judged` (checked further below) proves only
            # that a PRIOR verdict (any outcome, e.g. an old `pass`/`skip`)
            # already targets this envelope's id -- it says nothing about
            # whether the envelope object CURRENTLY sitting in
            # `state.envelopes` is itself strict-JSON-finite. A
            # pre-strict-JSON checkpoint (or a persisted JUDGE_VERDICT
            # record) can resurrect a NaN-poisoned payload next to an old
            # verdict that already targets it; without this unconditional,
            # first-in-body scan, `_judge_envelope` (the only other place
            # that would have caught this via strict serialization) would
            # never run, and the node would return `phase="synthesis"`
            # having never inspected the bad data. Runs the SAME linear
            # walker `_judge_envelope`/`dispatch_judge` would eventually
            # reach -- one O(depth+size) walk per envelope, independent of
            # whether a verdict already exists for it or what type it is.
            bad_field = find_non_finite_field(env)
            if bad_field is not None and unjudgeable_hit is None:
                preferred_vendors = list(judge_policy.preferred_judge_vendors) or ["codex"]
                synth_error = ValueError(
                    f"envelope {env.get('id')} contains a non-finite value at "
                    f"{bad_field}; refusing to write invalid JSON"
                )
                verdict = _unjudgeable_verdict(
                    envelope=env,
                    rubric_id="strict_serialization",
                    judge_vendor=preferred_vendors[0],
                    generator_vendor=_resolve_generator_vendor(env),
                    workflow_id=state.workflow_id,
                    attempts=[
                        {"vendor": v, "ok": False, "reason": "non_finite_envelope",
                         "retryable": False}
                        for v in preferred_vendors
                    ],
                    last_error=synth_error,
                )
                verdict_dict = verdict.model_dump(mode="json")
                new_verdicts.append(verdict_dict)
                unjudgeable_hit = verdict_dict
                emit_trace(judge_trace_root, state.workflow_id, "judge.unjudgeable_envelope_scan", {
                    "envelope_id": env.get("id"),
                    "field": bad_field,
                    "already_judged": env.get("id") in already_judged,
                })
                continue
            if env.get("type") == "JUDGE_VERDICT":
                # Cross-vendor judge finding (this round, item 1 HIGH): checked
                # BEFORE the unconditional skip below -- a persisted verdict
                # envelope with outcome="unjudgeable" and no matching entry in
                # `state.verdicts` (by verdict `id`, not `target_envelope_id`;
                # two different rubrics can legitimately share a target) is
                # exactly the imported/replayed scenario the module docstring
                # above describes. This cannot be bypassed by a replay that
                # rebuilds `state.envelopes` from the checkpoint but not
                # `state.verdicts` in lockstep, nor by an import that ingests
                # a raw verdict envelope directly, because the hard block
                # fires on the ENVELOPE itself, independent of whether
                # `state.verdicts` was ever populated for this pass.
                #
                # Cross-vendor judge finding (this round, item 1 HIGH,
                # follow-up): an id match alone is NOT proof this envelope is
                # the SAME record already folded into `state.verdicts` -- an
                # id collision with an unrelated verdict (e.g. a replayed
                # `{id: X, outcome: unjudgeable}` next to an unrelated
                # `{id: X, outcome: pass}`) must never suppress a genuine
                # unjudgeable hit. "Already folded in" now requires the SAME
                # id AND the SAME outcome. A missing/None id can never match
                # (an id-less record has no persisted counterpart to be), and
                # the outcome is read via `_verdict_outcome` so a nested
                # `payload.outcome` is honored on both sides. Any ambiguity
                # (id present but outcome differs, or id absent) resolves to
                # BLOCK, never suppress -- this guard exists to be
                # unbypassable.
                env_outcome = _verdict_outcome(env)
                if env_outcome == "unjudgeable" and unjudgeable_hit is None:
                    env_id = env.get("id")
                    matched = (
                        persisted_verdicts_by_id.get(env_id)
                        if env_id is not None else None
                    )
                    already_folded = (
                        matched is not None
                        and _verdict_outcome(matched) == env_outcome
                    )
                    if not already_folded:
                        unjudgeable_hit = env
                continue
            if env.get("id") in already_judged:
                continue
            # Skip envelopes Hydra itself authored as routing slips
            # (origin_squad="hydra"). These are inbound CSuiteDecisionPackets
            # the planner emits to brief a squad, not the squad's response.
            # Judging them adds no signal and forces the NoOp fallback
            # (because "hydra" isn't in enabled_squads).
            if env.get("origin_squad") == "hydra":
                continue
            # Skip host-pickup placeholders. The real response lands later
            # via a separate envelope from the Claude Code host.
            if env.get("_host_pickup_pending"):
                emit_trace(judge_trace_root, state.workflow_id, "judge.skipped", {
                    "envelope_id": env.get("id"),
                    "envelope_type": env.get("type"),
                    "rationale": "host_pickup_pending: real response awaited",
                })
                continue
            # Skip engineering DecisionRecords whose pp run already drove a
            # cross-vendor critique to a verdict. Re-judging them here would
            # force the NoOp client → pragmatic-pass guard → synthetic "revise"
            # → re-dispatch (a fresh start_run loop). The real verdict already
            # lives in the pp run record.
            if env.get("_pp_loop_terminal"):
                emit_trace(judge_trace_root, state.workflow_id, "judge.skipped", {
                    "envelope_id": env.get("id"),
                    "envelope_type": env.get("type"),
                    "rationale": "pp_loop_terminal: cross-vendor verdict already recorded in pp run",
                })
                continue
            env_verdicts = _judge_envelope(
                state, env, is_post_synthesis=False, skeleton_ids=skeleton_ids)
            new_verdicts.extend(env_verdicts)

            # (0) Unjudgeable envelope: HARD BLOCK, checked before anything
            # else. Cross-vendor judge finding (item 1/6, CRITICAL) — this is
            # a data defect (strict serialization failure), not a policy
            # verdict or a retryable `revise`; it must never be treated as
            # "no signal" (skip) and silently let the loop advance.
            env_unjudgeable = next(
                (v for v in env_verdicts if v.get("outcome") == "unjudgeable"),
                None,
            )
            if env_unjudgeable and unjudgeable_hit is None:
                unjudgeable_hit = env_unjudgeable
                continue  # do not attempt fail-severity/revise handling on unjudged content

            # (3) HITL escalation per envelope.
            severity_fail = next(
                (v for v in env_verdicts if _fail_must_gate(v, judge_policy)),
                None,
            )
            if severity_fail and breach is None:
                breach = severity_fail
                continue  # don't bother retrying a HITL-severity failure

            # (2) Reflexion retry on the first revise verdict.
            if env.get("_attended"):
                substantive = _substantive_revises(env, env_verdicts)
                if substantive:
                    attended_revise.append((env, substantive[0]))
                continue
            revise = next(
                (v for v in env_verdicts if v.get("outcome") == "revise"),
                None,
            )
            if revise is None:
                continue
            prior_retry = int(env.get("_retry_index", 0) or 0)
            if prior_retry >= active_ceiling:
                # (4) R3-tail: ceiling exhausted. Don't silently advance —
                # collect for the `reflexion_override` HITL emitted below.
                # Exception: if the envelope's origin squad is NOT enabled
                # for judging (NoOp client path), the `revise` came from the
                # pragmatic-pass guard downgrading NoOp's empty pass, not
                # from substantive critique. Suppress the HITL in that case
                # so staged-rollout squads don't block on synthetic revises.
                if judge_policy.squad_enabled(env.get("origin_squad")):
                    ceiling_blocked.append((env, revise))
                continue
            # Fix 2d: skip reflexion if budget is already at/over limit.
            if should_block_for_budget(state):
                emit_trace(judge_trace_root, state.workflow_id, "budget.reflexion_skipped", {
                    "reason": "over_budget", "spent_usd": state.budget.spent_usd,
                })
                continue
            r_envs, r_verdicts = _reflexion_retry(state, env, revise, prior_retry)
            retry_envelopes.extend(r_envs)
            retry_verdicts.extend(r_verdicts)
            # Fix 2b: _reflexion_retry sets state.phase="surfaced" when budget
            # is exhausted. Detect this and short-circuit the envelope loop —
            # there is no point judging further envelopes if we must halt.
            if state.phase == "surfaced":
                return {
                    "verdicts": new_verdicts + retry_verdicts,
                    "skeleton_verdict_ids": skeleton_ids,
                    "envelopes": retry_envelopes,
                    "phase": "surfaced",
                    "pending_hitl": state.pending_hitl,
                    "budget_downgrade_active": state.budget_downgrade_active,
                    # F9: propagate hitl_return_node so after_judge_per_squad
                    # routes to hitl_gate_judge instead of postcheck/halt.
                    "hitl_return_node": state.hitl_return_node,
                }

        # Fallback application of the `state.verdicts`-only non-finite scan
        # (see its docstring above): only takes effect if nothing in the
        # envelope loop above already caught the same (or a different)
        # unjudgeable condition, so a verdict WITH a matching envelope still
        # gets the richer, freshly emitted `unjudgeable` verdict from the
        # envelope-level scan instead of this raw fallback.
        if unjudgeable_hit is None and verdict_only_unjudgeable_hit is not None:
            unjudgeable_hit = verdict_only_unjudgeable_hit

        # Hydra#103: an attended envelope judged on an EARLIER pass whose
        # substantive revise never got its own gate (a higher-priority gate
        # took that pass) still needs one.
        for env in state.envelopes:
            if env.get("id") not in already_judged:
                continue
            prior_revise = _substantive_revises(env, state.verdicts)
            if prior_revise:
                attended_revise.append((env, prior_revise[0]))

        def _covered_verdict_ids(env_id: object) -> list[str]:
            """Every verdict on one envelope that would gate: what an
            operator overrides by approving that envelope's gate.

            With no envelope id there is no "one envelope": cover nothing."""
            if not env_id:
                return []
            verdicts = state.verdicts + new_verdicts + retry_verdicts
            env = next((e for e in state.envelopes
                        if str(e.get("id")) == str(env_id)), {})
            ids = [
                str(v.get("id")) for v in verdicts
                if str(v.get("target_envelope_id")) == str(env_id)
                and _fail_must_gate(v, judge_policy)
                and str(v.get("id")) not in overridden
            ]
            ids += [str(v.get("id")) for v in _substantive_revises(env, verdicts)]
            return [vid for i in ids if (vid := _verdict_id(i))]

        # R3-tail: also scan the just-completed retry verdicts. If a retry
        # envelope's own re-judge came back `revise`, the next pass would need
        # to retry it again — but the retry envelope already has
        # `_retry_index = active_ceiling`, so the ceiling is exhausted.
        # Surface those as ceiling_blocked alongside the for-loop entries.
        # Same squad-enabled filter as above: ignore retry verdicts from
        # staged-rollout squads whose `revise` is a pragmatic-guard artefact.
        retry_envs_by_id = {str(e.get("id")): e for e in retry_envelopes}
        for rv in retry_verdicts:
            if rv.get("outcome") != "revise":
                continue
            target_id = str(rv.get("target_envelope_id"))
            target_env = retry_envs_by_id.get(target_id)
            if target_env is None:
                continue
            if not judge_policy.squad_enabled(target_env.get("origin_squad")):
                continue
            target_retry_idx = int(target_env.get("_retry_index", 0) or 0)
            if target_retry_idx >= active_ceiling:
                ceiling_blocked.append((target_env, rv))

        out: dict[str, Any] = {
            "verdicts": new_verdicts + retry_verdicts,
            "skeleton_verdict_ids": skeleton_ids,
            "envelopes": retry_envelopes,
            "phase": "synthesis",
        }
        if unjudgeable_hit:
            # Cross-vendor judge finding (item 1/6, CRITICAL): checked FIRST,
            # ahead of `breach`/`ceiling_blocked` — an unjudgeable envelope is
            # a data defect, not a quality verdict, and must never be treated
            # as though real judgment occurred. Never advances to synthesis,
            # never marks the workflow done (the `phase="surfaced"` set here
            # is exactly what `node_postcheck`'s
            # `elif state.phase != "surfaced": state.phase = "done"` guard
            # checks — see supervisor.py's postcheck node).
            #
            # Cross-vendor judge finding (this round, item 2 MEDIUM): only
            # `abort` is offered, matching `node_plan_judge`'s
            # `unjudgeable_plan` gate (schemas.py's HITLRequest reason
            # docstring). `acknowledge` was a guaranteed re-surface loop —
            # the very next pass re-detects the SAME persisted verdict (see
            # the `already_judged`/`persisted_verdicts_by_id` scan above) and
            # surfaces this exact HITL again, with no path forward, because
            # nothing about "acknowledge" clears the underlying data defect.
            # The real remedy is named directly in the summary instead: the
            # offending field, and the corrective action (fix at source and
            # re-ingest, or start a new run).
            field_path = _unjudgeable_field_path(unjudgeable_hit.get("critique_md"))
            hitl = HITLRequest(
                workflow_id=state.workflow_id,
                origin_squad="hydra-judge",
                target_squad="human",
                reason="unjudgeable_envelope",
                summary=(
                    f"Envelope {unjudgeable_hit.get('target_envelope_id')} could not "
                    f"be judged — strict serialization failed on rubric "
                    f"{unjudgeable_hit.get('rubric_id')}. This is a data defect, not "
                    f"a quality verdict: the source envelope carries a non-finite "
                    f"value at {field_path}; fix it at source and re-ingest / start "
                    f"a new run. "
                    f"Detail: {(unjudgeable_hit.get('critique_md') or '')[:200]}"
                ),
                options=["abort"],
                default_option="abort",
            )
            hitl_dict = hitl.model_dump(mode="json")
            hitl_dict["gate_node"] = "judge_per_squad"  # C2 dedupe key half
            eights.hitl_request(hitl_dict, gate_node="judge_per_squad")
            out["pending_hitl"] = hitl_dict
            out["phase"] = "surfaced"
            out["hitl_return_node"] = "judge_per_squad"
            emit_trace(judge_trace_root, state.workflow_id, "judge.unjudgeable_escalation", {
                "stage": "per_squad",
                "rubric_id": unjudgeable_hit.get("rubric_id"),
                "envelope_id": unjudgeable_hit.get("target_envelope_id"),
            })
        elif breach:
            covered = _covered_verdict_ids(breach.get("target_envelope_id"))
            also = sorted({
                str(v.get("rubric_id"))
                for v in state.verdicts + new_verdicts + retry_verdicts
                if str(v.get("id")) in covered and v.get("id") != breach.get("id")
            })
            hitl = HITLRequest(
                workflow_id=state.workflow_id,
                origin_squad="hydra-judge",
                target_squad="human",
                reason="policy_breach",
                summary=(
                    f"Per-squad judge FAIL on rubric {breach.get('rubric_id')}. "
                    + (f"Also covers {', '.join(also)}. " if also else "")
                    + f"Critique: {(breach.get('critique_md') or '')[:240]}"
                ),
                # F10: "send_back_for_revision" had no distinct engine behaviour
                # (it was identical to "reject" without a clear mechanism to
                # re-dispatch). Removed so every advertised option maps to a real
                # action in the cli.py F10 option dispatch table.
                options=["approve_override", "reject"],
                default_option="reject",
            )
            hitl_dict = hitl.model_dump(mode="json")
            hitl_dict["gate_node"] = "judge_per_squad"  # C2 dedupe key half
            hitl_dict["verdict_ids"] = covered
            _reject_only_if_uncoverable(hitl_dict)
            eights.hitl_request(hitl_dict, gate_node="judge_per_squad")
            out["pending_hitl"] = hitl_dict
            out["phase"] = "surfaced"
            # F9: set hitl_return_node so after_judge_per_squad routes to
            # hitl_gate_judge (interrupt_before) instead of postcheck/halt.
            out["hitl_return_node"] = "judge_per_squad"
            emit_trace(judge_trace_root, state.workflow_id, "judge.hitl_escalation", {
                "stage": "per_squad",
                "rubric_id": breach.get("rubric_id"),
                "envelope_id": breach.get("target_envelope_id"),
            })
        elif attended_revise:
            first_env, first_revise = attended_revise[0]
            hitl = HITLRequest(
                workflow_id=state.workflow_id,
                origin_squad="hydra-judge",
                target_squad="human",
                reason="policy_breach",
                summary=(
                    f"Per-squad judge REVISE on {len(attended_revise)} attended "
                    f"result(s), first from {first_env.get('origin_squad')} on rubric "
                    f"{first_revise.get('rubric_id')}. Critique: "
                    f"{(first_revise.get('critique_md') or '')[:240]}"
                ),
                options=["approve_override", "reject"],
                default_option="reject",
            )
            hitl_dict = hitl.model_dump(mode="json")
            hitl_dict["gate_node"] = "judge_per_squad"  # C2 dedupe key half
            hitl_dict["verdict_ids"] = [
                vid for env, _ in attended_revise
                for vid in _covered_verdict_ids(env.get("id"))
            ]
            _reject_only_if_uncoverable(hitl_dict)
            eights.hitl_request(hitl_dict, gate_node="judge_per_squad")
            out["pending_hitl"] = hitl_dict
            out["phase"] = "surfaced"
            out["hitl_return_node"] = "judge_per_squad"
            emit_trace(judge_trace_root, state.workflow_id, "judge.hitl_escalation", {
                "stage": "per_squad",
                "rubric_id": first_revise.get("rubric_id"),
                "envelope_id": first_revise.get("target_envelope_id"),
            })
        elif ceiling_blocked:
            # R3-tail post-mortem (2026-05-21): emit a single
            # `reflexion_override` HITL when at least one envelope's `revise`
            # verdict could not be retried because the active ceiling is
            # exhausted. The constitutional ×1 invariant is unchanged — the
            # operator's choices are (a) raise the ceiling for THIS workflow
            # only via `approve_override_raise_to_N`, (b) accept the partial
            # output via `accept_partial`, or (c) abort. Summary truncates
            # the first blocked envelope's critique for readability; the full
            # critiques are reachable via state.verdicts lookup by id.
            first_env, first_revise = ceiling_blocked[0]
            count = len(ceiling_blocked)
            blocked_ids = ", ".join(
                str(env.get("id", "?"))[:8] for env, _ in ceiling_blocked
            )
            summary = (
                f"Reflexion ceiling (={active_ceiling}) exhausted on "
                f"{count} envelope(s) [{blocked_ids}] still in 'revise'. "
                f"First critique: "
                f"{(first_revise.get('critique_md') or '')[:200]}"
            )[:240]
            hitl = HITLRequest(
                workflow_id=state.workflow_id,
                origin_squad="hydra-judge",
                target_squad="human",
                reason="reflexion_override",
                summary=summary,
                options=[
                    f"approve_override_raise_to_{active_ceiling + 1}",
                    f"approve_override_raise_to_{active_ceiling + 2}",
                    "accept_partial",
                    "abort",
                ],
                default_option="accept_partial",
            )
            hitl_dict = hitl.model_dump(mode="json")
            hitl_dict["gate_node"] = "judge_per_squad"  # C2 dedupe key half
            eights.hitl_request(hitl_dict, gate_node="judge_per_squad")
            out["pending_hitl"] = hitl_dict
            out["phase"] = "surfaced"
            # F9: set hitl_return_node so after_judge_per_squad routes to
            # hitl_gate_judge (interrupt_before pause) instead of postcheck/halt.
            out["hitl_return_node"] = "judge_per_squad"
            emit_trace(judge_trace_root, state.workflow_id, "judge.reflexion_ceiling_hit", {
                "active_ceiling": active_ceiling,
                "blocked_count": count,
                "blocked_envelope_ids": [str(env.get("id")) for env, _ in ceiling_blocked],
                "rubric_ids": [v.get("rubric_id") for _, v in ceiling_blocked],
            })
        return out

    def node_synthesis(state: HydraState) -> dict:
        """Synthesize the workflow into a DecisionRecord.

        R3-tail post-mortem Fix 2.2 (2026-05-21): the synthesis contract
        (this node now does that work in Python, in the engine)
        was previously not wired into the LangGraph — `node_synthesis` emitted
        a minimal boilerplate DecisionRecord and `node_judge_synthesis`
        validated against it. When the subagent dropped mid-action (R3-tail
        observed this), Claude had to take over orchestration manually.

        This enriched implementation does deterministically (no LLM call)
        what the subagent contract specifies:
          - Group envelopes by squad (non-fleet) OR by repo (fleet).
          - Preserve dissenting opinions verbatim (verdicts with
            outcome='revise' OR explicit dissenting_opinions field).
          - List every artifact id (no drops).
          - Call out budget burn + remaining headroom.
          - Note any HITL gates that fired.
          - Set sealed=False when mutually-exclusive verdicts exist.

        WS8 SLICE 2 — multi-repo fleet synthesis:
          - When the dispatched tasks span >=2 distinct target_repo_id values
            the rationale SECTIONS BY REPO (sorted deterministically by repo_id),
            not just by squad.  Grouping by squad collapses all engineering repos
            into one section, losing per-repo distinction.
          - Each repo section: status (done/failed/surfaced/cancelled), key
            outcome, per-repo dissents (tagged with repo_id, verbatim).
          - Cancelled repos are explicitly noted.
          - sealed=False if any repo failed/surfaced/has mutually-exclusive verdict.
          - Non-fleet runs (single repo / fleet_parallel=False) use the existing
            squad-grouped synthesis unchanged (no regression).

        Cathedral voice for user-facing output; plaza slugs remain in the
        envelope's structured fields. Per the manifesto: "no head speaks
        to the user without Hydra's synthesis."
        """
        _emit_node_context(state, "synthesis")
        cathedral_roster = ", ".join(
            crown_label_for_squad(s) for s in state.selected_squads
        ) or "(no heads convened)"

        # Group envelopes by origin_squad (skip Hydra's own routing slips, and
        # any RESERVED_META_SQUADS origin such as "planning"). A plan is the
        # FRAME a decision record is read within, not one of the voices
        # contributing to it — surfacing it as a squad voice here would be a
        # category error symmetric with routing a goal TO it (see
        # RESERVED_META_SQUADS in hydra_core/router.py). This filter covers
        # BOTH emission points that can put a "planning"-origin envelope into
        # state.envelopes: an ordinary in-graph dispatch envelope, and the
        # DECISION_RECORD `_materialize_attended_results` (hydra_core/cli.py)
        # synthesizes for an attended planning task — both are read through
        # this same `state.envelopes` grouping loop.
        # Redact at synthesis boundary — envelopes from different squads are
        # merged here, so cross-squad text must be sanitized.
        squad_to_envs: dict[str, list[dict]] = {}
        for env in state.envelopes:
            origin = env.get("origin_squad") or "hydra"
            if origin == "hydra" or origin in RESERVED_META_SQUADS:
                continue
            try:
                redacted = _validate_and_redact_envelope(
                    env, direction="synthesis_merge", squad_id=origin,
                )
                squad_to_envs.setdefault(origin, []).append(redacted)
            except ValueError as exc:
                # Cross-vendor judge finding (b1baf30 revise round, item 3):
                # this branch used to append the RAW envelope on ANY
                # exception (`except (ValueError, Exception)` — the same
                # class twice, since ValueError already IS an Exception —
                # which is exactly why it silently swallowed everything,
                # schema failures and unrelated bugs alike, and leaked the
                # unredacted envelope through the boundary either way). A
                # legacy envelope that fails the newer, stricter schema (e.g.
                # a PLAN with a non-finite budget now rejected at
                # `Constraints`/`PlanStep` construction, see schemas.py) must
                # still be redacted so synthesis keeps working for it — it
                # must NEVER cross the boundary unredacted. Narrowed to
                # `ValueError` (what `validate_envelope` raises, including
                # pydantic's `ValidationError`) so a genuinely unrelated bug
                # in `_validate_and_redact_envelope` propagates instead of
                # being silently swallowed here.
                try:
                    redacted = _boundary.redact_envelope_text_fields(
                        env, redact_fn=redact_for_squad_boundary,
                    )
                    emit_trace(judge_trace_root, "boundary",
                               "envelope_validation_failed_redacted_fallback", {
                                   "envelope_id": env.get("id"),
                                   "envelope_type": env.get("type"),
                                   "squad_id": origin,
                                   "error": str(exc),
                               })
                    squad_to_envs.setdefault(origin, []).append(redacted)
                except Exception as redact_exc:  # noqa: BLE001 — last-resort: drop, never leak raw
                    emit_trace(judge_trace_root, "boundary",
                               "envelope_dropped_unredactable", {
                                   "envelope_id": env.get("id"),
                                   "envelope_type": env.get("type"),
                                   "squad_id": origin,
                                   "validation_error": str(exc),
                                   "redaction_error": str(redact_exc),
                               })

        # ------------------------------------------------------------------ #
        # WS8 SLICE 2: detect whether this was a fleet run.
        # Fix 4: gate on state.fleet_dispatched (set True only when
        # dispatch_fleet was actually invoked), NOT merely on distinct repo
        # count.  A sequential multi-repo run has distinct repos but
        # fleet_dispatched=False -> uses existing per-squad synthesis.
        # ------------------------------------------------------------------ #
        distinct_task_repos: set[str] = {
            t.target_repo_id for t in state.tasks
            if t.target_repo_id is not None
        }
        _is_fleet_run = getattr(state, "fleet_dispatched", False) and len(distinct_task_repos) >= 2

        # Build a task_id -> target_repo_id lookup (for correlating envelopes
        # tagged with _task_id back to their repo when in fleet mode).
        _task_id_to_repo: dict[str, str] = {
            str(t.task_id): t.target_repo_id
            for t in state.tasks
            if t.target_repo_id is not None
        }
        # Build a task_id -> task status lookup for per-repo status.
        _task_id_to_status: dict[str, str] = {
            str(t.task_id): t.status for t in state.tasks
        }
        # Build repo -> task_ids mapping.
        _repo_to_task_ids: dict[str, list[str]] = {}
        for t in state.tasks:
            if t.target_repo_id is not None:
                _repo_to_task_ids.setdefault(t.target_repo_id, []).append(str(t.task_id))

        # ------------------------------------------------------------------ #
        # Preserve dissenting opinions verbatim (R3-tail contract: NEVER
        # paraphrase, NEVER truncate).
        # Fix 3: the complete original string is preserved — no [:480] slice,
        #   no .strip() on the content.
        # Fix 5: repo-tag fail-closed — if the envelope can't be correlated to
        #   a repo (no _task_id or task not in map), tag it [repo:unknown] so
        #   every fleet dissent carries an explicit, non-empty repo attribution.
        # Tag format: "[repo:<id>]\n" prepended as a prefix line so the
        #   verbatim critique text is unmodified.
        # Sources:
        #   1. Any verdict with outcome='revise' or 'fail' — dissent = critique.
        #   2. envelope.dissenting_opinions field (explicit dissent strings).
        # ------------------------------------------------------------------ #
        dissents: list[str] = []
        for v in state.verdicts:
            if v.get("outcome") in ("revise", "fail"):
                critique = v.get("critique_md") or ""
                if critique:
                    if _is_fleet_run:
                        target_id = str(v.get("target_envelope_id") or "")
                        target_env = next(
                            (e for e in state.envelopes if str(e.get("id")) == target_id),
                            None,
                        )
                        env_task_id = (target_env or {}).get("_task_id") or ""
                        repo_tag = _task_id_to_repo.get(env_task_id, "unknown")
                        # Prefix on its own line; critique is verbatim below.
                        repo_prefix = f"[repo:{repo_tag}]\n"
                    else:
                        repo_prefix = ""
                    # No truncation, no strip — verbatim as received (Fix 3).
                    # Fleet path: ONLY [repo:<id>] prefix + verbatim critique.
                    # [vendor@rubric] is NOT inserted into the fleet dissent string.
                    # Non-fleet path: restore original [vendor@rubric] prefix format.
                    if _is_fleet_run:
                        dissents.append(f"{repo_prefix}{critique}")
                    else:
                        dissents.append(
                            f"[{v.get('judge_vendor', '?')}@{v.get('rubric_id', '?')}] "
                            f"{critique}"
                        )
        for env in state.envelopes:
            for d in (env.get("dissenting_opinions") or []):
                if isinstance(d, str) and d:
                    if _is_fleet_run:
                        env_task_id = env.get("_task_id") or ""
                        repo_tag = _task_id_to_repo.get(env_task_id, "unknown")
                        # Prefix on its own line; d is verbatim (Fix 3 + Fix 5).
                        repo_prefix = f"[repo:{repo_tag}]\n"
                    else:
                        repo_prefix = ""
                    # No strip, no truncation — preserve the string as-is.
                    dissents.append(f"{repo_prefix}{d}")

        # Conflict detection: mutually-exclusive verdicts at the synthesis
        # stage = NOT sealed. Per the synthesis contract this node implements
        # ("surface instead of decide"): if engineering says ship and security
        # says block, the synthesis node does NOT pick.
        has_mutually_exclusive = False
        outcomes_by_squad: dict[str, set[str]] = {}
        for v in state.verdicts:
            target_id = v.get("target_envelope_id")
            target_env = next((e for e in state.envelopes if str(e.get("id")) == str(target_id)), None)
            squad = (target_env or {}).get("origin_squad") or "?"
            outcomes_by_squad.setdefault(squad, set()).add(v.get("outcome") or "?")
        # Heuristic: any squad with both 'pass' AND 'fail' verdicts indicates
        # cross-rubric disagreement worth surfacing.
        for _sq, outs in outcomes_by_squad.items():
            if "pass" in outs and "fail" in outs:
                has_mutually_exclusive = True
                break

        # HITL trace: any prior HITL the workflow surfaced.
        hitl_count = len(state.hitl_history or [])

        # Artifact list: every artifact, no drops (Fix 2).
        # Convert raw artifact dicts to MemoryRef handles for DecisionRecord.
        # state.artifacts is a list[dict]; each dict may carry a "ref" key
        # (the pp_run_id) and a "kind" key.  We build a MemoryRef per artifact
        # using the ref as the key (fallback: the artifact's index as a string)
        # and tier="episodic" (all squad artifacts are episodic by convention).
        # Deterministic stable order: matches state.artifacts insertion order.
        from .schemas import MemoryRef
        all_artifacts: list[MemoryRef] = []
        for _i, _art in enumerate(state.artifacts or []):
            _ref_key = (
                _art.get("ref")
                or _art.get("run_id")
                or _art.get("id")
                or f"artifact-{_i}"   # stable positional fallback — never id()
            )
            _summary = _art.get("kind") or _art.get("summary") or None
            all_artifacts.append(MemoryRef(tier="episodic", key=str(_ref_key), summary=_summary))
        artifact_count = len(all_artifacts)

        budget_pct = (
            int(100 * state.budget.spent_usd / state.budget.budget_usd)
            if state.budget.budget_usd > 0 else 0
        )

        # ------------------------------------------------------------------ #
        # Build the rationale body.
        # Fleet path: section-per-repo, ordered deterministically by repo_id.
        # Non-fleet path: existing squad-grouped block (unchanged behaviour).
        # ------------------------------------------------------------------ #
        if _is_fleet_run:
            # Per-repo sections — sorted by repo_id for determinism.
            # For each repo: status of its tasks, outcome summary, per-repo
            # dissents (verbatim, tagged).  Cancelled repos noted explicitly.
            repo_section_lines: list[str] = []
            _any_repo_bad = False  # failed/surfaced/cancelled -> sealed=False

            for repo_id in sorted(distinct_task_repos):
                task_ids_for_repo = _repo_to_task_ids.get(repo_id, [])
                # Aggregate repo status: worst-case across its tasks.
                # Priority: surfaced > failed > cancelled > running > done > pending.
                _status_priority = {
                    "surfaced": 5, "failed": 4, "cancelled": 3,
                    "running": 2, "done": 1, "pending": 0,
                }
                repo_statuses = [
                    _task_id_to_status.get(tid, "pending") for tid in task_ids_for_repo
                ]
                repo_status = max(
                    repo_statuses,
                    key=lambda s: _status_priority.get(s, 0),
                    default="unknown",
                )
                if repo_status in ("failed", "surfaced", "cancelled"):
                    _any_repo_bad = True

                # Per-repo dissents: filter global dissents by repo tag.
                repo_dissent_lines = [
                    d for d in dissents if f"[repo:{repo_id}]" in d
                ]
                # Per-repo envelopes: correlate via _task_id tag.
                repo_env_count = sum(
                    1 for env in state.envelopes
                    if _task_id_to_repo.get(env.get("_task_id") or "", "") == repo_id
                    and (env.get("origin_squad") or "hydra") != "hydra"
                )

                section = [f"  ── repo: {repo_id} ──"]
                section.append(f"     status: {repo_status}")
                section.append(f"     envelopes: {repo_env_count}")
                if repo_status == "cancelled":
                    section.append("     CANCELLED: task did not dispatch (fleet was cancelled before this repo's worker started)")
                if repo_dissent_lines:
                    section.append("     dissents (verbatim):")
                    for dline in repo_dissent_lines:
                        section.append(f"       {dline}")
                repo_section_lines.extend(section)

            repo_block = "\n".join(repo_section_lines)

            # sealed=False if any repo bad OR mutually-exclusive verdicts.
            if _any_repo_bad:
                has_mutually_exclusive = True  # reuse sealed gate

            rationale_lines: list[str] = [
                f"Council: {cathedral_roster}.",
                f"Plaza slugs: {state.selected_squads}.",
                f"Fleet run: {len(distinct_task_repos)} repos dispatched in parallel.",
                f"",
                f"Per-repo results (sorted by repo_id):",
                repo_block,
                f"",
                f"Tasks: {[t.status for t in state.tasks]}.",
                f"Artifacts: {artifact_count} archived.",
                f"Budget: ${state.budget.spent_usd:.2f} of ${state.budget.budget_usd:.2f} "
                f"({budget_pct}% used; "
                f"${state.budget.usd_remaining:.2f} headroom).",
            ]
            if hitl_count > 0:
                rationale_lines.append(f"HITL: {hitl_count} gate(s) fired during workflow.")
            if has_mutually_exclusive:
                rationale_lines.append(
                    "CONFLICT or PARTIAL: at least one repo failed/surfaced/cancelled — "
                    "sealed=False, operator must reconcile before downstream consumers act."
                )
        else:
            # Non-fleet: existing squad-grouped breakdown (unchanged behaviour).
            squad_lines = []
            for squad, envs in sorted(squad_to_envs.items()):
                squad_lines.append(
                    f"  • {crown_label_for_squad(squad)} ({squad}): "
                    f"{len(envs)} envelope(s)"
                )
            squad_block = "\n".join(squad_lines) if squad_lines else "  (no squad envelopes)"

            rationale_lines = [
                f"Council: {cathedral_roster}.",
                f"Plaza slugs: {state.selected_squads}.",
                f"",
                f"Squad outputs:",
                squad_block,
                f"",
                f"Tasks: {[t.status for t in state.tasks]}.",
                f"Artifacts: {artifact_count} archived.",
                f"Budget: ${state.budget.spent_usd:.2f} of ${state.budget.budget_usd:.2f} "
                f"({budget_pct}% used; "
                f"${state.budget.usd_remaining:.2f} headroom).",
            ]
            if hitl_count > 0:
                rationale_lines.append(f"HITL: {hitl_count} gate(s) fired during workflow.")
            if has_mutually_exclusive:
                rationale_lines.append(
                    "CONFLICT: mutually-exclusive verdicts detected — sealed=False, "
                    "operator must reconcile before downstream consumers act on this record."
                )

        # Decision line: be honest about completeness.
        if has_mutually_exclusive:
            decision_line = f"Workflow synthesis for: {state.root_goal} (UNSEALED — operator reconciliation required)"
        elif dissents:
            decision_line = f"Workflow synthesis for: {state.root_goal} (with {len(dissents)} preserved dissent(s))"
        else:
            decision_line = f"Workflow synthesis for: {state.root_goal}"

        record = DecisionRecord(
            workflow_id=state.workflow_id,
            origin_squad="hydra",
            target_squad="human",
            decision=decision_line,
            rationale="\n".join(rationale_lines),
            dissenting_opinions=dissents,
            artifacts=all_artifacts,  # Fix 2: every artifact, no drops
            sealed=not has_mutually_exclusive,
        )
        record_dict = record.model_dump(mode="json")
        eights.envelope_record(record_dict)

        # RA-8: persist the synthesized DECISION_RECORD to episodic memory so
        # the workflow becomes queryable via list_episodic / search_episodic.
        # Fail-soft: a DB error (locked file, disk full, schema mismatch) must
        # never prevent synthesis from completing and returning to the caller.
        try:
            from . import memory as _mem  # noqa: PLC0415 — local import to keep runtime-agnostic
            _run_squads = list({t.owner_squad for t in (state.tasks or [])})
            _rationale_excerpt = "\n".join(rationale_lines)[:500]
            _mem.append_episodic(
                state.workflow_id,
                kind="decision_record",
                payload={
                    "rationale": _rationale_excerpt,
                    "artifact_refs": [a.key for a in all_artifacts],
                    "squads": _run_squads,
                },
                key=f"ep:{state.workflow_id}:decision_record",
                origin_squad="hydra",
            )
            for _art_ref in all_artifacts:
                _art_kind = _art_ref.summary or "artifact"
                _mem.append_episodic(
                    state.workflow_id,
                    kind=_art_kind,
                    payload={"ref_key": _art_ref.key},
                    key=f"ep:{state.workflow_id}:{_art_ref.key}",
                    origin_squad="hydra",
                )
        except Exception:  # noqa: BLE001 — never block synthesis on a DB error
            pass

        return {
            "envelopes": [record_dict],
            "phase": "judge_synthesis",
        }

    def node_judge_synthesis(state: HydraState) -> dict:
        """Judge the final Cathedral artifact before postcheck.

        Always cross_vendor + synthesis-coherence@1 (+ constitution-alignment@1).
        On a `fail` outcome for a high-severity rubric, set pending_hitl with
        reason=policy_breach so /hydra:approve can intervene.
        """
        state.phase = "judge_synthesis"
        record_env = next(
            (e for e in reversed(state.envelopes)
             if e.get("type") == "DECISION_RECORD"),
            None,
        )
        if record_env is None:
            return {"phase": "postcheck"}
        verdicts = _judge_envelope(state, record_env, is_post_synthesis=True)

        # Cross-vendor judge finding (item 1/6, CRITICAL): an unjudgeable
        # final DecisionRecord (strict serialization failed) must never let
        # `node_postcheck` mark the workflow done — checked ahead of
        # `breach` below, same priority as `node_judge_per_squad`.
        unjudgeable = next(
            (v for v in verdicts if v.get("outcome") == "unjudgeable"), None,
        )

        # HITL escalation: any fail on a high-severity rubric surfaces.
        breach = next(
            (v for v in verdicts if _fail_must_gate(v, judge_policy)),
            None,
        )
        out: dict[str, Any] = {"verdicts": verdicts, "phase": "postcheck"}
        if unjudgeable:
            # Cross-vendor judge finding (this round, item 2 MEDIUM): abort-only,
            # same as `node_judge_per_squad` above and `node_plan_judge`'s
            # `unjudgeable_plan` gate — `acknowledge` is a guaranteed re-surface
            # loop (re-entry re-detects the same `record_env` and re-judges it
            # to the identical unjudgeable outcome), and the field is named
            # directly so the remediation is actionable without re-deriving it.
            field_path = _unjudgeable_field_path(unjudgeable.get("critique_md"))
            hitl = HITLRequest(
                workflow_id=state.workflow_id,
                origin_squad="hydra-judge",
                target_squad="human",
                reason="unjudgeable_envelope",
                summary=(
                    f"Final DecisionRecord could not be judged — strict "
                    f"serialization failed on rubric {unjudgeable.get('rubric_id')}. "
                    f"This is a data defect, not a quality verdict: the source "
                    f"envelope carries a non-finite value at {field_path}; fix it "
                    f"at source and re-ingest / start a new run. "
                    f"Detail: {(unjudgeable.get('critique_md') or '')[:200]}"
                ),
                options=["abort"],
                default_option="abort",
            )
            hitl_dict = hitl.model_dump(mode="json")
            hitl_dict["gate_node"] = "judge_synthesis"  # C2 dedupe key half
            eights.hitl_request(hitl_dict, gate_node="judge_synthesis")
            out["pending_hitl"] = hitl_dict
            out["phase"] = "surfaced"
            emit_trace(judge_trace_root, state.workflow_id, "judge.unjudgeable_escalation", {
                "stage": "synthesis",
                "rubric_id": unjudgeable.get("rubric_id"),
                "envelope_id": unjudgeable.get("target_envelope_id"),
            })
        elif breach:
            hitl = HITLRequest(
                workflow_id=state.workflow_id,
                origin_squad="hydra-judge",
                target_squad="human",
                reason="policy_breach",
                summary=(
                    f"Judge verdict FAIL on rubric {breach.get('rubric_id')}. "
                    f"Critique: {(breach.get('critique_md') or '')[:240]}"
                ),
                # F10: "send_back_for_revision" had no distinct engine behaviour
                # (identical to "reject" without a clear re-dispatch mechanism).
                # Removed from judge_synthesis gate for the same reason it was
                # removed from judge_per_squad — every advertised option must map
                # to a real action in the cli.py F10 option dispatch table.
                options=["approve_override", "reject"],
                default_option="reject",
            )
            hitl_dict = hitl.model_dump(mode="json")
            hitl_dict["gate_node"] = "judge_synthesis"  # C2 dedupe key half
            hitl_dict["verdict_ids"] = [
                vid for v in verdicts
                if _fail_must_gate(v, judge_policy)
                and (vid := _verdict_id(v.get("id")))
            ]
            _reject_only_if_uncoverable(hitl_dict)
            eights.hitl_request(hitl_dict, gate_node="judge_synthesis")
            out["pending_hitl"] = hitl_dict
            out["phase"] = "surfaced"
            emit_trace(judge_trace_root, state.workflow_id, "judge.hitl_escalation", {
                "rubric_id": breach.get("rubric_id"),
                "envelope_id": breach.get("target_envelope_id"),
            })
        return out

    def node_postcheck(state: HydraState) -> dict:
        _emit_node_context(state, "postcheck")
        verdict = enforce_governance(state, packs, constitution=constitution)
        if verdict.surfaced:
            state.phase = "surfaced"
            # Hydra#163: a constitution breach is a real, resolvable HITL gate
            # (approve_override / reject), not a bare governance string. Filed
            # BEFORE the open_pp_runs drain so an undrained-lock gate still
            # becomes the active gate and keeps this one under prior_gate.
            # Every other governance surface (loop/envelope/mcp/budget/failed
            # tasks) deliberately files no gate.
            if verdict.reason.startswith("constitution_breach"):
                _breach_hitl = HITLRequest(
                    workflow_id=state.workflow_id,
                    origin_squad="hydra-governance",
                    target_squad="human",
                    reason="constitution_breach",
                    summary=verdict.reason,
                    options=["approve_override", "reject"],
                    default_option="reject",
                )
                _breach_dict = _breach_hitl.model_dump(mode="json")
                _breach_dict["gate_node"] = "postcheck"
                eights.hitl_request(_breach_dict, gate_node="postcheck")
                state.pending_hitl = _breach_dict
            # B7 — release pp-harness locks for any open runs this workflow
            # started. On a clean "done" path we intentionally leave the
            # entries in place (pp owns those runs from start_run onward),
            # but on a surface the workflow has explicitly failed and any
            # outstanding pp run is now an orphaned lock — drain it.
            if state.open_pp_runs:
                try:
                    from .squad_node import abort_open_pp_runs
                    drained = abort_open_pp_runs(
                        state, dispatcher, reason=f"hydra_surface:{verdict.reason}"
                    )
                    emit_trace(
                        judge_trace_root,
                        state.workflow_id,
                        "supervisor.pp_runs_aborted",
                        {
                            "count_drained": len(drained),
                            "count_remaining": len(state.open_pp_runs),
                            "surface_reason": verdict.reason,
                        },
                    )
                    # WS3d — safe salvage: if any entries remain undrained, surface
                    # an operator HITL listing the run_ids/project_paths that still
                    # hold locks. NEVER auto force_unlock — that is an operator action.
                    if state.open_pp_runs:
                        _undrained_ids = [e.get("run_id", "?") for e in state.open_pp_runs]
                        _undrained_paths = [e.get("project_path", "?") for e in state.open_pp_runs]
                        _lock_hitl: dict[str, Any] = {
                            "workflow_id": str(state.workflow_id),
                            "reason": "lock_release_pending",
                            "gate_node": "postcheck",
                            "summary": (
                                f"{len(state.open_pp_runs)} pp run(s) could not be finalized "
                                f"during abort. Locks may still be held. "
                                f"run_ids={_undrained_ids}; "
                                f"project_paths={_undrained_paths}. "
                                "Use `pp_harness.force_unlock` manually to release each lock."
                            ),
                            "options": ["acknowledge"],
                            "default_option": "acknowledge",
                            "undrained_run_ids": _undrained_ids,
                            "undrained_project_paths": _undrained_paths,
                        }
                        eights.hitl_request(_lock_hitl, gate_node="postcheck")
                        # Fix 5: lock_release_pending MUST be the active gate so
                        # the operator actually sees it and can act on the orphaned
                        # locks. If another gate is already pending, preserve it in
                        # the lock_hitl metadata so nothing is lost, then overwrite.
                        if state.pending_hitl:
                            _lock_hitl["prior_gate"] = state.pending_hitl
                        state.pending_hitl = _lock_hitl
                        emit_trace(
                            judge_trace_root,
                            state.workflow_id,
                            "supervisor.pp_runs_lock_pending",
                            {
                                "undrained": _undrained_ids,
                                "paths": _undrained_paths,
                            },
                        )
                except Exception as e:  # noqa: BLE001 — never mask the original surface
                    emit_trace(
                        judge_trace_root,
                        state.workflow_id,
                        "supervisor.pp_runs_abort_failed",
                        {"error": repr(e), "surface_reason": verdict.reason},
                    )
        elif state.phase != "surfaced":
            # Only advance to "done" if the workflow was not already surfaced
            # before postcheck ran (e.g. intake rejected an unknown --repo and
            # routed here via the after_intake "halt" edge).  Clobbering an
            # already-surfaced phase would hide the pending_hitl and report
            # the workflow as successful.
            state.phase = "done"

        # Flush tool usage analytics to disk at workflow end.
        try:
            flushed = tool_tracker.flush_to_file(
                analytics_path(Path(project_root) if project_root else Path.cwd())
            )
            if flushed:
                report = tool_tracker.report(str(state.workflow_id))
                emit_trace(judge_trace_root, state.workflow_id, "tool_usage_report", {
                    "total_calls": report.total_calls,
                    "unique_tools": report.unique_tools,
                    "calls_by_server": report.calls_by_server,
                    "declared_but_unused": report.declared_but_unused[:10],
                    "used_but_undeclared": report.used_but_undeclared[:10],
                    "recommendations": report.recommendations,
                })
        except Exception:
            pass

        out: dict[str, Any] = {
            "phase": state.phase,
            "last_event": verdict.reason,
            "open_pp_runs": state.open_pp_runs,
            "budget_downgrade_active": state.budget_downgrade_active,
        }
        if state.pending_hitl is not None:
            out["pending_hitl"] = state.pending_hitl
        return out

    # ----- F9: hitl_gate nodes (resumable HITL interrupt points) -----

    def hitl_gate_dispatch(state: HydraState) -> dict[str, Any]:
        """Interrupt point for HITL gates triggered from node_dispatch.

        The operator resumes after clearing pending_hitl (via /hydra:approve
        or /hydra:resume). This node clears hitl_return_node and resets phase
        to "executing" so node_dispatch re-runs and continues remaining work.
        The operator's approve action in cli.py (F10 option dispatch) adjusts
        state (e.g. extends budget for over_budget gates) before resuming.
        """
        return {"hitl_return_node": None, "phase": "executing"}

    def hitl_gate_judge(state: HydraState) -> dict[str, Any]:
        """Interrupt point for HITL gates triggered from node_judge_per_squad.

        Clears hitl_return_node and signals re-entry into node_judge_per_squad
        so remaining envelope judgements / reflexion retries execute.
        """
        return {"hitl_return_node": None, "phase": "judge_per_squad"}

    # ----- P5a: plan judge + plan gate (plan_approval HITL) -----

    def node_plan_judge(state: HydraState) -> dict[str, Any]:
        """Judges the drafted plan and files the `plan_approval` HITL gate.

        Runs BEFORE the `plan_gate` interrupt — the same pre-interrupt filing
        discipline `node_planner` uses for `approval` (see its comment): a
        gate built inside the interrupted node is invisible to
        `/hydra:status` and to TheEights' hitl_queue until AFTER the operator
        has already resumed.

        Routes its verdict through the critique client the graph already
        injects (`MCPCritiqueClient` when live, `NoOpCritiqueClient` under a
        null dispatcher) via `dispatch_judge` directly — not a host judge
        agent, because this is a graph node, not an attended stage.

        Sums the plan's `PlanStep.estimated_budget_usd` values into
        `plan_detail` and flags `over_plan_budget` when that sum exceeds the
        budget remaining before dispatch, so the operator sees the number
        driving the gate rather than having to reconstruct it.
        """
        plan_ref = state.plan_ref if isinstance(state.plan_ref, dict) else {}
        plan_steps = plan_ref.get("steps") or []
        # Cross-vendor judge finding (item 2/6, HIGH): route through the SAME
        # overflow-aware helper `plan_artifact._sum_step_budgets` uses, not
        # an independent unguarded `+=` loop. Two individually-valid,
        # individually-finite step budgets near `sys.float_info.max` (e.g.
        # two 1e308s) still overflow a plain sum to `inf` -- and this dict
        # summation, unlike `_sum_step_budgets`'s typed `PlanStep` path, IS
        # the live path a plan's budget total reaches `plan_detail`
        # (checkpoint/HITL/MCP-visible data) and the approval summary
        # through. `estimated_total` is `None` when the sum overflowed;
        # every consumer below must treat that as "unavailable", never
        # format a `None`/`inf` as a dollar amount.
        def _raw_step_budgets():
            for step in plan_steps:
                v = step.get("estimated_budget_usd") if isinstance(step, dict) else None
                yield v if isinstance(v, (int, float)) else None

        estimated_total, _estimated_total_overflowed = sum_finite_budgets(_raw_step_budgets())
        remaining_budget = max(0.0, state.budget.budget_usd - state.budget.spent_usd)
        over_plan_budget = (
            False if estimated_total is None else estimated_total > remaining_budget
        )

        # A PLAN-shaped envelope for the judge to inspect. Prefer the real
        # plan_ref (set once the ingest PLAN branch materialises it — P5b);
        # fall back to a minimal stand-in so the judge always has something
        # concrete to score rather than crashing the gate on an empty plan.
        plan_envelope: dict[str, Any] = dict(plan_ref) if plan_ref else {
            "id": str(state.plan_envelope_id or uuid4()),
            "type": "PLAN",
            "workflow_id": str(state.workflow_id),
            "origin_squad": "planning",
            "target_squad": "hydra",
            "rigor": state.plan_rigor or "standard",
            "goal_restatement": state.root_goal,
            "summary": state.root_goal,
            "steps": plan_steps,
        }

        use_client = critique_client if critique_client is not None else NoOpCritiqueClient()
        judge_vendor = "codex"
        try:
            judge_vendor = (list(judge_policy.preferred_judge_vendors) or ["codex"])[0]
            verdict = dispatch_judge(
                envelope=plan_envelope,
                rubric_id="plan-decomposition-quality@1",
                judge_vendor=judge_vendor,
                workflow_id=state.workflow_id,
                generator_vendor="claude",
                client=use_client,
                trace_root=judge_trace_root,
            )
            verdict_dict = verdict.model_dump(mode="json")
        except JudgeDispatchError as e:
            if e.reason == "non_finite_envelope":
                # Cross-vendor judge finding (item 1/6, CRITICAL): a
                # serialization failure is a genuine data defect, not a
                # vendor/infra outage — fabricate the DISTINCT `unjudgeable`
                # outcome, never the ordinary `skip` this except clause used
                # to fold every failure into (which the gate below then
                # offered the ordinary approve/reject/modify options for, as
                # if the plan HAD been judged).
                emit_trace(judge_trace_root, state.workflow_id, "plan_judge.unjudgeable", {
                    "error": str(e),
                })
                verdict_dict = {
                    "outcome": "unjudgeable",
                    "critique_md": (
                        f"[UNJUDGEABLE — plan failed strict serialization] {e}"
                    ),
                    "rubric_id": "plan-decomposition-quality@1",
                }
            else:
                emit_trace(judge_trace_root, state.workflow_id, "plan_judge.error", {
                    "error": str(e),
                })
                verdict_dict = {
                    "outcome": "skip",
                    "critique_md": f"[plan_judge error] {e}",
                    "rubric_id": "plan-decomposition-quality@1",
                }
        except Exception as e:  # noqa: BLE001 — a judge outage must not wedge the plan gate
            emit_trace(judge_trace_root, state.workflow_id, "plan_judge.error", {
                "error": str(e),
            })
            verdict_dict = {
                "outcome": "skip",
                "critique_md": f"[plan_judge error] {e}",
                "rubric_id": "plan-decomposition-quality@1",
            }

        # P5c: the `--modify-plan` revision ceiling. `plan_revision_ceiling_
        # reached` is the ONE shared decision (state.py) `hydra_core.cli`'s
        # `--modify-plan` handler also calls before seeding another
        # revision -- defined once so the gate's advertised options and the
        # CLI's enforcement can never drift apart.
        max_revisions = plan_max_revisions()
        revision_ceiling_reached = plan_revision_ceiling_reached(
            state.plan_revision, max_revisions
        )

        plan_detail: dict[str, Any] = {
            # `None` (never `inf`/`NaN`) when the sum overflowed -- JSON
            # `null` is valid RFC 8259; the raw float would not be. The
            # sibling `_overflowed` flag lets a consumer render "unavailable"
            # instead of misreading `null` as "no budget estimated at all".
            "estimated_total_budget_usd": estimated_total,
            "estimated_total_budget_overflowed": _estimated_total_overflowed,
            "remaining_budget_usd": remaining_budget,
            "over_plan_budget": over_plan_budget,
            "verdict_outcome": verdict_dict.get("outcome"),
            # D3 (Hydra#69 part 3): the critique text previously lived ONLY in
            # `state.verdicts` -- the plan gate render (approve/SKILL.md) and
            # any MCP/checkpoint consumer of `plan_detail` alone never saw
            # WHY the judge reached its outcome. Truncated (not the raw,
            # unbounded critique_md) to keep plan_detail's JSON size bounded
            # the same way every other trace/checkpoint field is; a trailing
            # marker makes a cut visible instead of silently swallowing text.
            "verdict_critique": _truncate_plan_critique(verdict_dict.get("critique_md")),
            "verdict_plan_revision": state.plan_revision,
            "step_count": len(plan_steps),
            "max_revisions": max_revisions,
            "revisions_used": max(0, state.plan_revision - 1),
            "revision_ceiling_reached": revision_ceiling_reached,
            # What the gate must render (hitl-protocol format): the plan's
            # repo-relative path, the step table with dependencies, the
            # judge verdict and vendor, the budget estimate (above), and the
            # open-question count. No node in this engine ever runs `git
            # commit` -- say so rather than let the operator assume the
            # artifact is committed.
            "artifact_location": state.plan_artifact_location,
            # Operator decision 2026-09-24: the repo id the plan artifact
            # actually lives in (None when the workflow had no single
            # engineering target and the artifact fell back to the Hydra
            # project root -- see `plan_artifact_repo_root`), so a plan_gate
            # render never has to guess which checkout `artifact_location`
            # resolves against.
            "artifact_repo_id": state.plan_artifact_repo_id,
            "artifact_committed": False,
            "judge_vendor": judge_vendor,
            "open_question_count": len(plan_ref.get("open_questions") or []),
            "steps_with_dependencies": [
                {
                    "step_id": s.get("step_id"),
                    "description": s.get("description"),
                    "depends_on": s.get("depends_on") or [],
                    # Hydra#91: carried only when non-empty (head-less plans
                    # keep their exact pre-existing shape).
                    **({"heads": list(s["heads"])} if s.get("heads") else {}),
                }
                for s in plan_steps if isinstance(s, dict)
            ],
        }

        # D4 (Hydra#69 part 3): the plan HTML is rendered ONCE at ingest
        # (`hydra_core.ingest.dispatch_ingested_envelopes`'s PLAN branch),
        # BEFORE this node ever runs -- so the artifact on disk always says
        # "No verdict recorded yet." even after a real verdict exists. Node
        # functions here ARE inside `build_supervisor`'s closure over
        # `dispatcher`/`project_root` (the same two values the ingest PLAN
        # branch uses), so writing a repo artifact from this graph node is
        # not architecturally disallowed -- re-render through the SAME
        # `render_plan_html` + `write_repo_artifact` path ingest uses (no
        # second writer), reusing `plan_ref` (the same dict the judge above
        # was handed) to reconstruct the `Plan` model. Fail-soft: a re-render
        # failure must never break the gate -- only a trace event marks it.
        try:
            if plan_ref and state.plan_artifact_location and str(
                state.plan_artifact_location
            ).startswith("repo:artifact:"):
                from .artifact_store import (
                    ArtifactStoreError,
                    resolve_repo_artifact_path,
                    write_repo_artifact,
                )
                from .plan_artifact import (
                    extract_governance_section,
                    extract_plan_provenance,
                    plan_artifact_repo_root,
                    render_plan_html,
                )

                _relpath = str(state.plan_artifact_location)[len("repo:artifact:"):]
                _default_root = getattr(dispatcher, "project_root", None) or project_root
                if _default_root is None:
                    raise ArtifactStoreError(
                        "no project_root available; cannot re-render the plan artifact"
                    )
                # Operator decision 2026-09-24: reuse the SAME resolved root
                # `hydra_core.ingest`'s PLAN branch recorded on `state`
                # (`plan_artifact_repo_root`, precedence 1 -- a recorded
                # root always wins) rather than re-deriving it, so this
                # re-render can never disagree with where the artifact was
                # actually written.
                _repo_root, _ = plan_artifact_repo_root(
                    state, _default_root, purpose="read",
                    emit=lambda k, p: emit_trace(judge_trace_root, state.workflow_id, k, p),
                )
                _plan_model_for_render = Plan.model_validate(plan_ref)
                _existing_path = resolve_repo_artifact_path(_repo_root, _relpath)
                _existing_html = (
                    _existing_path.read_text(encoding="utf-8")
                    if _existing_path.is_file() else ""
                )

                # Stale-write guard (cross-vendor judge revision finding
                # #2): (a) the verdict was computed against THIS state's
                # `plan_ref`, so its own plan_revision must match
                # `state.plan_revision` -- a mismatch means `plan_ref` and
                # `state.plan_revision` have drifted apart (should never
                # happen, but a stale write is exactly the failure mode this
                # guard exists to catch, so refuse rather than assume). (b)
                # the artifact path is deterministic from goal+workflow_id
                # ALONE (see `plan_slug`), shared across every revision -- a
                # checkpoint replay invoking this node with an OLDER `state`
                # snapshot after a NEWER revision's artifact already exists
                # on disk must not clobber it. `extract_plan_provenance`
                # reads the revision/envelope id the CURRENT on-disk artifact
                # already carries (every `render_plan_html` call emits both,
                # from the very first ingest-time write) and this render is
                # only allowed to proceed when the artifact on disk is not
                # already at or past the revision this render carries.
                _on_disk_revision, _on_disk_envelope_id = extract_plan_provenance(_existing_html)
                _render_is_stale = (
                    _plan_model_for_render.plan_revision != state.plan_revision
                ) or (
                    _on_disk_revision is not None
                    and (
                        _on_disk_revision > _plan_model_for_render.plan_revision
                        or (
                            _on_disk_revision == _plan_model_for_render.plan_revision
                            and _on_disk_envelope_id is not None
                            and _on_disk_envelope_id != str(_plan_model_for_render.id)
                        )
                    )
                )
                if _render_is_stale:
                    emit_trace(
                        judge_trace_root, state.workflow_id,
                        "plan_judge.artifact_rerender_skipped_stale", {
                            "plan_artifact_location": state.plan_artifact_location,
                            "verdict_plan_revision": state.plan_revision,
                            "plan_ref_revision": _plan_model_for_render.plan_revision,
                            "on_disk_revision": _on_disk_revision,
                            "on_disk_envelope_id": _on_disk_envelope_id,
                        },
                    )
                else:
                    _judge_verdict_text = (
                        f"outcome={verdict_dict.get('outcome') or 'unknown'}; "
                        f"judge_vendor={judge_vendor}; plan_revision={state.plan_revision}. "
                        + (plan_detail.get("verdict_critique") or "")
                    ).strip()
                    _governance_section = extract_governance_section(_existing_html)
                    _rerendered = render_plan_html(
                        _plan_model_for_render, judge_verdict=_judge_verdict_text,
                    )
                    if _governance_section:
                        _rerendered = (
                            _rerendered.rstrip("\n") + "\n" + _governance_section + "\n"
                        )
                    write_repo_artifact(_repo_root, _relpath, _rerendered)
                    emit_trace(
                        judge_trace_root, state.workflow_id,
                        "plan_judge.artifact_rerendered", {
                            "plan_artifact_location": state.plan_artifact_location,
                            "plan_revision": state.plan_revision,
                        },
                    )
        except Exception as exc:  # noqa: BLE001 — fail-soft: never break the gate
            emit_trace(judge_trace_root, state.workflow_id, "plan_judge.artifact_rerender_failed", {
                "plan_artifact_location": state.plan_artifact_location,
                "error": f"{type(exc).__name__}: {exc}",
            })

        # Cross-vendor judge finding (item 2/6, HIGH): never format `None`
        # (the overflow sentinel) as a dollar amount -- report "unavailable"
        # in the operator-facing summary the same way `plan_detail` does.
        _estimated_total_display = (
            "unavailable (sum of step budgets overflowed float range)"
            if estimated_total is None else f"${estimated_total:.2f}"
        )
        summary = (
            f"Review plan (rigor={state.plan_rigor}) for goal: {state.root_goal!r} — "
            f"estimated step budget {_estimated_total_display} of "
            f"${remaining_budget:.2f} remaining."
        )
        if over_plan_budget:
            summary += " ESTIMATED PLAN COST EXCEEDS REMAINING BUDGET."
        if not state.plan_artifact_location:
            summary += " No plan artifact on record."

        plan_unjudgeable = verdict_dict.get("outcome") == "unjudgeable"
        if plan_unjudgeable:
            # Cross-vendor judge finding (item 1/6, CRITICAL): the plan was
            # NEVER actually evaluated (strict serialization failed) — never
            # offer the ordinary approve/reject/modify-plan/modify-budget
            # options as if a real judgment had occurred. Surface a hard
            # stop with its own reason instead.
            reason = "unjudgeable_plan"
            summary = (
                f"Plan for goal {state.root_goal!r} could not be judged — strict "
                f"serialization failed. This is a data defect, not a quality "
                f"verdict; investigate before proceeding. Detail: "
                f"{(verdict_dict.get('critique_md') or '')[:200]}"
            )
            # Deliberately ONLY `abort` (a terminal resolution — see
            # cli.py's `_terminal_resolution = action == "reject" or
            # option == "abort"`), never `acknowledge`: `node_plan_gate`
            # materialises tasks on any non-terminal resume regardless of
            # which option was chosen (it only checks whether a DIFFERENT
            # gate is pending, not the resolved option or `state.verdicts`),
            # unlike `judge_per_squad`/`judge_synthesis` where the same
            # unjudgeable verdict is re-detected from `state.verdicts` on
            # every re-entry. Offering `acknowledge` here would silently
            # behave exactly like `approve`.
            options = ["abort"]
            default_option = "abort"
        elif revision_ceiling_reached:
            # P5c: HYDRA_PLAN_MAX_REVISIONS is spent -- offer only a
            # terminal decision. `abort` (not `reject`) is the default here:
            # `reject` still raises the plan barrier permanently (see
            # state.py's `_PLAN_BARRIER_STATES` comment), which is the
            # correct outcome for a genuine rejection but the wrong DEFAULT
            # for an unattended gate expiry at the ceiling -- `abort` parks
            # the workflow without stamping a rejection the operator never
            # actually chose.
            reason = "plan_approval"
            options = ["approve", "abort"]
            default_option = "abort"
        else:
            reason = "plan_approval"
            options = ["approve", "reject", "modify-plan", "modify-budget"]
            default_option = "reject"

        hitl = HITLRequest(
            workflow_id=state.workflow_id,
            origin_squad="hydra",
            target_squad="human",
            reason=reason,
            summary=summary,
            options=options,
            default_option=default_option,
        )
        hitl_dict = hitl.model_dump(mode="json")
        hitl_dict["gate_node"] = "plan_gate"  # C2-style dedupe key half
        hitl_dict["plan_detail"] = plan_detail
        eights.hitl_request(hitl_dict, gate_node="plan_gate")

        return {
            "phase": "approval",
            "plan_status": "judged",
            "pending_hitl": hitl_dict,
            "verdicts": [verdict_dict],
        }

    def node_plan_gate(state: HydraState) -> dict[str, Any]:
        """Post-resume bookkeeping for the `plan_approval` HITL gate.

        Runs only AFTER the operator resumes past the `plan_gate` interrupt —
        the gate itself is rendered+filed by `node_plan_judge` above. Thin
        wrapper around the module-level `materialise_plan_steps` (Hydra#69
        defect A) — that function IS the decision; this node exists only
        because the compiled graph needs a callable with this name at this
        position. `hydra_core.cli`'s attended `--gate-only` resume handler is
        the SECOND caller of `materialise_plan_steps`, for the case where
        `sup.invoke` never runs this node at all — see that function's
        docstring for the full rationale (idempotency, defect H's bypass
        no-op, defect E's acceptance_criteria/envelope_type propagation,
        defect B's placeholder supersession).

        Hydra#69 follow-up defect 2 (HIGH): the real closure for "a detached
        `--action modify-budget` at plan_gate must never reach dispatch" is
        in `cli.py`'s resume handler -- `modify-budget` at plan_gate now
        RETURNS before ever calling `sup.invoke` (on both the gate_only and
        detached routes), so this node is never reached with a re-filed,
        still-open gate. That guard lives at the CALL SITE, not here: this
        node (and `materialise_plan_steps`) is also called directly by
        `cli.py`'s own `--gate-only` approve path with the ORIGINAL
        (pre-resolution) `pending_hitl` dict still attached to `state`
        (`_pre_state` is the pre-patch snapshot) -- refusing here on
        `isinstance(state.pending_hitl, dict)` would refuse every genuine
        approval too, not just a re-filed one. See `materialise_plan_steps`'s
        own docstring for the (deliberately narrower) other-gate guard it
        keeps.
        """
        return materialise_plan_steps(state)

    # ----- routing edges -----

    def after_intake(state: HydraState) -> str:
        """Route to postcheck (halt) when intake surfaced — e.g. bad --repo arg.
        Postcheck handles pending_hitl and reaches END cleanly via after_postcheck.
        """
        return "halt" if state.phase == "surfaced" else "planner"

    def after_planner(state: HydraState) -> str:
        # Hydra#102: node_dispatch does not stop on phase=="surfaced", and
        # fleet/campaign tasks are already in state -- route past it.
        pending = state.pending_hitl
        if isinstance(pending, dict) and pending.get("reason") == "plan_required":
            return "halt"
        return "approval" if state.requires_human_approval else "dispatch"

    def after_dispatch(state: HydraState) -> str:
        """F9: when dispatch surfaced a resumable HITL gate, route to
        hitl_gate_dispatch (interrupt_before pause) instead of postcheck/halt.
        Legacy behaviour (no hitl_return_node in checkpoint) falls through to
        the 'halt' branch so existing persisted workflows are unaffected.
        """
        if state.hitl_return_node == "dispatch":
            return "hitl_gate_dispatch"
        if state.phase == "surfaced":
            return "halt"
        # P5a: the plan was drafted this pass — judge it before anything else
        # can dispatch. Checked BEFORE _plan_authoring_parked so the two
        # branches stay mutually exclusive (see _plan_authoring_parked's
        # docstring).
        if state.plan_status == "drafted":
            return "plan_judge"
        # P5a: the plan barrier held every non-planning task (still
        # authoring, awaiting the plan_gate decision, or sent back for
        # rework) — there is nothing to judge and nothing to synthesize yet.
        # The host drives the planning squad's stage next and re-enters via
        # the continuation transport, same as the E2-22 case below.
        if _plan_authoring_parked(state):
            return "await_host"
        # E2-22: dispatch parked EVERY task awaiting the attended host — there
        # is nothing to judge and nothing to synthesize. Stop here (phase stays
        # "executing") so the trace does not record verdicts and a synthesis
        # for work that has not run. The host drives the real stages next and
        # re-enters via the continuation transport.
        if _all_tasks_deferred_to_host(state, packs):
            return "await_host"
        return "judge_per_squad"

    def after_judge_per_squad(state: HydraState) -> str:
        """F9: when judge_per_squad surfaced a resumable HITL gate, route to
        hitl_gate_judge (interrupt_before pause) instead of postcheck/halt.
        """
        if state.hitl_return_node == "judge_per_squad":
            return "hitl_gate_judge"
        return "halt" if state.phase == "surfaced" else "synthesis"

    def after_postcheck(state: HydraState) -> str:
        return END

    # ----- assemble graph -----

    if force_pure_python or not _HAS_LANGGRAPH:
        # PurePythonRunner does not include hitl_gate nodes — it exits on
        # phase=="surfaced" and does not support interrupt_before. The
        # hitl_return_node field is still set on the state so tests can verify
        # the gating logic without requiring the compiled graph.
        return _PurePythonRunner(
            packs=packs,
            steps=[
                ("intake", node_intake),
                ("planner", node_planner),
                ("approval", node_approval),
                ("dispatch", node_dispatch),
                # P5a: unreachable on this runner today (force_pure_python
                # forces plan_rigor to "trivial", above) — kept in the list
                # for parity with the compiled graph. See invoke()'s skip
                # conditions.
                ("plan_judge", node_plan_judge),
                ("plan_gate", node_plan_gate),
                ("judge_per_squad", node_judge_per_squad),
                ("synthesis", node_synthesis),
                ("judge_synthesis", node_judge_synthesis),
                ("postcheck", node_postcheck),
            ],
        )

    graph = StateGraph(HydraState)
    graph.add_node("intake", node_intake)
    graph.add_node("planner", node_planner)
    graph.add_node("approval", node_approval)
    graph.add_node("dispatch", node_dispatch)
    # F9: dedicated interrupt nodes for resumable HITL gates.
    graph.add_node("hitl_gate_dispatch", hitl_gate_dispatch)
    graph.add_node("hitl_gate_judge", hitl_gate_judge)
    # P5a: plan judge + plan gate (plan_approval HITL).
    graph.add_node("plan_judge", node_plan_judge)
    graph.add_node("plan_gate", node_plan_gate)
    graph.add_node("judge_per_squad", node_judge_per_squad)
    graph.add_node("synthesis", node_synthesis)
    graph.add_node("judge_synthesis", node_judge_synthesis)
    graph.add_node("postcheck", node_postcheck)

    graph.set_entry_point("intake")
    graph.add_conditional_edges("intake", after_intake, {
        "planner": "planner",
        "halt": "postcheck",
    })
    graph.add_conditional_edges("planner", after_planner, {
        "approval": "approval",
        "dispatch": "dispatch",
        "halt": "postcheck",
    })
    graph.add_edge("approval", "dispatch")
    # F9: conditional edge from dispatch — resumable gates route to
    # hitl_gate_dispatch; budget/envelope surfaces still halt at postcheck.
    graph.add_conditional_edges("dispatch", after_dispatch, {
        "judge_per_squad": "judge_per_squad",
        "hitl_gate_dispatch": "hitl_gate_dispatch",
        "halt": "postcheck",
        # P5a: the plan was drafted this pass — judge it.
        "plan_judge": "plan_judge",
        # E2-22 / P5a: every task deferred to the attended host, OR the plan
        # barrier held everything non-planning — end the graph pass here
        # rather than judging/synthesizing work that never ran. Note this
        # goes to END, not postcheck: postcheck would stamp phase="done".
        "await_host": END,
    })
    # F9: hitl_gate_dispatch → dispatch (re-entry after operator approval).
    graph.add_edge("hitl_gate_dispatch", "dispatch")
    # P5a: plan_judge always hands off to the plan_gate interrupt point;
    # plan_gate re-enters dispatch once the operator resumes (mirrors
    # hitl_gate_dispatch → dispatch).
    graph.add_edge("plan_judge", "plan_gate")
    graph.add_edge("plan_gate", "dispatch")
    # F9: conditional edge from judge_per_squad — resumable gates route to
    # hitl_gate_judge; reflexion/policy surfaces still halt at postcheck.
    graph.add_conditional_edges("judge_per_squad", after_judge_per_squad, {
        "synthesis": "synthesis",
        "hitl_gate_judge": "hitl_gate_judge",
        "halt": "postcheck",
    })
    # F9: hitl_gate_judge → judge_per_squad (re-entry after operator approval).
    graph.add_edge("hitl_gate_judge", "judge_per_squad")
    graph.add_edge("synthesis", "judge_synthesis")
    graph.add_edge("judge_synthesis", "postcheck")
    graph.add_conditional_edges("postcheck", after_postcheck, {END: END})

    # HYDRA_CHECKPOINT_DB override (C2): keeps the supervisor, the hydra_memory
    # read tools, and `hydra resume` pointed at the same store — and lets tests
    # run against a hermetic temp DB.
    _env_cp = os.environ.get("HYDRA_CHECKPOINT_DB")
    cp_path = checkpoint_path or (Path(_env_cp) if _env_cp else (Path.home() / ".hydra" / "checkpoints.db"))
    cp_path.parent.mkdir(parents=True, exist_ok=True)
    import sqlite3
    conn = sqlite3.connect(str(cp_path), check_same_thread=False)
    # MU3: use the shared serde helper so all SqliteSaver construction sites
    # register hydra_core.state types and suppress the deprecation warning.
    _serde = make_checkpoint_serde()
    checkpointer = SqliteSaver(conn, serde=_serde) if _serde is not None else SqliteSaver(conn)
    _register_saver(checkpointer)
    # Safety net (Hydra#220): a supervisor dropped without close_supervisor()
    # (a local in a test, a verb that returned early) still releases its
    # connection when the saver is collected, so GC never has to finalize an
    # unclosed sqlite3.Connection (ResourceWarning).
    weakref.finalize(checkpointer, _close_conn_quietly, conn)

    # F9: add hitl_gate_dispatch and hitl_gate_judge to interrupt_before so
    # the operator can review the gate before the node clears it and re-enters
    # the originating node. Additive-only change: existing persisted workflows
    # are unaffected (hitl_return_node defaults to None → halt path unchanged).
    interrupts = [
        "approval",
        "hitl_gate_dispatch",
        "hitl_gate_judge",
        "synthesis",
        "judge_synthesis",
        # P5a: the plan_approval HITL gate. Filed pre-interrupt by
        # node_plan_judge (mirroring node_planner's "approval" discipline);
        # this node is where the pause actually happens.
        "plan_gate",
    ]
    if plan_only:
        # Attended (host-bridged) planning surface: halt after planner, before
        # any squad executes. Combined with the existing "approval" interrupt
        # this guarantees the run stops at the planner output in BOTH the
        # approval-required and no-approval cases.
        interrupts.append("dispatch")
    return graph.compile(
        checkpointer=checkpointer,
        interrupt_before=interrupts,
    )


def _all_tasks_deferred_to_host(state: HydraState, packs: dict) -> bool:
    """True when dispatch parked every task, engineering included, for the host.

    E2-22. Two deliberate narrowings:

    ALL, not ANY. On the live/detached path dispatch defers the non-mcp packs
    and still runs engineering in-graph; that mixed pass must keep judging and
    synthesizing the leg it actually executed.

    At least one mcp pack. This finding is about the engineering leg being
    parked, so the hold applies only to a pass that deferred one. A workflow
    with no mcp squad at all keeps its existing routing — whether an all-native
    pass should synthesize placeholder output is a separate question this fix
    does not answer.
    """
    tasks = list(getattr(state, "tasks", []) or [])
    # Hydra#87: "queued_attended" is parked for the attended host too.
    if not tasks or not all(
        t.status in ("deferred_to_host", "queued_attended") for t in tasks
    ):
        return False
    return any(
        getattr(packs.get(t.owner_squad), "entrypoint", None) == "mcp"
        for t in tasks
    )


def _plan_authoring_parked(state: HydraState) -> bool:
    """True when the plan barrier held every non-planning task this pass.

    P5a. ``plan_barrier_active`` covers "authoring", "drafted", "judged", and
    "rejected" (see the ``_PLAN_BARRIER_STATES`` docstring in state.py).
    ``plan_status == "drafted"`` has its OWN ``after_dispatch`` branch (routes
    to ``plan_judge``) and must never also match here — checked first so the
    two branches stay mutually exclusive. That leaves "authoring" (the plan
    is not yet drafted), "judged" (awaiting the operator's ``plan_gate``
    decision), and "rejected" (sent back for rework): in all three the
    barrier is active and every non-planning task is deliberately held at
    "pending"/"blocked", so ``after_dispatch`` must report the honest
    "held for the plan" outcome instead of falling through to
    ``_all_tasks_deferred_to_host``'s narrower (mcp-pack-only) check, which
    would otherwise under-report the phase as "executing" for an all-native
    or mixed-but-not-yet-dispatched task set.
    """
    if not plan_barrier_active(state) or state.plan_status == "drafted":
        return False
    tasks = list(getattr(state, "tasks", []) or [])
    if not tasks:
        return False
    return all(
        t.owner_squad == "planning"
        or t.status in ("pending", "blocked", "queued_attended")
        for t in tasks
    )


def _reducer_channels() -> tuple[set[str], set[str]]:
    """Channels on HydraState that carry a LangGraph reducer annotation.

    Returns (append_channels, merge_dict_channels). Everything else is
    replace-by-default — including `selected_squads` (operator force-select
    must be replaceable) and `open_pp_runs` (must be able to shrink during
    drain; see state.py).
    """
    from .state import _append as _append_fn, _merge_dict as _merge_fn
    append_ch: set[str] = set()
    merge_ch: set[str] = set()
    for fname, field in HydraState.model_fields.items():
        for meta in getattr(field, "metadata", ()):
            if meta is _append_fn:
                append_ch.add(fname)
            elif meta is _merge_fn:
                merge_ch.add(fname)
    return append_ch, merge_ch


class _PurePythonRunner:
    """Fallback runner when LangGraph is not installed. Step-by-step execution,
    in-memory state. Useful for tests and the bootstrap dev loop."""
    def __init__(self, packs, steps):
        self.packs = packs
        self.steps = steps

    def invoke(self, initial: HydraState, *, stop_before: str | None = None) -> HydraState:
        # Mirror LangGraph channel semantics: append/merge ONLY where the
        # state model declares that reducer; otherwise replace. The previous
        # blanket list-append duplicated replace-channels like
        # `selected_squads` whenever a node both mutated state in place and
        # returned the same value in its patch.
        append_ch, merge_ch = _reducer_channels()
        s = initial
        for name, fn in self.steps:
            if stop_before == name:
                return s
            # The compiled-graph version skips `approval` unless planner set
            # requires_human_approval; mirror that here so the fallback runner
            # can reach later nodes.
            if name == "approval" and not s.requires_human_approval:
                continue
            # P5a: mirror the compiled graph's conditional routing for the
            # plan_judge/plan_gate pair — plan_judge only runs once the plan
            # is "drafted" (after_dispatch's third branch); plan_gate only
            # runs immediately after plan_judge set plan_status="judged".
            # force_pure_python forces plan_rigor to "trivial" (see
            # build_supervisor), so plan_status never reaches "drafted" on
            # this runner today — this skip exists so the runner stays
            # correct if that forcing is ever relaxed for a hermetic test.
            if name == "plan_judge" and s.plan_status != "drafted":
                continue
            if name == "plan_gate" and s.plan_status != "judged":
                continue
            patch = fn(s) or {}
            for k, v in patch.items():
                if hasattr(s, k):
                    cur = getattr(s, k)
                    if k in append_ch and isinstance(cur, list) and isinstance(v, list):
                        setattr(s, k, [*cur, *v])
                    elif k in merge_ch and isinstance(cur, dict) and isinstance(v, dict):
                        setattr(s, k, {**cur, **v})
                    else:
                        setattr(s, k, v)
            if s.phase in ("done", "surfaced"):
                return s
            # E2-22: mirror the compiled graph's "await_host" edge — a dispatch
            # pass that parked every task for the attended host stops here
            # instead of falling through to judge/synthesis/postcheck.
            if name == "dispatch":
                # P5a: plan_status=="drafted" falls through to plan_judge
                # instead of stopping (mirrors after_dispatch's precedence:
                # the "drafted" branch is checked BEFORE _plan_authoring_parked).
                if s.plan_status != "drafted" and _plan_authoring_parked(s):
                    return s
                if _all_tasks_deferred_to_host(s, self.packs):
                    return s
        return s
