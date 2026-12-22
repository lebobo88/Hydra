"""Consult-tier state store with a kernel-held lock (W4.1 s1).

All consult state lives in ``<project_root>/.hydra/consults/state.json``::

    {version: 1, entries: {consult_id: entry}, spent_usd: float,
     charged_keys: [str], close_results: {consult_id: result}}

Every read-modify-write goes through :func:`_transact`, which holds an OS
byte-range lock (``msvcrt.locking`` / ``fcntl.flock``) on ``state.lock``. The
kernel releases that lock when the holder dies, so there is no owner-pid
bookkeeping and no stale-lock cleanup: the lock file is created once and never
deleted or renamed. Stdlib and ``hydra_core`` only.
"""
from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import re
import time
import uuid
from datetime import datetime, timezone
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

if os.name == "nt":
    import msvcrt
else:
    import fcntl

from . import (
    consult_scope, dispatch_seam, governance, head_registry, pricing, schemas, squad_loader,
    telemetry, venom,
)
from .strict_json import dumps_strict

STATE_VERSION = 1
_STATE_FILE = "state.json"
_LOCK_FILE = "state.lock"
_POLL_S = 0.05
_NO_LINK_ERRNOS = frozenset(
    {errno.EPERM, errno.EINVAL, errno.ENOSYS, getattr(errno, "ENOTSUP", errno.EINVAL)})


def _default_state() -> dict[str, Any]:
    return {
        "version": STATE_VERSION,
        "entries": {},
        "spent_usd": 0.0,
        "charged_keys": [],
        "close_results": {},
    }


def consults_dir(project_root: Path) -> Path:
    """Return (creating it) ``<project_root>/.hydra/consults``."""
    d = Path(project_root) / ".hydra" / "consults"
    d.mkdir(parents=True, exist_ok=True)
    return d


# ---------- kernel lock ----------

if os.name == "nt":
    # msvcrt.locking reports a held lock as EACCES (or EDEADLK after its retries).
    _CONTENTION_ERRNOS = frozenset({errno.EACCES, errno.EDEADLK})
else:
    # fcntl.flock(LOCK_NB) reports a held lock as EACCES or EAGAIN/EWOULDBLOCK.
    _CONTENTION_ERRNOS = frozenset({errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK})


def _is_contention(exc: OSError) -> bool:
    return isinstance(exc, BlockingIOError) or exc.errno in _CONTENTION_ERRNOS


def _os_lock(fd: int) -> None:
    """Try-acquire the lock on ``fd`` without blocking; raise OSError if busy."""
    if os.name == "nt":
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _os_unlock(fd: int) -> None:
    os.lseek(fd, 0, os.SEEK_SET)
    if os.name == "nt":
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def _state_lock(consults_dir: Path, timeout_s: float = 10.0) -> Iterator[None]:
    """Hold the consult kernel lock; raise TimeoutError if still busy at deadline."""
    lock_path = os.path.join(os.fspath(consults_dir), _LOCK_FILE)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT)
    try:
        deadline = time.monotonic() + timeout_s
        while True:
            os.lseek(fd, 0, os.SEEK_SET)
            try:
                _os_lock(fd)
                break
            except OSError as exc:
                if not _is_contention(exc):
                    raise  # permanent failure: bad fd/path/permissions
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"consult state lock busy after {timeout_s}s: {lock_path}"
                    ) from None
                time.sleep(_POLL_S)
        try:
            yield
        finally:
            _os_unlock(fd)
    finally:
        os.close(fd)


@contextmanager
def _with_lock(consults_dir: Path, *, timeout_s: float = 10.0) -> Iterator[None]:
    """Hold the SAME kernel lock as :func:`_transact` without reading/committing state.

    For short side-effect critical sections (e.g. trace appends). NOT re-entrant:
    it must never be nested inside :func:`_transact` or inside itself -- the
    inner acquire opens a fresh fd, finds the lock busy, and times out.
    """
    with _state_lock(consults_dir, timeout_s):
        yield


# ---------- state read / commit ----------

