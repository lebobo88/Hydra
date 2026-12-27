"""Who may start a headless (``--live``) engine run (Hydra#101).

Trust boundary: the policy prevents accidental and goal-text-driven headless
runs. It is not a defense against a hostile local user: anyone who can invoke
the CLI can also set HYDRA_ALLOW_DETACHED=1. So the --transport flag is
authorization by structure plus workflow state, not a secret. Server
provenance (for example a signed token) is out of scope.

Every input is structured (argv flags, environment, on-disk workflow state);
goal text is never read. Nothing in this module writes to disk.

Replay is not checked here: the exactly-once claim ledger in ``hydra ingest``
(``hydra_core.ingest.claim_ingested_ids`` / ``load_ingested_ids``) is the
single authority on already-ingested envelope ids.
"""
from __future__ import annotations

import fnmatch
import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Mapping, Sequence
from urllib.parse import quote

from .repo_registry import parse_repos_arg
from .squad_loader import discover_squads

ALLOW_ENV = "HYDRA_ALLOW_DETACHED"

Surface = Literal["run", "launch", "resume", "ingest"]

#: Pack entrypoints whose squads execute in the host session.
_HOST_EXECUTED_ENTRYPOINTS = frozenset({"claude-skill", "claude-native"})

#: The exact file-name shape ``hydra_control.server._launch_ingest`` writes.
_PAYLOAD_GLOB = "ingest_envelopes_*.json"

_REMEDIATION = (
    "set HYDRA_ALLOW_DETACHED=1 (automation), pass >=2 allow-listed ids via "
    "--repos (fleet), or use plan/step/submit_host_result (attended)"
)


@dataclass(frozen=True)
class DetachedDecision:
    allowed: bool
    reason: str
    detail: str
    surface: str
    repo_ids: tuple[str, ...]

    def to_refusal(self) -> dict[str, Any]:
        return {
            "ok": False,
            "error": "detached_disabled",
            "surface": self.surface,
            "reason": self.reason,
            "detail": self.detail,
            "remediation": _REMEDIATION,
        }


def resolve_fleet_repo_ids(repos: str | Sequence[str] | None) -> tuple[str, ...]:
    """Validate a structured ``--repos`` value against the repo allow-list.

    Returns lowercased ids, de-duplicated in first-occurrence order. Raises
    ``ValueError`` (``RepoFlagIgnored`` included) on any invalid input. Only
    ever pass the flag or parameter value, never goal text.
    """
    if not repos:
        return ()
    joined = repos if isinstance(repos, str) else ",".join(repos)
    if not joined:
        return ()
    ids, leftover = parse_repos_arg("--repos " + joined)
    if leftover:
        # The value was not purely a comma-separated id list; the engine would
        # read it differently from what was just validated.
        raise ValueError(f"--repos: unexpected text after the id list: {leftover!r}")
    return tuple(ids)


def decide_detached(
    *,
    surface: Surface,
    repo_ids: str | Sequence[str] | None = None,
    transport: Literal["skill-continuation"] | None = None,
    continuation_verified: bool = False,
    env: Mapping[str, str] | None = None,
) -> DetachedDecision:
    """Decide whether a headless live run may start. First match wins."""

    def _decision(allowed: bool, reason: str, detail: str,
                  ids: tuple[str, ...] = ()) -> DetachedDecision:
        return DetachedDecision(allowed=allowed, reason=reason, detail=detail,
                                surface=surface, repo_ids=ids)

    # 1. Transport validity: holds even with the env var set or a fleet.
    if transport is not None and surface != "ingest":
        return _decision(False, "transport_not_valid_for_surface",
                         f"transport {transport!r} is only valid for ingest")
    # 2. Env authorization, read at call time.
    if (env if env is not None else os.environ).get(ALLOW_ENV) == "1":
        return _decision(True, "automation_env", f"{ALLOW_ENV}=1")
    # 3. Fleet. Resume is env-only by design: MCP _launch_resume only spawns
    # --live when the env var is set, and fleet repos run in-process inside the
    # single `run --live` (hydra_core.fleet.dispatch_fleet).
    if surface in ("run", "launch"):
        try:
            ids = resolve_fleet_repo_ids(repo_ids)
        except ValueError as exc:
            return _decision(False, "invalid_repos", str(exc))
        if len(ids) >= 2:
            return _decision(True, "fleet", f"fleet of {len(ids)} repos", ids)
    # 4. Ingest continuation.
    if surface == "ingest" and transport == "skill-continuation":
        if continuation_verified:
            return _decision(True, "skill_continuation",
                             "verified host-squad continuation")
        return _decision(False, "continuation_unverified",
                         "skill continuation was not verified")
    # 5.
    return _decision(False, "no_authorization",
                     f"{ALLOW_ENV} is not 1 and no other authorization applies")


def checkpoint_db_path() -> Path:
    """The shared checkpoint DB, resolved as the supervisor and CLI do."""
    return Path(os.environ.get("HYDRA_CHECKPOINT_DB")
                or Path.home() / ".hydra" / "checkpoints.db")


def _readonly_uri(db_path: Path) -> str:
    """``file:`` URI opening *db_path* read-only.

    The path is percent-encoded so that ``?``, ``#`` and ``%`` stay part of the
    file name and cannot cut off or rewrite ``mode=ro``.
    """
    encoded = quote(db_path.resolve().as_posix(), safe="/:")
    if encoded.startswith("//"):  # UNC: keep the server out of the authority
        encoded = "//" + encoded
    return f"file:{encoded}?mode=ro"


