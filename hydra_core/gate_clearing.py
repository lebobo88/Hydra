"""Gate-clearing classification of every catalog tool (W3.4, Hydra#97).

One explicit literal table maps each (server, tool) in the default toolshed
catalog to a GateClass. ``verifier`` names who must verify a caller before the
tool may run: ``gateway`` (gateway-side check) or ``backend`` (the owning
backend enforces it). Unclassified tools return ``None`` from ``classify`` and
callers must treat that as fail-closed.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Optional

Kind = Literal["gate_clearing", "not_gate_clearing"]
Verifier = Literal["gateway", "backend"]


@dataclass(frozen=True)
class GateClass:
    kind: Kind
    verifier: Optional[Verifier]
    reason: str


def _gw(reason: str) -> GateClass:
    return GateClass("gate_clearing", "gateway", reason)


def _bk(reason: str) -> GateClass:
    return GateClass("gate_clearing", "backend", reason)


def _ng(reason: str) -> GateClass:
    return GateClass("not_gate_clearing", None, reason)


GATE_KEYWORDS: tuple[str, ...] = (
    "approve",
    "resolve",
    "release",
    "reset",
    "unlock",
    "commit",
)

GATE_CLEARING: dict[tuple[str, str], GateClass] = {
    # pp_harness
    ('pp_harness', 'ack_run'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'analyze_autogenesis'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'agents_md_status'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'apply_agents_md_patch'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'apply_master_plan_patch'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'archive_artifact'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'archive_winner_and_losers'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'artifact_validate'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'audit_status'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'borda_count'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'browser_validation_finalize'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'browser_validation_start'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'budget_status'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'completion_checklist'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'constitution_status'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'detect_profile'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'diff_entropy'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'doctor'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'ensure_agents_md'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'ensure_constitution'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'ensure_master_plan'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'ensure_run'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'finalize_run'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'finalize_stage'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'force_unlock'): _gw('force-unlocks a pp run lock; pp harness-server force_unlock checks only lock staleness, no operator capability, so the gateway must verify'),
    ('pp_harness', 'gate_eligible_judges'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'get_artifact_validation'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'get_builtin_profile'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'get_claude_tier_models'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'get_copilot_claude_tier_models'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'get_design_template'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'get_forum'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'get_profile'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'get_rubric'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'get_run'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'get_stage_finalize_readiness'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'get_tdd_check'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'hydra_envelope_query'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'janitor'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'list_design_templates'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'list_evolution_proposals'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'list_forums'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'list_missability_checks'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'list_prior_critiques'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'list_profiles'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'list_rubrics'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'list_runs'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'list_taxonomy_sections'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'loop_ceiling_status'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'map_taxonomy'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'master_plan_status'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'record_attempt'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'record_smoke_status'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'record_taxonomy_mapping'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'record_verdict'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'replay'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'report_hydra_completion'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'request_brand_review'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'request_strategic_framing'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'request_visual_advisory'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'retract_verdict'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'retry_with_critique'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'review_evolution_proposal'): _gw('approves or rejects an evolution proposal in pp; review_evolution_proposal only calls setProposalStatus, no operator capability check, so the gateway must verify'),
    ('pp_harness', 'run_missability_checks'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'start_best_of_stage'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'start_run'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'start_stage'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'tdd_post_check'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'tdd_pre_check'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'team_get'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'team_list'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'teardown_candidates'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'triage_request'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'visual_regression_capture'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'visual_regression_diff'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_harness', 'write_profile'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    # eights
    ('eights', 'eights.adapters.exec.register_now'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.adapters.exec.start'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.adapters.exec.stop'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.adapters.exec.sync_now'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.adapters.hydra.register_now'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.adapters.pp.register_now'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.adapters.pp.start'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.adapters.pp.stop'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.adapters.pp.sync_now'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.adapters.rlm.register_now'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.adapters.rlm.start'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.adapters.rlm.stop'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.adapters.rlm.sync_now'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.audit.bom'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.audit.trace'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.audit.verify'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.cells.classify'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.cells.distribution'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.cells.query'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.constitution.attest'): _gw('attests the constitution hash'),
    ('eights', 'eights.constitution.get'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.constitution.propose_amendment'): _gw('amends the constitution'),
    ('eights', 'eights.evolution.approve'): _gw('approves an evolution proposal'),
    ('eights', 'eights.evolution.commit'): _gw('commits an approved evolution'),
    ('eights', 'eights.evolution.detect_drift'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.evolution.evaluate'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.evolution.get_resource'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.evolution.list_pending'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.evolution.list_resources'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.evolution.propose'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.evolution.register'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.evolution.reject'): _gw('rejects an evolution proposal'),
    ('eights', 'eights.evolution.rollback'): _gw('rolls back a committed evolution'),
    ('eights', 'eights.evolution.unfreeze'): _gw('unfreezes a frozen evolution resource'),
    ('eights', 'eights.governance.access.check'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.governance.breaker.outcome'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.governance.breaker.reset'): _gw('resets a tripped circuit breaker'),
    ('eights', 'eights.governance.breaker.status'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.governance.budget.charge'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.governance.cap.set'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.governance.ceiling.tick'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.governance.consistency_check'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.governance.hitl.list'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.governance.hitl.request'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.governance.hitl.resolve'): _gw('resolves (clears) a HITL ticket'),
    ('eights', 'eights.governance.policy.evaluate'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.governance.redact'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.governance.redact_for_squad'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.hydra.envelope.query'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.hydra.envelope.record'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.hydra.handoff.list'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.identity.register_actor'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.identity.register_project'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.memory.add'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.memory.get'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.memory.link'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.memory.resolve'): _ng('resolves a MemoryRef handle to content; read-only'),
    ('eights', 'eights.memory.resolve_batch'): _ng('batch MemoryRef resolution; read-only'),
    ('eights', 'eights.memory.search'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.miner.run_now'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.prompt.diff'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.prompt.get'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.prompt.list'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.squad.get'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('eights', 'eights.squad.list'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    # agentsmith
    ('agentsmith', 'agentsmith.archivist.audit'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('agentsmith', 'agentsmith.archivist.decisions'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('agentsmith', 'agentsmith.archivist.seal'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('agentsmith', 'agentsmith.constitution.attest'): _gw('attests the constitution hash'),
    ('agentsmith', 'agentsmith.constitution.get'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('agentsmith', 'agentsmith.constitution.propose_amendment'): _gw('amends the constitution'),
    ('agentsmith', 'agentsmith.eights.evolution_propose'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('agentsmith', 'agentsmith.eights.hitl_request'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('agentsmith', 'agentsmith.eights.lookup_envelope_attempt'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('agentsmith', 'agentsmith.eights.memory_add'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('agentsmith', 'agentsmith.factory.promote'): _ng('promotes a scaffolded squad artifact; not a ticket, evolution, breaker, quarantine or lock operation'),
    ('agentsmith', 'agentsmith.factory.scaffold'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('agentsmith', 'agentsmith.hydra.squad_list'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('agentsmith', 'agentsmith.hydra.venom_cross_check'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('agentsmith', 'agentsmith.inspector.inspect'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('agentsmith', 'agentsmith.inspector.invariants_list'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('agentsmith', 'agentsmith.keymaker.gap_report'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('agentsmith', 'agentsmith.keymaker.scan'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('agentsmith', 'agentsmith.oracle.evaluate'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('agentsmith', 'agentsmith.pp.best_of_start'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('agentsmith', 'agentsmith.pp.borda_count'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('agentsmith', 'agentsmith.quarantine.isolate'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('agentsmith', 'agentsmith.quarantine.release'): _gw('releases an artifact from quarantine'),
    ('agentsmith', 'agentsmith.replicator.list'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('agentsmith', 'agentsmith.replicator.spawn'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('agentsmith', 'agentsmith.replicator.teardown'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('agentsmith', 'agentsmith.sentinel.classify'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('agentsmith', 'agentsmith.sentinel.events_recent'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('agentsmith', 'agentsmith.sentinel.signatures_list'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    # hydra_memory
    ('hydra_memory', 'hydra-mem.write_episodic'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('hydra_memory', 'hydra-mem.read_episodic'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('hydra_memory', 'hydra-mem.list_workflow'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('hydra_memory', 'hydra-mem.semantic_search'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('hydra_memory', 'hydra-mem.query_eights'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('hydra_memory', 'hydra-mem.tag_memory'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('hydra_memory', 'hydra-mem.ping'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('hydra_memory', 'hydra-mem.workflows_list'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('hydra_memory', 'hydra-mem.workflow_status'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('hydra_memory', 'hydra-mem.squad_list'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('hydra_memory', 'hydra-mem.hitl_pending'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    # executive_suite
    ('executive_suite', 'es.roster.list'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('executive_suite', 'es.agent.get'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('executive_suite', 'es.skill.list'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('executive_suite', 'es.skill.get'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('executive_suite', 'es.command.list'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('executive_suite', 'es.command.get'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('executive_suite', 'es.output.write'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('executive_suite', 'es.output.read'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('executive_suite', 'es.ping'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    # rlm_creative
    ('rlm_creative', 'rlm.skill.list'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('rlm_creative', 'rlm.skill.get'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('rlm_creative', 'rlm.command.list'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('rlm_creative', 'rlm.command.get'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('rlm_creative', 'rlm.agent.list'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('rlm_creative', 'rlm.agent.get'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('rlm_creative', 'rlm.output.write'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('rlm_creative', 'rlm.output.read'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('rlm_creative', 'rlm.ping'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    # rlm_gaming
    ('rlm_gaming', 'rlmgaming.skill.list'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('rlm_gaming', 'rlmgaming.skill.get'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('rlm_gaming', 'rlmgaming.command.list'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('rlm_gaming', 'rlmgaming.command.get'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('rlm_gaming', 'rlmgaming.agent.list'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('rlm_gaming', 'rlmgaming.agent.get'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('rlm_gaming', 'rlmgaming.output.write'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('rlm_gaming', 'rlmgaming.output.read'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('rlm_gaming', 'rlmgaming.ping'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    # marketbliss
    ('marketbliss', 'mb.roster.list'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('marketbliss', 'mb.agent.get'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('marketbliss', 'mb.skill.list'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('marketbliss', 'mb.skill.get'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('marketbliss', 'mb.command.list'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('marketbliss', 'mb.command.get'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('marketbliss', 'mb.output.write'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('marketbliss', 'mb.output.read'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('marketbliss', 'mb.ping'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    # hydra_control
    ('hydra_control', 'hydra.control.ping'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('hydra_control', 'hydra.workflow.launch'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('hydra_control', 'hydra.workflow.plan'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('hydra_control', 'hydra.workflow.step'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('hydra_control', 'hydra.workflow.submit_host_result'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('hydra_control', 'hydra.workflow.finalize'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('hydra_control', 'hydra.workflow.resume'): _bk('resumes a HITL-paused workflow (operator decision 1)'),
    ('hydra_control', 'hydra.workflow.submit_envelopes'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('hydra_control', 'hydra.cockpit.audit'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('hydra_control', 'hydra.venom.cross_check'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('hydra_control', 'hydra.squad.list'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('hydra_control', 'hydra.repo.list'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('hydra_control', 'hydra.repo.resolve'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('hydra_control', 'hydra.envelope.record'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('hydra_control', 'hydra.telemetry.tail'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('hydra_control', 'hydra.workflow.budget'): _bk('raises or sets workflow budget caps (operator decision 1)'),
    ('hydra_control', 'hydra.worktree.sweep_status'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    # xenia
    ('xenia', 'xenia.skill.list'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('xenia', 'xenia.skill.get'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('xenia', 'xenia.command.list'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('xenia', 'xenia.command.get'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('xenia', 'xenia.agent.list'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('xenia', 'xenia.agent.get'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('xenia', 'xenia.output.write'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('xenia', 'xenia.output.read'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('xenia', 'xenia.ping'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    # senate
    ('senate', 'senate.roster.list'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('senate', 'senate.agent.get'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('senate', 'senate.skill.list'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('senate', 'senate.skill.get'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('senate', 'senate.command.list'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('senate', 'senate.command.get'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('senate', 'senate.output.write'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('senate', 'senate.output.read'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('senate', 'senate.ping'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    # pp_codex
    ('pp_codex', 'generate'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_codex', 'critique'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    # pp_agy
    ('pp_agy', 'generate'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('pp_agy', 'critique'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    # xenia_kb
    ('xenia_kb', 'xenia-kb.search'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('xenia_kb', 'xenia-kb.get'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('xenia_kb', 'xenia-kb.list'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('xenia_kb', 'xenia-kb.ping'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    # xenia_tickets
    ('xenia_tickets', 'xenia-tickets.create'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('xenia_tickets', 'xenia-tickets.get'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('xenia_tickets', 'xenia-tickets.list'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('xenia_tickets', 'xenia-tickets.comment'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('xenia_tickets', 'xenia-tickets.update_fields'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('xenia_tickets', 'xenia-tickets.send_response'): _ng('sends a response; gated server-side by WS-AUTH'),
    ('xenia_tickets', 'xenia-tickets.recommend'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('xenia_tickets', 'xenia-tickets.execute_approved'): _ng('executes an already-approved action; gated server-side by WS-AUTH, does not clear a gate'),
    ('xenia_tickets', 'xenia-tickets.ping'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    # blender
    ('blender', 'get_scene_info'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('blender', 'get_object_info'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('blender', 'execute_blender_code'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
    ('blender', 'get_viewport_screenshot'): _ng('does not clear a HITL, evolution, breaker, quarantine, lock or constitution gate'),
}


def classify(server: str, tool: str) -> Optional[GateClass]:
    """Return the GateClass for a tool, or None if unclassified (fail-closed)."""
    return GATE_CLEARING.get((server, tool))


def is_gate_clearing(server: str, tool: str) -> bool:
    """True only when the tool is explicitly classified gate_clearing."""
    cls = classify(server, tool)
    return cls is not None and cls.kind == "gate_clearing"