def _read_state(consults_dir: Path) -> dict[str, Any]:
    path = Path(consults_dir) / _STATE_FILE
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _default_state()
    state = json.loads(raw)
    base = _default_state()
    base.update(state)
    return base


def _commit_state(consults_dir: Path, new_state: dict[str, Any]) -> None:
    """Atomically replace state.json. Call only while the lock is held."""
    d = Path(consults_dir)
    tmp = d / f".state-{uuid.uuid4().hex}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(dumps_strict(new_state, label="consult_state", sort_keys=True))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, d / _STATE_FILE)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def _transact(
    consults_dir: Path,
    mutate: Callable[[dict[str, Any]], tuple[Optional[dict[str, Any]], Any]],
    *,
    timeout_s: float = 10.0,
) -> Any:
    """Lock, read state, run ``mutate(state) -> (new_state | None, result)``, commit.

    ``mutate`` must be pure (no I/O). A ``None`` new_state commits nothing. An
    exception from ``mutate`` or the commit propagates with nothing committed.
    """
    with _state_lock(consults_dir, timeout_s):
        state = _read_state(consults_dir)
        new_state, result = mutate(state)
        if new_state is not None:
            _commit_state(consults_dir, new_state)
        return result


# ======================================================================
# W4.1 s3: consult lifecycle (open / close / list)
# ======================================================================

_DEFAULT_MAX_USD = 0.50
_TRIGGER_ORDER = (
    "engineer_or_judge_agent", "write_attempt", "venom_tool",
    "second_squad_or_unscoped_tool", "emitted_envelopes", "spend_over_threshold",
)


def _parse_consult_id(consult_id: Any) -> Optional[str]:
    try:
        return str(uuid.UUID(str(consult_id)))
    except (ValueError, AttributeError, TypeError):
        return None


def _max_usd() -> float:
    try:
        v = float(os.environ.get("HYDRA_CONSULT_MAX_USD", _DEFAULT_MAX_USD))
    except ValueError:
        return _DEFAULT_MAX_USD
    return v if math.isfinite(v) and v >= 0 else _DEFAULT_MAX_USD


def _finite_nonneg(v: Any) -> bool:
    return (isinstance(v, (int, float)) and not isinstance(v, bool)
            and math.isfinite(v) and v >= 0)


def _nonneg_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _consult_path(cdir: Path, consult_id: str) -> Path:
    return Path(cdir) / consult_id


def _write_overwrite_identical(path: Path, data: bytes) -> None:
    """Write ``data`` at ``path`` unless identical bytes exist; never replace different bytes."""
    path = Path(path)

    def _check_existing() -> None:
        if path.read_bytes() != data:
            raise FileExistsError(f"{path} exists with different content")

    if path.exists():
        _check_existing()
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.link(tmp, path)  # atomic create-only publish of complete bytes
        except FileExistsError:
            _check_existing()
        except OSError as exc:
            if exc.errno in _NO_LINK_ERRNOS:
                # Hard links unsupported: refuse rather than expose partial bytes.
                raise OSError(
                    exc.errno,
                    f"hard links unsupported; cannot atomically publish {path}",
                ) from exc
            raise
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def _append_trace_once(consults_dir: Path, consult_id: str, event_id: str,
                       record: dict[str, Any]) -> bool:
    """Deduplicated trace append under the consult kernel lock (never inside _transact).

    Returns True when this call appended the line, False when it was already present."""
    with _with_lock(consults_dir):
        return telemetry.append_trace_line_once(
            Path(consults_dir) / consult_id / "trace.jsonl", event_id, record)


def _converge_trace(consults_dir: Path, entry: dict[str, Any],
                    close_result: Optional[dict[str, Any]]) -> None:
    cid = entry["consult_id"]
    _append_trace_once(consults_dir, cid, f"consult.opened:{cid}", {
        "event": "consult.opened", "consult_id": cid, "squad": entry["squad"],
        "head": entry["head"], "agent_type": entry["agent_type"],
        "question_sha256": entry["question_sha256"],
        "ticket_id": entry.get("ticket_id"),
        "escalated_at_open": bool(entry.get("escalated_at_open")),
    })
    if close_result is not None:
        status = close_result["status"]
        name = "consult.escalated" if status == "escalated" else "consult.closed"
        rec: dict[str, Any] = {
            "event": name, "consult_id": cid, "squad": entry["squad"],
            "head": entry["head"], "status": status,
            "cost_usd": close_result["cost_usd"],
            "answer_ref": close_result["answer_ref"],
        }
        esc = close_result.get("escalation")
        if esc:
            rec["trigger"] = esc["trigger"]
        _append_trace_once(consults_dir, cid, f"{name}:{cid}", rec)