def read_checkpoint_values_readonly(
    db_path: Path, thread_id: str,
) -> dict[str, Any] | None:
    """Channel values of the latest checkpoint for *thread_id*, or ``None``.

    Never creates the DB or its tables. The row is selected directly because
    every ``SqliteSaver`` read path runs ``setup()`` (DDL) first. Decoding uses
    the supervisor's own serde (``state.make_checkpoint_serde``), so its
    non-finite scan applies; decode and database errors propagate.
    """
    if not db_path.is_file():
        return None
    from .state import make_checkpoint_serde

    serde = make_checkpoint_serde()
    if serde is None:  # langgraph absent: nothing can have been checkpointed
        return None
    conn = sqlite3.connect(_readonly_uri(db_path), uri=True)
    try:
        try:
            # checkpoint_ns '' is the root graph (not a subgraph namespace).
            row = conn.execute(
                "SELECT type, checkpoint FROM checkpoints "
                "WHERE thread_id = ? AND checkpoint_ns = '' "
                "ORDER BY checkpoint_id DESC LIMIT 1",
                (thread_id,),
            ).fetchone()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc):
                return None
            raise
        if row is None:
            return None
        checkpoint = serde.loads_typed((row[0], row[1]))
        return dict(checkpoint.get("channel_values") or {})
    finally:
        conn.close()


def _field(obj: Any, name: str) -> Any:
    return obj.get(name) if isinstance(obj, Mapping) else getattr(obj, name, None)


def verify_skill_continuation(
    project: Path,
    workflow_id: str,
    envelopes_path: Path,
    envelopes: list[dict[str, Any]],
) -> tuple[bool, str]:
    """Check that an ingest payload continues host work the engine handed out.

    Read-only. Returns ``(True, "verified")`` or
    ``(False, "<reason code>: <detail>")``.
    """
    # a. Payload location. workflow_id must be a single path component.
    if workflow_id in ("", ".", "..") or "/" in workflow_id or "\\" in workflow_id:
        return False, f"payload_location: invalid workflow_id {workflow_id!r}"
    payload = envelopes_path.resolve()
    hydra_dir = (project / ".hydra").resolve()
    workflow_dir = (hydra_dir / workflow_id).resolve()
    if hydra_dir not in workflow_dir.parents:
        return False, (f"payload_location: workflow directory {workflow_dir} "
                       f"is not inside {hydra_dir}")
    if not (payload.is_relative_to(workflow_dir)
            and fnmatch.fnmatchcase(payload.name, _PAYLOAD_GLOB)):
        return False, (f"payload_location: expected {_PAYLOAD_GLOB} inside "
                       f"{workflow_dir}, got {payload}")
    # b. Workflow binding.
    if not envelopes:
        return False, "workflow_mismatch: no envelopes"
    for index, env in enumerate(envelopes):
        if not isinstance(env, dict):
            return False, f"malformed_envelope: envelope {index} is not an object"
    for env in envelopes:
        carried = env.get("workflow_id")
        if carried is not None and str(carried) != workflow_id:
            return False, (f"workflow_mismatch: envelope carries {carried!r}, "
                           f"expected {workflow_id!r}")
    # c. Origin must be a host-executed squad.
    try:
        packs = discover_squads(project)
    except (OSError, ValueError) as exc:
        return False, f"origin_not_host_executed: squad discovery failed: {exc}"
    origins: list[str] = []
    for env in envelopes:
        origin = env.get("origin_squad")
        pack = packs.get(origin) if isinstance(origin, str) else None
        if pack is None or pack.entrypoint not in _HOST_EXECUTED_ENTRYPOINTS:
            return False, (f"origin_not_host_executed: origin_squad {origin!r} "
                           "is not a claude-skill or claude-native pack")
        if origin not in origins:
            origins.append(origin)
    # d. The workflow must have a checkpoint.
    db_path = checkpoint_db_path()
    try:
        values = read_checkpoint_values_readonly(db_path, workflow_id)
    except Exception as exc:  # noqa: BLE001 -- unreadable state never authorizes
        return False, f"checkpoint_unreadable: {type(exc).__name__}: {exc}"
    if values is None:
        return False, f"no_checkpoint: no checkpoint for {workflow_id!r} in {db_path}"
    # e. Each origin must own a task the engine handed to the host.
    # state.TaskState.status marks that hand-off "deferred_to_host" (set by
    # supervisor.node_dispatch). There is no attended-done status literal: the
    # `tasks` channel is append-only, so host completion is recorded as the
    # task id in HydraState.attended_done_task_ids (cli._cmd_attended_submit).
    done_ids = {str(i) for i in values.get("attended_done_task_ids") or []}
    handed_out = {
        _field(task, "owner_squad")
        for task in values.get("tasks") or []
        if _field(task, "status") == "deferred_to_host"
        or str(_field(task, "task_id")) in done_ids
    }
    for origin in origins:
        if origin not in handed_out:
            return False, (f"origin_not_pending_in_workflow: no host-executed "
                           f"task owned by {origin!r} in {workflow_id!r}")
    return True, "verified"