def _escalation(consult_id: str, squad: str, head: str, question_ref: dict[str, Any],
                budget: float, question: str,
                fired: list[tuple[str, str]]) -> dict[str, Any]:
    ordered = sorted(fired, key=lambda t: _TRIGGER_ORDER.index(t[0]))
    trigger, reason = ordered[0]
    goal = (f"Escalated consult {consult_id} ({trigger}: {reason}) for "
            f"{squad}/{head}: {question[:2000]}")
    return {
        "consult_id": consult_id, "trigger": trigger,
        "triggers": [t for t, _ in ordered], "reason": reason, "squad": squad,
        "head": head, "question_ref": question_ref, "goal": goal,
        "command": ["python", "-m", "hydra_core.cli", "plan", "--squad", squad,
                    "--budget", str(budget), goal],
        "suggested": "/hydra:run " + dumps_strict(goal, label="consult_goal"),
    }


def _note(entry: dict[str, Any], status: str, *, answer_ref: Optional[dict] = None,
          cost_usd: float = 0.0, tokens_in: int = 0, tokens_out: int = 0,
          escalation: Optional[dict] = None) -> dict[str, Any]:
    note: dict[str, Any] = {
        "type": "CONSULT_NOTE", "origin_squad": "hydra",
        "workflow_id": entry["consult_id"], "consult_id": entry["consult_id"],
        "squad": entry["squad"], "head": entry["head"],
        "agent_type": entry["agent_type"], "status": status,
        "question_sha256": entry["question_sha256"],
        "question_ref": entry["question_ref"], "cost_usd": cost_usd,
        "tokens_in": tokens_in, "tokens_out": tokens_out,
    }
    if entry.get("ticket_id"):
        note["ticket_id"] = entry["ticket_id"]
    if answer_ref is not None:
        note["answer_ref"] = answer_ref
    if escalation is not None:
        note["escalation_trigger"] = escalation["trigger"]
        note["escalation_reason"] = escalation["reason"]
    return note


def _is_engineer_or_judge(agent_type: str) -> bool:
    name = agent_type.split(":")[-1]
    return (agent_type == "hydra:engineer" or agent_type.startswith("hydra:judge-")
            or name == "engineer" or name.startswith("judge-"))


def _load_packs() -> dict[str, Any]:
    return squad_loader.discover_squads(Path(__file__).resolve().parents[1])


def _ref(consult_id: str, suffix: str) -> dict[str, Any]:
    return schemas.MemoryRef(
        tier="ephemeral", key=f"consult:{consult_id}:{suffix}"
    ).model_dump(mode="json", exclude_none=True)


def open_consult(project_root: Path, squad: str, head: str, question: str,
                 budget_usd: Optional[float] = None) -> dict[str, Any]:
    if squad == "planning":
        return {"ok": False, "error": "squad 'planning' cannot be consulted"}
    if budget_usd is not None and not _finite_nonneg(budget_usd):
        return {"ok": False, "error": "invalid_budget"}
    packs = _load_packs()
    pack = packs.get(squad)
    if pack is None:
        return {"ok": False, "error": f"unknown squad {squad!r}"}
    if getattr(pack, "entrypoint", "stub") == "stub":
        return {"ok": False, "error": f"squad {squad!r} is a stub"}
    res = head_registry.resolve_head(squad, head, packs=packs)
    if res.rule == "unresolved":
        return {"ok": False, "error": f"head unresolved: {res.error or head}"}

    consult_id = str(uuid.uuid4())
    agent_type = res.qualified_name
    redacted_q = governance.redact_for_squad_boundary(question)
    q_bytes = redacted_q.encode("utf-8")
    question_ref = _ref(consult_id, "question")
    budget = float(budget_usd) if budget_usd else _max_usd()
    entry: dict[str, Any] = {
        "consult_id": consult_id, "squad": squad, "head": head,
        "agent_type": agent_type, "status": "open",
        "question_ref": question_ref,
        "question_sha256": hashlib.sha256(q_bytes).hexdigest(),
        "budget_usd": budget, "cost_usd": 0.0, "tokens_in": 0, "tokens_out": 0,
        "opened_at": datetime.now(timezone.utc).isoformat(), "attempts": [],
    }
    cdir = consults_dir(project_root)
    cpath = _consult_path(cdir, consult_id)
    _write_overwrite_identical(cpath / "question.md", q_bytes)

    escalating = _is_engineer_or_judge(agent_type)
    result: dict[str, Any]
    if escalating:
        esc = _escalation(consult_id, squad, head, question_ref, budget, redacted_q,
                          [("engineer_or_judge_agent",
                            f"agent {agent_type} is an engineer or judge agent")])
        entry.update(status="escalated", escalated_at_open=True, escalation=esc)
        result = {"ok": True, "escalate": True, "consult_id": consult_id,
                  "escalation": esc}
        ticket = None
        prompt = ""
    else:
        action, _ = dispatch_seam.prepare_host_action(
            {"prompt": redacted_q}, kind="squad", pack=pack)
        prompt = action["prompt"]
        prompt_sha = hashlib.sha256(
            dispatch_seam.canonical_prompt_text(action).encode("utf-8")).hexdigest()
        ticket_id = dispatch_seam.compute_ticket_id(consult_id, "consult", "open")
        ticket = {"ticket_id": ticket_id, "consult_id": consult_id,
                  "workflow_id": consult_id, "run_id": "consult",
                  "call_key": "open", "prompt_sha256": prompt_sha,
                  "question_sha256": entry["question_sha256"]}
        entry["ticket_id"] = ticket_id
        _write_overwrite_identical(
            cpath / "ticket.json",
            (dumps_strict(ticket, label="consult_ticket", sort_keys=True) + "\n").encode("utf-8"))
        result = {"ok": True, "escalate": False, "consult_id": consult_id,
                  "agent_type": agent_type, "prompt": prompt, "ticket": ticket}

    def mutate(state: dict[str, Any]):
        spent = float(state["spent_usd"])
        if not escalating and spent >= budget:
            return None, {"ok": False, "error": "budget_exhausted"}
        e = dict(entry)
        e["spent_usd_at_open"] = spent
        schemas.validate_envelope(_note(
            e, "escalated" if escalating else "open",
            escalation=e.get("escalation")))
        new = dict(state)
        new["entries"] = {**state["entries"], consult_id: e}
        return new, {"ok": True, "entry": e}

    out = _transact(cdir, mutate)
    if not out["ok"]:
        return out
    _converge_trace(cdir, out["entry"], None)
    return result


CONSULT_TTL_DEFAULT_S = 1800
_INELIGIBLE_NAMES = frozenset({"engineer", "plan-author"})


def _ttl_s() -> float:
    try:
        v = float(os.environ.get("HYDRA_CONSULT_TTL_S", CONSULT_TTL_DEFAULT_S))
    except ValueError:
        return float(CONSULT_TTL_DEFAULT_S)
    return v if math.isfinite(v) and v >= 0 else float(CONSULT_TTL_DEFAULT_S)


def _strip_hydra(t: str) -> str:
    return t[len("hydra:"):] if t.startswith("hydra:") else t


def _type_matches(entry_agent_type: str, requested: str) -> bool:
    if entry_agent_type == requested:
        return True
    if _strip_hydra(entry_agent_type) == _strip_hydra(requested):
        return True
    return entry_agent_type.split(":")[-1] == requested.split(":")[-1]


def _is_ineligible_type(agent_type: str) -> bool:
    return (_is_engineer_or_judge(agent_type)
            or agent_type.split(":")[-1] in _INELIGIBLE_NAMES)


def _is_bound(entry: dict[str, Any]) -> bool:
    return bool(entry.get("spawn_id"))


def _age_s(entry: dict[str, Any]) -> Optional[float]:
    """Seconds since opened_at, or None when missing/unparseable."""
    raw = entry.get("opened_at")
    if not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - dt).total_seconds()


def _past_ttl(entry: dict[str, Any]) -> bool:
    age = _age_s(entry)
    return age is None or age > _ttl_s()


def _is_expired(entry: dict[str, Any]) -> bool:
    """UNBOUND open entry past its TTL (bound entries never expire)."""
    return (entry.get("status") == "open" and not _is_bound(entry)
            and _past_ttl(entry))


def _is_stale_bound(entry: dict[str, Any]) -> bool:
    return (entry.get("status") == "open" and _is_bound(entry)
            and _past_ttl(entry))


def resolve_agent_type(agent_type: str,
                       packs: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """Map an agent type to exactly one consultable (squad, head), or a typed refusal."""
    if _is_ineligible_type(agent_type):
        return {"ok": False, "error": "ineligible_agent_type", "agent_type": agent_type}
    if packs is None:
        packs = _load_packs()
    stripped = _strip_hydra(agent_type)
    bare = ":" not in agent_type
    matches = []
    for r in head_registry.resolve_all_heads(packs):
        if r.rule == "unresolved" or r.error:
            continue
        if bare:
            hit = r.agent_name == agent_type
        else:
            hit = r.qualified_name in (agent_type, stripped)
        if hit:
            matches.append(r)
    if not matches:
        return {"ok": False, "error": "not_a_consult_head", "agent_type": agent_type}
    ok_matches = []
    for r in matches:
        pack = packs.get(r.squad)
        if r.squad == "planning" or getattr(pack, "entrypoint", "stub") == "stub":
            continue
        ok_matches.append(r)
    if not ok_matches:
        return {"ok": False, "error": "squad_not_consultable", "agent_type": agent_type,
                "squads": sorted({r.squad for r in matches})}
    pairs = sorted({(r.squad, r.head) for r in ok_matches})
    if len(pairs) > 1:
        squads = sorted({sq for sq, _ in pairs})
        sq, hd = pairs[0]
        return {"ok": False, "error": "agent_type_ambiguous", "agent_type": agent_type,
                "squads": squads, "candidates": [{"squad": a, "head": b} for a, b in pairs],
                "hint": ("agent type matches several squads; pick one with "
                         f"`hydra consult open --squad {sq} --head {hd}`")}
    return {"ok": True, "squad": pairs[0][0], "head": pairs[0][1]}


def open_consult_by_agent_type(project_root: Path, agent_type: str, question: str,
                               spawn_id: Optional[str] = None,
                               budget_usd: Optional[float] = None) -> dict[str, Any]:
    if _is_ineligible_type(agent_type):
        return {"ok": False, "error": "ineligible_agent_type", "agent_type": agent_type}
    cdir = consults_dir(project_root)

    def decide(state: dict[str, Any]):
        open_matching = [e for e in state["entries"].values()
                         if e.get("status") == "open"
                         and _type_matches(str(e.get("agent_type", "")), agent_type)]
        for e in open_matching:
            if _is_stale_bound(e):
                cid = e["consult_id"]
                return None, ("stale", {
                    "ok": False, "error": "stale_bound_consult", "consult_id": cid,
                    "hint": (f"hydra consult close {cid} "
                             '--answer "Abandoned consult; no answer available" '
                             "--usage-missing --usage-reason abandoned")})
        adoptable = [e for e in open_matching
                     if not _is_bound(e) and not _past_ttl(e)]
        if len(adoptable) > 1:
            return None, ("ambig", {
                "ok": False, "error": "adoption_ambiguous", "agent_type": agent_type,
                "consult_ids": sorted(e["consult_id"] for e in adoptable)})
        if len(adoptable) == 1:
            e = dict(adoptable[0])
            if spawn_id:
                e["spawn_id"] = spawn_id
            new = dict(state)
            new["entries"] = {**state["entries"], e["consult_id"]: e}
            return (new if spawn_id else None), ("adopt", e)
        return None, ("none", None)

    kind, payload = _transact(cdir, decide)
    if kind in ("stale", "ambig"):
        return payload
    if kind == "adopt":
        e = payload
        cid = e["consult_id"]
        packs = _load_packs()
        pack = packs.get(e["squad"])
        question_text = (_consult_path(cdir, cid) / "question.md").read_text(encoding="utf-8")
        action, _ = dispatch_seam.prepare_host_action(
            {"prompt": question_text}, kind="squad", pack=pack)
        ticket = json.loads(
            (_consult_path(cdir, cid) / "ticket.json").read_text(encoding="utf-8"))
        return {"ok": True, "escalate": False, "consult_id": cid,
                "agent_type": e["agent_type"], "prompt": action["prompt"],
                "ticket": ticket}
    res = resolve_agent_type(agent_type)
    if not res["ok"]:
        return res
    out = open_consult(project_root, res["squad"], res["head"], question, budget_usd)
    if out.get("ok") and spawn_id and out.get("consult_id"):
        cid = out["consult_id"]

        def bind(state: dict[str, Any]):
            e = state["entries"].get(cid)
            if e is None:
                return None, None
            new = dict(state)
            new["entries"] = {**state["entries"], cid: {**e, "spawn_id": spawn_id}}
            return new, None

        _transact(cdir, bind)
    return out


def _same_squad_violation(squad: str, envs: list[Any]) -> list[tuple[str, str]]:
    fired: list[tuple[str, str]] = []
    for env in envs:
        for field in ("origin_squad", "target_squad"):
            v = env.get(field) if isinstance(env, dict) else getattr(env, field, None)
            if v and v != squad:
                fired.append((consult_scope.TRIGGER_UNSCOPED,
                              f"emitted envelope {field} names squad {v!r}"))
    return fired


def _venom_hits(entry_ref: Any) -> list[tuple[str, str]]:
    server, tool, _cmd = consult_scope.normalize_tool_ref(entry_ref)
    names = {tool, str(entry_ref.get("name") if isinstance(entry_ref, dict) else entry_ref)}
    if server:
        names.add(f"{server}.{tool}")
    hits = [n for n in sorted(names) if venom.get_venom(n) is not None]
    return [("venom_tool", f"venom capability {hits[0]!r}")] if hits else []


def record_attempt(project_root: Path, consult_id: str, tool: str,
                   command: Optional[str] = None,
                   tool_use_id: Optional[str] = None) -> dict[str, Any]:
    """Append a tool attempt to an open consult (deduplicated by ``tool_use_id``)."""
    cid = _parse_consult_id(consult_id)
    if cid is None:
        return {"ok": False, "error": "invalid_consult_id"}
    if not isinstance(tool, str) or not tool.strip():
        return {"ok": False, "error": "invalid_tool"}
    if command is not None and not isinstance(command, str):
        return {"ok": False, "error": "invalid_command"}
    if tool_use_id is not None and not isinstance(tool_use_id, str):
        return {"ok": False, "error": "invalid_tool_use_id"}
    rec: dict[str, Any] = {"tool": tool}
    if command is not None:
        rec["command"] = command
    if tool_use_id is not None:
        rec["tool_use_id"] = tool_use_id

    def mutate(state: dict[str, Any]):
        e = state["entries"].get(cid)
        if e is None:
            return None, {"ok": False, "error": "unknown_consult"}
        if e.get("escalated_at_open"):
            return None, {"ok": False, "error": "escalated_at_open"}
        if e.get("status") != "open" or f"consult-charge:{cid}" in state["charged_keys"]:
            return None, {"ok": False, "error": "consult_closed"}
        attempts = list(e.get("attempts") or [])
        if tool_use_id is not None and any(
                isinstance(a, dict) and a.get("tool_use_id") == tool_use_id
                for a in attempts):
            return None, {"ok": True, "consult_id": cid, "recorded": False,
                          "attempts": len(attempts)}
        attempts.append(rec)
        new = dict(state)
        new["entries"] = {**state["entries"], cid: {**e, "attempts": attempts}}
        return new, {"ok": True, "consult_id": cid, "recorded": True,
                     "attempts": len(attempts)}

    return _transact(consults_dir(project_root), mutate)


def _merge_attempts(cdir: Path, cid: str, entry: dict[str, Any]
                    ) -> tuple[list[dict[str, Any]], bool]:
    """Union entry attempts with valid hook_attempts.jsonl lines; flag any bad line."""
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    bad = False

    def add(rec: Any) -> None:
        nonlocal bad
        if not isinstance(rec, dict) or not isinstance(rec.get("tool"), str):
            bad = True
            return
        tid = rec.get("tool_use_id")
        if isinstance(tid, str):
            if tid in seen:
                return
            seen.add(tid)
        merged.append(rec)

    for rec in entry.get("attempts") or []:
        add(rec)
    path = _consult_path(cdir, cid) / "hook_attempts.jsonl"
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raw = b""
    except OSError:
        raw = b""
        bad = True
    for bline in raw.splitlines():
        if not bline.strip():
            continue
        try:
            add(json.loads(bline.decode("utf-8")))
        except ValueError:  # UnicodeDecodeError and JSONDecodeError are ValueErrors
            bad = True
    return merged, bad


def close_consult(project_root: Path, consult_id: str, answer: str,
                  cost_usd: Optional[float] = None,
                  tokens_in: int = 0, tokens_out: int = 0,
                  emitted_envelopes: Optional[list[Any]] = None,
                  tools_used: Optional[list[Any]] = None, *,
                  model: Optional[str] = None, cache_write_tokens: int = 0,
                  cache_read_tokens: int = 0, usage_missing: bool = False,
                  usage_reason: Optional[str] = None) -> dict[str, Any]:
    cid = _parse_consult_id(consult_id)
    if cid is None:
        return {"ok": False, "error": "invalid_consult_id"}
    modes = (cost_usd is not None) + (model is not None) + bool(usage_missing)
    if modes != 1:
        return {"ok": False, "error": "exactly_one_of_cost_usd_model_usage_missing"}
    if cost_usd is not None and not _finite_nonneg(cost_usd):
        return {"ok": False, "error": "invalid_cost_usd"}
    if not _nonneg_int(tokens_in) or not _nonneg_int(tokens_out):
        return {"ok": False, "error": "invalid_tokens"}
    if not _nonneg_int(cache_write_tokens) or not _nonneg_int(cache_read_tokens):
        return {"ok": False, "error": "invalid_tokens"}
    if cache_write_tokens + cache_read_tokens > tokens_in:
        return {"ok": False, "error": "invalid_tokens"}
    extra: dict[str, Any] = {}
    if cost_usd is not None:
        cost = float(cost_usd)
    elif model is not None:
        priced = pricing.price_call(
            model, tokens_in - cache_write_tokens - cache_read_tokens, tokens_out,
            cache_write_tokens=cache_write_tokens, cache_read_tokens=cache_read_tokens,
        ) if model else None
        if priced is None:
            cost, extra = 0.0, {"cost_source": "usage_unpriced"}
        else:
            cost, extra = float(priced), {"cost_source": "priced"}
    else:
        reason = usage_reason if usage_reason is not None else "no_usage_in_response"
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", reason):
            return {"ok": False, "error": "invalid_usage_reason"}
        cost = 0.0
        extra = {"cost_source": "usage_unavailable", "usage_reason": reason}
    key = f"consult-charge:{cid}"
    cdir = consults_dir(project_root)

    def _gate(state: dict[str, Any]):
        """Shared pre-checks; returns (kind, payload, entry) or None to proceed."""
        entry = state["entries"].get(cid)
        if key in state["charged_keys"]:
            return "done", state["close_results"][cid], entry
        if entry is None:
            return "err", {"ok": False, "error": "unknown_consult"}, None
        if entry.get("escalated_at_open"):
            return "err", {"ok": False, "error": "escalated_at_open",
                           "escalation": entry["escalation"]}, entry
        return None

    def preflight(state: dict[str, Any]):
        g = _gate(state)
        if g is not None:
            return None, g
        # Attempt merge happens under the state lock, before trigger evaluation.
        e = state["entries"][cid]
        return None, ("go", _merge_attempts(cdir, cid, e), e)

    kind, payload, entry = _transact(cdir, preflight)
    if kind == "err":
        if entry is not None:
            _converge_trace(cdir, entry, None)
        return payload
    if kind == "done":
        _converge_trace(cdir, entry, payload)
        return payload

    redacted = governance.redact_for_squad_boundary(answer)
    a_bytes = redacted.encode("utf-8")
    sha16 = hashlib.sha256(a_bytes).hexdigest()[:16]
    answer_ref = _ref(cid, f"answer:{sha16}")
    squad = entry["squad"]
    fired: list[tuple[str, str]] = []
    if _is_engineer_or_judge(entry["agent_type"]):
        fired.append(("engineer_or_judge_agent", "engineer or judge agent"))
    merged_attempts, attempts_bad = payload
    if attempts_bad:
        fired.append(("write_attempt", "unreadable hook attempt record"))
    tools = list(tools_used or [])
    for a in merged_attempts:
        ref: Any = ({"name": a["tool"], "command": a["command"]}
                    if a.get("command") is not None else a["tool"])
        if ref not in tools:
            tools.append(ref)
    if tools:
        packs = _load_packs()
        for t in tools:
            fired.extend(consult_scope.scope_verdict(squad, t, packs))
            fired.extend(_venom_hits(t))
    envs = list(emitted_envelopes or [])
    fired.extend(_same_squad_violation(squad, envs))
    if envs:
        fired.append(("emitted_envelopes", f"emitted {len(envs)} envelope(s)"))
    qpath = _consult_path(cdir, cid) / "question.md"
    try:
        question = qpath.read_text(encoding="utf-8")
    except FileNotFoundError:
        question = ""
    _write_overwrite_identical(_consult_path(cdir, cid) / f"answer-{sha16}.md", a_bytes)
    max_usd = _max_usd()

    def decide(state: dict[str, Any]):
        g = _gate(state)
        if g is not None:
            return None, g
        e = state["entries"][cid]
        spent = float(state["spent_usd"])
        trig = list(fired)
        if cost > max_usd or spent + cost > float(e["budget_usd"]):
            trig.append(("spend_over_threshold",
                         f"cost {cost} exceeds consult budget or threshold"))
        esc = None
        if trig:
            esc = _escalation(cid, squad, e["head"], e["question_ref"],
                              e["budget_usd"], question, trig)
        status = "escalated" if esc else "closed"
        schemas.validate_envelope(_note(
            e, status, answer_ref=answer_ref, cost_usd=cost, tokens_in=tokens_in,
            tokens_out=tokens_out, escalation=esc))
        res = {"ok": True, "consult_id": cid, "status": status,
               "answer_ref": answer_ref, "cost_usd": cost,
               "escalate": esc is not None,
               "reason": esc["reason"] if esc else None,
               "suggested": esc["suggested"] if esc else None,
               "escalation": esc, **extra}
        new_e = {**e, "status": status, "cost_usd": cost, "tokens_in": tokens_in,
                 "tokens_out": tokens_out, "answer_ref": answer_ref, **extra}
        if esc:
            new_e["escalation"] = esc
        new = dict(state)
        new["spent_usd"] = spent + cost
        new["charged_keys"] = list(state["charged_keys"]) + [key]
        new["entries"] = {**state["entries"], cid: new_e}
        new["close_results"] = {**state["close_results"], cid: res}
        return new, ("done", res, new_e)

    kind, payload, entry = _transact(cdir, decide)
    if kind == "err":
        if entry is not None:
            _converge_trace(cdir, entry, None)
        return payload
    _converge_trace(cdir, entry, payload)
    return payload


def list_consults(project_root: Path) -> list[dict[str, Any]]:
    cdir = consults_dir(project_root)
    state = _transact(cdir, lambda s: (None, s))
    out: list[dict[str, Any]] = []
    for cid, entry in state["entries"].items():
        _converge_trace(cdir, entry, state["close_results"].get(cid))
        listed = dict(entry)
        if _is_expired(entry):
            listed["status"] = "expired"
        out.append(listed)
    return out
