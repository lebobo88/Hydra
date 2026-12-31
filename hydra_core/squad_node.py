"""Generic squad executor.

A squad-node in the LangGraph supervisor calls `execute_squad(state, pack, envelope)`
and translates the squad's `entrypoint` declaration into a concrete invocation:

  - `mcp`                  → call MCP tool(s) declared in `pack.tools`
  - `subprocess`           → spawn a CLI (e.g. `pp` runner)
  - `agent-impersonation`  → returns a *prompt blob* the supervisor passes to
                             Claude Code; Claude impersonates the relevant
                             roster member(s) in-process (ExecutiveSuite pattern)
  - `claude-skill`         → invokes a Claude Code skill (`/rlm-team`, etc.)
  - `stub`                 → returns a structured placeholder so Hydra
                             gracefully degrades when a squad is scaffolded
                             but not yet implemented

This module is intentionally **runtime-agnostic** — the actual dispatch is
performed by an injected `Dispatcher` strategy so unit tests and other hosts
(e.g. a future Temporal-driven host) can substitute their own.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
from dataclasses import dataclass
from typing import Any, Callable, Protocol
from uuid import uuid4

import subprocess
from pathlib import Path

_log = logging.getLogger("hydra.engineering")

from .iolaus import post_dispatch, pre_dispatch
from .judge_vendor import _judge_vendor_chain
from .auth.capability import child_env
from .proc import is_infra_interrupt_returncode, run_text
from .schemas import (
    DecisionRecord,
    Handoff,
    HITLRequest,
    HydraEnvelope,
    MemoryRef,
    validate_envelope,
)
from .squad_loader import SquadPack
from .state import HydraState, TaskState
from .strict_json import dumps_strict, is_non_finite_float
from .tool_scope import build_tool_scope_directive
from .version import DoubleSpawnRefused, SquadDeprecated


class Dispatcher(Protocol):
    def call_mcp(self, server: str, tool: str, args: dict[str, Any],
                 *, squad_id: str | None = None) -> dict[str, Any]: ...
    def spawn_subprocess(self, cmd: list[str], env: dict[str, str] | None = None) -> dict[str, Any]: ...
    def emit_claude_prompt(self, prompt: str, *, agent: str | None = None) -> dict[str, Any]: ...
    def invoke_claude_skill(self, skill: str, args: dict[str, Any]) -> dict[str, Any]: ...
    # Shared host-executor seam (engineering Claude generation + headless skill
    # executor). Run a host-driven Claude subagent SYNCHRONOUSLY and return its
    # result envelope, or None when no Claude Code host is attached (pure
    # headless) so callers fall back. Implementations are INJECTED at the host
    # boundary; callers MUST treat it as optional via getattr so dispatchers /
    # test doubles that don't provide it keep working.
    def run_host_agent(
        self, agent_type: str, prompt: str, *,
        cwd: str | None = None, timeout_s: int | None = None,
    ) -> dict[str, Any] | None: ...


@dataclass
class SquadResult:
    envelopes: list[HydraEnvelope]
    artifacts: list[dict[str, Any]]
    status: str
    rationale: str = ""
    requires_hitl: bool = False
    hitl_request: HITLRequest | None = None
    # True when the squad's "output" is actually a host-pickup placeholder
    # (impersonation / claude-skill in headless mode). The judge plane must
    # NOT score these — there's no substance yet. The host (Claude Code)
    # fulfils the prompt out-of-band and a follow-up envelope arrives later.
    host_pickup_pending: bool = False
    # True when the engineering live drive loop reached a TERMINAL outcome for
    # this DecisionRecord — it already drove generate→critique→record_verdict→
    # finalize itself, so the supervisor's NoOp judge plane must NOT re-judge it
    # (re-judging would downgrade a vacuous "pass" to "revise" via the
    # pragmatic-pass guard and re-dispatch engineering, spawning a fresh start_run
    # loop). The name is "terminal", not "judged": a non-passing outcome is
    # surfaced via SquadResult.status, not represented as a judge verdict here.
    # Unlike host_pickup_pending the work is DONE, not awaited, so synthesis still
    # treats it as a real candidate.
    pp_loop_terminal: bool = False


def execute_squad(
    state: HydraState,
    pack: SquadPack,
    inbound: HydraEnvelope,
    dispatcher: Dispatcher,
    *,
    allow_archived: bool = False,
    collect_open_runs: list | None = None,
) -> SquadResult:
    """Single entry point. Selects strategy by `pack.entrypoint`.

    Iolaus is wrapped around the strategy call: `pre_dispatch` enforces
    deprecation and refuses duplicate spawns, `post_dispatch` records the
    close of the lifecycle. Refused dispatches are returned as a `failed`
    SquadResult with the Iolaus rationale, not raised — so the supervisor
    can surface them to HITL rather than crash.
    """
    try:
        verdict = pre_dispatch(pack, inbound, allow_archived=allow_archived)
    except SquadDeprecated as e:
        return SquadResult(
            envelopes=[], artifacts=[{"kind": "lifecycle_event",
                                       "data": {"kind": "refused_deprecated",
                                                "slug": e.slug,
                                                "deprecated_after": e.deprecated_after.isoformat()}}],
            status="failed",
            rationale=f"iolaus: {e}",
        )
    except DoubleSpawnRefused as e:
        return SquadResult(
            envelopes=[], artifacts=[{"kind": "lifecycle_event",
                                       "data": {"kind": "refused_duplicate",
                                                "slug": e.slug,
                                                "envelope_id": e.envelope_id}}],
            status="failed",
            rationale=f"iolaus: {e}",
        )

    if pack.entrypoint == "stub":
        result = _stub(pack, inbound)
    elif pack.entrypoint == "mcp":
        result = _via_mcp(state, pack, inbound, dispatcher,
                          collect_open_runs=collect_open_runs)
    elif pack.entrypoint == "agent-impersonation":
        result = _via_impersonation(state, pack, inbound, dispatcher)
    elif pack.entrypoint == "claude-skill":
        result = _via_claude_skill(state, pack, inbound, dispatcher)
    elif pack.entrypoint == "claude-native":
        # Native Claude Code packs are attended by the host cursor in cli.py.
        # A non-hosted graph run must surface honestly rather than pretending a
        # pack agent executed.
        result = SquadResult(
            envelopes=[], artifacts=[], status="deferred_to_host",
            rationale=(f"native Claude Code squad {pack.slug!r} requires an "
                       "attended host cursor"),
            host_pickup_pending=True,
        )
    elif pack.entrypoint == "subprocess":
        result = _via_subprocess(state, pack, inbound, dispatcher)
    else:
        result = SquadResult(
            envelopes=[],
            artifacts=[],
            status="failed",
            rationale=f"unknown entrypoint {pack.entrypoint!r}",
        )

    post_evt = post_dispatch(pack, inbound, status=result.status, detail=result.rationale[:200])
    result.artifacts.append({"kind": "lifecycle_event", "data": post_evt.to_dict()})
    # Tuck pre_dispatch event at the head so the trace reads chronologically.
    result.artifacts.insert(0, {"kind": "lifecycle_event", "data": verdict.event.to_dict()})
    return result


# ---------- strategies ----------

def _stub(pack: SquadPack, inbound: HydraEnvelope) -> SquadResult:
    decision = DecisionRecord(
        workflow_id=inbound.workflow_id,
        parent_id=inbound.id,
        origin_squad=pack.slug,
        target_squad=inbound.origin_squad,
        decision=f"[STUB] {pack.name} not yet implemented",
        rationale=(
            f"Squad {pack.slug!r} is scaffolded but its entrypoint is 'stub'. "
            "Implementers: add a real entrypoint (mcp / subprocess / agent-impersonation "
            "/ claude-skill) in squad.yaml and supply the corresponding tools / commands."
        ),
        artifacts=[],
        sealed=False,
    )
    return SquadResult(
        envelopes=[decision],
        artifacts=[],
        status="surfaced",
        rationale="stub squad — surfaced for human follow-up",
    )


def _pp_inner(res: Any) -> dict[str, Any]:
    """Unwrap an MCP envelope's inner result dict, tolerating bare payloads."""
    if not isinstance(res, dict):
        return {}
    inner = res.get("result", res)
    return inner if isinstance(inner, dict) else {}


def _pp_ok(res: Any) -> bool:
    """True when an MCP envelope reports unambiguous success."""
    return (
        isinstance(res, dict)
        and res.get("status") in {"done", "ok", "complete"}
        and not _pp_inner(res).get("error")
    )


# Markers in a generate response (or its text) that mean codex never wrote
# code -- a genuine failure to surface, not a low-quality attempt to judge.
_GEN_FAIL_MARKERS: tuple[str, ...] = (
    "read-only sandbox", "rejected by user approval", "approval settings",
    "usage limit", "rate limit", "quota", "timed out", "permission denied",
)


def _worktree_dirty_set(project_path: str | None) -> set[str]:
    """Set of porcelain paths with uncommitted changes in the project tree.

    Fail-soft: a non-git root or any git error returns an empty set. Used to
    scope the drive loop's "did THIS run write code?" signal and the harvest
    commit — so we never attribute (or commit) changes a run did not make.
    """
    if not project_path:
        return set()
    root = Path(project_path)
    if not root.is_dir():
        return set()
    if not (root / ".git").exists() and not (root.parent / ".git").exists():
        return set()
    try:
        res = run_text(
            ["git", "status", "--porcelain"],
            cwd=root, capture_output=True, check=False,
        )
    except Exception:  # noqa: BLE001 — never crash on a git hiccup
        return set()
    if res.returncode != 0:
        return set()
    out: set[str] = set()
    for line in res.stdout.splitlines():
        # porcelain v1: "XY <path>" (path may be quoted / a "old -> new" rename).
        path = line[3:].strip() if len(line) > 3 else ""
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        path = path.strip().strip('"')
        if path:
            out.add(path)
    return out


def _worktree_committed_since(project_path: str | None, base_sha: str | None) -> set[str]:
    """Paths touched by commits made in ``project_path`` since ``base_sha``
    (exclusive of ``base_sha`` itself, inclusive of ``HEAD``).

    Hydra#71: the attended host path COMMITS the engineer's work (unlike the
    headless drive loop, which leaves it uncommitted for the harness to
    harvest), so ``_worktree_dirty_set`` alone -- which only sees uncommitted
    porcelain status -- reports an empty run-scoped diff for a run that in
    fact wrote and committed real changes. This is the commit-aware
    complement: a run's true attribution is the union of this and the
    dirty-set delta.

    Fail-soft, same discipline as ``_worktree_dirty_set``: a missing base sha,
    non-git root, or any git error returns an empty set rather than raising.
    """
    if not project_path or not base_sha:
        return set()
    root = Path(project_path)
    if not root.is_dir():
        return set()
    try:
        res = run_text(
            ["git", "diff", "--name-only", f"{base_sha}..HEAD"],
            cwd=root, capture_output=True, check=False,
        )
    except Exception:  # noqa: BLE001 — never crash on a git hiccup
        return set()
    if res.returncode != 0:
        return set()
    return {line.strip() for line in res.stdout.splitlines() if line.strip()}


def _git_head_sha(project_path: str | None) -> str | None:
    """Current ``HEAD`` sha in ``project_path``, or ``None`` on any failure.

    Used to stamp a generate attempt's base commit (``generate_base_sha``) so
    a later attribution pass can scope ``_worktree_committed_since`` to
    exactly the commits THIS attempt made, not the whole branch history.
    """
    if not project_path:
        return None
    try:
        res = run_text(
            ["git", "rev-parse", "HEAD"],
            cwd=Path(project_path), capture_output=True, check=False,
        )
    except Exception:  # noqa: BLE001
        return None
    return res.stdout.strip() if res.returncode == 0 else None


def _generate_failure_reason(
    gen: Any, gen_text: str, wrote_changes: bool = False,
    *, apply_text_markers: bool = True,
) -> str | None:
    """Reason a ``pp_codex.generate`` call produced no code, else ``None``.

    The drive loop used to treat a timeout / quota / read-only-sandbox / empty
    result identically to a real low-quality attempt: it fabricated a default
    ``revise`` verdict and surfaced the run with a misleading ``stage_outcome``,
    hiding the true cause (e.g. ``workspace read-only``). When this returns a
    reason the loop records a failed attempt and surfaces with that reason
    instead of judging or burning a Reflexion retry on a condition a retry
    cannot fix.

    Diff-aware: the soft text markers (``permission denied`` etc.) describe what
    codex narrated, and under ``--sandbox workspace-write`` codex CAN edit the
    worktree but CANNOT ``git commit`` (``.git/index.lock`` is read-only in that
    sandbox) or spawn child test runners (``spawn EPERM``). When codex honestly
    reports "commit/test blocked" AFTER writing files (``wrote_changes=True``,
    computed run-scoped by the caller), that is NOT a generate failure — the
    harness owns commit + smoke outside the sandbox (see
    ``harvest_pp_run_artifacts`` / ``_run_smoke``). So a text marker only counts
    as a failure when this run wrote NOTHING. The hard cases (timeout /
    transport error / empty output) remain failures regardless, since they mean
    no code was produced.

    ``apply_text_markers`` (Hydra#71): the soft narration markers above describe
    what an autonomous CLI generator (codex) narrated about ITS OWN sandbox
    restrictions, and were never meant to classify free-text prose written by a
    human-attended host session reporting the project's own test/build results
    ("one test timed out", "permission denied" in a fixture, etc.) — those are
    substrings of an honest summary, not a signal the generator produced no
    code. The headless drive loop (this module's own callers) always passes
    ``True`` (unchanged behaviour). The attended host-bridge path
    (``host_bridge._apply_generate``) passes ``False``: on that path a host
    result is a structured payload (``result.get(...)``), not free-form CLI
    narration, so only the hard signals below (an explicit failure-shaped
    ``gen`` dict, or truly empty output with NOTHING attributed to the run)
    still fail the stage; markers embedded in a host's prose summary never do.
    """
    if isinstance(gen, dict):
        if gen.get("timeout"):
            return f"codex generate timed out: {str(gen.get('error') or gen)[:300]}"
        if not _pp_ok(gen):
            inner_err = _pp_inner(gen).get("error") or gen.get("error")
            if inner_err:
                return f"codex generate failed: {str(inner_err)[:300]}"
            status = gen.get("status")
            if status and status not in {"done", "ok", "complete"}:
                return f"codex generate returned status={status!r}"
    if not (gen_text or "").strip():
        # Headless: always a failure (unchanged). Attended: only a failure when
        # this run also attributed no committed/dirty changes -- an engineer
        # that committed real work but wrote a terse/empty summary still did
        # its job.
        if apply_text_markers or not wrote_changes:
            return "codex generate returned no output (no code written)"
        return None
    if not apply_text_markers:
        # Attended host path: prose is a human-facing summary, not CLI
        # narration about sandbox restrictions -- never marker-classified.
        return None
    low = (gen_text or "").lower()
    for marker in _GEN_FAIL_MARKERS:
        if marker in low:
            # Suppress when THIS run actually wrote code: the marker is about the
            # commit/test/browser steps the harness now performs itself.
            if wrote_changes:
                _log.info(
                    "codex narrated %r but the run wrote changes — treating "
                    "generate as success (harness owns commit/smoke)", marker,
                )
                return None
            # Tag quota/rate-limit distinctly (an account/credits condition, not a
            # code or sandbox problem) so the surfaced reason + traces can be
            # triaged apart from read-only/approval blocks. Quota is ACTIVE/recurring.
            if marker in ("usage limit", "rate limit", "quota"):
                _log.warning("codex quota exhausted during generate (marker=%r)", marker)
                return f"codex quota exhausted ({marker}): {gen_text.strip()[:200]}"
            return f"codex generate blocked ({marker}): {gen_text.strip()[:300]}"
    return None


# Independent smoke: codex RUNS the project's build/test command and reports its
# real exit code. This is an execution, not self-attestation about the diff --
# which is what PP-VG-5's anti-gaming gate requires before a code stage may
# finalize 'complete'. Any failure to obtain a clear pass degrades to 'skipped'
# (run stays honestly surfaced), never a forged 'pass'.
_SMOKE_PROMPT = (
    "Run this project's smoke check from the working directory. Detect and run "
    "the standard build/test command (e.g. `pytest -q`, `npm test` or `npm run "
    "build`, `node --check <entry>`, `go build ./...`). Do NOT modify any files. "
    "Report the REAL result from the command's exit code. Output ONLY a single "
    "JSON object as the LAST line: "
    '{"status":"pass"|"fail"|"skipped","reason":"<command + exit code>"}. '
    'Use "skipped" only if the project has no runnable smoke/test/build command.'
)


# Hydra#71 follow-up, cross-vendor re-review (gpt-5.6-terra): a bounded-region
# heuristic ("marker somewhere in the first N lines") is still not evidence
# that the smoke RUNNER ITSELF failed to launch -- a test suite that
# fast-fails on its very first assertion, and whose assertion text happens to
# mention "spawn" or "ENOENT", sits in that same early region and would still
# be wrongly excused as infra_error. Line POSITION never proves origin.
#
# Replaced with a shared matcher of IDENTIFIABLE LAUNCHER/STRUCTURED-ERROR
# patterns -- output shapes that only a failed LAUNCH produces, never a
# passing-runner's own test output, anchored to the start of a transcript
# line (`re.MULTILINE`) so incidental substrings inside a longer diagnostic
# line never match:
#
#   - Windows cmd.exe:  `'<x>' is not recognized as an internal or external
#     command` -- cmd's own message when the shell could not resolve the
#     command at all (bare `npm`/`npx`/etc. not on PATH).
#   - POSIX shell, SHELL-PREFIXED ONLY (cross-vendor re-review, gpt-5.6-terra:
#     the earlier bare `\S.*: (?:command not found|not found)$` alternative
#     matched ANY unindented line ending that way -- e.g. a test's own
#     `route /api/foo: not found` or `fixture data.json: not found` assertion
#     output -- reclassifying a genuine test failure as infra. Replaced with
#     patterns anchored to an actual shell's own diagnostic prefix, which
#     ordinary test output never happens to start a line with):
#       * dash:  `sh: <n>: <cmd>: not found` (dash prints the offending
#         word's 1-based position, no `line` keyword).
#       * any absolute/relative path to sh/bash/dash/zsh/ksh: `<path to
#         shell>: [line <n>: ]<cmd>: (command not found|not found)`, e.g.
#         `/bin/sh: <cmd>: not found`, `./bash: <cmd>: command not found`.
#       * bash: `bash: <cmd>: command not found` and
#         `bash: line <n>: <cmd>: command not found`.
#       * zsh's own command-first form: `zsh: command not found: <cmd>`, and
#         non-interactive zsh's no-space, line-numbered variant of that same
#         form: `zsh:<n>: command not found: <cmd>` / `/bin/zsh:<n>: ...`
#         (cross-vendor re-review, gpt-5.6-terra: zsh scripts print
#         `zsh:1: command not found: x`, not `zsh: 1: ...` -- the colon
#         immediately precedes the line number, no space, unlike bash/sh's
#         `[line ]<n>: ` form above).
#     Deliberately NOT matched (documented, not reopened):
#       * ksh/mksh's bracketed job-number form `ksh[3]: <cmd>: not found` /
#         `/bin/ksh[3]: ...` -- a different, bracket-delimited shape from the
#         colon-prefixed forms above; adding a third shape here would widen
#         the anchor surface for marginal benefit (ksh's plain
#         `ksh: <cmd>: not found`, no brackets, IS already covered by the
#         shared shell-prefixed alternative).
#       * a shell SCRIPT's filename, e.g. `script.sh: line 3: x: command not
#         found` -- `script.sh` is a script path, not one of the literal
#         shell names `sh|bash|dash|zsh|ksh`, so it never matches; this is
#         intentional, since a project's own `script.sh` could legitimately
#         emit lines shaped like that as part of ordinary (non-launcher)
#         output and must not be reclassified as an infra_error.
#     (PowerShell's `is not recognized as the name of a cmdlet...` is
#     intentionally NOT included: `_detect_smoke_command_and_cwd`'s commands
#     are only ever launched via `run_text`/`popen_detached` with
#     `shell=False`, or `shell=True` for npm/npx/yarn/pnpm on Windows, which
#     invokes `cmd.exe` (COMSPEC) -- never `powershell.exe`/`pwsh.exe` -- so
#     that diagnostic can never appear in a smoke transcript.)
#   - Node `child_process`: `Error: spawn [<x> ]ENOENT|EACCES|EPERM` -- node's
#     own launch-error form (`Error: spawn`, optionally the executable name,
#     then an errno code); this is what a FAILED `child_process.spawn`
#     itself prints (node omits the executable name for some syscall-level
#     failures, e.g. a bare `Error: spawn EPERM`), never ordinary test
#     output that merely mentions the word "spawn".
#   - npm: `npm ERR! code ENOENT|EPERM|EACCES` -- npm's own structured error
#     line when ITS OWN spawn of a script failed.
#   - Python: `<path-to-python>: No module named <x>` (the interpreter's own
#     one-line startup failure for `python -m <missing>`), OR a transcript
#     whose LAST non-empty line is `ModuleNotFoundError: ...` AND the
#     transcript contains no test-runner summary line anywhere (pytest's
#     `==== ... ====` trailer, a `\d+ (?:passed|failed|error)` count line, or
#     a `FAILED <nodeid>` line) -- i.e. the interpreter's own unhandled,
#     terminating traceback because it never even reached a test runner,
#     not a test that legitimately raises/reports `ModuleNotFoundError`
#     as part of a suite that DID run (which always leaves a summary line).
#
# Bare words ("spawn", "ENOENT", "EPERM", "esbuild", "segfault", "No module
# named" appearing anywhere in ordinary test output/diagnostics) no longer
# qualify on their own -- see `_smoke_infra_marker_hit`'s docstring.
_INFRA_LAUNCHER_LINE_RE = re.compile(
    r"^(?:"
    r"'[^']+' is not recognized as an internal or external command"
    r"|(?:\S*/)?(?:sh|bash|dash|zsh|ksh)(?:\.exe)?: (?:(?:line )?\d+: )?\S+: "
    r"(?:command not found|not found)\s*$"
    r"|(?:\S*/)?zsh(?:\.exe)?(?::\d+)?: command not found: \S+\s*$"
    r"|Error: spawn (?:\S+ )?(?:ENOENT|EACCES|EPERM)"
    r"|npm ERR! code (?:ENOENT|EPERM|EACCES)"
    r"|\S*python\S*: No module named"
    r")",
    re.MULTILINE | re.IGNORECASE,
)

# A test-runner summary line -- its presence anywhere in the transcript means
# the runner itself DID start and run, so a terminating `ModuleNotFoundError`
# traceback is a genuine test/import failure inside a completed run, not
# evidence the runner failed to launch. Covers pytest's `==== ... ====`
# trailer, its `N passed/failed/error(s)` count line, and a `FAILED <id>`
# line (pytest, and the shape most other runners also emit).
_TEST_RUNNER_SUMMARY_RE = re.compile(
    r"^={3,}.*={3,}\s*$|^\d+ (?:passed|failed|error)|^FAILED ",
    re.MULTILINE | re.IGNORECASE,
)


def _smoke_infra_marker_hit(combined: str) -> bool:
    """``True`` when the smoke transcript carries evidence that the RUNNER
    ITSELF failed to launch/run -- one of the identifiable launcher/
    structured-error patterns in `_INFRA_LAUNCHER_LINE_RE`, or a terminating
    `ModuleNotFoundError` traceback with no test-runner summary anywhere in
    the transcript (see the module-level note above for why line position
    alone is never used as the signal)."""
    text = combined or ""
    if _INFRA_LAUNCHER_LINE_RE.search(text):
        return True
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return False
    if lines[-1].strip().startswith("ModuleNotFoundError"):
        return not _TEST_RUNNER_SUMMARY_RE.search(text)
    return False


def _parse_smoke_verdict(text: str) -> tuple[str, str]:
    """Extract the last ``{"status": ...}`` JSON object from smoke output.

    Conservative: anything not explicitly ``pass`` / ``fail`` / ``infra_error``
    degrades to ``skipped`` so an unparseable smoke can never forge a pass.
    """
    import json as _json
    import re as _re
    for blob in reversed(_re.findall(r'\{[^{}]*"status"[^{}]*\}', text or "")):
        try:
            obj = _json.loads(blob)
        except Exception:  # noqa: BLE001
            continue
        st = str(obj.get("status") or "").strip().lower()
        if st in {"pass", "fail", "infra_error", "skipped"}:
            return st, str(obj.get("reason") or "")[:300]
    return "skipped", "no parseable smoke verdict"


def _git_can_discover(start: Path) -> bool:
    """Filesystem-only precheck: could ``git`` find a repository from *start*?

    ``False`` only when no directory git would look at (up to
    ``GIT_CEILING_DIRECTORIES``) holds a ``.git`` entry or is a bare repo, so
    smoke-command detection spawns no subprocess for a non-git directory.
    """
    if os.environ.get("GIT_DIR"):
        return True
    ceilings = {
        os.path.normcase(os.path.realpath(entry))
        for entry in (os.environ.get("GIT_CEILING_DIRECTORIES") or "").split(os.pathsep)
        if entry
    }
    current = Path(os.path.realpath(start))
    while True:
        if (current / ".git").exists() or (
                (current / "HEAD").is_file() and (current / "objects").is_dir()):
            return True
        parent = current.parent
        if parent == current or os.path.normcase(str(parent)) in ceilings:
            return False
        current = parent


def _resolve_worktree_main_root(project_path: Path) -> "Path | None":
    """Return the main repo root when *project_path* is a git linked worktree.

    Runs ``git -C <project_path> rev-parse --git-common-dir`` (same probe as
    ``repo_registry._get_base``). Returns ``None`` when:
      - git is not available or times out (5 s)
      - the path is not inside a git repository
      - the path IS the main checkout (not a linked worktree)

    Fail-soft: any exception → ``None``. Callers treat None as "not a worktree".
    """
    try:
        if not _git_can_discover(project_path):
            return None
        proc = run_text(
            ["git", "-C", str(project_path), "rev-parse", "--git-common-dir"],
            capture_output=True,
            timeout=5,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        raw = proc.stdout.strip()
        raw_path = Path(raw)
        # --git-common-dir may return a relative or absolute path; resolve
        # relative paths against project_path (same as repo_registry).
        common_dir = (
            raw_path.resolve()
            if raw_path.is_absolute()
            else (project_path / raw_path).resolve()
        )
        # For a normal checkout common_dir == project_path/.git (a directory).
        # For a linked worktree the .git entry is a FILE so its resolved path
        # differs from common_dir (which points at the MAIN repo's .git dir).
        expected_git = (project_path / ".git").resolve()
        if common_dir != expected_git:
            # common_dir is e.g. C:\Hydra\.git — its parent is the main root.
            return common_dir.parent
        return None  # not a linked worktree
    except Exception:  # noqa: BLE001 — git not found / timeout → fail-soft
        return None


_SMOKE_NESTED_IGNORE_DIRS = frozenset({
    "node_modules", ".git", ".harness", ".hg", ".svn", "dist", "build",
    "__pycache__", ".venv", "venv", ".tox", ".pytest_cache", "coverage",
    ".next", ".turbo", "target", "out",
})


def _find_nested_package_root(root: Path) -> Path | None:
    """Locate a SINGLE immediate-subdirectory package root when the repo root
    itself has no runnable ``package.json``.

    W2 (nested package roots): pair-programmer's package root is ``daemon/``,
    not the repo root, so ``_detect_smoke_command`` used to return ``None`` for
    every pp stage and a passing candidate surfaced as "no runnable build/test
    command detected". Detects EXACTLY ONE immediate subdirectory that either:

    - has a ``package.json`` with a runnable ``test`` or ``build`` script, or
    - is named in a root ``package.json`` ``workspaces`` list or a
      ``pnpm-workspace.yaml`` (a non-glob, non-nested entry only).

    Returns ``None`` (skip, as before) when zero or more than one subdirectory
    qualifies — an ambiguous repo shape must never guess and run the wrong
    command; that would be worse than the honest ``skipped`` it replaces.
    """
    import json as _json

    workspace_dirs: set[str] = set()
    root_pkg = root / "package.json"
    if root_pkg.is_file():
        try:
            root_data = _json.loads(root_pkg.read_text(encoding="utf-8")) or {}
        except Exception:  # noqa: BLE001
            root_data = {}
        ws = root_data.get("workspaces")
        if isinstance(ws, dict):
            ws = ws.get("packages")
        if isinstance(ws, list):
            for pat in ws:
                if isinstance(pat, str) and "*" not in pat and "/" not in pat.strip("/"):
                    workspace_dirs.add(pat.strip("/"))
    pnpm_ws = root / "pnpm-workspace.yaml"
    if pnpm_ws.is_file():
        try:
            for line in pnpm_ws.read_text(encoding="utf-8").splitlines():
                entry = line.strip().lstrip("-").strip().strip("'\"")
                if entry and "*" not in entry and "/" not in entry:
                    workspace_dirs.add(entry)
        except Exception:  # noqa: BLE001
            pass

    try:
        subdirs = [d for d in root.iterdir()
                  if d.is_dir() and not d.name.startswith(".")
                  and d.name not in _SMOKE_NESTED_IGNORE_DIRS]
    except OSError:
        return None

    candidates: list[Path] = []
    for d in subdirs:
        pkg = d / "package.json"
        if not pkg.is_file():
            continue
        qualifies = d.name in workspace_dirs
        if not qualifies:
            try:
                scripts = (_json.loads(pkg.read_text(encoding="utf-8")) or {}).get("scripts", {})
            except Exception:  # noqa: BLE001
                scripts = {}
            qualifies = isinstance(scripts, dict) and bool(
                scripts.get("test") or scripts.get("build"))
        if qualifies:
            candidates.append(d)

    return candidates[0] if len(candidates) == 1 else None


def _node_smoke_cmd_for(root: Path) -> list[str] | None:
    """Return the npm test/build argv for ``root`` if its ``package.json``
    declares one, else ``None``. Shared by the top-level and nested-root
    detection paths so both apply the same test-over-build preference."""
    import json as _json
    pkg = root / "package.json"
    if not pkg.is_file():
        return None
    try:
        scripts = (_json.loads(pkg.read_text(encoding="utf-8")) or {}).get("scripts", {})
    except Exception:  # noqa: BLE001
        scripts = {}
    if not isinstance(scripts, dict):
        return None
    if scripts.get("test"):
        return ["npm", "test", "--silent"]
    if scripts.get("build"):
        return ["npm", "run", "build", "--silent"]
    return None


def _detect_smoke_command(project_path: str) -> list[str] | None:
    """Detect the project's build/test command, or ``None`` if there isn't one.

    Thin wrapper over ``_detect_smoke_command_and_cwd`` kept for the existing
    call sites that only need the argv (not the directory to run it in).
    """
    return _detect_smoke_command_and_cwd(project_path)[0]


def _detect_smoke_command_and_cwd(project_path: str) -> tuple[list[str] | None, str]:
    """Detect the project's build/test command AND the directory to run it in.

    Heuristic, ordered by specificity. Returns argv (no shell). Node projects
    prefer a declared ``test`` script, else ``build``; Python projects prefer
    pytest. Keep this conservative — an undetected project degrades to
    ``skipped`` (an honest non-pass), never a forged pass.

    Operator-authored override: ``<project_path>/.harness/smoke_cmd.json`` is
    checked FIRST. When it exists and parses to ``{"cmd": [non-empty list of
    strings]}``, that list is returned directly (cwd == project_path — an
    operator-authored override is trusted to already know its own directory).
    Operator-accepted tradeoff: PP-VG-5 still gets a real execution — the
    operator is responsible for ensuring the command actually runs tests.
    Malformed or unreadable → logs a warning and falls through to heuristic
    auto-detection.
    """
    import json as _json
    root = Path(project_path)
    # Operator-authored smoke command override (PP-VG-5 operator-accepted tradeoff).
    _override = root / ".harness" / "smoke_cmd.json"
    if _override.is_file():
        try:
            _data = _json.loads(_override.read_text(encoding="utf-8"))
            if (isinstance(_data, dict)
                    and isinstance(_data.get("cmd"), list)
                    and _data["cmd"]
                    and all(isinstance(x, str) for x in _data["cmd"])):
                return _data["cmd"], str(root)
            _log.warning(
                "_detect_smoke_command: %s malformed "
                '(expected {"cmd": [non-empty list of strings]}); falling through',
                _override,
            )
        except Exception:  # noqa: BLE001
            _log.warning(
                "_detect_smoke_command: could not parse %s; falling through to auto-detection",
                _override,
            )

    # RA-11: when the local override is absent and project_path is a git linked
    # worktree, also look for the override at the main repo root.  Attended
    # finalise runs in a worktree where .harness/ is gitignored, so the
    # project-local path never contains smoke_cmd.json even when one exists in
    # the main checkout.  Worktree-local file wins when present (the block above
    # already returned in that case).
    if not _override.is_file():
        _main_root = _resolve_worktree_main_root(root)
        if _main_root is not None and _main_root != root:
            _wt_override = _main_root / ".harness" / "smoke_cmd.json"
            if _wt_override.is_file():
                try:
                    _wt_data = _json.loads(_wt_override.read_text(encoding="utf-8"))
                    if (isinstance(_wt_data, dict)
                            and isinstance(_wt_data.get("cmd"), list)
                            and _wt_data["cmd"]
                            and all(isinstance(x, str) for x in _wt_data["cmd"])):
                        return _wt_data["cmd"], str(root)
                    _log.warning(
                        "_detect_smoke_command: worktree main-root override %s malformed; "
                        "falling through to auto-detection",
                        _wt_override,
                    )
                except Exception:  # noqa: BLE001
                    _log.warning(
                        "_detect_smoke_command: could not parse worktree main-root "
                        "override %s; falling through to auto-detection",
                        _wt_override,
                    )

    _node_cmd = _node_smoke_cmd_for(root)
    if _node_cmd:
        return _node_cmd, str(root)
    if (root / "pyproject.toml").is_file() or (root / "pytest.ini").is_file() \
            or (root / "tox.ini").is_file() or (root / "setup.cfg").is_file() \
            or (root / "tests").is_dir():
        # F3: resolve pytest via the running interpreter. A bare `pytest` is
        # frequently NOT on PATH (esp. on Windows) → subprocess raises
        # FileNotFoundError at LAUNCH (before pytest starts), which the old code
        # laundered into "skipped". `sys.executable -m pytest` is always runnable.
        import sys as _sys
        return [_sys.executable, "-m", "pytest", "-q"], str(root)
    if (root / "go.mod").is_file():
        return ["go", "build", "./..."], str(root)
    if (root / "Cargo.toml").is_file():
        return ["cargo", "build"], str(root)
    # W2: nested package root (e.g. pair-programmer's daemon/) — only when the
    # repo root itself had no runnable command above, and only when exactly
    # ONE candidate subdirectory qualifies (see _find_nested_package_root).
    _nested = _find_nested_package_root(root)
    if _nested is not None:
        _nested_cmd = _node_smoke_cmd_for(_nested)
        if _nested_cmd:
            return _nested_cmd, str(_nested)
    return None, str(root)


def _write_smoke_log(
    project_path: str, stage_id: str, content: str, *,
    evidence_dir: "str | Path | None" = None,
) -> str | None:
    """Persist full smoke output to ``<smoke_dir>/<stage_id>-<ts>.log``.

    MU6b: gives post-mortem access to the full runner transcript so failing
    test ids and stack traces are not discarded after a smoke failure.

    Hydra#71 follow-up (cross-vendor judge finding): by default (no
    ``evidence_dir``) this still writes under
    ``<project_path>/.harness/smoke/`` — the synchronous headless
    drive-loop path (``_run_smoke``) keeps that behaviour unchanged, per the
    task contract. The ASYNC attended smoke job
    (``smoke_job._run_smoke_tracked``) passes ``evidence_dir`` explicitly —
    a directory next to the attended cursor file, OUTSIDE the candidate
    worktree — because ``project_path`` there IS the worktree: on a
    discarded merge (a lost/losing candidate, an infra-failed smoke) the
    whole worktree is deleted, taking a log written under it down with it,
    exactly when the transcript is most needed for post-mortem. Evidence
    written under ``evidence_dir`` survives that deletion.

    Returns the absolute path string on success; None on any write error
    (fail-soft — callers always have a short-form fallback reason ready).
    """
    import time as _t
    try:
        smoke_dir = (
            Path(evidence_dir) / "smoke" if evidence_dir is not None
            else Path(project_path) / ".harness" / "smoke"
        )
        smoke_dir.mkdir(parents=True, exist_ok=True)
        ts = int(_t.time())
        log_file = smoke_dir / f"{stage_id}-{ts}.log"
        log_file.write_text(content, encoding="utf-8", errors="replace")
        return str(log_file)
    except Exception:  # noqa: BLE001
        return None


def _smoke_timeout_s() -> int:
    """Return the smoke timeout in seconds from ``HYDRA_SMOKE_TIMEOUT_S`` (default 2400).

    Default raised from 600 → 2400 to align with the attend-submit timeout
    (HYDRA_SUBMIT_TIMEOUT_S, default 2700).  A 40-min test suite now fits within
    the ceiling without requiring an env override.

    Fail-soft: any non-integer or missing value returns 2400.
    """
    raw = os.environ.get("HYDRA_SMOKE_TIMEOUT_S")
    try:
        v = int(raw) if raw else 2400
    except (TypeError, ValueError):
        v = 2400
    return v if v > 0 else 2400


def _run_smoke(
    dispatcher: "Dispatcher", *, project_path: str, stage_id: str
) -> tuple[str, str]:
    """Run an independent smoke OUTSIDE the codex sandbox; return ``(status, reason)``.

    PP-VG-5 (anti-gaming) requires a real execution before a code stage may
    finalize ``complete``. This used to run the build/test command *through*
    ``pp_codex.generate`` under ``--sandbox workspace-write`` — but that sandbox
    forbids spawning child processes (e.g. vitest/esbuild → ``spawn EPERM``), so
    the smoke could never produce a real ``pass`` on a target repo and always
    degraded to ``skipped``. We now detect and run the command directly on the
    host. Exit code is authoritative: 0 → ``pass``, non-zero → ``fail``. No
    runnable command → ``skipped`` (an honest non-pass, never a forged pass).

    GAP-g: on Windows, npm/npx are cmd-shell scripts that require shell=True
    (bare subprocess exec fails with ENOENT). Detected automatically.

    The ``dispatcher`` parameter is retained for call-site stability and possible
    future use; the host-side runner does not need it.
    """
    # W2: cmd may come from a NESTED package root (e.g. pair-programmer's
    # daemon/) — smoke_cwd is where the command must actually run, which is
    # project_path for every pre-existing detection path and only diverges
    # for the new nested-root case.
    cmd, smoke_cwd = _detect_smoke_command_and_cwd(project_path)
    if not cmd:
        # Genuinely no command — an honest non-pass that is NOT an infra failure.
        return "skipped", "no runnable build/test command detected"
    # GAP-g: npm/npx are cmd-shell scripts on Windows; run with shell=True.
    _use_shell = os.name == "nt" and cmd[0].lower() in ("npm", "npx", "yarn", "pnpm")
    _timeout = _smoke_timeout_s()
    try:
        res = run_text(
            cmd if not _use_shell else " ".join(cmd),
            cwd=smoke_cwd, capture_output=True,
            check=False, timeout=_timeout, shell=_use_shell,
        )
    except subprocess.TimeoutExpired as exc:
        # F10: a timeout is an INFRA failure, NOT "skipped" (which reads as
        # "nothing to run") and NOT "pass". Distinct class so PP-VG-5 never
        # finalizes complete on it, and triage can tell it apart from no-command.
        # MU6b: capture whatever partial output was buffered before the timeout.
        def _dec_exc(v: bytes | str | None) -> str:
            if v is None:
                return ""
            return v.decode("utf-8", errors="replace") if isinstance(v, bytes) else v
        _timeout_combined = f"{_dec_exc(exc.stderr)}\n{_dec_exc(exc.stdout)}"
        _art = _write_smoke_log(project_path, stage_id, _timeout_combined)
        _log_suffix = f" :: full_log={_art}" if _art else ""
        return (
            "infra_error",
            f"smoke timed out after {_timeout}s: {' '.join(cmd)}{_log_suffix}"[:2000],
        )
    except Exception as e:  # noqa: BLE001 — launch failure (ENOENT/EPERM) is infra
        return "infra_error", f"smoke could not launch ({' '.join(cmd)}): {e!r}"[:300]
    label = " ".join(cmd)
    combined = f"{res.stderr or ''}\n{res.stdout or ''}"
    # F10: a runner that STARTED then exited non-zero for an INFRA reason
    # (host EPERM/ENOENT, esbuild crash, segfault, spawn failure, missing
    # toolchain) is mislabeled `fail` — pattern-match those markers → infra_error.
    # Hydra#70 follow-up: an EXTERNAL interruption (Ctrl-C propagation, a
    # session logoff mid-run) is classified the SAME way — retryable
    # infra_error, never `fail` — via the shared, code-based classifier
    # (`is_infra_interrupt_returncode`), independent of transcript text.
    # Hydra#71 follow-up: the text-marker check now only matches
    # identifiable launcher/structured-error patterns (`_smoke_infra_marker_hit`),
    # never a full-transcript substring search — see that helper's docstring.
    _interrupted = is_infra_interrupt_returncode(res.returncode)
    if res.returncode != 0 and (_interrupted or _smoke_infra_marker_hit(combined)):
        # MU6b: persist full log so infra crashes are recoverable post-mortem.
        artifact = _write_smoke_log(project_path, stage_id, combined)
        tail = combined.strip().splitlines()[-1:] or [""]
        _kind = "external interruption" if _interrupted else "infra"
        reason = f"`{label}` exit={res.returncode} ({_kind}) :: {tail[0]}"
        if artifact:
            reason += f" :: full_log={artifact}"
        return "infra_error", reason[:2000]
    status = "pass" if res.returncode == 0 else "fail"
    tail = (res.stderr or res.stdout or "").strip().splitlines()[-1:] or [""]
    if status == "fail":
        # MU6b: persist full log and embed pytest FAILED lines in reason so
        # failing test ids are not discarded after a smoke failure.
        artifact = _write_smoke_log(project_path, stage_id, combined)
        failed_lines = [
            ln for ln in combined.splitlines() if ln.startswith("FAILED ")
        ][:20]
        reason = f"`{label}` exit={res.returncode} :: {tail[0]}"
        if failed_lines:
            reason += f" :: failed=[{'; '.join(failed_lines)}]"
        if artifact:
            reason += f" :: full_log={artifact}"
        return status, reason[:2000]
    return status, f"`{label}` exit={res.returncode} :: {tail[0]}"[:300]


def _build_engineer_prompt(request_text: str, project_path: str) -> str:
    """Prompt contract for headless code generation.

    Replaces what the typed Claude `engineer` agent supplies on the skill path:
    stage intent, the working directory, repo-convention awareness, and a
    request for a change summary + smoke evidence.
    """
    return (
        "You are the engineering implementation agent for a Hydra-dispatched task. "
        f"The working directory is the target repo ({project_path}). Implement the "
        "request by editing files DIRECTLY in this directory, following existing "
        "conventions (read AGENTS.md / CLAUDE.md first). Keep the change minimal and "
        "focused. After implementing, summarize the files you changed and any "
        "tests / smoke checks you ran and their result.\n\n"
        f"REQUEST:\n{request_text}"
    )


def _augment_with_critique(base_prompt: str, critique_md: str) -> str:
    """Reflexion ×1: fold the prior critique back into the retry prompt."""
    return (
        f"{base_prompt}\n\n"
        "A prior attempt was judged and needs revision. Address this critique "
        "specifically, then re-summarize your changes:\n"
        f"<critique>\n{critique_md[:3000]}\n</critique>"
    )


def coerce_untrusted_cost(raw: Any) -> tuple[float, str]:
    """Coerce an UNTRUSTED cost value (from a vendor CLI, an MCP response, a
    host-driven subagent result, or any other externally-reported figure
    that ends up compared against a budget) to a finite float.

    Renamed from `coerce_vendor_cost` (cross-vendor judge finding, follow-up
    round, framing correction): this is no longer only a "vendor parsing"
    helper -- it is also the cast-site guard for `host_bridge._priced_cost`
    (the ATTENDED path's host-result cost) and `cli.py`'s
    `_cmd_attended_submit` (the same host result, re-validated at the
    coercion point rather than only at the earlier whole-payload scan). A
    name scoped to one of its four call sites would mislead the next reader
    into adding a fifth cast site with a fresh, unguarded `float(...)`.

    Every cost entry point in this module (Claude CLI stdout, a
    pp_codex/pp_harness MCP response, a host-driven subagent result, a
    SquadResult artifact `supervisor._extract_squad_cost` reads) routes
    through this ONE helper, so the next source added inherits the guard
    instead of repeating the omission.

    Cross-vendor judge finding (this round, HIGH): coerce FIRST, THEN check
    finiteness on the COERCED value -- checking `is_non_finite_float` on the
    RAW value before casting (the previous shape of this fix) missed a
    hostile JSON STRING like `"NaN"`/`"Infinity"`: `is_non_finite_float`
    only recognizes an actual `float` instance, so a string sails past that
    check, and `float("NaN")` / `float("Infinity")` still happily convert it
    to a real non-finite number afterward. Validating the value that is
    ACTUALLY CHARGED (post-coercion) closes that gap for every input shape
    (a real float, a string, `None`, or garbage) in one place.

    Framing correction (cross-vendor judge finding, follow-up round): a
    STRING like `"NaN"` sitting in PERSISTED state (a checkpoint, a JSONL
    row) is valid RFC 8259 JSON and is NOT itself a defect -- it round-trips
    cleanly and `find_non_finite_field` correctly leaves it alone (widening
    that walker to also hunt strings would produce false refusals on
    ordinary text fields). The defect this helper closes is narrower and
    specific: an untrusted string that BECOMES a non-finite float at a
    `float()` CAST that feeds money or a gate decision. This helper belongs
    at every such cast site, not at the choke point that merely persists
    the (still-valid-JSON) string.

    Returns ``(cost_usd, cost_source)``: ``cost_source`` is ``"measured"``
    for a real finite number, ``"unmeasured"`` for anything missing,
    unparseable, or non-finite after coercion -- a rejected report is never
    silently indistinguishable from a genuine free call.
    """
    value, ok = _coerce_finite_float(raw)
    return value, ("measured" if ok else "unmeasured")


def _coerce_finite_float(raw: Any) -> tuple[float, bool]:
    """Shared coercion primitive behind `coerce_untrusted_cost` and
    `coerce_untrusted_count`: coerce FIRST, then check finiteness on the
    COERCED value. Returns ``(value, ok)`` -- ``ok`` is ``False`` for
    anything missing, unparseable, or non-finite after coercion (value is
    then ``0.0``), so a caller that needs to REJECT a submission (rather
    than clamp/relabel it) can do so without borrowing `coerce_untrusted_cost`'s
    cost-specific ``"measured"``/``"unmeasured"`` labeling for a field that
    isn't a dollar amount (e.g. `cli.py`'s `_cmd_attended_submit` preflight
    validates `tokens_in`/`tokens_out` -- a COUNT, not a cost -- through
    this primitive directly, cross-vendor judge finding, follow-up round,
    HIGH: using the cost-labeled wrapper there was the wrong helper for the
    field type)."""
    if raw is None:
        return 0.0, False
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        return 0.0, False
    if is_non_finite_float(value):
        return 0.0, False
    return value, True


def coerce_untrusted_count(raw: Any) -> int:
    """Coerce an UNTRUSTED vendor-reported token count to a non-negative
    int, clamping anything unparseable, non-finite (including a
    NaN/Infinity STRING -- see `coerce_untrusted_cost`'s coerce-then-check
    rationale), OR NEGATIVE to 0 rather than raising or passing the
    negative value through. Tokens are informational counters in most
    callers, but `host_bridge._priced_cost` feeds them into
    `pricing.price_call`'s multiplication -- cross-vendor judge finding
    (follow-up round, HIGH): this docstring already PROMISED a
    non-negative clamp but the implementation never enforced it, so a
    vendor reporting a negative token count could REDUCE a stage's priced
    cost below what the actually-measured portion alone would charge. A
    hostile value must never be able to discard an otherwise-successful
    result via an unrelated exception handler, nor lower a charge by going
    negative."""
    value, ok = _coerce_finite_float(raw)
    if not ok:
        return 0
    try:
        n = int(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return n if n >= 0 else 0


# Precedence for `resolve_reported_cost`'s upstream/coerced combination:
# STRICTLY increasing confidence. An upstream verdict may only move the
# final answer DOWN this scale (weaken it), never up -- see that
# function's docstring for why an upgrade path is a spoofable hole, not a
# convenience. Expressed as an explicit rank table (not a chain of `if`s)
# so a future fourth source only needs an entry here; the `min()`-by-rank
# combinator in `resolve_reported_cost` cannot silently regain an upgrade
# path for it the way an ad hoc conditional could.
_COST_SOURCE_RANK: dict[str, int] = {"unmeasured": 0, "estimated": 1, "measured": 2}


def resolve_reported_cost(result: dict[str, Any]) -> tuple[float, str]:
    """Resolve a vendor call's ``(cost_usd, cost_source)``: coerce the raw
    value FIRST, then combine with any upstream verdict by taking the
    WEAKER (less confident) of the two -- an upstream verdict may only
    DOWNGRADE the coercion's own answer, never upgrade it.

    Cross-vendor judge finding (follow-up round, HIGH -- the fix from the
    previous round turning on itself): that version trusted ANY recognized
    upstream ``cost_source`` outright, coercing the raw value only for its
    numeric VALUE. That let a vendor pair a REJECTED value with
    ``cost_source: "measured"`` (``{"cost_usd": "NaN", "cost_source":
    "measured"}`` -> ``(0.0, "measured")``) and suppress the unmeasured
    audit record entirely -- the ORIGINAL defect this whole thread closes,
    reintroduced BY the fix meant to protect the legitimate downgrade case.
    This is not hypothetical: `resolve_reported_cost` is applied to more
    than Hydra's own parser output -- `_drive_generate` forwards the raw
    inner dict from a host-driven `dispatcher.run_host_agent` subagent
    unchanged, and the critique accrual processes vendor-controlled
    pp_agy/pp_codex/Claude critique dicts directly. ``cost_source`` on any
    of those is therefore UNTRUSTED input from the party the provenance
    chain exists to hold accountable, and can only ever WEAKEN the
    verdict this function reaches on its own -- never strengthen it.

    The three cases this precedence produces:
      - Coercion REJECTS the value (absent, non-finite, unparseable):
        the result is `"unmeasured"` regardless of what upstream claims --
        upstream cannot promote a rejected value to measured.
      - Coercion ACCEPTS the value and upstream claims something WEAKER
        (`"unmeasured"`/`"estimated"`): the upstream, weaker answer wins --
        this is the legitimate downgrade the previous round fixed, where
        `_parse_claude_cli_result` knows a coercion-acceptable `0.0` was
        actually a fabricated placeholder for a rejected/absent report.
      - Coercion accepts and upstream claims `"measured"` (or claims
        nothing recognized at all): the result is `"measured"` -- the
        over-correction control this round's tests pin.

    `coerce_untrusted_cost` itself only ever returns `"measured"` (a real
    finite value) or `"unmeasured"` (value forced to `0.0`) -- it never
    produces `"estimated"` on its own, so the REJECTED-value case above is
    exactly "coerced source is the WEAKEST rank" and needs no special
    casing; the shared `_COST_SOURCE_RANK` table and a single `min()` over
    it handle every combination, including a rejected value paired with
    ANY upstream claim, uniformly.

    When ``result`` carries no recognized ``cost_source`` at all (the
    codex/agy MCP critique response shape, the host-driven engineer
    subagent shape when it happens not to set one) this reduces to plain
    fresh coercion, unchanged from before this function existed.

    Tokens have NO analogous upstream provenance to lose: no parser in
    this codebase ever emits a `tokens_in_source`/`tokens_out_source`
    verdict (tokens are plain informational counters, clamped by
    `coerce_untrusted_count` directly from the raw field at every site,
    with no "was this measured" concept ever attached to them upstream) --
    so there is nothing here for tokens to re-derive over, and
    `coerce_untrusted_count(result.get("tokens_in"))` remains correct
    as-is at every accrual site.
    """
    coerced_value, coerced_source = coerce_untrusted_cost(result.get("cost_usd"))
    upstream_source = result.get("cost_source")
    # `upstream_source not in _COST_SOURCE_RANK` below is a dict-key
    # membership test, which HASHES `upstream_source` -- an unhashable
    # vendor-supplied value (a dict or list, e.g. a vendor sending a JSON
    # object for `cost_source`) would raise TypeError before the fallback
    # ever runs, turning a would-be degrade-to-coerced case into a crashed
    # drive loop. Require `str` explicitly first: anything not a string
    # (unhashable or not) falls back to the coerced verdict exactly like an
    # unrecognized string does, and this check alone is sufficient because
    # `bool`/`int`/`None` are already hashable and already fall back
    # correctly via the membership test.
    if not isinstance(upstream_source, str) or upstream_source not in _COST_SOURCE_RANK:
        return coerced_value, coerced_source
    final_source = min(
        (coerced_source, upstream_source),
        key=lambda s: _COST_SOURCE_RANK[s],
    )
    return coerced_value, final_source


def _parse_claude_cli_result(
    stdout: str, stderr: str, returncode: int, model: str,
) -> dict[str, Any]:
    """Parse ``claude -p --output-format json`` into the pp-generate inner shape.

    The JSON result object carries ``result`` (the final assistant text — a change
    summary; the file edits already happened as tool side-effects), plus
    ``total_cost_usd`` and ``usage.{input,output}_tokens``. Real model id + spend
    flow into the budget ledger so the 80%/100% tripwires stay live. Degrade to
    raw stdout (cost 0 — budget blind on this attempt) when the output isn't JSON.

    Cross-vendor judge finding (this round, CRITICAL): ``total_cost_usd`` /
    ``usage.{input,output}_tokens`` come from the vendor CLI's OWN stdout --
    an untrusted trust boundary, the same class of exposure
    ``strict_json.reject_non_finite`` closes for an operator-supplied
    ``--budget`` value. A NaN cost makes every later budget COMPARISON fail
    open (``x < nan`` is always ``False``, so the block/downgrade gates
    never fire); an Infinity cost disables the cap outright. Reachable in
    ordinary operation -- it is whatever the CLI happens to print, not
    something Hydra controls.

    Unlike an operator-supplied flag, this is NOT input we can simply
    refuse: the subprocess has already RUN by the time this parses its
    output (real money may already be spent, and ``text`` carries the real
    completed work -- the engineer's file edits already happened as side
    effects). Discarding the whole result over an untrustworthy cost figure
    would be strictly worse than the poisoned number itself. Instead, a
    non-finite reported cost is treated exactly like a MISSING one:
    ``cost_usd=0.0`` with ``cost_source="unmeasured"`` -- the same concept
    ``host_bridge._priced_cost`` already uses for a host that reports no
    cost at all -- so nothing downstream ever compares a NaN/Infinity to a
    budget cap, yet the call is never silently indistinguishable from a
    genuine free call (``cost_source`` tells them apart, and ``text`` notes
    the rejection for the record) or thrown away.

    ``usage.input_tokens``/``usage.output_tokens`` get the same treatment
    (clamped to 0 rather than fed to ``int()``, which would otherwise raise
    ``ValueError``/``OverflowError`` on a NaN/Infinity token count and
    discard this ENTIRE result -- including the real ``text`` -- via the
    caller's unrelated broad exception handler). Tokens are informational
    counters in this module (no downstream budget COMPARISON reads them
    directly, unlike ``cost_usd``), but a hostile value must not be able to
    destroy an otherwise-successful generation's output as a side effect of
    an unrelated field.
    """
    text = stdout or "(claude returned no output)"
    cost = 0.0
    cost_source = "unmeasured"
    tin = tout = 0
    mdl = model
    try:
        obj = json.loads(stdout)
    except (ValueError, TypeError):
        obj = None
    if isinstance(obj, dict):
        text = str(obj.get("result") or obj.get("text") or stdout
                   or "(claude returned no output)")
        raw_cost = obj.get("total_cost_usd")
        if raw_cost is None:
            raw_cost = obj.get("cost_usd")
        cost, cost_source = coerce_untrusted_cost(raw_cost)
        if cost_source == "unmeasured" and raw_cost is not None:
            # Only a REPORTED-but-rejected value (as opposed to a field that
            # was simply absent) is worth a note in the record.
            text += (
                "\n[hydra] vendor CLI reported a non-finite cost_usd "
                f"({raw_cost!r}); treated as unmeasured, not charged as $0."
            )
        usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
        tin = coerce_untrusted_count(usage.get("input_tokens"))
        tout = coerce_untrusted_count(usage.get("output_tokens"))
        mdl = str(obj.get("model") or model)
    if returncode != 0 and stderr:
        text += f"\n[claude stderr] {stderr[-800:]}"
    return {"text": text, "model": mdl, "cost_usd": cost, "cost_source": cost_source,
            "tokens_in": tin, "tokens_out": tout,
            "status": "done" if returncode == 0 else "error"}


# Default Claude ids for headless generation and the same-vendor judge. Both
# must be priced in ``pricing._BUILTIN_RATES``.
DEFAULT_CLAUDE_GEN_MODEL = "claude-opus-5-6"
DEFAULT_CLAUDE_JUDGE_MODEL = "claude-sonnet-5-6"


def _gen_timeout_s() -> int:
    """P2.1: wall-clock cap (seconds) for a single headless generation subprocess
    (nested ``claude -p`` / codex ``generate``). Default 600 (10 min) — a small
    task finishes in 1-3 min, so a wedged/slow generation now fails fast instead
    of holding the sequential best-of loop for the old 30-min ceiling (which,
    silent under ``capture_output=True``, looked exactly like a dispatch hang).
    Env: HYDRA_GEN_TIMEOUT_S."""
    raw = os.environ.get("HYDRA_GEN_TIMEOUT_S")
    try:
        v = int(raw) if raw else 600
    except (TypeError, ValueError):
        v = 600
    return v if v > 0 else 600


def _judge_timeout_ms() -> int:
    """P2.1: wall-clock cap (ms) forwarded to a codex ``critique`` subprocess so it
    self-kills and the stage records skip/failed (loop continues) instead of the
    old 30-min ceiling. Default 8 min. Env: HYDRA_JUDGE_TIMEOUT_MS (shared with
    hydra_core/judge/mcp_client.py)."""
    raw = os.environ.get("HYDRA_JUDGE_TIMEOUT_MS")
    try:
        v = int(raw) if raw else 480_000
    except (TypeError, ValueError):
        v = 480_000
    return v if v > 0 else 480_000


def _run_claude_cli(
    prompt: str, *, cwd: str, model: str | None = None, timeout_s: int | None = None,
    read_only: bool = False,
) -> dict[str, Any]:
    """Headless Claude CLI in ``cwd``. Returns the pp-generate-shaped inner dict
    ``{text, model, cost_usd, tokens_in, tokens_out, status}`` (a plain-text
    return would leave ``cost_usd=0`` and blind the budget tripwires).

    Two modes:
      - generation (``read_only=False``): ``--permission-mode acceptEdits`` so the
        engineer writes code (model from ``HYDRA_CLAUDE_MODEL``, default opus).
      - critique (``read_only=True``): all mutating tools are DISALLOWED so a
        same-vendor judge can read but NEVER edit the repo (a write-capable judge
        would contaminate the run's diff/smoke/retry).

    Inherits the env (incl. ``HYDRA_PP_STAGE_ACTIVE=1`` so the in-tree write block
    sanctions the engineer's edits).
    """
    if timeout_s is None:
        timeout_s = _gen_timeout_s()
    mdl = model or os.environ.get("HYDRA_CLAUDE_MODEL") or DEFAULT_CLAUDE_GEN_MODEL
    # PP-BV-ISO: the headless engineer's browser-validator must NEVER drive the
    # operator's live Chrome (a second CDP controller on the operator's tab
    # crashes with "Headless commands are not compatible with remote debugging").
    # Force isolated headless Playwright for any browser validation this
    # subprocess runs, and mark the engineer stage active so the in-tree write
    # block sanctions the engineer's edits.
    # Leaf child (claude -p): never inherits the operator key.
    sub_env = child_env()
    sub_env.setdefault("PP_BROWSER_ENGINE", "playwright")
    sub_env.setdefault("HYDRA_PP_STAGE_ACTIVE", "1")
    cmd = ["claude", "-p", prompt, "--model", mdl,
           "--add-dir", cwd, "--output-format", "json"]
    if read_only:
        # Judge/critique must NOT mutate the repo — block every writing tool.
        cmd += ["--disallowedTools", "Edit Write MultiEdit NotebookEdit Bash"]
    else:
        cmd += ["--permission-mode", "acceptEdits"]
    try:
        res = run_text(
            cmd, cwd=cwd, capture_output=True, timeout=timeout_s,
            env=sub_env,
        )
        return _parse_claude_cli_result(res.stdout, res.stderr, res.returncode, mdl)
    except Exception as e:  # noqa: BLE001 — never crash the loop on a CLI hiccup
        return {"text": f"[claude-cli error] {e!r}", "model": mdl,
                "cost_usd": 0.0, "cost_source": "unmeasured",
                "tokens_in": 0, "tokens_out": 0,
                "status": "error"}


def _claude_critique(artifact_text: str, rubric_md: str, cwd: str) -> dict[str, Any]:
    """Same-vendor Claude judge — critique the change, return the pp critique
    shape (``{parsed:{outcome,critique_md,score}, model, cost_usd, ...}``). Uses a
    DIFFERENT Claude model from the generator (sonnet) so it is same-vendor /
    different-model. Used by the drive loop when pp's ``gate_eligible_judges``
    selects a same-vendor tier for a Claude-produced change (codex is not spent)."""
    prompt = (
        "You are a SAME-VENDOR code judge. Do NOT edit any files. Evaluate the "
        "engineering change below against the rubric. Respond with ONLY a "
        'single-line JSON object: {"outcome":"pass|revise|fail","critique_md":'
        '"<=400 chars","score":{"correctness":0-1,"adherence":0-1,'
        '"absence_of_regressions":0-1}}.\n\n'
        f"RUBRIC:\n{rubric_md}\n\nCHANGE:\n{artifact_text[:8000]}"
    )
    res = _run_claude_cli(prompt, cwd=cwd, model=DEFAULT_CLAUDE_JUDGE_MODEL, timeout_s=300,
                          read_only=True)
    raw = res.get("text", "")
    try:
        s = raw[raw.index("{"): raw.rindex("}") + 1]
        parsed = json.loads(s)
    except Exception:  # noqa: BLE001 — degrade to revise on unparseable judge output
        parsed = {"outcome": "revise", "critique_md": raw[:1000], "score": {}}
    # `res["cost_usd"]` already passed through `_parse_claude_cli_result`'s
    # (or `_run_claude_cli`'s exception-fallback) non-finite guard -- it is
    # never NaN/Infinity here. `cost_source` is propagated (defaulting to
    # the min-trust "unmeasured", never a false "measured") rather than
    # dropped, so a caller can still tell a genuinely-measured cost from an
    # unmeasured/rejected one after this re-wrap.
    return {"parsed": parsed, "model": res.get("model") or DEFAULT_CLAUDE_JUDGE_MODEL,
            "cost_usd": float(res.get("cost_usd") or 0.0),
            "cost_source": res.get("cost_source") or "unmeasured",
            "tokens_in": int(res.get("tokens_in") or 0),
            "tokens_out": int(res.get("tokens_out") or 0)}


def _claude_cli_generation_enabled(dispatcher: "Dispatcher") -> bool:
    """True when engineering generation should run on the headless ``claude`` CLI
    (Claude writes the code; codex is reserved for cross-vendor judging).

    Precedence:
      - ``HYDRA_DISABLE_CLAUDE_ENGINEER=1`` → never (true-headless CI/cron where
        codex is the only generator available).
      - ``HYDRA_CLAUDE_ENGINEER=1`` → always (explicit operator force-on).
      - else AUTO: only on a real live dispatcher (``live_execution`` — not a
        unit-test / scaffold double) with the ``claude`` CLI actually installed.

    This keeps codex out of the GENERATOR role whenever a genuine Claude
    capability is attached. Most scripted test dispatchers set no
    ``live_execution`` and so resolve to codex, the documented headless-fallback
    path, but some tests do set it. Such a test must supply its own fake
    generator; ``hydra_core.vendor_guard`` refuses the real CLI under tests.
    """
    if os.environ.get("HYDRA_DISABLE_CLAUDE_ENGINEER") == "1":
        return False
    if os.environ.get("HYDRA_CLAUDE_ENGINEER") == "1":
        return True
    if not getattr(dispatcher, "live_execution", False):
        return False
    return shutil.which("claude") is not None


def _drive_generate(
    dispatcher: "Dispatcher", *, prompt: str, project_path: str,
    model_tier: str | None, sq: str,
) -> tuple[dict[str, Any], str]:
    """Produce one code attempt for the engineering drive loop.

    Producer precedence (Claude generates; codex is a judge, not a generator,
    whenever a Claude capability is attached — the engineering ``squad.yaml``
    intent "Claude producer writes files locally; codex is sandboxed"):
      1. A host-driven Claude ``engineer`` subagent via
         ``dispatcher.run_host_agent`` — the INTENDED producer (Phase 2; edits
         the worktree in-place). ``producer="claude"``.
      2. The headless ``claude`` CLI engineer (``_run_claude_cli``) whenever a
         real Claude capability is attached (``_claude_cli_generation_enabled``).
         ``producer="claude"`` so the downstream codex critique is genuinely
         CROSS-vendor — and generation spends NO codex quota.
      3. Fallback: ``pp_codex.generate`` under ``--sandbox workspace-write`` ONLY
         when no Claude capability exists (true headless CI). ``producer="codex"``
         — the codex critique is then SAME-vendor (marked degraded) and this
         SPENDS codex quota, so emit a warning.

    Returns ``(gen_envelope, producer)`` where ``gen_envelope`` matches the
    ``pp_codex.generate`` MCP shape (``{"status","result":{text,cost_usd,...}}``)
    the loop already consumes via ``_pp_inner``.
    """
    # (1) Host-driven Claude engineer subagent — the intended producer.
    run_host = getattr(dispatcher, "run_host_agent", None)
    if callable(run_host):
        try:
            hosted = run_host("engineer", prompt, cwd=project_path)
        except Exception:  # noqa: BLE001 — never crash the loop on a host hiccup
            hosted = None
        if isinstance(hosted, dict):
            inner = hosted.get("result", hosted)
            if not isinstance(inner, dict):
                inner = {"text": str(inner)}
            return {"status": hosted.get("status", "done"), "result": inner}, "claude"
    # (2) Headless Claude CLI engineer — default when a Claude capability is
    #     attached. Claude writes the code; no codex spend on generation.
    if _claude_cli_generation_enabled(dispatcher):
        res = _run_claude_cli(prompt, cwd=project_path)
        return {"status": res.get("status", "done"), "result": res}, "claude"
    # (3) True-headless fallback: codex generates (and SPENDS codex quota). Warn
    #     so the degraded, quota-consuming mode is visible in the logs/trace.
    _log.warning(
        "engineering generate falling back to CODEX (no Claude capability "
        "attached) — this consumes codex quota and makes the judge same-vendor. "
        "Install the `claude` CLI or set HYDRA_CLAUDE_ENGINEER=1 to generate "
        "with Claude.")
    gen = dispatcher.call_mcp(
        "pp_codex", "generate",
        {"prompt": prompt, "cwd": project_path, "sandbox": "workspace-write",
         "timeout_ms": _gen_timeout_s() * 1000},
        squad_id=sq,
    )
    return gen, "codex"


def _rubric_md_ex(rubric_id: str, dispatcher: Any = None) -> tuple[str, bool]:
    """``(body_md, fallback)`` for the judge. ``fallback=True`` means no registry
    served the named rubric and the judge is getting the generic text instead —
    the caller MUST surface that rather than ledger the id as applied (E2-25)."""
    from .judge.rubric_resolution import rubric_body
    return rubric_body(rubric_id, dispatcher, squad_id="engineering")


def _rubric_md(rubric_id: str, dispatcher: Any = None) -> str:
    """Resolve a rubric body for the judge; degrade to a minimal rubric."""
    return _rubric_md_ex(rubric_id, dispatcher)[0]


# pp's gate_eligible_judges accepts a STRICT gate_type enum; start_stage accepts
# free-form. Map a Hydra stage kind/gate to the nearest pp gate_type.
_PP_GATE_TYPES = frozenset(
    {"spec", "design", "security", "contract", "code_style", "docs_polish", "lint_class"})
_PP_GATE_TYPE_BY_KIND = {
    "code": "code_style", "spec": "spec", "design": "design",
    "architecture": "design", "contracts": "contract", "security": "security",
    "tests": "lint_class", "docs": "docs_polish",
}


def _pp_gate_type(kind: str, gate_type: str | None = None) -> str:
    """Map a Hydra stage to pp's strict gate_type enum for gate_eligible_judges
    (which rejects anything outside the enum, unlike the loose start_stage)."""
    if gate_type in _PP_GATE_TYPES:
        return gate_type  # already a valid pp gate type
    return _PP_GATE_TYPE_BY_KIND.get(kind, "code_style")


# B9: the real signal for "what kind of gate is this stage" is the typed
# Hydra envelope that reached the engineering squad (squad.yaml `accepts`:
# PRD/ARCH_RFC/DEV_TASK/HANDOFF), NOT a hardcoded "code" literal. Map the
# envelope's `type` to the nearest ``_PP_GATE_TYPE_BY_KIND`` key so
# ``_gate_type_for_envelope`` below can resolve a real gate_type end-to-end
# (envelope -> kind -> pp gate_type) instead of always falling through to the
# code_style default.
# CONSULT_NOTE is deliberately absent: a consult note is never judged as a work product.
_ENVELOPE_TYPE_TO_KIND = {
    "PRD": "spec",
    "ARCH_RFC": "design",
    "DEV_TASK": "code",
    "HANDOFF": "code",
    # P5b: a PLAN is a decomposition artifact, same shape of judgment as a
    # PRD -- without this a PLAN judged through this path would be graded
    # code_style against the wrong rubric. Reuses "spec" rather than
    # inventing a "plan" pp gate type: the pp GateType union is
    # hand-duplicated in four places and start_stage does not validate it,
    # so a half-migrated new gate type would be silently lossy. In practice
    # node_plan_judge (supervisor.py) scores a PLAN directly against
    # "plan-decomposition-quality@1" and never routes through this map --
    # this entry exists for the offline/ingest-adjacent callers that do
    # resolve a gate_type from an envelope's `type`.
    "PLAN": "spec",
}


def _gate_type_for_envelope(envelope_type: Any) -> str:
    """Resolve the real pp gate_type for a Hydra envelope's ``type`` (B9).

    PRD -> spec, ARCH_RFC -> design, DEV_TASK/HANDOFF -> code_style, anything
    else (e.g. the planner's C_SUITE_DECISION_PACKET dispatch envelope, or a
    missing/unrecognized type) falls back to the documented code_style
    DEFAULT via ``_pp_gate_type``'s own fallback -- same as before this fix,
    just no longer a hardcode for the cases that DO carry real signal.
    """
    kind = _ENVELOPE_TYPE_TO_KIND.get(str(envelope_type or ""), "code")
    return _pp_gate_type(kind)


def _default_rubric_id(gate_type: str | None) -> str:
    """Gate-typed default rubric BASE id (E2-25). See judge/rubric_resolution."""
    from .judge.rubric_resolution import default_rubric_id
    return default_rubric_id(gate_type)


def _resolve_rubric_id(dispatcher: Any, rubric_id: str,
                       on_unresolved: Any = None) -> str:
    """Turn a base rubric id into its highest registered ``@N`` (E2-25)."""
    from .judge.rubric_resolution import resolve_rubric_id
    return resolve_rubric_id(dispatcher, rubric_id, squad_id="engineering",
                             on_unresolved=on_unresolved)


# B7: a real 36,295-char diff (run_THLiv-q5AnGD) was silently truncated to a
# ~38% prefix with no marker — the judge scored missing test evidence at the
# floor for tests that DID exist, and (the dangerous inverse) a defect past
# the cutoff would be invisible while the judge believes it saw everything.
# Default raised 14000 -> 40000; truncation now always leaves an explicit,
# unmissable marker with real N/M/K numbers.
_DIFF_TRUNCATION_MARKER_TEMPLATE = (
    "\n\n[!] DIFF TRUNCATED BY THE HARNESS - showing {shown} of {total} "
    "characters; {omitted} file(s) omitted entirely. Evidence is "
    "INCOMPLETE: score any dimension you cannot see as UNVERIFIED, never as "
    "passing."
)

# D1: fixed-length fallback used ONLY when `max_chars` is too small to fit
# the full N/M/K marker above. No interpolated numbers -> constant, known
# length -> can ALWAYS be reserved/fit exactly, never sliced. Truncation
# must stay visible even when the cap can't afford the real numbers; losing
# the digits is acceptable, losing the WARNING is not.
_DIFF_TRUNCATION_MARKER_MINIMAL = (
    "\n\n[!] TRUNCATED BY THE HARNESS - details omitted (cap too small); "
    "evidence INCOMPLETE, do not score unseen content as passing."
)


def _judge_artifact_text(
    project_path: str, changed_paths: list[str], gen_text: str,
    max_chars: int = 40000,
) -> str:
    """Build the judge's artifact text: the generator summary PLUS the real
    verbatim code — the unified diff of MODIFIED tracked files AND the full
    content of NEW/untracked files (``git diff`` omits untracked, so a judge that
    saw only the diff would miss brand-new files entirely). This gives the judge
    real code instead of a prose summary, which causes false gate FAILs. Falls
    back to the summary alone when nothing is readable. All read-only.

    B7: builds the FULL (untruncated) body first, tracking each file's exact
    character span within it, so truncation can report precisely how much was
    cut (N of M characters) and how many changed files never made it into the
    judge's view at all (K omitted entirely) instead of silently slicing a
    bare string. The returned string never exceeds ``max_chars`` INCLUDING the
    truncation marker.
    """
    summary = (gen_text or "").strip()
    if not changed_paths:
        return summary or "(no diff summary returned)"

    # (file_path_or_None, chunk_text) — one entry per modified-file diff chunk
    # plus one entry per new/untracked file, in the order they get
    # concatenated. file_path is used only to attribute a truncation cut.
    file_sections: list[tuple[str | None, str]] = []

    # Modified tracked files → a real unified diff, split per file so a
    # truncation boundary can be attributed to specific files.
    try:
        res = run_text(
            ["git", "-C", project_path, "diff", "--", *changed_paths],
            capture_output=True, timeout=30,
        )
        full_diff = (res.stdout or "").strip()
        if full_diff:
            file_sections.extend(_split_diff_into_file_chunks(full_diff))
    except Exception:  # noqa: BLE001 — never block the loop on a git hiccup
        pass
    has_diff = bool(file_sections)

    # New/untracked files → include their content (git diff omits them).
    try:
        u = run_text(
            ["git", "-C", project_path, "ls-files", "--others",
             "--exclude-standard", "--", *changed_paths],
            capture_output=True, timeout=15,
        )
        for rel in (u.stdout or "").splitlines():
            rel = rel.strip()
            if not rel:
                continue
            try:
                with open(os.path.join(project_path, rel), "r",
                          encoding="utf-8", errors="replace") as fh:
                    body = fh.read()
                file_sections.append((rel, f"NEW FILE {rel}:\n{body}"))
            except Exception:  # noqa: BLE001 — unreadable/binary new file; skip
                pass
    except Exception:  # noqa: BLE001
        pass

    if not file_sections:
        return summary or "(no diff summary returned)"

    # Build the full body while recording each file's [start, end) span, so
    # a later cut at any offset can be mapped straight back to "which files
    # got zero bytes" without re-deriving the concatenation logic.
    head = (summary + "\n\n") if summary else ""
    pieces: list[str] = [head]
    spans: list[tuple[str | None, int, int]] = []  # (path, start, end)
    cursor = len(head)
    if has_diff:
        pieces.append("UNIFIED DIFF (modified):\n")
        cursor += len(pieces[-1])
    first = True
    for path, chunk in file_sections:
        sep = "" if first else "\n\n"
        first = False
        pieces.append(sep + chunk)
        start = cursor + len(sep)
        end = start + len(chunk)
        spans.append((path, start, end))
        cursor = end
    full_body = "".join(pieces)
    total_chars = len(full_body)

    if total_chars <= max_chars:
        return full_body

    # Truncation bites. D1: reserve room for the marker BEFORE slicing the
    # body, and NEVER slice the marker itself afterward -- a marker cut
    # mid-string is a mangled fragment, which is exactly the
    # invisible/misleading-truncation failure mode B7 exists to eliminate.
    #
    # Reserve using the worst-case digit-length for "shown"/"omitted" (both
    # bounded above by the untruncated totals -- shown <= total_chars and
    # omitted <= len(spans), so neither can ever need MORE digits than this
    # upper-bound render) so the FINAL marker, built after the real cut is
    # known, can never end up longer than what was reserved here.
    worst_marker = _DIFF_TRUNCATION_MARKER_TEMPLATE.format(
        shown=total_chars, total=total_chars, omitted=len(spans))

    if len(worst_marker) <= max_chars:
        budget_for_body = max_chars - len(worst_marker)
        truncated_body = full_body[:budget_for_body]
        # A file whose span starts at or beyond the cutoff contributed ZERO
        # characters to `truncated_body` — that's "omitted entirely" (as
        # opposed to merely truncated mid-file, which we do not separately
        # count since the marker already flags the whole artifact as
        # incomplete).
        omitted_files = sum(1 for _path, start, _end in spans
                            if start >= budget_for_body)
        marker = _DIFF_TRUNCATION_MARKER_TEMPLATE.format(
            shown=len(truncated_body), total=total_chars, omitted=omitted_files)
        # `marker` is provably <= `worst_marker` in length (see above), so
        # `truncated_body + marker` is provably <= max_chars. No trailing
        # slice — slicing here is exactly what would re-mangle the marker.
        return truncated_body + marker

    # max_chars can't fit the full N/M/K marker. Fall back to the fixed,
    # numberless minimal notice — still an intact, parseable warning, just
    # without the exact counts.
    if len(_DIFF_TRUNCATION_MARKER_MINIMAL) <= max_chars:
        budget_for_body = max_chars - len(_DIFF_TRUNCATION_MARKER_MINIMAL)
        truncated_body = full_body[:budget_for_body]
        return truncated_body + _DIFF_TRUNCATION_MARKER_MINIMAL

    # max_chars is smaller than even the fixed minimal notice -- there is
    # NO room for any visible truncation warning without breaking the
    # caller's max_chars contract. This is a pathological/degenerate input
    # (max_chars is always tens of thousands of characters in production);
    # the only remaining honest behavior is a bare, unmarked slice rather
    # than raising or silently exceeding the cap. Documented explicitly:
    # in this branch ONLY, truncation is NOT visible in the returned text.
    return full_body[:max_chars]


# D2: git quotes+C-escapes a diff header path whenever it contains a byte
# git considers "special" (by default: any non-ASCII byte, since
# core.quotepath defaults to true; also quotes, backslashes, and control
# characters regardless of core.quotepath) — e.g.
# ``diff --git "a/caf\303\251.py" "b/caf\303\251.py"``. A plain space does
# NOT trigger quoting, so the unquoted form below still needs to tolerate
# spaces inside the path.
_DIFF_HEADER_QUOTED_RE = re.compile(
    r'^diff --git "((?:[^"\\]|\\.)*)" "((?:[^"\\]|\\.)*)"$')
_DIFF_HEADER_UNQUOTED_RE = re.compile(r"^diff --git a/(.+?) b/(.+)$")

# Simple (non-octal) C-style escapes git's quote_path() may emit.
_GIT_QUOTE_SIMPLE_ESCAPES = {
    "\\": 0x5C, '"': 0x22, "n": 0x0A, "t": 0x09, "r": 0x0D,
    "a": 0x07, "b": 0x08, "f": 0x0C, "v": 0x0B,
}


def _unquote_git_path(raw: str) -> str:
    """Reverse git's C-style path quoting (``\\NNN`` octal-byte and simple
    ``\\n``/``\\t``/``\\"``/... escapes) back to the real path. Octal escapes
    encode raw UTF-8 BYTES (not codepoints), so this collects a byte buffer
    and decodes it as UTF-8 once at the end rather than treating each octal
    escape as an independent character."""
    out = bytearray()
    i = 0
    n = len(raw)
    while i < n:
        c = raw[i]
        if c == "\\" and i + 1 < n:
            nxt = raw[i + 1]
            if nxt in _GIT_QUOTE_SIMPLE_ESCAPES:
                out.append(_GIT_QUOTE_SIMPLE_ESCAPES[nxt])
                i += 2
                continue
            if nxt in "01234567":
                j = i + 1
                digits = ""
                while j < n and len(digits) < 3 and raw[j] in "01234567":
                    digits += raw[j]
                    j += 1
                out.append(int(digits, 8) & 0xFF)
                i = j
                continue
            # Unknown escape — keep the escaped char literally rather than
            # dropping data.
            out.extend(nxt.encode("utf-8", errors="replace"))
            i += 2
            continue
        out.extend(c.encode("utf-8"))
        i += 1
    return out.decode("utf-8", errors="replace")


def _diff_header_b_path(line: str) -> str | None:
    """Extract the post-image (``b/...``) path from a ``diff --git`` header
    line, in EITHER git's quoted or unquoted form. Returns ``None`` when the
    line is not a ``diff --git`` header at all."""
    line = line.rstrip("\n")
    m = _DIFF_HEADER_QUOTED_RE.match(line)
    if m:
        b_token = _unquote_git_path(m.group(2))
    else:
        m2 = _DIFF_HEADER_UNQUOTED_RE.match(line)
        if not m2:
            return None
        b_token = m2.group(2)
    return b_token[2:] if b_token.startswith("b/") else b_token


def _split_diff_into_file_chunks(diff_text: str) -> list[tuple[str | None, str]]:
    """Split a ``git diff`` unified-diff blob into ``(file_path, chunk_text)``
    pieces on each ``diff --git ...`` header (quoted or unquoted), so B7's
    truncation accounting can attribute a cut to specific files instead of
    reporting an opaque byte count."""
    if not diff_text:
        return []
    lines = diff_text.splitlines(keepends=True)
    chunks: list[tuple[str | None, str]] = []
    cur_path: str | None = None
    cur_lines: list[str] = []
    for line in lines:
        b_path = _diff_header_b_path(line)
        if b_path is not None:
            if cur_lines:
                chunks.append((cur_path, "".join(cur_lines).rstrip("\n")))
            cur_path = b_path
            cur_lines = [line]
        else:
            cur_lines.append(line)
    if cur_lines:
        chunks.append((cur_path, "".join(cur_lines).rstrip("\n")))
    return chunks


def _execution_evidence_md(
    project_path: str, smoke_status: str, smoke_reason: str
) -> str:
    """Render a short ``## Execution evidence`` block for the judge (R9).

    The smoke is a REAL install/build/test execution outside the sandbox. Judges
    that see only a prose summary + diff have no signal that the candidate's
    build/tests actually ran, so they withhold ``pass`` for "regression
    confidence" even when the smoke already succeeded. Feeding the smoke command
    + its outcome into the judge context gives that evidence explicitly. Kept
    short (reason clipped) so it never crowds out the diff."""
    cmd = _detect_smoke_command(project_path)
    cmd_str = " ".join(cmd) if cmd else "(no runnable build/test command detected)"
    reason = (smoke_reason or "").strip()
    lines = [
        "## Execution evidence",
        f"- smoke command: `{cmd_str}`",
        f"- smoke status: {smoke_status}",
    ]
    if reason:
        lines.append(f"- smoke detail: {reason[:500]}")
    return "\n".join(lines)


def _drop_open_run(
    state: "HydraState", collect_open_runs: list | None, run_id: str
) -> None:
    """Remove a finalized run from the open-runs ledger so node_postcheck's
    abort path does not try to finalize an already-closed run."""
    try:
        if collect_open_runs is not None:
            collect_open_runs[:] = [
                e for e in collect_open_runs if e.get("run_id") != run_id
            ]
        else:
            state.open_pp_runs = [
                e for e in state.open_pp_runs if e.get("run_id") != run_id
            ]
    except Exception:  # noqa: BLE001
        pass


def _drive_pp_stage_loop(
    dispatcher: Dispatcher,
    *,
    run_id: str,
    project_path: str,
    request_text: str,
    model_tier: str | None = None,
    judge_rubric_id: str | None = None,
    workflow_id: str | None = None,
    invoke_mode: str | None = None,
    # MU16: optional budget state for pre-operation gates (fleet or global).
    # None = no gate (unit tests / callers that don't thread state).
    state: "HydraState | None" = None,
    repo_id: str | None = None,
    # B9: the real pp gate_type for this stage (see `_gate_type_for_envelope`),
    # threaded by the caller from the actual dispatched envelope's type. None
    # falls through to the documented code_style DEFAULT via `_pp_gate_type`.
    gate_type: str | None = None,
) -> dict[str, Any]:
    """Drive a pp `code` stage to a finalized run, headless (no Claude driver).

    The pp daemon is a pure state machine — ``start_run`` only scaffolds. On the
    skill path the Claude session drives the lifecycle; on the headless live /
    fleet path THIS function is that driver. It calls only tools the engineering
    squad declares (RBAC-safe):

        start_stage → _drive_generate (host Claude `engineer` writes locally,
                       else pp_codex.generate fallback)
                    → archive_artifact + record_attempt
                    → pp_codex.critique (cross-vendor when producer=claude;
                       same-vendor+degraded when producer=codex) + record_verdict
                    → [Reflexion ×1 on revise]
                    → finalize_stage(winner_attempt_id) → finalize_run

    Fail-soft: ANY exception triggers a best-effort ``finalize_run(aborted)`` to
    release the project lock, and returns ``final_status="aborted"``. NEVER
    raises — dispatch must not crash on a daemon hiccup.

    Opt-in best-of-N: when ``HYDRA_BEST_OF_N=<2..8>`` is set, delegate the stage
    to ``_drive_best_of_loop`` (N Claude candidates → Borda → merge winner). If
    that path can't open the best-of stage it returns None and we fall through to
    the single-candidate body below (unchanged).

    F18: ``invoke_mode="pp_best_of"`` implies N=3 when HYDRA_BEST_OF_N is unset.
    An explicit HYDRA_BEST_OF_N always wins over the invoke_mode default.
    """
    # B9: resolve the real pp gate_type ONCE for this stage; used for both the
    # rubric default below and every gate_eligible_judges / _judge_vendor_chain
    # call downstream (including the best-of delegate) so they cannot drift
    # from each other. E2-25: still defaults to the code rubric (NOT the spec
    # rubric `rfc-2119-normative`, which pp's gates.ts maps only to
    # gate_type="spec") when the caller carries no better signal.
    gate_type = _pp_gate_type("code", gate_type)
    judge_rubric_id = judge_rubric_id or _default_rubric_id(gate_type)
    # F18: explicit env wins; invoke_mode="pp_best_of" implies N=3 as fallback.
    _effective_n = _best_of_n() or (3 if invoke_mode == "pp_best_of" else None)
    if _effective_n:
        _bo = _drive_best_of_loop(
            dispatcher, run_id=run_id, project_path=project_path,
            request_text=request_text, n=_effective_n, model_tier=model_tier,
            judge_rubric_id=judge_rubric_id, workflow_id=workflow_id,
            state=state, repo_id=repo_id, gate_type=gate_type)
        if _bo is not None:
            return _bo
        _log.warning("best-of-N could not open; falling back to single-candidate "
                     "(run=%s)", run_id)
    sq = "engineering"
    # PP-BV-ISO: this headless driver (and every pp/codex/validator subprocess it
    # spawns) isolates browser validation from the operator's live Chrome — the
    # browser-validator agent honours PP_BROWSER_ENGINE=playwright and skips the
    # claude-in-chrome probe entirely. Set, don't override an explicit operator value.
    os.environ.setdefault("PP_BROWSER_ENGINE", "playwright")
    cm = dispatcher.call_mcp
    out: dict[str, Any] = {
        "final_status": "aborted", "stage_outcome": None,
        # E2-38: the LAST recorded judge verdict for this stage ("pass"/
        # "revise"/"fail"), kept SEPARATE from ``stage_outcome`` because the
        # latter is overwritten with "surfaced" by the readiness / finalize
        # downgrades. The harvest gate reads THIS: output that no judge
        # passed must never land on the operator's current branch.
        "verdict_outcome": None,
        "attempt_id": None, "critique": "", "error": None, "finalized": False,
        "wrote_changes": False, "smoke_status": "skipped", "smoke_reason": "",
        "harvest_sha": None, "harvest_error": None, "changed_paths": [],
        # F6: real codegen cost is captured here per-attempt and surfaced on the
        # SquadResult artifact so _extract_squad_cost can charge the budget ledger
        # (start_run only SCAFFOLDS at cost 0 — reading cost from it left the 80%
        # downgrade + 100% HITL tripwires dead for all engineering work).
        # `unmeasured_count`: bumped every time a vendor call in this stage
        # reported a missing/unparseable/non-finite cost -- so a rejected
        # report is never silently indistinguishable from a genuine $0.00
        # (see `coerce_untrusted_cost`).
        "cost_usd": 0.0, "tokens_in": 0, "tokens_out": 0, "unmeasured_count": 0,
    }

    def _trace(kind: str, payload: dict[str, Any]) -> None:
        # F11-trace: the driven engineering run bypasses the supervisor judge
        # plane (pp_loop_terminal), so its judge/stage outcomes were invisible in
        # the hydra trace. Emit them here when a workflow_id is wired (cli/fleet).
        if not workflow_id:
            return
        try:
            from . import telemetry as _tel
            _tel.emit(Path(project_path), workflow_id, kind, {"run_id": run_id, **payload})
        except Exception:  # noqa: BLE001 — never crash the loop on a trace write
            pass

    # Snapshot the working tree BEFORE any generation so we can attribute (and
    # later commit) ONLY the files this run touches — never pre-existing dirt.
    pre_dirty = _worktree_dirty_set(project_path)
    try:
        st = cm("pp_harness", "start_stage",
                {"run_id": run_id, "kind": "code", "gate_type": "code"},
                squad_id=sq)
        stage_id = _pp_inner(st).get("stage_id")
        if not stage_id:
            raise RuntimeError(f"start_stage returned no stage_id: {st!r}")

        base_prompt = _build_engineer_prompt(request_text, project_path)
        attempt_id: str | None = None
        outcome: str | None = None
        critique_md = ""
        # Preload; the per-attempt gate decision below re-resolves and overwrites
        # both of these before the judge ever sees them.
        rubric_body, rubric_fallback = _rubric_md_ex(
            _resolve_rubric_id(dispatcher, judge_rubric_id), dispatcher)
        gen_failed = False

        # Reflexion ×1 → at most two attempts.
        for retry_index in range(2):
            prompt = (base_prompt if retry_index == 0
                      else _augment_with_critique(base_prompt, critique_md))
            # Producer precedence: a host-driven Claude `engineer` subagent (writes
            # files locally — the intended producer) else pp_codex.generate under
            # --sandbox workspace-write (codex CAN edit the worktree; without it the
            # call defaults to read-only and never writes code). See _drive_generate.
            gen, producer = _drive_generate(
                dispatcher, prompt=prompt, project_path=project_path,
                model_tier=model_tier, sq=sq)
            out["producer"] = producer
            gi = _pp_inner(gen)
            gen_text = str(gi.get("text") or "")
            # F6 / cost-loss fix: accumulate real generate cost BEFORE the
            # gen_fail branch. A soft-block / empty-output failure can still be a
            # SUCCESSFUL token-consuming generate envelope — charging it only on
            # the success path (and break-ing out on failure) under-charged the
            # budget ledger and weakened the 80%/100% tripwires. Hard failures
            # (timeout/transport) carry no cost fields → add 0, harmless.
            # Resolved ONCE here (`resolve_reported_cost`/`coerce_untrusted_count`)
            # and reused for every downstream use of this generate envelope's
            # cost/tokens in this iteration (the accumulator, both
            # `record_attempt` calls, and the cost-unknown trace check below)
            # -- so `gi`'s raw, vendor-controlled fields are never re-cast
            # with a bare `float()`/`int()` anywhere in this loop body.
            # `resolve_reported_cost` (not a bare `coerce_untrusted_cost`)
            # because `gi` may already carry an UPSTREAM `cost_source` from
            # `_parse_claude_cli_result` -- see that function's docstring
            # for why re-coercing an already-judged value is wrong.
            _gen_cost, _gen_src = resolve_reported_cost(gi)
            _gen_tin = coerce_untrusted_count(gi.get("tokens_in"))
            _gen_tout = coerce_untrusted_count(gi.get("tokens_out"))
            out["cost_usd"] += _gen_cost
            out["tokens_in"] += _gen_tin
            out["tokens_out"] += _gen_tout
            # Cross-vendor judge finding (follow-up round, HIGH -- rule fix,
            # not a fourth patch): trust `coerce_untrusted_cost`'s OWN
            # "measured only on positive evidence" answer directly, rather
            # than re-deriving "was this reported at all" here. The
            # previous `and gi.get("cost_usd") is not None` guard meant a
            # vendor that OMITTED `cost_usd` entirely (the common case, not
            # an exotic one) incremented nothing, so a stage whose EVERY
            # call omitted cost stayed at `unmeasured_count=0` -- read by
            # `supervisor._extract_squad_cost` as a finite, confident
            # MEASURED $0.00. `coerce_untrusted_cost(None)` already
            # correctly returns `"unmeasured"`; there is no scenario where
            # trusting it directly is wrong.
            if _gen_src == "unmeasured":
                out["unmeasured_count"] += 1

            # Run-scoped: paths dirtied since the pre-generate snapshot. Excludes
            # any files that were already modified before this run started.
            run_changed = _worktree_dirty_set(project_path) - pre_dirty
            wrote_changes = bool(run_changed)
            out["wrote_changes"] = out["wrote_changes"] or wrote_changes
            out["changed_paths"] = sorted(set(out["changed_paths"]) | run_changed)
            gen_fail = _generate_failure_reason(gen, gen_text, wrote_changes)
            if gen_fail:
                # Real generate failure (timeout / transport error / read-only
                # sandbox with NO diff / empty): surface the TRUE reason instead
                # of fabricating an empty 'revise' verdict, and don't spend a
                # Reflexion retry on a condition a retry cannot fix. Note: a
                # "commit/test blocked" narration AFTER codex wrote files is NOT
                # a failure here — _generate_failure_reason suppresses it because
                # the harness owns commit + smoke outside the sandbox.
                _log.warning(
                    "drive_loop generate failed (run=%s wrote_changes=%s): %s",
                    run_id, wrote_changes, gen_fail,
                )
                out["error"] = gen_fail
                out["stage_outcome"] = "error"
                gen_failed = True
                fail_status = ("timeout" if (isinstance(gen, dict)
                               and gen.get("timeout")) else "error")
                try:
                    cm("pp_harness", "archive_artifact", {
                        "run_id": run_id,
                        "relative_path": f"code/{producer}-attempt-{retry_index}.failed.md",
                        "bytes": f"GENERATE FAILED: {gen_fail}\n\n{gen_text or '(no output)'}",
                        "stage_id": stage_id, "kind": "code", "encoding": "utf8",
                    }, squad_id=sq)
                except Exception:  # noqa: BLE001
                    pass
                try:
                    att = cm("pp_harness", "record_attempt", {
                        "stage_id": stage_id, "producer": producer,
                        "model_id": str(gi.get("model") or model_tier or f"{producer}-default"),
                        # A soft-block/empty failure can still be a token-consuming
                        # generate (esp. the Claude CLI path); record its real spend
                        # so the pp ledger matches the budget charge accrued above.
                        "tokens_in": _gen_tin,
                        "tokens_out": _gen_tout,
                        "cost_usd": _gen_cost,
                        "status": fail_status, "retry_index": retry_index,
                        "notes": {"candidate_index": 1},
                        **({"parent_attempt_id": attempt_id} if attempt_id else {}),
                    }, squad_id=sq)
                    attempt_id = _pp_inner(att).get("attempt_id") or attempt_id
                except Exception:  # noqa: BLE001
                    pass
                # MU14: if the failure carries no cost/token info (typical for
                # subprocess.TimeoutExpired or CLI launch failures), emit a trace
                # so the unaccounted spend is visible. Never fabricate numbers.
                if _gen_cost == 0.0 and _gen_tin == 0:
                    _trace("budget.cost_unknown_timeout",
                           {"candidate": 1, "retry": retry_index})
                break

            # codex writes files in cwd directly; archive the producer summary
            # as the stage's code-record artifact (best-effort).
            try:
                cm("pp_harness", "archive_artifact", {
                    "run_id": run_id,
                    "relative_path": f"code/{producer}-attempt-{retry_index}.md",
                    "bytes": gen_text or "(no summary returned)",
                    "stage_id": stage_id, "kind": "code", "encoding": "utf8",
                }, squad_id=sq)
            except Exception:  # noqa: BLE001
                pass

            att = cm("pp_harness", "record_attempt", {
                "stage_id": stage_id,
                "producer": producer,
                "agent_type": "engineer",  # F29
                "model_id": str(gi.get("model") or model_tier or f"{producer}-default"),
                "tokens_in": _gen_tin,
                "tokens_out": _gen_tout,
                "cost_usd": _gen_cost,
                "wall_ms": coerce_untrusted_count(gi.get("wall_ms")),
                "status": "ok",
                "retry_index": retry_index,
                "notes": {"candidate_index": 1},
                **({"parent_attempt_id": attempt_id} if attempt_id else {}),
            }, squad_id=sq)
            attempt_id = _pp_inner(att).get("attempt_id") or attempt_id
            # (generate cost already accumulated above, before the gen_fail branch)

            # Judge per pair-programmer's OWN routing rather than a hardcoded
            # vendor. gate_eligible_judges decides cross- vs same-vendor for this
            # gate (pp: "Driver MUST call this before invoking any judge"); we
            # follow it. Default when the gate tool is unavailable (no daemon /
            # scripted): prefer cross-vendor. B4: the actual cross-vendor
            # producer (codex or agy) is picked below via the shared
            # `_judge_vendor_chain` mapping, not hardcoded to codex. B9: reuse
            # the stage's real gate_type (resolved once above) rather than
            # re-deriving a hardcoded literal here.
            gate_type_used = gate_type
            gate_dec: dict[str, Any] = {}
            try:
                gate_dec = _pp_inner(cm("pp_harness", "gate_eligible_judges", {
                    "gate_type": gate_type_used,
                    "generator_producer": producer,
                    "prompt_keywords": request_text[:1000],
                }, squad_id=sq))
            except Exception:  # noqa: BLE001 — never block the loop on a policy miss
                gate_dec = {}
            required_cross = bool(gate_dec.get("required_cross_vendor", True))
            # B4: pull pp's own closing (cross-vendor) lane so its
            # preferred_producers feed the vendor-selection mapping below
            # instead of being discarded (mirrors host_bridge.py).
            _allowed_judges_list = gate_dec.get("allowed_judges") or []
            _closing_lane = next(
                (j for j in _allowed_judges_list
                 if isinstance(j, dict) and j.get("closing")), None) or {}
            _pp_preferred_producers = _closing_lane.get("preferred_producers") or []
            # E2-25: pp's registries key rubrics by an immutable `@N`; request the
            # resolved version and say so when no registry served the body.
            _requested_rubric = str(gate_dec.get("rubric_id") or judge_rubric_id)
            gate_rubric = _resolve_rubric_id(
                dispatcher, _requested_rubric,
                lambda base: _trace("engineering.rubric_unresolved",
                                    {"stage_id": stage_id, "requested": base}))
            rubric_body, rubric_fallback = _rubric_md_ex(gate_rubric, dispatcher)
            if rubric_fallback:
                _trace("engineering.rubric_fallback", {
                    "stage_id": stage_id, "requested": _requested_rubric,
                    "effective": gate_rubric,
                })

            # The judge reads the REAL diff (verbatim code), not just the
            # generator's prose summary — a condensed summary causes false gate
            # FAILs. Falls back to the summary when no diff is available.
            judge_text = _judge_artifact_text(
                project_path, sorted(run_changed), gen_text)

            # Vendor selection follows the gate decision:
            #   same-vendor + Claude producer -> a Claude critique (different
            #     model) judges it — the cross-vendor CLI is NOT spent (the
            #     common path; keeps scarce codex/agy quota for the gates that
            #     truly need cross-vendor).
            #   else -> a genuine cross-vendor critique, vendor chosen by
            #     `_judge_vendor_chain` (codex/agy per pp's authoritative
            #     mapping; a SAME-vendor degraded judge only when the chosen
            #     vendor equals the generator's own, e.g. no cross-vendor CLI
            #     is configured).
            use_claude_judge = (not required_cross) and producer == "claude"
            if use_claude_judge:
                ci = _claude_critique(judge_text, rubric_body, project_path)
                judge_producer = "claude"
            else:
                # Mirrors host_bridge.py: the cross-vendor mapping only
                # applies when cross-vendor was actually REQUIRED. Otherwise
                # (e.g. a non-Claude producer on a same-vendor-eligible gate)
                # the producer's own vendor self-judges — no reason to spend
                # a second vendor's quota when the gate didn't ask for one.
                if required_cross:
                    judge_vendor_chain = _judge_vendor_chain(
                        producer, gate_type_used, _pp_preferred_producers)
                else:
                    judge_vendor_chain = [producer]
                judge_producer = judge_vendor_chain[0]
                _critique_server = ("pp_agy" if judge_producer == "agy"
                                    else "pp_codex")
                ci = _pp_inner(cm(_critique_server, "critique", {
                    "artifact_text": judge_text,
                    "rubric_md": rubric_body,
                    "cwd": project_path,
                    "timeout_ms": _judge_timeout_ms(),
                }, squad_id=sq))
                # judge_producer already holds the vendor actually dispatched
                # to (the `_judge_vendor_chain[0]` pick above); report that.
            # cross_vendor := the judge vendor differs from the producer vendor.
            cross_vendor = judge_producer != producer
            # _judge_degraded: cross-vendor was REQUIRED but unattainable —
            # only when the selected cross-vendor CLI is unavailable and the
            # generator ends up self-judging. A gate-sanctioned same-vendor
            # Claude judge is NOT degraded.
            degraded = required_cross and not cross_vendor

            # F6: critique cost counts toward the run's budget charge too.
            # Vendor-controlled (pp_agy / pp_codex / Claude) -- resolved the
            # same way as the generate cost above (`ci` carries an upstream
            # `cost_source` when the judge is `_claude_critique`; the
            # codex/agy MCP critique shape carries none and falls back to
            # fresh coercion).
            _crit_cost, _crit_src = resolve_reported_cost(ci)
            out["cost_usd"] += _crit_cost
            out["tokens_in"] += coerce_untrusted_count(ci.get("tokens_in"))
            out["tokens_out"] += coerce_untrusted_count(ci.get("tokens_out"))
            # See the matching comment on the generate accrual above: trust
            # `coerce_untrusted_cost`'s own answer directly (an OMITTED
            # cost_usd is `"unmeasured"` too, not just a rejected one).
            if _crit_src == "unmeasured":
                out["unmeasured_count"] += 1
            parsed = ci.get("parsed") if isinstance(ci.get("parsed"), dict) else ci
            if not isinstance(parsed, dict):
                parsed = {}
            outcome = parsed.get("outcome") or parsed.get("verdict") or "revise"
            critique_md = parsed.get("critique_md") or parsed.get("critique") or ""
            score_json = dict(parsed.get("score") or parsed.get("score_json") or {})
            score_json["_cross_vendor"] = cross_vendor
            score_json["_judge_tier"] = (
                "cross_vendor" if required_cross else "same_vendor")
            if degraded:
                score_json["_judge_degraded"] = True
            # E2-25: never ledger a rubric id whose body the judge never saw.
            score_json["_rubric_id"] = gate_rubric
            if rubric_fallback:
                score_json["_rubric_fallback"] = True

            # F26+M8: capture record_verdict success; failure on pass → downgrade.
            _rv_ok = True
            if attempt_id:
                try:
                    cm("pp_harness", "record_verdict", {
                        "attempt_id": attempt_id,
                        "judge_producer": judge_producer,
                        "judge_model_id": str(
                            ci.get("model") or f"{judge_producer}-default"),
                        "outcome": outcome if outcome in {"pass", "revise", "fail"} else "revise",
                        "critique_md": str(critique_md)[:4000],
                        "score_json": score_json,
                        "rubric_id": gate_rubric,
                    }, squad_id=sq)
                except Exception:  # noqa: BLE001
                    _rv_ok = False
            # Finding 2: track infra-failure downgrades so we can skip Reflexion.
            # Infra failures (RPC error, degraded judge) are not code defects —
            # retrying the engineer cannot fix them.
            _infra_downgrade = False
            if outcome == "pass" and not _rv_ok:
                outcome = "revise"
                _infra_downgrade = True
                out["error"] = (out.get("error") or "") + \
                    " record_verdict RPC failed; stage downgraded to surfaced"
            # F11-trace: per-attempt verdict event (Reflexion×1 → up to 2 attempts).
            _trace("judge.verdict", {
                "stage_id": stage_id, "rubric_id": gate_rubric,
                "retry_index": retry_index, "attempt_id": attempt_id,
                "producer": producer, "judge_producer": judge_producer,
                "outcome": outcome, "cross_vendor": cross_vendor,
            })

            # F31: required cross-vendor but got same-vendor (degraded) → downgrade pass.
            if degraded and outcome == "pass":
                outcome = "revise"
                _infra_downgrade = True
                out["error"] = (out.get("error") or "") + \
                    " required_cross_vendor=true but judge was same-vendor; downgraded"

            # E2-38: record the effective verdict for THIS attempt. The last
            # loop iteration wins, which is exactly the "last recorded verdict"
            # the harvest gate needs. Set after the F26/F31 downgrades so an
            # infra-degraded "pass" is never read back as a real pass.
            out["verdict_outcome"] = outcome

            if outcome == "pass":
                break  # accept; no Reflexion needed
            if _infra_downgrade:
                break  # Finding 2: infra failure → surface immediately, skip Reflexion

        out["attempt_id"] = attempt_id

        # PP-VG-5 (anti-gaming): a code stage may finalize 'complete' only when a
        # real smoke result is recorded for the winning candidate. Run an
        # INDEPENDENT smoke (codex executes the project's build/test command and
        # reports its true exit code) and record it -- never a forged 'pass'.
        passed = False
        smoke_status = "skipped"
        smoke_reason = ""
        if not gen_failed:
            out["stage_outcome"] = outcome
            out["critique"] = str(critique_md)[:1000]
            if outcome == "pass" and attempt_id:
                smoke_status, smoke_reason = _run_smoke(
                    dispatcher, project_path=project_path, stage_id=stage_id)
                try:
                    cm("pp_harness", "record_smoke_status", {
                        "stage_id": stage_id, "candidate_index": 1,
                        "status": smoke_status,
                        "reason": (smoke_reason or "headless drive-loop smoke")[:300],
                    }, squad_id=sq)
                except Exception:  # noqa: BLE001
                    pass
                passed = smoke_status == "pass"
                _log.info(
                    "drive_loop smoke (run=%s): status=%s reason=%s",
                    run_id, smoke_status, smoke_reason[:200],
                )
        out["smoke_status"] = smoke_status
        out["smoke_reason"] = smoke_reason

        # PP readiness preflight: honour pair-programmer's OWN finalize gate
        # (verdict / validator / smoke / findings-closure / hallucination rules)
        # before claiming the stage passed. finalize_stage enforces these
        # server-side anyway, but checking first lets us SURFACE the real blocker
        # instead of swallowing a finalize_stage refusal. Safe default: when the
        # tool is unavailable (no daemon / scripted) `can_pass` is absent → we do
        # NOT downgrade (keep the smoke-based decision). For a standalone code
        # stage (no tests_pre predecessor) pp requires no TDD rows, so a passing
        # verdict + smoke resolves to can_pass=true.
        if passed and not gen_failed:
            try:
                rd = _pp_inner(cm("pp_harness", "get_stage_finalize_readiness",
                                  {"stage_id": stage_id}, squad_id=sq))
            except Exception:  # noqa: BLE001
                rd = {}
            if rd.get("can_pass") is False:
                na = rd.get("next_action") or "not_ready"
                # finalize_stage AUTO-RUNS missing validator / TDD gate rows, so a
                # "missing row" next_action is NOT a real block — defer it to
                # finalize_stage. Only surface on TERMINAL blockers the headless
                # loop cannot resolve here (Reflexion ×1 is already spent).
                _auto_resolved = {"run_artifact_validate", "run_tdd_pre_check",
                                  "run_tdd_post_check", "record_smoke_or_assertion"}
                if na in _auto_resolved:
                    _log.info(
                        "drive_loop readiness defers '%s' to finalize_stage "
                        "auto-run (run=%s)", na, run_id)
                else:
                    passed = False
                    blockers = rd.get("blockers") or []
                    btxt = "; ".join(
                        str(b.get("reason") or b.get("kind") or b)
                        if isinstance(b, dict) else str(b)
                        for b in blockers[:3]) if blockers else ""
                    out["stage_outcome"] = "surfaced"
                    out["error"] = (f"pp readiness: not ready "
                                    f"(next_action={na})"
                                    f"{f' :: {btxt}' if btxt else ''}")
                    _log.warning("drive_loop readiness blocked (run=%s): %s",
                                 run_id, out["error"])

        # F26+M8: capture finalize_stage success; failure on pass → downgrade.
        _fs_ok = True
        try:
            cm("pp_harness", "finalize_stage", {
                "stage_id": stage_id,
                "status": "passed" if passed else "surfaced",
                **({"winner_attempt_id": attempt_id} if (passed and attempt_id) else {}),
            }, squad_id=sq)
        except Exception:  # noqa: BLE001
            _fs_ok = False
        if passed and not _fs_ok:
            passed = False
            out["stage_outcome"] = "surfaced"
            out["error"] = (out.get("error") or "") + \
                " finalize_stage RPC failed; stage downgraded to surfaced"

        # F30: embed error/abort reason in summary_md (FinalizeRunSchema strips
        # standalone 'reason'/'project_path' keys).
        if gen_failed:
            summary = f"Headless drive loop: generate failed -- {out.get('error')}"
        elif passed:
            summary = f"Headless drive loop: stage_outcome=pass; smoke={smoke_status}."
        else:
            extra = f" :: {out['error']}" if out.get("error") else ""
            summary = (f"Headless drive loop: "
                       f"stage_outcome={out.get('stage_outcome') or outcome}; "
                       f"smoke={smoke_status} ({smoke_reason[:120]}){extra}.")

        # finalize_run runs PP gates server-side and may downgrade -- don't
        # assume success; reflect the returned status.
        fin = cm("pp_harness", "finalize_run", {
            "run_id": run_id,
            "status": "complete" if passed else "surfaced",
            "summary_md": summary,
        }, squad_id=sq)
        out["finalized"] = True
        fin_inner = _pp_inner(fin)
        # finalize_run (PP-VG-7) returns {effective_status, requested_status,
        # downgraded, surfaced_stage_count}; older/scripted shapes use {status}.
        # Read the REAL effective status and honour an explicit downgrade so a
        # server-side surface is never laundered into "complete".
        fin_status = fin_inner.get("effective_status") or fin_inner.get("status")
        fin_downgraded = bool(fin_inner.get("downgraded"))
        # PP-VG-5 honesty: finalize "complete" ONLY when the finalize envelope is
        # unambiguously successful. The old `fin_status in {complete,done,ok} or
        # _pp_ok(fin)` short-circuited `_pp_ok` on the inner status alone, so an
        # inner error ({"status":"done","result":{"status":"complete","error":..}})
        # or a failed OUTER envelope ({"status":"failed","result":{"status":
        # "complete"}}) was laundered into "complete". `_pp_ok` already checks the
        # OUTER status in {done,ok,complete} AND inner has no error — gate on it.
        if passed and _pp_ok(fin) and not fin_downgraded \
                and fin_status not in {"surfaced", "failed", "aborted", "blocked"}:
            out["final_status"] = "complete"
        else:
            out["final_status"] = "surfaced"
        _trace("stage_outcome_set", {
            "stage_id": stage_id, "final_status": out["final_status"],
            "stage_outcome": out.get("stage_outcome"), "smoke_status": out.get("smoke_status"),
            "producer": out.get("producer"), "cost_usd": out.get("cost_usd"),
        })
        return out
    except Exception as e:  # noqa: BLE001 — fail-soft; always release the lock
        out["error"] = repr(e)
        try:
            # F30: embed reason in summary_md (FinalizeRunSchema strips 'reason'/'project_path').
            abort_fin = cm("pp_harness", "finalize_run", {
                "run_id": run_id, "status": "aborted",
                "summary_md": f"drive_loop_error: {e!r}",
            }, squad_id=sq)
            # Don't claim the run was finalized unless the abort envelope itself
            # succeeded — a failed finalize_run leaves the project lock held, and
            # a false `finalized=True` hides that from postcheck's lock cleanup.
            out["finalized"] = isinstance(abort_fin, dict) and abort_fin.get("status") != "failed"
        except Exception:  # noqa: BLE001
            out["finalized"] = False
        out["final_status"] = "aborted"
        return out


def _best_of_n() -> int | None:
    """Operator opt-in: ``HYDRA_BEST_OF_N=<2..8>`` turns the headless engineering
    stage into a real best-of-N (N Claude candidates → judge each → Borda → merge
    winner). Unset / out-of-range → None (single-candidate + Reflexion×1, the
    default). Sequential here (no Task parallelism), so N× codegen cost + time."""
    raw = os.environ.get("HYDRA_BEST_OF_N")
    if not raw:
        return None
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return None
    return n if 2 <= n <= 8 else None


# Safety BOUND (not a scale assumption) on any single rubric dimension's
# contribution to `_rank_key`'s mean -- rubrics are documented as 0-1 or
# 0-10, but nothing upstream enforces that on an untrusted judge response.
# Clamping every dimension into this range BEFORE averaging is what makes
# the outcome (*1000) / smoke (+100) terms dominate ABSOLUTELY, for any
# input (see `_rank_key`'s docstring, cross-vendor judge finding, follow-up
# round, HIGH): with an unbounded mean, a sufficiently negative score could
# make a "pass" lose to a "revise", and an unbounded positive score could
# already only reach `min(mean, 999)` -- bounded above, but NOT below.
_SCORE_DIM_FLOOR = 0.0
_SCORE_DIM_CEIL = 10.0


def _rank_key(outcome: str, score: dict[str, Any], smoke_status: str) -> float:
    """Scalar rank for a best-of candidate. Verdict DOMINATES absolutely (scaled
    by 1000 so it outranks any rubric scale), then smoke-pass, then mean rubric
    score. A `fail` can never outrank a `revise`/`pass` regardless of score
    magnitude (rubrics may be 0-1 or 0-10; this is proven for ANY numeric
    input below, not just that documented range). Booleans (e.g.
    _cross_vendor) and non-numeric metadata fields (e.g. `_judge_tier`,
    `_rubric_id`) are excluded from the mean entirely -- they were never a
    scoring attempt.

    Cross-vendor judge finding (follow-up round, HIGH -- the ORIGINAL defect
    class of this whole thread, found on a path nothing else covered): a
    GENUINE float NaN/Infinity dimension (the judge model's own untrusted
    response -- `judge.dispatcher.dispatch_judge` refuses to even construct
    a `JudgeVerdict` carrying one via `find_non_finite_field`, but THIS
    module's independent best-of-N loop never routes its `score` dict
    through that or any other guard) poisons the ranking key that
    `sorted(eligible, key=lambda s: s["rank"], reverse=True)` uses to pick
    which candidate's CODE gets merged.

    Two DISTINCT bugs, both fixed here (cross-vendor judge finding,
    follow-up round, HIGH, both items):

    1. An EARLIER version of this fix simply EXCLUDED a non-finite
       dimension from the mean, the same treatment the isinstance filter
       gives a genuinely non-numeric value. That was wrong: excluding a bad
       dimension RAISES the mean of the remainder (`{0.9, NaN}` excluded ->
       mean 0.9, versus `{0.9, 0.3}` -> mean 0.6), so a candidate whose
       WORST dimension happened to come back non-finite could rank BETTER
       than one that was honestly scored low on that same dimension --
       "a candidate benefits from its worst dimension being unusable".
       Fixed by COUNTING a non-finite dimension AGAINST the candidate at
       the score FLOOR (`_SCORE_DIM_FLOOR`) instead of dropping it: it is
       still included in the mean's denominator, exactly like a genuine
       floor-value score would be. A poisoned dimension can therefore only
       ever hurt a candidate's rank, never help it -- this is the "ranking
       basis that cannot be gamed by omission" the finding asked for,
       chosen over refusing the whole candidate for the same reason the
       earlier (also-correct) reasoning gave: outcome and smoke still
       dominate this rank (see point 2), so a candidate should not be
       thrown out entirely over one bad rubric field.
       A non-numeric/bool value is still EXCLUDED, not floored: it was
       never a scoring attempt (Hydra's own bookkeeping fields like
       `_cross_vendor`/`_judge_tier`/`_rubric_id` live in this same dict),
       and floor-penalizing every candidate identically for its own
       metadata would be nonsensical, not a defect being closed.

    2. The "outcome/smoke dominate absolutely" claim was FALSE as
       previously written: `min(mean, 999)` bounds the mean ABOVE but not
       BELOW, so an unbounded negative score (nothing rejects a judge
       reporting a negative rubric value) could drag a "pass" (`2000 +
       mean`) below a "revise" (`1000 + mean'`), and an all-unusable
       candidate's neutral `mean=0.0` could outrank a genuinely-scored
       candidate with a valid negative mean. Fixed by clamping every
       INDIVIDUAL dimension into `[_SCORE_DIM_FLOOR, _SCORE_DIM_CEIL]`
       before averaging (not clamping the mean after the fact, which would
       let one wildly out-of-range dimension still skew the average of the
       others): the resulting mean is therefore ALWAYS in `[0, 10]`,
       dwarfed by the `*1000`/`+100` terms for any input whatsoever --
       verified below and in the accompanying test suite for negative,
       huge, and poisoned inputs together.

    A candidate left with NO scoring attempt at all (every value absent,
    non-numeric, or bool) contributes `mean = 0.0` -- the pre-existing
    NEUTRAL default, identical to a dimension floored for being non-finite,
    so it is never distinguishable from "scored the floor on everything".
    """
    base = {"pass": 2, "revise": 1, "fail": 0}.get(outcome, 0)
    dims: list[float] = []
    for v in (score or {}).values():
        if not isinstance(v, (int, float)) or isinstance(v, bool):
            continue  # not a scoring attempt: metadata, string, dict, bool, ...
        fv = float(v)
        if is_non_finite_float(fv):
            # Reported but unusable: counts AGAINST the candidate at the
            # floor (included in the mean), never simply dropped -- see
            # point 1 above.
            dims.append(_SCORE_DIM_FLOOR)
        else:
            dims.append(min(max(fv, _SCORE_DIM_FLOOR), _SCORE_DIM_CEIL))
    mean = (sum(dims) / len(dims)) if dims else 0.0
    # Redundant with the per-dimension clamp above by construction (mean of
    # values in [0, 10] is itself in [0, 10]) -- kept as an explicit,
    # self-documenting invariant at the return site rather than relying
    # solely on the loop above never changing.
    mean = min(max(mean, _SCORE_DIM_FLOOR), 999.0)
    return base * 1000.0 + (100.0 if smoke_status == "pass" else 0.0) + mean


def _drive_best_of_loop(
    dispatcher: Dispatcher, *, run_id: str, project_path: str, request_text: str,
    n: int, model_tier: str | None = None,
    judge_rubric_id: str | None = None, workflow_id: str | None = None,
    # MU16: optional budget state + repo_id for pre-candidate gates.
    # None = no gate (unit tests / callers that don't thread state).
    state: "HydraState | None" = None,
    repo_id: str | None = None,
    # B9: the real pp gate_type for this stage, threaded from the caller
    # (`_drive_pp_stage_loop`, already resolved via `_pp_gate_type`). None
    # falls through to the documented code_style DEFAULT.
    gate_type: str | None = None,
) -> dict[str, Any] | None:
    """Real best-of-N for the headless engineering stage (opt-in HYDRA_BEST_OF_N).

    start_best_of_stage(n) allocates N candidate worktrees; each is generated by
    Claude (``_drive_generate``, producer=claude in its own worktree) and judged
    via pp's gate routing; Borda picks the winner; archive_winner_and_losers
    merges it; teardown_candidates cleans up. Returns the same ``out`` shape as
    ``_drive_pp_stage_loop`` — or ``None`` when the best-of stage cannot be opened
    (the caller then falls back to the single-candidate path). Fail-soft: any
    exception finalizes the run aborted (lock released)."""
    sq = "engineering"
    # B9: resolve once; E2-25 default (code stage → code rubric, not spec)
    # unchanged when the caller carries no better signal.
    gate_type = _pp_gate_type("code", gate_type)
    judge_rubric_id = judge_rubric_id or _default_rubric_id(gate_type)
    os.environ.setdefault("PP_BROWSER_ENGINE", "playwright")
    cm = dispatcher.call_mcp
    out: dict[str, Any] = {
        "final_status": "aborted", "stage_outcome": None,
        # E2-38: the LAST recorded judge verdict for this stage ("pass"/
        # "revise"/"fail"), kept SEPARATE from ``stage_outcome`` because the
        # latter is overwritten with "surfaced" by the readiness / finalize
        # downgrades. The harvest gate reads THIS: output that no judge
        # passed must never land on the operator's current branch.
        "verdict_outcome": None,
        "attempt_id": None, "critique": "", "error": None, "finalized": False,
        "wrote_changes": False, "smoke_status": "skipped", "smoke_reason": "",
        "harvest_sha": None, "harvest_error": None, "changed_paths": [],
        # `unmeasured_count`: see the sequential drive loop's `out` dict --
        # same rejected-report auditability signal.
        "cost_usd": 0.0, "tokens_in": 0, "tokens_out": 0, "best_of_n": n,
        "unmeasured_count": 0,
        "smoke_excluded_candidates": [],
    }

    def _trace(kind: str, payload: dict[str, Any]) -> None:
        if not workflow_id:
            return
        try:
            from . import telemetry as _tel
            _tel.emit(Path(project_path), workflow_id, kind,
                      {"run_id": run_id, **payload})
        except Exception:  # noqa: BLE001
            pass

    # Open the best-of stage. pp requires a non-Claude judge vendor (codex)
    # reachable to open it; if it can't open, signal the caller to fall back to
    # the single-candidate path (return None) rather than abort the whole run.
    try:
        bo = _pp_inner(cm("pp_harness", "start_best_of_stage", {
            "run_id": run_id, "kind": "code",
            "gate_type": gate_type, "n": n,
        }, squad_id=sq))
    except Exception as e:  # noqa: BLE001
        _log.warning("start_best_of_stage raised (run=%s): %r", run_id, e)
        return None
    stage_id = bo.get("stage_id")
    candidates = bo.get("candidates") or []
    if not stage_id or not candidates:
        _log.warning("start_best_of_stage opened no candidates (run=%s): %r",
                     run_id, bo)
        return None

    try:
        base_prompt = _build_engineer_prompt(request_text, project_path)
        scored: list[dict[str, Any]] = []
        _budget_gate_fired = False  # P2: tracks MU16 between-candidate budget gate
        for c in candidates:
            ci_idx = int(c.get("candidate_index") or 0)
            wt = str(c.get("worktree_path") or project_path)
            slot = c.get("attempt_slot_id")
            pre = _worktree_dirty_set(wt)
            # MU16: pre-operation budget gate. Fires BEFORE the next expensive
            # generate so we never start a generation that would exceed the budget.
            # Between-candidates only (never mid-flight): a running generate is
            # always allowed to finish; we only skip the NEXT one.
            # _drive_pp_stage_loop is single-stage, so no inter-stage gate is
            # needed here — only this between-candidates gate applies.
            if state is not None:
                _is_fleet_budget = bool(
                    repo_id and repo_id in state.budget.repo_budgets
                )
                if _is_fleet_budget:
                    _bud_remaining = state.budget.repo_remaining(
                        repo_id)  # type: ignore[arg-type]
                    if _bud_remaining <= 0:
                        _trace("fleet.repo_budget_exhausted",
                               {"repo_id": repo_id, "candidate": ci_idx})
                        _log.warning(
                            "best-of: repo budget exhausted, skipping candidates "
                            "from %d (repo=%s, run=%s)", ci_idx, repo_id, run_id)
                        _budget_gate_fired = True
                        break
                else:
                    _bud_remaining = state.budget.usd_remaining
                    if _bud_remaining <= 0:
                        _trace("budget.candidates_skipped",
                               {"candidate": ci_idx, "remaining": _bud_remaining})
                        _log.warning(
                            "best-of: workflow budget exhausted, skipping candidates "
                            "from %d (run=%s)", ci_idx, run_id)
                        _budget_gate_fired = True
                        break
            # P2.2: heartbeat so a running dispatch shows forward motion in
            # trace.jsonl (a silent generate/judge is indistinguishable from a
            # hang and triggers premature kills).
            _trace("candidate.start", {"candidate": ci_idx, "n": n})
            _trace("gen.start", {"candidate": ci_idx, "n": n})
            gen, producer = _drive_generate(
                dispatcher, prompt=base_prompt, project_path=wt,
                model_tier=model_tier, sq=sq)
            gi = _pp_inner(gen)
            gen_text = str(gi.get("text") or "")
            # Resolved ONCE (see the sequential drive loop's identical
            # comment) and reused for the accumulator, `record_attempt`, and
            # the cost-unknown trace check below.
            _gen_cost, _gen_src = resolve_reported_cost(gi)
            _gen_tin = coerce_untrusted_count(gi.get("tokens_in"))
            _gen_tout = coerce_untrusted_count(gi.get("tokens_out"))
            out["cost_usd"] += _gen_cost
            out["tokens_in"] += _gen_tin
            out["tokens_out"] += _gen_tout
            # See the sequential drive loop's matching comment: trust
            # `coerce_untrusted_cost`'s own answer directly.
            if _gen_src == "unmeasured":
                out["unmeasured_count"] += 1
            out["producer"] = producer
            run_changed = _worktree_dirty_set(wt) - pre
            wrote = bool(run_changed)
            out["wrote_changes"] = out["wrote_changes"] or wrote
            gen_fail = _generate_failure_reason(gen, gen_text, wrote)
            _trace("gen.done", {"candidate": ci_idx, "n": n, "producer": producer,
                                "wrote": wrote, "failed": bool(gen_fail)})
            try:
                cm("pp_harness", "archive_artifact", {
                    "run_id": run_id,
                    "relative_path": f"code/candidate-{ci_idx}.md",
                    "bytes": (f"GENERATE FAILED: {gen_fail}\n\n{gen_text}"
                              if gen_fail else (gen_text or "(no summary)")),
                    "stage_id": stage_id, "kind": "code", "encoding": "utf8",
                }, squad_id=sq)
            except Exception:  # noqa: BLE001
                pass
            try:
                att = cm("pp_harness", "record_attempt", {
                    "stage_id": stage_id, "producer": producer,
                    "model_id": str(gi.get("model") or model_tier or f"{producer}-default"),
                    "tokens_in": _gen_tin,
                    "tokens_out": _gen_tout,
                    "cost_usd": _gen_cost,
                    "status": "error" if gen_fail else "ok",
                    **({"attempt_slot_id": slot} if slot else {}),
                    "notes": {"candidate_index": ci_idx},
                }, squad_id=sq)
                att_id = _pp_inner(att).get("attempt_id")
            except Exception:  # noqa: BLE001
                att_id = None
            if gen_fail:
                # MU14: emit trace when timeout/launch failure carries no cost.
                # Don't fabricate token numbers.
                if _gen_cost == 0.0 and _gen_tin == 0:
                    _trace("budget.cost_unknown_timeout", {"candidate": ci_idx})
                scored.append({"ci": ci_idx, "att": att_id, "outcome": "fail",
                               "rank": -1.0, "smoke": "skipped", "critique": gen_fail})
                continue
            # (A) R9: run the smoke BEFORE judging (it used to run after). Two
            # reasons: winner selection below can be smoke-aware (B), and the
            # judge is handed the real execution outcome (evidence appended to
            # judge_text) so it stops withholding pass for regression fear on a
            # candidate whose build/tests already passed.
            smoke_status, _smoke_reason = _run_smoke(
                dispatcher, project_path=wt, stage_id=stage_id)
            try:
                cm("pp_harness", "record_smoke_status", {
                    "stage_id": stage_id, "candidate_index": ci_idx,
                    "status": smoke_status,
                    "reason": (_smoke_reason or "best-of candidate smoke")[:300],
                }, squad_id=sq)
            except Exception:  # noqa: BLE001
                pass
            # Judge per pp's routing (identical policy to the single path).
            # B9: reuse the stage's real gate_type (resolved once above).
            gate_type_used = gate_type
            gate: dict[str, Any] = {}
            try:
                gate = _pp_inner(cm("pp_harness", "gate_eligible_judges", {
                    "gate_type": gate_type_used,
                    "generator_producer": producer,
                    "prompt_keywords": request_text[:1000],
                }, squad_id=sq))
            except Exception:  # noqa: BLE001
                gate = {}
            required_cross = bool(gate.get("required_cross_vendor", True))
            # B4: pull pp's own closing (cross-vendor) lane so its
            # preferred_producers feed the vendor-selection mapping below.
            _allowed_judges_list = gate.get("allowed_judges") or []
            _closing_lane = next(
                (j for j in _allowed_judges_list
                 if isinstance(j, dict) and j.get("closing")), None) or {}
            _pp_preferred_producers = _closing_lane.get("preferred_producers") or []
            # E2-25: versioned id + explicit fallback, same as the single path.
            _requested_rubric = str(gate.get("rubric_id") or judge_rubric_id)
            gate_rubric = _resolve_rubric_id(
                dispatcher, _requested_rubric,
                lambda base: _trace("engineering.rubric_unresolved",
                                    {"candidate": ci_idx, "requested": base}))
            rubric_body, rubric_fallback = _rubric_md_ex(gate_rubric, dispatcher)
            if rubric_fallback:
                _trace("engineering.rubric_fallback", {
                    "candidate": ci_idx, "requested": _requested_rubric,
                    "effective": gate_rubric,
                })
            judge_text = _judge_artifact_text(wt, sorted(run_changed), gen_text)
            # (A) Give the judge the candidate's real execution outcome.
            judge_text = judge_text + "\n\n" + _execution_evidence_md(
                wt, smoke_status, _smoke_reason)
            if (not required_cross) and producer == "claude":
                _trace("judge.start", {"candidate": ci_idx, "n": n,
                                       "vendor": "claude"})
                jci = _claude_critique(judge_text, rubric_body, wt)
                jp = "claude"
            else:
                # Mirrors the single-candidate path above and host_bridge.py:
                # the cross-vendor mapping only applies when actually
                # REQUIRED; otherwise the producer's own vendor self-judges.
                if required_cross:
                    judge_vendor_chain = _judge_vendor_chain(
                        producer, gate_type_used, _pp_preferred_producers)
                else:
                    judge_vendor_chain = [producer]
                jp = judge_vendor_chain[0]
                _critique_server = "pp_agy" if jp == "agy" else "pp_codex"
                _trace("judge.start", {"candidate": ci_idx, "n": n,
                                       "vendor": jp})
                jci = _pp_inner(cm(_critique_server, "critique", {
                    "artifact_text": judge_text, "rubric_md": rubric_body,
                    "cwd": wt, "timeout_ms": _judge_timeout_ms()}, squad_id=sq))
            _jci_cost, _jci_src = resolve_reported_cost(jci)
            out["cost_usd"] += _jci_cost
            out["tokens_in"] += coerce_untrusted_count(jci.get("tokens_in"))
            out["tokens_out"] += coerce_untrusted_count(jci.get("tokens_out"))
            # See the matching comment on the sequential drive loop's
            # critique accrual: trust `coerce_untrusted_cost`'s own answer
            # directly.
            if _jci_src == "unmeasured":
                out["unmeasured_count"] += 1
            parsed = jci.get("parsed") if isinstance(jci.get("parsed"), dict) else jci
            if not isinstance(parsed, dict):
                parsed = {}
            v_outcome = parsed.get("outcome") or parsed.get("verdict") or "revise"
            v_crit = parsed.get("critique_md") or parsed.get("critique") or ""
            _trace("judge.done", {"candidate": ci_idx, "n": n, "vendor": jp,
                                  "outcome": v_outcome})
            score = dict(parsed.get("score") or parsed.get("score_json") or {})
            cross_vendor = jp != producer
            score["_cross_vendor"] = cross_vendor
            score["_judge_tier"] = "cross_vendor" if required_cross else "same_vendor"
            if required_cross and not cross_vendor:
                score["_judge_degraded"] = True
            # E2-25: never ledger a rubric id whose body the judge never saw.
            score["_rubric_id"] = gate_rubric
            if rubric_fallback:
                score["_rubric_fallback"] = True
            # F26+M8: capture record_verdict success; failure on pass → downgrade.
            _bo_rv_ok = True
            if att_id:
                try:
                    cm("pp_harness", "record_verdict", {
                        "attempt_id": att_id, "judge_producer": jp,
                        "judge_model_id": str(jci.get("model") or f"{jp}-default"),
                        "outcome": v_outcome if v_outcome in {"pass", "revise", "fail"} else "revise",
                        "critique_md": str(v_crit)[:4000], "score_json": score,
                        "rubric_id": gate_rubric,
                    }, squad_id=sq)
                except Exception:  # noqa: BLE001
                    _bo_rv_ok = False
            if v_outcome == "pass" and not _bo_rv_ok:
                v_outcome = "revise"
            # F31: required cross-vendor but same-vendor judge → downgrade.
            if (required_cross and not cross_vendor) and v_outcome == "pass":
                v_outcome = "revise"
                score["_judge_degraded"] = True
            # (A) smoke already ran + was recorded above (before judging).
            scored.append({"ci": ci_idx, "att": att_id, "outcome": v_outcome,
                           "rank": _rank_key(v_outcome, score, smoke_status),
                           "smoke": smoke_status, "critique": v_crit})
            _trace("best_of.candidate", {
                "stage_id": stage_id, "candidate_index": ci_idx,
                "attempt_id": att_id, "producer": producer, "judge_producer": jp,
                "outcome": v_outcome, "smoke": smoke_status,
                "cross_vendor": cross_vendor})

        # (B) R9: smoke-aware selection. The smoke is a REAL install/build/test
        # execution; a candidate whose smoke FAILED can never merge (pp refuses
        # merge_status="smoke_failed"), so picking it over a smoke-PASS candidate
        # on judge preference alone discarded the whole stage (incidents
        # run_eawskOzIx3TS / run_fL4GeNrIRfaS, ~USD 26 of judged work lost).
        # When >=1 candidate passed smoke, restrict selection to that subset and
        # rank within it by the existing judge/Borda order. When NONE passed,
        # keep today's behavior (judge order over all) and let the post-selection
        # smoke veto (C) surface the stage.
        smoke_passed = [s for s in scored if s["smoke"] == "pass"]
        if smoke_passed:
            eligible = smoke_passed
            excluded_by_smoke = [s for s in scored if s["smoke"] != "pass"]
        else:
            eligible = scored
            excluded_by_smoke = []
        out["smoke_excluded_candidates"] = [
            {"ci": s["ci"], "smoke": s["smoke"]} for s in excluded_by_smoke
        ]
        if excluded_by_smoke:
            _log.info(
                "best-of: %d candidate(s) excluded by smoke (run=%s): %s",
                len(excluded_by_smoke), run_id, out["smoke_excluded_candidates"])
            _trace("best_of.smoke_excluded", {
                "stage_id": stage_id,
                "excluded": out["smoke_excluded_candidates"],
                "eligible": [s["ci"] for s in eligible]})

        # Rank + Borda: highest rank first; Borda aggregates the judge order.
        # Ranking/Borda operate over the smoke-eligible subset only (B), so a
        # smoke-fail candidate can never be resurrected by a high judge score.
        ranked = sorted(eligible, key=lambda s: s["rank"], reverse=True)
        ranking_atts = [s["att"] for s in ranked if s["att"]]
        cand_atts = [s["att"] for s in eligible if s["att"]]
        winner_att = ranking_atts[0] if ranking_atts else None
        if len(cand_atts) >= 2 and ranking_atts:
            try:
                br = _pp_inner(cm("pp_harness", "borda_count", {
                    "candidate_ids": cand_atts, "rankings": [ranking_atts],
                }, squad_id=sq))
                winner_att = br.get("winner") or winner_att
            except Exception:  # noqa: BLE001
                pass
        # Resolve the winner: trust Borda only when its id matches EXACTLY one
        # candidate (real pp returns unique attempt ids); otherwise fall back to
        # the top-RANKED candidate so a duplicate / missing id can't pick the
        # wrong one regardless of rank.
        winner = None
        if winner_att:
            matches = [s for s in eligible if s["att"] == winner_att]
            if len(matches) == 1:
                winner = matches[0]
        if winner is None:
            winner = ranked[0] if ranked else None
        if winner is None:
            if _budget_gate_fired and not scored:
                # P2: budget exhausted before any candidate completed — finalize
                # honestly as surfaced (not aborted) so the operator sees the real
                # reason. Gate trace events were already emitted above.
                out["error"] = "budget_exhausted"
                out["stage_outcome"] = "surfaced"
                try:
                    cm("pp_harness", "finalize_stage",
                       {"stage_id": stage_id, "status": "surfaced"}, squad_id=sq)
                except Exception:  # noqa: BLE001
                    pass
                _cand_paths = [
                    str(_c.get("worktree_path") or project_path)
                    for _c in sorted(
                        candidates,
                        key=lambda _c: int(_c.get("candidate_index") or 0),
                    )
                ]
                try:
                    cm("pp_harness", "teardown_candidates", {
                        "project_path": project_path,
                        "candidate_paths": _cand_paths,
                        "run_id": run_id, "stage_kind": "code",
                    }, squad_id=sq)
                except Exception:  # noqa: BLE001
                    pass
                try:
                    cm("pp_harness", "finalize_run", {
                        "run_id": run_id, "status": "surfaced",
                        "summary_md": "best-of: budget exhausted, no candidates scored",
                    }, squad_id=sq)
                    out["finalized"] = True
                except Exception:  # noqa: BLE001
                    out["finalized"] = False
                out["final_status"] = "surfaced"
                _trace("best_of.stage_outcome", {
                    "stage_id": stage_id, "final_status": "surfaced",
                    "n": n, "cost_usd": out.get("cost_usd"),
                    "reason": "budget_exhausted"})
                return out
            raise RuntimeError("best-of produced no candidates")

        out["attempt_id"] = winner["att"]
        out["stage_outcome"] = winner["outcome"]
        out["verdict_outcome"] = winner["outcome"]  # E2-38 harvest gate input
        out["critique"] = str(winner["critique"])[:1000]
        out["smoke_status"] = winner["smoke"]

        candidate_paths = [str(c.get("worktree_path") or project_path)
                           for c in sorted(candidates,
                                           key=lambda c: int(c.get("candidate_index") or 0))]

        # Finding 5: preliminary passed check WITHOUT merging yet.  The winner
        # merge (archive_winner_and_losers) is deferred until AFTER
        # readiness + finalize_stage succeed.  Merging first then downgrading
        # left surfaced code in the project tree — the gate order was inverted.
        passed = (winner["outcome"] == "pass" and winner["smoke"] == "pass"
                  and bool(winner.get("att")))
        if not passed and not out.get("error"):
            out["error"] = (f"best-of: winner outcome={winner['outcome']} "
                            f"smoke={winner['smoke']}")

        # Readiness preflight (same terminal-blocker handling as the single path).
        if passed:
            try:
                rd = _pp_inner(cm("pp_harness", "get_stage_finalize_readiness",
                                  {"stage_id": stage_id}, squad_id=sq))
            except Exception:  # noqa: BLE001
                rd = {}
            if rd.get("can_pass") is False:
                na = rd.get("next_action") or "not_ready"
                if na not in {"run_artifact_validate", "run_tdd_pre_check",
                              "run_tdd_post_check", "record_smoke_or_assertion"}:
                    passed = False
                    out["stage_outcome"] = "surfaced"
                    out["error"] = f"pp readiness: not ready (next_action={na})"

        # F26+M8: capture finalize_stage success; failure on pass → downgrade.
        _bo_fs_ok = True
        try:
            cm("pp_harness", "finalize_stage", {
                "stage_id": stage_id,
                "status": "passed" if passed else "surfaced",
                **({"winner_attempt_id": winner["att"]}
                   if (passed and winner["att"]) else {}),
            }, squad_id=sq)
        except Exception:  # noqa: BLE001
            _bo_fs_ok = False
        if passed and not _bo_fs_ok:
            passed = False
            out["stage_outcome"] = "surfaced"
            out["error"] = (out.get("error") or "") + \
                " finalize_stage RPC failed; stage downgraded to surfaced"

        # Merge winner worktree ONLY when still passing after readiness +
        # finalize_stage.  pp refuses the merge if the winner's recorded smoke
        # failed (merge_status="smoke_failed").
        merge_status = "skipped"
        if passed:
            try:
                aw = _pp_inner(cm("pp_harness", "archive_winner_and_losers", {
                    "run_id": run_id, "stage_id": stage_id, "stage_kind": "code",
                    "winner_candidate_index": int(winner["ci"]),
                    "candidate_paths": candidate_paths,
                }, squad_id=sq))
                merge_status = str(aw.get("merge_status") or "unknown")
                wdp = aw.get("winner_diff_path")
                if wdp:
                    out["changed_paths"] = sorted(set(out["changed_paths"]) | {wdp})
            except Exception as e:  # noqa: BLE001
                out["error"] = (out.get("error") or "") + \
                    f" archive_winner_and_losers failed: {e!r}"
                merge_status = "error"
            merge_ok = merge_status in {"merged", "copy"}
            if not merge_ok:
                passed = False
                out["stage_outcome"] = "surfaced"
                if "merge" not in (out.get("error") or ""):
                    out["error"] = (out.get("error") or "") + \
                        f" merge failed: {merge_status}"

        # Teardown candidate worktrees (best-effort; pp preserves artifacts
        # first). A non-ok teardown (preserve_failed / partial) means orphaned
        # worktrees or un-preserved artifacts — surface it (pp's contract says the
        # caller MUST). We do NOT discard a successfully-merged winner over a
        # cleanup gap, but we make the gap visible in out + the trace + the log.
        try:
            td = _pp_inner(cm("pp_harness", "teardown_candidates", {
                "project_path": project_path, "candidate_paths": candidate_paths,
                "run_id": run_id, "stage_kind": "code",
            }, squad_id=sq))
            td_status = str(td.get("teardown_status") or "ok")
            if td_status != "ok":
                out["teardown_status"] = td_status
                out["teardown_not_torn_down"] = td.get("not_torn_down") or []
                _log.warning(
                    "best-of teardown not clean (run=%s): status=%s not_torn_down=%s",
                    run_id, td_status, out["teardown_not_torn_down"])
        except Exception as e:  # noqa: BLE001
            out["teardown_status"] = "error"
            _log.warning("best-of teardown raised (run=%s): %r", run_id, e)

        td_note = (f" teardown={out['teardown_status']}"
                   if out.get("teardown_status") else "")
        # (B) R9: record which candidates the smoke gate excluded from selection.
        _excl = out.get("smoke_excluded_candidates") or []
        _excl_note = (
            f" smoke_excluded={[e['ci'] for e in _excl]}" if _excl else "")
        # F30: embed any error reason in summary_md.
        summary = (f"Headless best-of-{n}: winner candidate={winner['ci']} "
                   f"outcome={winner['outcome']} smoke={winner['smoke']} "
                   f"merge={merge_status}{td_note}{_excl_note}"
                   f"{f' :: {out['error']}' if out.get('error') and not passed else ''}.")
        fin = cm("pp_harness", "finalize_run", {
            "run_id": run_id, "status": "complete" if passed else "surfaced",
            "summary_md": summary,
        }, squad_id=sq)
        out["finalized"] = True
        fin_inner = _pp_inner(fin)
        fin_status = fin_inner.get("effective_status") or fin_inner.get("status")
        fin_downgraded = bool(fin_inner.get("downgraded"))
        if passed and _pp_ok(fin) and not fin_downgraded \
                and fin_status not in {"surfaced", "failed", "aborted", "blocked"}:
            out["final_status"] = "complete"
        else:
            out["final_status"] = "surfaced"
        _trace("best_of.stage_outcome", {
            "stage_id": stage_id, "final_status": out["final_status"],
            "winner_candidate": winner["ci"], "merge_status": merge_status,
            "n": n, "cost_usd": out.get("cost_usd")})
        return out
    except Exception as e:  # noqa: BLE001 — fail-soft; always release the lock
        out["error"] = repr(e)
        try:
            # F30: embed reason in summary_md (FinalizeRunSchema strips 'reason'/'project_path').
            abort_fin = cm("pp_harness", "finalize_run", {
                "run_id": run_id, "status": "aborted",
                "summary_md": f"best_of_error: {e!r}",
            }, squad_id=sq)
            out["finalized"] = (isinstance(abort_fin, dict)
                                and abort_fin.get("status") != "failed")
        except Exception:  # noqa: BLE001
            out["finalized"] = False
        out["final_status"] = "aborted"
        return out


# Industries (Constraints.industries / squad.yaml industries) that signal game
# work and auto-default engineering dispatch to a pair-programmer game team.
_GAME_INDUSTRIES: frozenset[str] = frozenset({
    "games", "game-development", "interactive-entertainment",
    "live-service-games", "mobile-games", "aaa-games", "indie-games", "esports",
})
# Originating squads whose handed-off engineering work defaults to a game team.
_GAME_ORIGIN_SQUADS: frozenset[str] = frozenset({"rlm-gaming"})
# The default pp team for auto-detected game work. rlm-gaming sets a more
# specific team (game-netcode-team / game-cert-team / …) explicitly via pp_team
# when the DEV_TASK warrants it; this is only the safety-net default.
_DEFAULT_GAME_TEAM = "game-feature-team"


def _resolve_pp_team(inbound: HydraEnvelope) -> tuple[str | None, str]:
    """Resolve the pair-programmer team for an engineering dispatch.

    Precedence (per operator decision: explicit + auto-default):
      1. An explicit ``inbound.pp_team`` (set by the orchestrator squad, e.g.
         rlm-gaming on a forwarded DEV_TASK) always wins.
      2. Otherwise auto-default to a game team when the work originates from a
         game squad (``origin_squad in _GAME_ORIGIN_SQUADS``) or the envelope's
         ``constraints.industries`` intersect ``_GAME_INDUSTRIES``.
      3. Otherwise ``None`` — the caller falls back to the engineering
         ``squad.yaml`` default (unchanged legacy behaviour).

    Returns ``(team_or_None, reason)``; ``reason`` is recorded in the
    SquadResult rationale for observability.
    """
    explicit = getattr(inbound, "pp_team", None)
    if explicit:
        return str(explicit), f"explicit pp_team={explicit!r}"
    origin = getattr(inbound, "origin_squad", None)
    industries: set[str] = set()
    try:
        raw = getattr(getattr(inbound, "constraints", None), "industries", None) or []
        industries = {str(i).strip().lower() for i in raw}
    except Exception:  # noqa: BLE001 — never crash dispatch on a malformed envelope
        industries = set()
    if origin in _GAME_ORIGIN_SQUADS or (industries & _GAME_INDUSTRIES):
        return _DEFAULT_GAME_TEAM, (
            f"auto-default game team (origin={origin!r}, "
            f"game_industries={sorted(industries & _GAME_INDUSTRIES)})"
        )
    return None, "no game signal; squad default"


def _maybe_write_claude_shim(project_path: str) -> None:
    """Backfill the tool-specific shim when AGENTS.md exists but CLAUDE.md does not."""
    root = Path(project_path)
    agents_md = root / "AGENTS.md"
    claude_md = root / "CLAUDE.md"
    if agents_md.is_file() and not claude_md.exists():
        claude_md.write_text("@AGENTS.md\n", encoding="utf-8")


# Directories every Hydra-dispatched target repo must gitignore + runner-exclude.
# `.harness/` is the pp harness's own worktree/lock/smoke-log directory
# (assumed-gitignored by _detect_smoke_command / _resolve_worktree_main_root
# above); `.hydra/` is where telemetry.py and host_bridge.py write per-project
# trace/cursor state regardless of where worktrees live.
_TARGET_IGNORE_DIRS: tuple[str, ...] = ("harness", "hydra")


def _gitignore_pattern_covers(line: str, dirname: str) -> bool:
    """True if a single (non-comment, non-blank) .gitignore ``line`` already
    covers ``.{dirname}/`` — either literally or via a broader glob pattern.
    """
    import fnmatch

    pat = line.strip()
    if not pat or pat.startswith("#"):
        return False
    # Normalize: drop a leading "!" (negation is a different concern — treat
    # conservatively as NOT covering, so we still add our own entry) and any
    # leading/trailing slashes / doubled-star anchors.
    if pat.startswith("!"):
        return False
    norm = pat
    for prefix in ("**/",):
        if norm.startswith(prefix):
            norm = norm[len(prefix):]
    for suffix in ("/**", "/"):
        if norm.endswith(suffix):
            norm = norm[: -len(suffix)]
    if norm.startswith("/"):
        norm = norm[1:]
    target = f".{dirname}"
    if norm == target:
        return True
    # Broader glob (e.g. ".*", ".h*") that would also match our target dir.
    try:
        if fnmatch.fnmatch(target, norm):
            return True
    except Exception:  # noqa: BLE001 — malformed pattern, don't crash scaffolding
        return False
    return False


def ensure_target_repo_ignores(project_path: str) -> None:
    """Idempotently ensure the target repo's ``.gitignore`` covers ``.harness/``
    and ``.hydra/``.

    hydra_core.squad_node._detect_smoke_command already *assumes* `.harness/`
    is gitignored in the target repo (see its RA-11 comment above); nothing
    previously created that entry, so greenfield repos violated the
    assumption. `.hydra/` is written unconditionally by telemetry.py /
    host_bridge.py, independent of worktree layout.

    - Creates ``.gitignore`` only when absent.
    - Appends to an existing ``.gitignore`` rather than overwriting it.
    - Does not add an entry that is already present verbatim, or already
      covered by a broader existing pattern (checked via ``_gitignore_pattern_covers``,
      an fnmatch-based heuristic — untested pattern shapes may not be recognized
      as covering).
    - Fail-soft: never raises. Callers must not let this abort a stage.
    """
    try:
        root = Path(project_path)
        gitignore = root / ".gitignore"
        existing_lines: list[str] = []
        if gitignore.is_file():
            try:
                existing_lines = gitignore.read_text(encoding="utf-8").splitlines()
            except Exception:  # noqa: BLE001
                existing_lines = []

        missing = [
            dirname for dirname in _TARGET_IGNORE_DIRS
            if not any(_gitignore_pattern_covers(ln, dirname) for ln in existing_lines)
        ]
        if not missing:
            return

        new_entries = [f".{dirname}/" for dirname in missing]
        if gitignore.is_file():
            # Append: preserve the existing file verbatim, add a newline
            # separator if the file doesn't already end with one.
            current = gitignore.read_text(encoding="utf-8")
            sep = "" if (not current or current.endswith("\n")) else "\n"
            addition = "\n".join(new_entries) + "\n"
            gitignore.write_text(current + sep + addition, encoding="utf-8")
        else:
            gitignore.write_text("\n".join(new_entries) + "\n", encoding="utf-8")
    except Exception:  # noqa: BLE001 — scaffolding must never abort the stage
        _log.warning("ensure_target_repo_ignores: fail-soft skip for %s", project_path, exc_info=True)


def _merge_bracket_list(list_text: str, new_entries: list[str]) -> tuple[str, bool]:
    """Merge ``new_entries`` (already-quoted source literals) into an existing
    ``[...]`` source-literal list body, skipping any already present.

    Returns ``(merged_body, changed)``. Best-effort textual merge — used for
    config-file source lists (JS/TOML array literals), never for real code
    execution.
    """
    to_add = [e for e in new_entries if e not in list_text]
    if not to_add:
        return list_text, False
    body = list_text.rstrip()
    if body.strip() == "":
        merged = ", ".join(to_add)
    else:
        trailing_comma = body.rstrip().endswith(",")
        sep = " " if trailing_comma else ", "
        merged = body + sep + ", ".join(to_add)
    return merged, True


def _find_matching_brace(text: str, open_idx: int) -> int | None:
    """Return the index of the ``}`` that matches the ``{`` at ``text[open_idx]``.

    None if the braces are unbalanced from that point on — callers must then
    leave the file untouched rather than guess where the block ends.
    """
    depth = 0
    for i in range(open_idx, len(text)):
        c = text[i]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return i
    return None


def _mask_js_strings_and_comments(text: str) -> str:
    """Return a SAME-LENGTH copy of ``text`` with the contents of string
    literals (``'...'``, ``"..."``, `` `...` ``) and comments (``// ...``,
    ``/* ... */``) blanked out to spaces (newlines preserved).

    Brace-counting and key-matching must run against this masked text, never
    the original — a ``}`` inside a string or comment (e.g. a filename like
    ``'./weird-}-name.ts'`` or a comment ``// TODO: nested block } here``) is
    not a real structural brace, and counting it as one truncates the actual
    block early, leaving a real top-level key outside the scanned span. That
    previously caused a duplicate ``exclude:``/``testPathIgnorePatterns:`` key
    to be inserted alongside the operator's real one.

    Length is preserved so indices computed against the masked text index
    identically into the original text (for extraction/insertion there).
    """
    out = list(text)
    i = 0
    n = len(text)
    quote: str | None = None
    while i < n:
        c = text[i]
        if quote is not None:
            if c == "\\" and i + 1 < n:
                out[i] = " "
                out[i + 1] = " "
                i += 2
                continue
            if c == quote:
                quote = None
            if c != "\n":
                out[i] = " "
            i += 1
            continue
        if c in ("'", '"', "`"):
            quote = c
            out[i] = " "
            i += 1
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "/":
            j = i
            while j < n and text[j] != "\n":
                out[j] = " "
                j += 1
            i = j
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "*":
            j = i
            while j < n and not (text[j] == "*" and j + 1 < n and text[j + 1] == "/"):
                if text[j] != "\n":
                    out[j] = " "
                j += 1
            if j < n:
                out[j] = " "
                if j + 1 < n:
                    out[j + 1] = " "
                j += 2
            i = j
            continue
        i += 1
    return "".join(out)


def _top_level_array_match(block_text: str, key: str):
    """Find a ``key: [...]`` assignment that is a DIRECT (brace-depth-0) child
    of ``block_text`` — not nested inside a further object, e.g.
    ``coverage: { exclude: [...] }`` inside a vitest ``test`` block, or
    ``optimizeDeps: { exclude: [...] }`` alongside (not inside) it. Returns
    the first such regex match, or None.

    ``block_text`` must already be the MASKED text (see
    ``_mask_js_strings_and_comments``) so brace/bracket punctuation inside
    strings or comments doesn't distort the depth count.
    """
    import re

    for m in re.finditer(re.escape(key) + r"\s*:\s*\[([^\]]*)\]", block_text):
        depth = block_text.count("{", 0, m.start()) - block_text.count("}", 0, m.start())
        if depth == 0:
            return m
    return None


def _count_top_level_array_keys(block_text: str, key: str) -> int:
    """Count depth-0 ``key: [...]`` matches in (masked) ``block_text``.

    Used as a belt-and-braces post-edit invariant: our own scaffolding must
    never leave a block with more than one top-level ``key`` — JS's
    later-key-wins semantics would silently discard whichever one we intended
    to keep, and strict toolchains reject duplicate object keys outright.
    """
    import re

    count = 0
    for m in re.finditer(re.escape(key) + r"\s*:\s*\[([^\]]*)\]", block_text):
        depth = block_text.count("{", 0, m.start()) - block_text.count("}", 0, m.start())
        if depth == 0:
            count += 1
    return count


def _ensure_vitest_excludes(cfg_path: Path) -> bool:
    """Extend a vitest/vite config's ``test.exclude`` with the harness/hydra
    globs. When a new ``test.exclude`` key is created (no ``test:`` block, or
    a ``test:`` block with no existing ``exclude`` array), it is seeded with
    ``...configDefaults.exclude`` so vitest's own defaults are preserved. When
    ``test.exclude`` already exists as an array, the new globs are merged into
    that array as-is — vitest defaults are not (re-)introduced, since an
    operator who wrote a bare array has already chosen to replace vitest's
    defaults, and doing so would be an unrequested rewrite of their config.

    Returns True if the file was modified. When a same-named ``exclude`` key
    exists elsewhere in the file (e.g. ``optimizeDeps.exclude``, or a nested
    ``test.coverage.exclude``) but not as a direct child of ``test``, this is
    disambiguated correctly: the direct child of ``test`` is targeted (created
    or merged into) and the other, unrelated ``exclude`` array is left
    byte-identical.

    This is a targeted textual merge, not a JS/TS parser, and genuine bail-out
    cases remain: when the block's braces can't be reliably delimited (see
    ``_find_matching_brace``), or when a shape outside the tested cases (e.g.
    a regex literal containing a quote, which the masker cannot distinguish
    from a string) defeats the masking, it returns False without writing
    rather than guessing — see the masking blind-spot test coverage below.
    """
    import re

    try:
        text = cfg_path.read_text(encoding="utf-8")
    except Exception:  # noqa: BLE001
        return False

    new_globs = ["'**/.harness/**'", "'**/.hydra/**'"]
    if all(g.strip("'") in text for g in ("**/.harness/**", "**/.hydra/**")):
        return False  # already covered

    original = text
    # All structural scanning (brace matching, key location) runs against a
    # masked copy so a `}` inside a string literal or comment can never be
    # mistaken for a real block boundary. Extraction/insertion still happens
    # against the real `text` at the same indices (masking preserves length).
    masked = _mask_js_strings_and_comments(text)

    test_block = re.search(r"\btest\s*:\s*\{", masked)
    if test_block is None:
        # No `test:` block — insert a minimal one right after the config's
        # opening object, using configDefaults so we still extend (not
        # replace) vitest's own excludes.
        opener = re.search(r"defineConfig\s*\(\s*\{", masked)
        if opener is None:
            return False
        insert_at = opener.end()
        insertion = (
            "\n  test: {\n"
            "    exclude: [...configDefaults.exclude, "
            "'**/.harness/**', '**/.hydra/**'],\n"
            "  },"
        )
        text = text[:insert_at] + insertion + text[insert_at:]
    else:
        # Bound the search to the `test: { ... }` block itself — a naive
        # unbounded search would happily match the FIRST `exclude:` array
        # anywhere after `test:`, including an unrelated `optimizeDeps.exclude`
        # sibling or a nested `test.coverage.exclude`. Brace-match the block
        # (on the masked text) and only look for a depth-0 (direct-child)
        # `exclude:` inside it.
        open_brace_idx = test_block.end() - 1
        close_idx = _find_matching_brace(masked, open_brace_idx)
        if close_idx is None:
            return False  # can't reliably delimit the block — leave it alone
        block_start = test_block.end()
        masked_block = masked[block_start:close_idx]

        excl = _top_level_array_match(masked_block, "exclude")
        if excl is not None:
            body_start = block_start + excl.start(1)
            body_end = block_start + excl.end(1)
            merged_body, changed = _merge_bracket_list(text[body_start:body_end], new_globs)
            if not changed:
                return False
            text = text[:body_start] + merged_body + text[body_end:]
        else:
            insertion = (
                "\n    exclude: [...configDefaults.exclude, "
                "'**/.harness/**', '**/.hydra/**'],"
            )
            text = text[:block_start] + insertion + text[block_start:]

    # Belt-and-braces: even with masked-text scanning, never write out a file
    # with two top-level `exclude:` keys inside `test:` — re-scan the edited
    # text and bail out (discard the whole edit, return False) rather than
    # risk a duplicate key. JS's later-key-wins semantics would silently
    # discard our own edit anyway, and strict toolchains reject duplicate
    # object keys outright.
    verify_masked = _mask_js_strings_and_comments(text)
    verify_test_block = re.search(r"\btest\s*:\s*\{", verify_masked)
    if verify_test_block is not None:
        v_open = verify_test_block.end() - 1
        v_close = _find_matching_brace(verify_masked, v_open)
        if v_close is not None:
            v_block = verify_masked[verify_test_block.end():v_close]
            if _count_top_level_array_keys(v_block, "exclude") > 1:
                return False

    # Ensure `configDefaults` is imported from 'vitest/config' whenever we
    # referenced it above.
    if "configDefaults.exclude" in text and "configDefaults" not in original:
        import_match = re.search(r"import\s*\{([^}]*)\}\s*from\s*['\"]vitest/config['\"]", text)
        if import_match is not None:
            names = import_match.group(1)
            if "configDefaults" not in names:
                new_names = names.rstrip() + ", configDefaults"
                text = text[:import_match.start(1)] + new_names + text[import_match.end(1):]
        else:
            text = "import { configDefaults } from 'vitest/config'\n" + text

    if text == original:
        return False
    try:
        cfg_path.write_text(text, encoding="utf-8")
    except Exception:  # noqa: BLE001
        return False
    return True


def _ensure_jest_excludes(cfg_path: Path) -> bool:
    """Merge ``testPathIgnorePatterns`` entries into a jest config file.

    Supports jest.config.js/.cjs/.mjs (regex text edit) and jest.config.json
    / a package.json ``"jest"`` block (real JSON edit).
    """
    import re

    new_globs_json = ["<rootDir>/.harness/", "<rootDir>/.hydra/"]

    if cfg_path.suffix == ".json" or cfg_path.name == "package.json":
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return False
        if cfg_path.name == "package.json":
            if not isinstance(data.get("jest"), dict):
                return False  # no jest config here — nothing to extend
            target = data["jest"]
        else:
            target = data
        existing = target.get("testPathIgnorePatterns")
        if existing is None:
            existing = []
        if not isinstance(existing, list):
            return False
        changed = False
        for g in new_globs_json:
            if not any(g in str(e) or str(e) in g for e in existing):
                existing.append(g)
                changed = True
        if not changed:
            return False
        target["testPathIgnorePatterns"] = existing
        try:
            # Strict: `data` is the operator's OWN package.json/jest.config
            # parsed whole and about to be rewritten whole. If some
            # unrelated field in it is non-finite we refuse to write it back
            # rather than silently substitute a null into a file we don't
            # own the schema of -- the existing broad `except Exception`
            # here already treats that refusal exactly like any other
            # write failure (skip this run's edit, leave the file
            # untouched, `changed` state is simply not persisted).
            cfg_path.write_text(
                dumps_strict(data, label=f"jest config at {cfg_path}", indent=2) + "\n",
                encoding="utf-8",
            )
        except Exception:  # noqa: BLE001
            return False
        return True

    # jest.config.js/.cjs/.mjs — best-effort regex text edit.
    try:
        text = cfg_path.read_text(encoding="utf-8")
    except Exception:  # noqa: BLE001
        return False
    new_globs = ["'/.harness/'", "'/.hydra/'"]
    if all(g.strip("'") in text for g in ("/.harness/", "/.hydra/")):
        return False

    # Bound the search to the exported config object itself — an unbounded
    # search could match a `testPathIgnorePatterns:` nested inside an
    # unrelated sub-object (e.g. per-project entries under `projects: [...]`)
    # and merge into the wrong scope. Brace-match the object (on masked text,
    # so a `}` inside a string/comment can't truncate the block early) and
    # only accept a depth-0 (direct-child) match inside it.
    masked = _mask_js_strings_and_comments(text)
    opener = re.search(r"module\.exports\s*=\s*\{", masked)
    if opener is None:
        opener = re.search(r"export\s+default\s*\{", masked)
    if opener is None:
        return False
    open_brace_idx = opener.end() - 1
    close_idx = _find_matching_brace(masked, open_brace_idx)
    if close_idx is None:
        return False  # can't reliably delimit the object — leave it alone
    block_start = opener.end()
    masked_block = masked[block_start:close_idx]

    match = _top_level_array_match(masked_block, "testPathIgnorePatterns")
    if match is not None:
        body_start = block_start + match.start(1)
        body_end = block_start + match.end(1)
        merged_body, changed = _merge_bracket_list(text[body_start:body_end], new_globs)
        if not changed:
            return False
        text = text[:body_start] + merged_body + text[body_end:]
    else:
        insertion = (
            "\n  testPathIgnorePatterns: ['/.harness/', '/.hydra/'],"
        )
        text = text[:block_start] + insertion + text[block_start:]

    # Belt-and-braces: never leave the config with two top-level
    # `testPathIgnorePatterns:` keys — re-scan the edited text and bail out
    # (discard the whole edit) rather than risk a duplicate key.
    verify_masked = _mask_js_strings_and_comments(text)
    v_opener = re.search(r"module\.exports\s*=\s*\{", verify_masked)
    if v_opener is None:
        v_opener = re.search(r"export\s+default\s*\{", verify_masked)
    if v_opener is not None:
        v_open = v_opener.end() - 1
        v_close = _find_matching_brace(verify_masked, v_open)
        if v_close is not None:
            v_block = verify_masked[v_opener.end():v_close]
            if _count_top_level_array_keys(v_block, "testPathIgnorePatterns") > 1:
                return False

    try:
        cfg_path.write_text(text, encoding="utf-8")
    except Exception:  # noqa: BLE001
        return False
    return True


def _ensure_pytest_norecursedirs(cfg_path: Path) -> bool:
    """Merge ``.harness`` / ``.hydra`` into an existing ``norecursedirs`` (or
    create the option minimally) in ``pyproject.toml`` / ``pytest.ini`` /
    ``setup.cfg``. Best-effort text edit — a targeted regex against
    single-line ``norecursedirs = [...]`` / ``norecursedirs = ...`` forms
    avoids reformatting the file, but it is not a TOML/INI parser: multiline
    or commented variants of the option are outside the tested shapes and are
    not guaranteed to be recognized.
    """
    import re

    try:
        text = cfg_path.read_text(encoding="utf-8")
    except Exception:  # noqa: BLE001
        return False

    new_dirs = [".harness", ".hydra"]

    if cfg_path.name == "pyproject.toml":
        section = re.search(r"\[tool\.pytest\.ini_options\]", text)
        if section is None:
            return False  # no pytest config section — nothing to extend
        # Look for norecursedirs = [ ... ] within this section (up to the
        # next `[section]` header or EOF).
        rest = text[section.end():]
        next_section = re.search(r"\n\[", rest)
        section_body_end = section.end() + (next_section.start() if next_section else len(rest))
        match = re.search(r"norecursedirs\s*=\s*\[([^\]]*)\]", text[section.end():section_body_end])
        if match is not None:
            body_start = section.end() + match.start(1)
            body_end = section.end() + match.end(1)
            quoted_new = [f'"{d}"' for d in new_dirs]
            merged_body, changed = _merge_bracket_list(text[body_start:body_end], quoted_new)
            if not changed:
                return False
            text = text[:body_start] + merged_body + text[body_end:]
        else:
            quoted = ", ".join(f'"{d}"' for d in new_dirs)
            insertion = f'\nnorecursedirs = [{quoted}]\n'
            text = text[:section.end()] + insertion + text[section.end():]
    elif cfg_path.name in ("pytest.ini", "setup.cfg"):
        # pytest.ini declares its options under `[pytest]`; setup.cfg namespaces
        # them under `[tool:pytest]` (a bare `[pytest]` is never read there).
        # Using the wrong header would silently no-op every real setup.cfg.
        header = r"\[tool:pytest\]" if cfg_path.name == "setup.cfg" else r"\[pytest\]"
        section = re.search(header, text)
        if section is None:
            return False
        rest = text[section.end():]
        next_section = re.search(r"\n\[", rest)
        section_body_end = section.end() + (next_section.start() if next_section else len(rest))
        match = re.search(r"norecursedirs\s*=\s*(.*)", text[section.end():section_body_end])
        if match is not None:
            line_start = section.end() + match.start(1)
            line_end = section.end() + match.end(1)
            existing_line = text[line_start:line_end]
            to_add = [d for d in new_dirs if d not in existing_line]
            if not to_add:
                return False
            new_line = existing_line.rstrip() + " " + " ".join(to_add)
            text = text[:line_start] + new_line + text[line_end:]
        else:
            insertion = f"\nnorecursedirs = {' '.join(new_dirs)}\n"
            text = text[:section.end()] + insertion + text[section.end():]
    else:
        return False

    try:
        cfg_path.write_text(text, encoding="utf-8")
    except Exception:  # noqa: BLE001
        return False
    return True


def ensure_target_repo_test_excludes(project_path: str) -> None:
    """Extend the target repo's own test-runner config (vitest/vite, jest, or
    pytest — whichever it actually uses) to exclude ``.harness/`` and
    ``.hydra/``.

    Addresses the 62-vs-31 doubled-test-count failure mode: `_detect_smoke_command`
    globs the whole project tree, so a harness worktree copy under
    `.harness/worktrees/attended-*` gets re-collected as a second, stale copy
    of the same suite — silently letting a *deleted* test keep "passing" from
    the old copy.

    Only touches a config file that already exists on disk (vitest/vite
    config, jest config, `package.json`'s `jest` block, or `pyproject.toml`
    / `pytest.ini` / `setup.cfg`). This function never creates a new config
    file — a repo with a recognizable test-runner marker (e.g. a `jest` dep)
    but no config file yet, or a repo using none of vitest/jest/pytest, is
    left untouched, without error. Fail-soft: never raises.
    """
    try:
        root = Path(project_path)

        for name in (
            "vitest.config.ts", "vitest.config.js", "vitest.config.mjs", "vitest.config.cjs",
            "vite.config.ts", "vite.config.js", "vite.config.mjs", "vite.config.cjs",
        ):
            cfg = root / name
            if cfg.is_file():
                _ensure_vitest_excludes(cfg)
                break  # extend the first one found; don't double-patch a pair

        for name in ("jest.config.js", "jest.config.cjs", "jest.config.mjs", "jest.config.json"):
            cfg = root / name
            if cfg.is_file():
                _ensure_jest_excludes(cfg)
                break
        else:
            pkg = root / "package.json"
            if pkg.is_file():
                try:
                    has_jest = isinstance(json.loads(pkg.read_text(encoding="utf-8")).get("jest"), dict)
                except Exception:  # noqa: BLE001
                    has_jest = False
                if has_jest:
                    _ensure_jest_excludes(pkg)

        for name in ("pyproject.toml", "pytest.ini", "setup.cfg"):
            cfg = root / name
            if cfg.is_file():
                if _ensure_pytest_norecursedirs(cfg):
                    break
    except Exception:  # noqa: BLE001 — scaffolding must never abort the stage
        _log.warning("ensure_target_repo_test_excludes: fail-soft skip for %s", project_path, exc_info=True)


def _via_mcp(
    state: HydraState,
    pack: SquadPack,
    inbound: HydraEnvelope,
    dispatcher: Dispatcher,
    *,
    collect_open_runs: list | None = None,
) -> SquadResult:
    """Wire into the pair-programmer harness (engineering squad).

    Invocation contract from `squad.yaml.invoke`:
        mode: pp_run | pp_team | pp_best_of | pp_review
        default_team: feature-team
        forum_for_review: change-advisory-board
        model_tier: (optional) haiku | sonnet | opus | fable | deep

    WS9 — model_tier propagation:
        Effective tier = (inbound.model_tier if present) else
                         invoke.get("model_tier") else None.
        Validated via normalize_tier; unknown tier -> failed SquadResult (fail-closed).
        "fable" / "deep" -> FORCE mode="pp_team" + team="deep-reasoning-team".
        Fable is reachable ONLY by explicit tier; no automatic escalation.
        Other tiers (haiku/sonnet/opus): keep existing mode/team; tier is
        recorded in the SquadResult rationale for observability only (pp's
        start_run schema does not accept a raw model_tier arg).
    """
    from .tiers import normalize_tier, FABLE_TIERS

    invoke = pack.invoke or {}
    mode = invoke.get("mode", "pp_run")

    # WS9: resolve effective model_tier. Envelope wins over squad.yaml default.
    # Fix 1: use `is not None` guard so that an empty-string inbound tier ("") is
    # treated as an explicit (invalid) value rather than falling through to the
    # squad.yaml default — empty string is fail-closed, not silently ignored.
    inbound_tier = getattr(inbound, "model_tier", None)
    raw_tier = inbound_tier if inbound_tier is not None else invoke.get("model_tier")
    try:
        effective_tier = normalize_tier(raw_tier)
    except ValueError as tier_err:
        return SquadResult(
            envelopes=[], artifacts=[], status="failed",
            rationale=f"unknown model_tier={raw_tier!r}: {tier_err}",
        )

    # Repo-targeting: resolve target_repo_id FIRST, before reading any
    # invoke["project_path"] from squad.yaml — the registry is the only
    # authoritative path source when a repo override is requested.
    # resolve_repo_path is called immediately before dispatch (minimal TOCTOU
    # window) and the registry dirs are operator-trusted config, not user input.
    # A rejected id (unknown key, raw path, git verification failure, base
    # escape) short-circuits the dispatch with a "failed" result rather than
    # silently falling back to the default CWD.
    # Repo-targeting is only honoured for the engineering squad — other mcp
    # squads (e.g. executive) must not be retargeted via this mechanism.
    # resolve_repo_path is called immediately before dispatch (minimal TOCTOU
    # window); registry dirs are operator-trusted sibling repos so an attacker
    # who can swap those dirs already owns the host — no further mitigation needed.
    target_repo_id = getattr(inbound, "target_repo_id", None)
    target_repo_subpath = getattr(inbound, "target_repo_subpath", None)
    _repo_target_source: str | None = "envelope" if target_repo_id else None
    # B10: when the envelope itself carries no target_repo_id, fall back to
    # the workflow's already-resolved target (state.target_repo_id /
    # state.target_repo_subpath). Only PRD/DEV_TASK/CSuiteDecisionPacket-style
    # envelopes with an explicit target_repo_id skip this fallback — PRD and
    # ARCH_RFC schemas have no target_repo_id field at all, so without this
    # fallback they could never reach engineering dispatch even when the
    # workflow was planned with an explicit --repo <id>. The envelope value
    # always wins when present; this is strictly a fallback, and it is
    # resolved through the SAME resolve_repo_project_path call (and the same
    # failure handling below) as an envelope-level target, so an invalid
    # workflow-level id fails exactly the same way.
    if not target_repo_id and pack.slug == "engineering" and state.target_repo_id:
        target_repo_id = state.target_repo_id
        target_repo_subpath = state.target_repo_subpath
        _repo_target_source = "workflow"
    if target_repo_id and pack.slug == "engineering":
        from hydra_core.repo_registry import resolve_repo_project_path
        try:
            project_path = str(resolve_repo_project_path(target_repo_id, target_repo_subpath))
            if target_repo_subpath:
                Path(project_path).mkdir(parents=True, exist_ok=True)
        except Exception as e:
            return SquadResult(
                envelopes=[], artifacts=[], status="failed",
                rationale=(
                    "repo-targeting rejected "
                    f"target_repo_id={target_repo_id!r} "
                    f"target_repo_subpath={target_repo_subpath!r} "
                    f"(source={_repo_target_source}): {e}"
                ),
            )
        # Breadcrumb: record which source (envelope vs workflow) supplied the
        # resolved target, so a future ledger reader can tell them apart.
        try:
            from . import telemetry as _tel
            _tel.emit(
                Path(project_path), state.workflow_id, "repo_target_resolved",
                {
                    "target_repo_id": target_repo_id,
                    "target_repo_subpath": target_repo_subpath,
                    "source": _repo_target_source,
                },
            )
        except Exception:  # noqa: BLE001 — never abort dispatch on a trace write
            pass
    elif pack.slug == "engineering":
        # WS1-E: the engineering squad must never silently fall back to the
        # Hydra cwd. squad.yaml's `invoke.project_path` is a non-engineering
        # config knob (see the branch below); engineering dispatch requires
        # an explicit, resolved target_repo_id — surfaced here as a failed
        # result rather than proceeding against an unintended tree. The
        # attended path enforces the same contract earlier (node_planner's
        # HITL, before any worktree is cut); this covers the legacy/detached
        # `_via_mcp` dispatch path.
        from hydra_core.repo_registry import unknown_repo_hitl_fields
        return SquadResult(
            envelopes=[], artifacts=[], status="failed",
            rationale=(
                "engineering dispatch has no resolved target repo (no "
                "target_repo_id on the envelope or workflow). "
                + unknown_repo_hitl_fields("<repo-id>")["remediation"]
            ),
        )
    else:
        # No repo override, non-engineering mcp squad — use the trusted
        # operator config from squad.yaml, with ${project_root} -> cwd.
        project_path = invoke.get("project_path") or str(state.workflow_id and __import__("pathlib").Path.cwd())
        if "${project_root}" in str(project_path):
            project_path = str(__import__("pathlib").Path.cwd())

    # WS9: Fable routing — explicit tier="fable"/"deep" forces deep-reasoning-team.
    # This is the ONLY path to Fable; no auto-escalation is performed here.
    #
    # Fix 6: Reserve "deep-reasoning-team". The squad.yaml default_team is checked
    # AFTER tier routing. If the default_team happens to be "deep-reasoning-team"
    # but the effective tier is NOT fable/deep, we REJECT rather than silently
    # routing to the Fable team without an explicit tier. Match is case- and
    # whitespace-insensitive so minor config variants are caught.
    _DEEP_TEAM = "deep-reasoning-team"

    if effective_tier in FABLE_TIERS:
        mode = "pp_team"
        fable_team = _DEEP_TEAM
        resolved_team: str | None = None
        team_reason = "fable/deep tier -> deep-reasoning-team"
    else:
        fable_team = None  # not a Fable dispatch
        # Game-team routing (explicit pp_team or auto-default for game work).
        # A resolved team forces team-mode and overrides the squad.yaml default;
        # a None result preserves the legacy mode/default_team behaviour.
        resolved_team, team_reason = _resolve_pp_team(inbound)
        if resolved_team is not None:
            mode = "pp_team"

    # Fix 6 guard: if default_team points at the reserved Fable team but no fable
    # tier was given, reject — the deep-reasoning-team is only reachable via an
    # explicit fable/deep tier. Only relevant when we'd fall back to the
    # squad.yaml default_team (no fable team, no resolved game team).
    if fable_team is None and resolved_team is None and mode == "pp_team":
        default_team = (invoke.get("default_team") or "").strip().lower()
        if default_team == _DEEP_TEAM:
            return SquadResult(
                envelopes=[], artifacts=[], status="failed",
                rationale=(
                    f"deep-reasoning-team requires model_tier=fable/deep; "
                    f"current effective_tier={effective_tier!r}. "
                    "Set model_tier=fable in the dispatch envelope or squad.yaml invoke."
                ),
            )

    from .state import fold_acceptance_criteria_into_request_text
    _raw_objective_text = (
        getattr(inbound, "instructions", None)
        or getattr(inbound, "summary", None)
        or getattr(inbound, "objective", "")
        or str(inbound.model_dump())
    )
    # Hydra#69 follow-up defect 6: fold the dispatched task's own
    # `acceptance_criteria` into the request text, the SAME way the attended
    # request builder does (cli.py, defect E) — carried onto the shared
    # `CSuiteDecisionPacket` by `_build_payload` (supervisor.py).
    args = {
        "request_text": fold_acceptance_criteria_into_request_text(
            _raw_objective_text, getattr(inbound, "acceptance_criteria", None)),
        "project_path": project_path,
        "mode": "single" if mode == "pp_run" else ("team" if mode == "pp_team" else "single"),
    }
    if mode == "pp_team":
        # Precedence: Fable tier -> deep-reasoning-team; else a resolved game
        # team (explicit pp_team or auto-default); else the squad.yaml default.
        args["team"] = fable_team or resolved_team or invoke.get("default_team")
    if mode == "pp_best_of":
        args["mode"] = "best_of"
        args["n"] = 3
    if mode == "pp_review":
        args["mode"] = "review"
        args["forum"] = invoke.get("forum_for_review")
    # Drop None values — pp schema rejects them.
    args = {k: v for k, v in args.items() if v is not None}
    # RA-12b: thread Hydra provenance into the pp daemon's start_run call so
    # every run row carries hydra_workflow_id (v7 schema, harness-server.ts
    # lines 85-88). The pp DB indexes hydra_workflow_id for cost attribution
    # (MU16 gate) and eights provenance writes. All four fields are optional
    # on the pp start_run schema — absence is the standalone case.
    # hydra_workflow_id is the load-bearing identifier (required for context
    # parsing); the other three are enrichment and may be absent on bare envelopes.
    args["hydra_workflow_id"] = str(state.workflow_id)
    _hctx_env_id = getattr(inbound, "id", None)
    if _hctx_env_id is not None:
        args["hydra_envelope_id"] = str(_hctx_env_id)
    _hctx_origin = getattr(inbound, "origin_squad", None)
    if _hctx_origin:
        args["hydra_origin_squad"] = str(_hctx_origin)
    # Hydra#69 follow-up defect 6: a plan-step task's OWN envelope_type
    # (PRD/ARCH_RFC/DEV_TASK — propagated onto the packet by `_build_payload`
    # as `inbound.envelope_type`, the same field cli.py's attended path
    # reads via `getattr(task, "envelope_type", None)`) wins over the
    # packet's own literal `type` ("C_SUITE_DECISION_PACKET" — that names
    # the ENVELOPE WRAPPER, not the work item's originating stage, and was
    # never a meaningful `hydra_envelope_type` value for the attended path
    # either).
    _hctx_type = getattr(inbound, "envelope_type", None) or getattr(inbound, "type", None)
    if _hctx_type:
        args["hydra_envelope_type"] = str(_hctx_type)
    # WS9: record effective tier in rationale for observability.
    # Do NOT pass model_tier as an arg — pp's start_run schema rejects unknown args.
    try:
        result = dispatcher.call_mcp("pp_harness", "start_run", args,
                                     squad_id=pack.slug)
    except Exception as e:
        return SquadResult(
            envelopes=[], artifacts=[], status="failed",
            rationale=f"pp_harness unreachable: {e!r}",
        )

    # MCP results come back as {"status":"done","tool":"start_run","result":{...}}
    inner = result.get("result", result) if isinstance(result, dict) else {}
    run_id = (inner or {}).get("run_id") if isinstance(inner, dict) else None
    pp_status = result.get("status", "unknown") if isinstance(result, dict) else "unknown"
    # 7b: workflow/envelope metadata block from pp's start_run response. Prepended
    # to request_text so BOTH generators (_run_claude_cli and pp_codex.generate)
    # receive it via _build_engineer_prompt inside _drive_pp_stage_loop.
    _hctx_block: str | None = (inner or {}).get("hydra_context_block") if isinstance(inner, dict) else None

    # B7: register the pp run on state so node_postcheck can finalize-abort it
    # if the workflow surfaces. start_run acquired <project>/.harness/.lock and
    # the pp daemon will only release on a matching finalize_run. Without this
    # registration a supervisor crash leaves the lock orphaned past the pp-side
    # TTL — the failure surface the bootstrap session hit twice. We register
    # whenever pp returned a run_id, regardless of pp_status; even a "done"
    # response means the run row exists in pp's db and the lock is held until
    # finalize.
    if run_id and isinstance(run_id, str) and project_path:
        try:
            _entry: dict[str, str] = {"run_id": run_id, "project_path": str(project_path)}
            if collect_open_runs is not None:
                # Fleet path: caller owns a per-task collector; the fleet merges
                # all collectors into state.open_pp_runs in the MAIN thread after
                # the parallel join so workers never mutate shared state.
                collect_open_runs.append(_entry)
            else:
                # Sequential / non-fleet path: mutate state directly (safe —
                # single-threaded node_dispatch context).
                state.open_pp_runs.append(_entry)
        except Exception:  # noqa: BLE001 — never crash dispatch on state writes
            pass

    if run_id and isinstance(run_id, str) and pp_status == "done" and project_path:
        try:
            dispatcher.call_mcp(
                "pp_harness",
                "ensure_agents_md",
                {"project_path": str(project_path)},
                squad_id=pack.slug,
            )
            _maybe_write_claude_shim(str(project_path))
        except Exception:  # noqa: BLE001 — AGENTS/CLAUDE bootstrap is fail-soft
            pass
        ensure_target_repo_ignores(str(project_path))
        ensure_target_repo_test_excludes(str(project_path))

    # Headless drive loop: the live CLI / fleet dispatcher sets drive_pp_loop so
    # the engineering squad DRIVES pp to actual code generation (start_run alone
    # only scaffolds). On the skill path drive_pp_loop is absent/False and we
    # keep the legacy "scaffold + return running" behavior unchanged.
    loop_outcome: dict[str, Any] | None = None
    # `is True` (not just truthy) so a Mock/stub dispatcher whose attribute
    # access auto-vivifies a truthy object does NOT accidentally engage the
    # loop. Real callers (cli.py live path, fleet factory) set a literal True.
    if getattr(dispatcher, "drive_pp_loop", False) is True and run_id and pp_status == "done":
        _raw_request_text = str(args.get("request_text", ""))
        _eff_request_text = (
            f"{_hctx_block}\n\n{_raw_request_text}" if _hctx_block else _raw_request_text
        )
        loop_outcome = _drive_pp_stage_loop(
            dispatcher,
            run_id=str(run_id),
            project_path=str(project_path),
            request_text=_eff_request_text,
            model_tier=effective_tier,
            workflow_id=str(getattr(inbound, "workflow_id", "") or ""),
            invoke_mode=mode,
            state=state,
            repo_id=target_repo_id,
            # B9: real gate_type derived from the dispatched envelope's type
            # (PRD/ARCH_RFC/DEV_TASK/HANDOFF), not a hardcoded literal.
            gate_type=_gate_type_for_envelope(_hctx_type),
        )
        # The loop already finalized the run (complete/surfaced/aborted) → the
        # project lock is released. Drop the ledger entry so node_postcheck's
        # abort path does not double-finalize a closed run.
        if loop_outcome.get("finalized"):
            _drop_open_run(state, collect_open_runs, str(run_id))
        # Drive the downstream harvest + status mapping off the loop's result.
        pp_status = loop_outcome.get("final_status", pp_status)

    # Worktree handoff: when the inbound envelope ran on its own project_path
    # (i.e. the planner allocated a worktree per the pp_harness_project_lock
    # rule) and pp-harness reported a terminal status, harvest the archived
    # artifacts into the project tree and commit them. Without this, work
    # products end up stranded in <project>/.harness/<run_id>/ and are never
    # visible on a branch — Discovery agent E2's research artifacts hit this
    # exact failure mode in the bootstrap session.
    commit_sha: str | None = None
    preserved_branch: str | None = None
    preserved_reason: str | None = None
    # Harvest when pp reported a terminal status, OR when the drive loop reports
    # codex wrote changes (covers the case where codex produced good code but its
    # own commit was blocked by the workspace-write sandbox — the harness must
    # land those edits itself, outside the sandbox).
    wrote = bool(loop_outcome and loop_outcome.get("wrote_changes"))
    if run_id and project_path and (pp_status in {"done", "complete", "surfaced"} or wrote):
        try:
            # E2-38: the harvest may only touch the CURRENT branch when the run
            # finished AND its last judge verdict passed. Everything else —
            # surfaced, revise/fail, no verdict recorded — is preserved on
            # hydra/harvest/<run_id> instead. `verdict_outcome` is None on the
            # legacy scaffold-only path (no drive loop ran), which the gate
            # correctly reads as "not passed".
            harvest = harvest_pp_run_artifacts(
                project_path=str(project_path),
                run_id=str(run_id),
                workflow_id=inbound.workflow_id,
                changed_paths=(loop_outcome or {}).get("changed_paths"),
                pp_status=pp_status,
                verdict_outcome=(loop_outcome or {}).get("verdict_outcome"),
            )
            harvest = harvest if isinstance(harvest, dict) else {}
            if harvest.get("preserved"):
                preserved_branch = harvest.get("branch")
                preserved_reason = harvest.get("reason")
                _log.info(
                    "harvest PRESERVED run=%s branch=%s reason=%s sha=%s",
                    run_id, preserved_branch, preserved_reason,
                    harvest.get("sha") or "none",
                )
            else:
                # Only a direct, judged-pass commit reports a commit_sha — a
                # preserved sha lives on a side branch and must never be read
                # as "this landed on the operator's branch".
                commit_sha = harvest.get("sha")
                _log.info("harvest committed run=%s sha=%s", run_id, commit_sha or "none")
            if loop_outcome is not None:
                loop_outcome["harvest_sha"] = commit_sha
                loop_outcome["harvest_preserved_branch"] = preserved_branch
                loop_outcome["harvest_preserved_reason"] = preserved_reason
        except Exception as e:  # noqa: BLE001 — never crash dispatch on a git failure
            commit_sha = None
            if loop_outcome is not None:
                loop_outcome["harvest_error"] = repr(e)[:300]
            _log.warning("harvest failed for run=%s: %r", run_id, e)

    # Status mapping. Drive-loop runs report a terminal final_status; legacy
    # scaffold-only dispatch reports "running" (the pp daemon owns the rest).
    if loop_outcome is not None:
        fs = loop_outcome.get("final_status")
        result_status = "done" if fs == "complete" else ("failed" if fs == "aborted" else "surfaced")
        loop_summary = (
            f"; drive_loop: final_status={fs}, stage_outcome="
            f"{loop_outcome.get('stage_outcome')}"
            f", wrote_changes={loop_outcome.get('wrote_changes')}"
            f", smoke={loop_outcome.get('smoke_status')}"
            + (f", harvest_sha={loop_outcome.get('harvest_sha')}"
               if loop_outcome.get("harvest_sha") else "")
            + (f", harvest_error={loop_outcome.get('harvest_error')}"
               if loop_outcome.get("harvest_error") else "")
            # E2-38: synthesis MUST be able to tell the operator where unjudged
            # work was parked instead of silently reporting nothing landed.
            + (f", harvest_preserved_branch={loop_outcome.get('harvest_preserved_branch')}"
               f" (reason={loop_outcome.get('harvest_preserved_reason')})"
               if loop_outcome.get("harvest_preserved_branch") else "")
            + (f", error={loop_outcome.get('error')}" if loop_outcome.get("error") else "")
        )
    else:
        result_status = "running" if pp_status == "done" and run_id else pp_status
        loop_summary = ""

    decision = DecisionRecord(
        workflow_id=inbound.workflow_id,
        parent_id=inbound.id,
        origin_squad=pack.slug,
        target_squad=inbound.origin_squad,
        decision=f"Engineering work dispatched to pair-programmer (run_id={run_id or '?'})",
        rationale=(
            f"mode={mode}; team={args.get('team', 'n/a')} ({team_reason}); "
            f"pp_profile={getattr(inbound, 'pp_profile', None) or 'default'}; "
            f"model_tier={effective_tier or 'default'}; "
            f"pp dispatch status: {pp_status}; "
            f"commit_sha={commit_sha or 'none'}; "
            + (f"harvest_preserved_branch={preserved_branch} "
               f"(reason={preserved_reason}); " if preserved_branch else "")
            + f"{loop_summary}; inner: {str(inner)[:240]}"
        ),
        artifacts=[MemoryRef(tier="episodic", key=f"pp:run:{run_id or 'unknown'}")] if run_id else [],
    )
    return SquadResult(
        envelopes=[decision],
        artifacts=[{"kind": "pp_run", "ref": run_id, "raw": result, "commit_sha": commit_sha,
                    "harvest_preserved_branch": preserved_branch,
                    "harvest_preserved_reason": preserved_reason,
                    "drive_loop": loop_outcome}],
        status=result_status,
        # A driven run has already been cross-vendor judged inside pp — exempt
        # its DecisionRecord from the supervisor's NoOp re-judge / retry loop.
        pp_loop_terminal=loop_outcome is not None,
    )


_HARVEST_BRANCH_PREFIX = "hydra/harvest/"
_PROTECTED_BRANCHES = {"main", "master"}


def _harvest_default_branch(git: Any) -> str:
    """Best-effort name of the repo's default branch.

    ``origin/HEAD`` when a remote publishes it, else ``init.defaultBranch``,
    else ``main``. Only ever used to make the guard MORE protective — the
    caller unions the result with ``main``/``master``.
    """
    r = git("symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
    ref = r.stdout.strip() if r.returncode == 0 else ""
    if ref:
        return ref.split("/", 1)[-1]
    r = git("config", "--get", "init.defaultBranch")
    return (r.stdout.strip() if r.returncode == 0 else "") or "main"


def harvest_pp_run_artifacts(
    *,
    project_path: str,
    run_id: str,
    workflow_id: str,
    changed_paths: list[str] | None = None,
    pp_status: str | None = None,
    verdict_outcome: str | None = None,
) -> dict[str, Any] | None:
    """Land the pp run's outputs — on the current branch ONLY when a judge passed.

    Returns ``{"sha", "branch", "preserved", "reason"}`` on success, or ``None``
    when there is nothing to commit, the project isn't a git repo, or any git
    invocation fails. The helper is deliberately fail-soft — Hydra's dispatch
    path must never crash because the operator chose a non-git project root.

    Why this exists: codex (the headless generator) edits files DIRECTLY in the
    project tree under ``--sandbox workspace-write`` but CANNOT ``git commit``
    itself — that sandbox makes ``.git`` read-only (``.git/index.lock`` →
    Permission denied). pp-harness additionally archives metadata under
    ``<project>/.harness/<run_id>/``. Both are stranded if no one commits them.

    **E2-38 — the verdict gate.** This helper used to commit onto whatever
    branch was checked out, with no outcome check at all, so a *surfaced* run
    whose only verdict was ``revise`` (or that had no verdict at all) still
    landed unreviewed, sometimes truncated, code on the target repo's ``main``.
    Two conditions now guard the direct commit, mirroring what the attended path
    already does with its ``attended/<run>`` preserved branches:

    1. ``pp_status`` is ``done``/``complete`` AND the last recorded judge
       verdict is ``pass``. Anything else — surfaced, revise, fail, or simply
       unknown — is treated as NOT passed.
    2. The checkout is not on the repo's default branch, unless
       ``HYDRA_HARVEST_DIRECT_COMMIT=1`` says the operator allows it.

    When either guard trips the delta is preserved rather than discarded: it is
    committed onto ``hydra/harvest/<run_id>`` and the original branch is left
    exactly as it was (HEAD never moves, the working tree is never touched, and
    no branch is ever deleted). The branch name comes back in the result so
    synthesis can tell the operator where to pick the work up.

    The preserve path is deliberately stash-free and checkout-free: the staged
    index is turned into a tree with ``git write-tree``, committed off to the
    side with ``git commit-tree``, and published with ``git update-ref``. A
    dirty working tree — the normal state here, since the operator may have
    unrelated WIP open — is therefore never disturbed.

    Scope (RUN-SCOPED — never a blanket ``git add -u``): stages exactly
    ``changed_paths`` (the files THIS run dirtied, computed by the drive loop as
    the delta from a pre-generate snapshot — so pre-existing uncommitted edits in
    the operator's tree are never swept in) plus the run's archived metadata
    under ``.harness/<run_id>``. When ``changed_paths`` is None/empty only the
    archived metadata is committed. Paths are added with explicit pathspecs so
    git respects ``.gitignore`` and we never touch unrelated files.
    """
    root = Path(project_path)
    if not root.is_dir():
        return None
    if not (root / ".git").exists() and not (root.parent / ".git").exists():
        return None

    def _git(*args: str) -> subprocess.CompletedProcess[str]:
        return run_text(
            ["git", *args],
            cwd=root,
            capture_output=True,
            check=False,
        )

    def _emit(kind: str, payload: dict[str, Any]) -> None:
        if not workflow_id:
            return
        try:
            from . import telemetry as _tel
            _tel.emit(root, workflow_id, kind, {"run_id": run_id, **payload})
        except Exception:  # noqa: BLE001 — never crash harvest on a trace write
            pass

    # ── stage the run-scoped delta ────────────────────────────────────────
    staged_specs: list[str] = []
    # 1) archived run metadata (best-effort — may not exist on every path).
    harness_dir = root / ".harness" / run_id
    if harness_dir.is_dir():
        spec = str(harness_dir)
        if _git("add", "--", spec).returncode == 0:
            staged_specs.append(spec)
    # 2) ONLY the files this run touched (explicit pathspecs, .gitignore-aware).
    for rel in (changed_paths or []):
        rel = str(rel).strip()
        if rel and ".." not in rel:  # defensive: no path escape
            if _git("add", "--", rel).returncode == 0:
                staged_specs.append(rel)

    # Anything staged? `git diff --cached --quiet` exits 1 when there is.
    if _git("diff", "--cached", "--quiet").returncode == 0:
        return None  # nothing new to commit

    # ── decide where it may land ──────────────────────────────────────────
    sym = _git("symbolic-ref", "--quiet", "--short", "HEAD")
    current_branch = sym.stdout.strip() if sym.returncode == 0 else ""
    judged_pass = (
        str(pp_status or "").strip().lower() in {"done", "complete"}
        and str(verdict_outcome or "").strip().lower() == "pass"
    )
    allow_default = os.environ.get("HYDRA_HARVEST_DIRECT_COMMIT") == "1"
    protected = _PROTECTED_BRANCHES | {_harvest_default_branch(_git)}

    reason: str | None = None
    if not judged_pass:
        reason = "unjudged"
    elif not current_branch:
        # Detached HEAD: a commit made here is unreachable once HEAD moves on.
        reason = "detached_head"
    elif current_branch in protected and not allow_default:
        reason = "default_branch"

    message = f"chore(hydra): harvest pp run {run_id} (workflow={workflow_id})"
    ident = ("-c", "user.name=hydra-dispatcher", "-c", "user.email=hydra@local")

    # ── direct commit: judged pass, on a non-default branch ───────────────
    if reason is None:
        if _git(*ident, "commit", "-m", message).returncode != 0:
            return None
        sha = _git("rev-parse", "HEAD").stdout.strip() or None
        if not sha:
            return None
        _emit("harvest.committed", {"sha": sha, "branch": current_branch})
        return {"sha": sha, "branch": current_branch,
                "preserved": False, "reason": None}

    # ── preserve: commit off to the side, leave this branch untouched ─────
    branch = f"{_HARVEST_BRANCH_PREFIX}{run_id}"
    ref = f"refs/heads/{branch}"

    def _unstage() -> None:
        """Restore the index for exactly the specs we staged."""
        has_head = _git("rev-parse", "--verify", "--quiet", "HEAD").returncode == 0
        for spec in staged_specs:
            if has_head:
                _git("reset", "-q", "HEAD", "--", spec)
            else:
                _git("rm", "--cached", "-q", "-r", "--", spec)

    tree = _git("write-tree").stdout.strip()
    if not tree:
        _unstage()
        return None
    # Re-harvesting the same run stacks onto its existing branch rather than
    # rewriting it — a harvest branch is never deleted or moved backwards.
    parent = _git("rev-parse", "--verify", "--quiet", ref).stdout.strip()
    if not parent:
        parent = _git("rev-parse", "--verify", "--quiet", "HEAD").stdout.strip()
    ct_args = [*ident, "commit-tree", tree, "-m", message]
    if parent:
        ct_args += ["-p", parent]
    ct = _git(*ct_args)
    sha = ct.stdout.strip()
    if ct.returncode != 0 or not sha:
        _unstage()
        return None
    if _git("update-ref", ref, sha).returncode != 0:
        _unstage()
        return None
    _unstage()
    _emit("harvest.preserved",
          {"branch": branch, "run_id": run_id, "reason": reason, "sha": sha})
    return {"sha": sha, "branch": branch, "preserved": True, "reason": reason}


def _via_impersonation(
    state: HydraState,
    pack: SquadPack,
    inbound: HydraEnvelope,
    dispatcher: Dispatcher,
) -> SquadResult:
    """ExecutiveSuite pattern — Claude Code impersonates the roster IN PROCESS.

    Enrichment pass: consult the `executive_suite` MCP for the live roster, then
    after the host-pickup envelope, persist the prompt to the pack's `output/`
    tree via `es.output.write`. The returned `MemoryRef.key` points at the real
    on-disk path so downstream consumers can resolve it.
    """
    # Pre-call: pull live roster from the MCP shim (falls back to pack.agents).
    _on_mcp_err = _record_mcp_failure(state)
    live_roster = _mcp_call_safe(
        dispatcher, "executive_suite", "es.roster.list", {},
        squad_id=pack.slug, on_error=_on_mcp_err, idempotent=True,
    )
    roster_list = (live_roster or {}).get("agents", []) if isinstance(live_roster, dict) else []
    if roster_list:
        roster = ", ".join(r["name"] for r in roster_list[:8])
    else:
        roster = ", ".join(
            f"{a.slug} ({a.role})" for a in pack.agents if a.authority != "advisory"
        ) or ", ".join(a.slug for a in pack.agents[:4])

    objective = getattr(inbound, "objective", None) or getattr(inbound, "summary", None) or "(see envelope)"
    tool_scope = build_tool_scope_directive(pack)
    prompt = (
        "[Hydra→Executive Squad] You are the boardroom facilitator. "
        f"Convene relevant executives ({roster}). "
        f"Topic: {objective}\n\n"
        f"Constraints: {inbound.constraints.model_dump()}\n"
        f"Envelope type: {inbound.type}\n"
        "Follow ExecutiveSuite Board Meeting Protocol. Output a "
        "C_SUITE_DECISION_PACKET with proposed_tasks decomposed for downstream "
        "squads, and a DECISION_RECORD with dissenting opinions preserved verbatim."
        + (f"\n\n{tool_scope}" if tool_scope else "")
    )
    try:
        result = dispatcher.emit_claude_prompt(prompt, agent="boardroom")
    except Exception as e:
        return SquadResult(
            envelopes=[], artifacts=[], status="failed",
            rationale=f"impersonation dispatch failed: {e!r}",
        )

    # Post-call: persist the prompt + host-pickup envelope under ExecutiveSuite/output/.
    domain = _domain_for(pack, inbound)
    topic = (objective or "boardroom")[:80]
    write_result = _mcp_call_safe(
        dispatcher, "executive_suite", "es.output.write",
        {"domain": domain, "topic": topic,
         "content": _render_session_md("Boardroom Session", prompt, result)},
        squad_id=pack.slug, on_error=_on_mcp_err,
    )
    artifacts_refs: list[MemoryRef] = []
    rel_path = (write_result or {}).get("relative") if isinstance(write_result, dict) else None
    if rel_path:
        artifacts_refs.append(MemoryRef(
            tier="episodic",
            key=f"es:output:{rel_path}",
            summary=f"Boardroom session for {topic}",
        ))
    else:
        artifacts_refs.append(MemoryRef(tier="episodic", key=f"es:boardroom:{uuid4()}"))

    decision = DecisionRecord(
        workflow_id=inbound.workflow_id,
        parent_id=inbound.id,
        origin_squad=pack.slug,
        target_squad=inbound.origin_squad,
        decision="Boardroom session run",
        rationale=str(result.get("summary", "(see artifact)"))[:1000],
        artifacts=artifacts_refs,
    )
    _raw_imp_status = result.get("status", "done") if isinstance(result, dict) else "done"
    host_pickup = _raw_imp_status == "host_pickup_required"
    # F19: extract any delegation envelopes the impersonation result emitted
    # (DEV_TASK/PRD → engineering, etc.), mirroring _via_claude_skill's RC1 block.
    emitted = _extract_emitted_envelopes(result, inbound, pack.slug, state)
    # F11: never report 'done' when work was only deferred to the host.
    # Rider (c): also map raw 'stub' → 'deferred_to_host' (mirrors _via_claude_skill).
    _imp_status = (
        "deferred_to_host"
        if _raw_imp_status in ("host_pickup_required", "stub")
        else _raw_imp_status
    )
    return SquadResult(
        envelopes=[decision, *emitted],
        artifacts=[{"kind": "boardroom_minutes", "raw": result, "persisted": write_result}],
        status=_imp_status,
        host_pickup_pending=host_pickup,
    )


# Per-squad shim registry for claude-skill packs. Each entry names the MCP
# shim server, its tool prefix (`<prefix>.command.list`, `<prefix>.output.write`),
# how the output-write path is keyed ("phase" → _phase_for, "domain" →
# _domain_for), and the user-facing labels. An UNKNOWN claude-skill squad is a
# routing bug (it would write to the wrong server/path); _resolve_skill_shim
# logs loudly and falls back to garland only so legacy packs don't hard-crash.
_SKILL_PACK_SHIMS: dict[str, dict[str, str]] = {
    "garland": {
        "server": "rlm_creative", "prefix": "rlm", "default_cmd": "/rlm-creative:creative-campaign",
        "path_key": "phase", "label": "Creative work", "artifact_kind": "creative_output",
    },
    "legal-compliance": {
        "server": "senate", "prefix": "senate", "default_cmd": "/senate",
        "path_key": "domain", "label": "Legal counsel", "artifact_kind": "legal_output",
    },
    "rlm-gaming": {
        "server": "rlm_gaming", "prefix": "rlmgaming", "default_cmd": "/game-studio",
        "path_key": "phase", "label": "Game studio", "artifact_kind": "game_design_output",
    },
    # customer-support → Xenia. xenia/server.py output_write honors ONLY `phase`
    # (it ignores `domain`); output lands in hearth/output/{phase}/.
    "customer-support": {
        "server": "xenia", "prefix": "xenia", "default_cmd": "/support-ticket",
        "path_key": "phase", "label": "Customer Support", "artifact_kind": "support_output",
    },
    # marketing-* → MarketBliss. The shim prefix is `mb` (mb.command.list /
    # mb.output.write read `domain`); each squad.yaml supplies its own
    # invoke.command_hint, so default_cmd is only a fallback.
    "marketing-creative": {
        "server": "marketbliss", "prefix": "mb", "default_cmd": "/campaign-brief",
        "path_key": "domain", "label": "Marketing creative", "artifact_kind": "marketing_output",
    },
    "marketing-ops": {
        "server": "marketbliss", "prefix": "mb", "default_cmd": "/marketing-board",
        "path_key": "domain", "label": "Marketing ops", "artifact_kind": "marketing_output",
    },
    "marketing-production": {
        "server": "marketbliss", "prefix": "mb", "default_cmd": "/production-brief",
        "path_key": "domain", "label": "Marketing production", "artifact_kind": "marketing_output",
    },
    "marketing-research": {
        "server": "marketbliss", "prefix": "mb", "default_cmd": "/market-research",
        "path_key": "domain", "label": "Marketing research", "artifact_kind": "marketing_output",
    },
    "marketing-strategy": {
        "server": "marketbliss", "prefix": "mb", "default_cmd": "/marketing-board",
        "path_key": "domain", "label": "Marketing strategy", "artifact_kind": "marketing_output",
    },
}


def _resolve_skill_shim(slug: str) -> dict[str, str] | None:
    """Resolve the MCP shim for a claude-skill squad.

    RA-3 (fail-CLOSED): an unknown slug is a routing bug. Returning garland's
    shim would silently persist output to the *wrong* pack store (rlm_creative)
    and RBAC-authorize calls to a server the squad does not own. We now return
    None so the caller (_via_claude_skill) can surface a clear error instead of
    writing to the wrong destination.
    """
    shim = _SKILL_PACK_SHIMS.get(slug)
    if shim is None:
        _log.warning(
            "claude-skill squad %r has no _SKILL_PACK_SHIMS entry — "
            "returning None (fail-CLOSED). Add a shim entry to _SKILL_PACK_SHIMS.",
            slug,
        )
        return None
    return shim


# Envelope types a claude-skill orchestrator (e.g. rlm-gaming) may emit for
# delegation to a sibling squad. The supervisor routes these onward
# (DEV_TASK/PRD -> engineering; CREATIVE_BRIEF/SHOT_LIST/ASSET_JOB -> garland).
# CONSULT_NOTE is deliberately absent: consult notes are written by the consult store, not emitted for delegation.
_DELEGATION_EMIT_TYPES: frozenset[str] = frozenset({
    "PRD", "DEV_TASK", "ARCH_RFC",
    "CREATIVE_BRIEF", "SHOT_LIST", "ASSET_JOB", "HANDOFF",
    # P5b: a claude-skill orchestrator (e.g. the planning pack, run
    # attended) may emit a PLAN for the host to feed back in. This protects
    # `_extract_emitted_envelopes` below, which is called from the two
    # in-graph forwarding sweep sites in this module (squad_node.py:3781,
    # :4103) -- NOT the attended CLI path: `_cmd_attended_submit`
    # (cli.py:2886) reads `res["emitted_envelopes"]` directly and hands it
    # straight to `hydra_core.ingest.dispatch_ingested_envelopes`, bypassing
    # this allow-list entirely. Added on both paths anyway so a PLAN is never
    # silently dropped regardless of which leg produced it.
    "PLAN",
})


def _extract_emitted_envelopes(
    result: Any, inbound: HydraEnvelope, producer_slug: str,
    state: "HydraState | None" = None,
) -> list[HydraEnvelope]:
    """Pull typed delegation envelopes out of a claude-skill result.

    RC1: the skill adapter historically returned ONLY a DecisionRecord, so the
    PRD/DEV_TASK/CREATIVE_BRIEF envelopes a game-studio run emits to delegate
    implementation never reached engineering/garland. When the host / gateway
    actually runs the skill it returns those envelopes under ``emitted_envelopes``
    (or ``envelopes``); we validate each, stamp the producing squad as
    ``origin_squad`` (so engineering auto-defaults to a game pp team) and the
    parent/workflow ids, and surface them so the supervisor can route them.

    Defensive: a malformed entry is skipped, never crashes dispatch. Non-dict
    results (e.g. a bare host-pickup stub) yield ``[]``. F8: drops are no longer
    SILENT — a VALIDATION drop (a delegation-typed envelope that failed schema)
    is a real loss of work and is logged + counted into
    ``state.error_counters['emitted_envelope_drop']`` so postcheck/synthesis can
    surface stranded delegation. Benign type-filtering (a DECISION_RECORD that is
    not a delegation type) is only DEBUG-logged.
    """
    dropped_validation = 0
    skipped_type = 0
    skipped_shape = 0

    def _finish(out_list: list[HydraEnvelope]) -> list[HydraEnvelope]:
        if state is not None and dropped_validation:
            try:
                state.error_counters["emitted_envelope_drop"] = (
                    state.error_counters.get("emitted_envelope_drop", 0)
                    + dropped_validation
                )
            except Exception:  # noqa: BLE001 — never crash dispatch on a counter
                pass
        if dropped_validation:
            _log.warning(
                "emitted-envelope drop (producer=%s workflow=%s): %d validation, "
                "%d wrong-shape, %d non-delegation-type — stranded delegation.",
                producer_slug, getattr(inbound, "workflow_id", "?"),
                dropped_validation, skipped_shape, skipped_type,
            )
        return out_list

    if not isinstance(result, dict):
        return []
    raw = result.get("emitted_envelopes")
    if raw is None:
        raw = result.get("envelopes")
    if not isinstance(raw, list):
        return []
    from .repo_registry import is_known_repo, normalize_repo_subpath
    out: list[HydraEnvelope] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            skipped_shape += 1
            continue
        if item.get("type") not in _DELEGATION_EMIT_TYPES:
            skipped_type += 1
            continue
        env = dict(item)
        # FORCE origin_squad to the producing squad — never trust a skill-set
        # value (audit integrity + game-team auto-default both key off it, so a
        # spoofed origin must not slip through). workflow_id/parent_id are
        # inherited from the inbound only when absent.
        env["origin_squad"] = producer_slug
        env.setdefault("workflow_id", str(inbound.workflow_id))
        env.setdefault("parent_id", str(inbound.id))
        # Repo targeting: a DEV_TASK whose `repo` names an allow-listed repo_id
        # gets target_repo_id mirrored so _via_mcp resolves the real path (e.g.
        # repo="candc" -> the CandC checkout) instead of the workflow CWD.
        if (
            env.get("type") == "DEV_TASK"
            and not env.get("target_repo_id")
            and is_known_repo(env.get("repo") or "")
        ):
            env["target_repo_id"] = str(env["repo"]).strip().lower()
        if env.get("type") == "DEV_TASK":
            raw_subpath = (
                env.get("target_repo_subpath")
                or env.get("repo_subpath")
                or env.get("subdir")
            )
            if raw_subpath:
                try:
                    env["target_repo_subpath"] = normalize_repo_subpath(str(raw_subpath))
                except ValueError:
                    # Fail closed later in _via_mcp if an explicit target_repo_subpath
                    # is malformed; aliases are ignored unless they normalize cleanly.
                    if env.get("target_repo_subpath"):
                        env["target_repo_subpath"] = str(raw_subpath)
        try:
            out.append(validate_envelope(env))
        except Exception as exc:  # noqa: BLE001 — skip malformed; never crash dispatch
            dropped_validation += 1
            # Sanitized metadata only — NEVER the raw envelope content (PII /
            # redaction hazard at the squad boundary).
            _log.warning(
                "emitted-envelope[%d] from %s FAILED validation (type=%s): %s: %s",
                idx, producer_slug, str(item.get("type")),
                type(exc).__name__, str(exc)[:200],
            )
            continue
    return _finish(out)


def _via_claude_skill(
    state: HydraState,
    pack: SquadPack,
    inbound: HydraEnvelope,
    dispatcher: Dispatcher,
) -> SquadResult:
    """Pack-skill pattern — invoke a Claude Code skill (e.g. /rlm-team, /senate).

    Enrichment: consult the squad's MCP shim (per `_SKILL_PACK_SHIMS`) for the
    live command catalogue, then persist the resulting host-pickup envelope via
    `<prefix>.output.write`. The returned `MemoryRef.key` points at the real
    on-disk path. Squads without a shim entry use the RLM shim (legacy default).
    """
    shim = _resolve_skill_shim(pack.slug)
    # RA-3 fail-CLOSED: unknown slug has no shim → surface instead of routing
    # to the wrong pack store. This is a configuration error (add an entry to
    # _SKILL_PACK_SHIMS), never a silent fallback.
    if shim is None:
        return SquadResult(
            envelopes=[],
            artifacts=[],
            status="surfaced",
            rationale=(
                f"claude-skill squad {pack.slug!r} has no entry in _SKILL_PACK_SHIMS. "
                "Routing to the wrong pack store is not allowed. "
                "Add a shim entry for this squad in hydra_core/squad_node.py."
            ),
        )
    server, prefix = shim["server"], shim["prefix"]
    invoke = pack.invoke or {}
    cmd = invoke.get("command_hint", shim["default_cmd"])

    _on_mcp_err = _record_mcp_failure(state)
    catalogue = _mcp_call_safe(
        dispatcher, server, f"{prefix}.command.list", {},
        squad_id=pack.slug, on_error=_on_mcp_err, idempotent=True,
    )
    available_cmds = [c["name"] for c in (catalogue or {}).get("commands", [])] if isinstance(catalogue, dict) else []
    tool_scope = build_tool_scope_directive(pack)
    # RC5: cross-squad delegation priming so the host-run skill emits properly
    # typed DEV_TASK/CREATIVE_BRIEF envelopes (with pp_team + game context) for
    # Hydra to forward — instead of returning prose that strands implementation.
    from .node_context import get_squad_dispatch_priming
    priming = get_squad_dispatch_priming(pack.slug)
    skill_args: dict[str, Any] = {
        "envelope": inbound.model_dump(mode="json"),
        "available_commands": available_cmds,
        "tool_scope": tool_scope,
    }
    if priming:
        skill_args["priming"] = priming
    # LOCKED decision 1 — a host-driven executor runs the skill SYNCHRONOUSLY when
    # a Claude Code host is attached (real DECISION_RECORD + delegation envelopes),
    # else we fall back to the host_pickup continuation (the documented async path
    # that ingest.py re-injects when the host fulfils the skill out-of-band).
    result: dict[str, Any] | None = None
    run_host = getattr(dispatcher, "run_host_agent", None)
    if callable(run_host):
        import json as _json
        try:
            hosted = run_host(
                f"skill:{cmd.lstrip('/')}",
                _json.dumps({"command": cmd, "squad": pack.slug, **skill_args}, default=str),
                cwd=getattr(state, "project_root", None),
            )
        except Exception:  # noqa: BLE001 — never crash dispatch on a host hiccup
            hosted = None
        if isinstance(hosted, dict):
            result = hosted
    if result is None:
        try:
            result = dispatcher.invoke_claude_skill(cmd.lstrip("/"), skill_args)
        except Exception as e:
            return SquadResult(
                envelopes=[], artifacts=[], status="failed",
                rationale=f"claude-skill {cmd} failed: {e!r}",
            )

    path_val = (_domain_for(pack, inbound) if shim["path_key"] == "domain"
                else _phase_for(inbound))
    topic = (getattr(inbound, "objective", None)
             or getattr(inbound, "summary", None)
             or cmd.lstrip("/"))[:80]
    write_result = _mcp_call_safe(
        dispatcher, server, f"{prefix}.output.write",
        {shim["path_key"]: path_val, "topic": topic,
         **({"domain": "creative", "scopes": ["team:garland-crew"]}
            if server == "rlm_creative" else {}),
         "content": _render_session_md(f"{shim['label']} dispatch via {cmd}",
                                       f"command_hint={cmd}\navailable={available_cmds}",
                                       result)},
        squad_id=pack.slug, on_error=_on_mcp_err,
    )
    artifacts_refs: list[MemoryRef] = []
    rel_path = (write_result or {}).get("relative") if isinstance(write_result, dict) else None
    if rel_path:
        artifacts_refs.append(MemoryRef(
            tier="episodic",
            key=f"{prefix}:output:{rel_path}",
            summary=f"{shim['label']} dispatch: {topic}",
        ))
    else:
        artifacts_refs.append(MemoryRef(tier="episodic", key=f"{prefix}:{uuid4()}"))

    decision = DecisionRecord(
        workflow_id=inbound.workflow_id,
        parent_id=inbound.id,
        origin_squad=pack.slug,
        target_squad=inbound.origin_squad,
        decision=f"{shim['label']} dispatched via {cmd}",
        rationale=str(result.get("summary", ""))[:1000],
        artifacts=artifacts_refs,
    )
    host_pickup = (
        isinstance(result, dict)
        and result.get("status") == "host_pickup_required"
    )
    # RC1: surface any delegation envelopes the skill emitted (DEV_TASK/PRD ->
    # engineering, CREATIVE_BRIEF/SHOT_LIST/ASSET_JOB -> garland) so the
    # supervisor can route them onward. The DecisionRecord stays first.
    emitted = _extract_emitted_envelopes(result, inbound, pack.slug, state)
    # F11: 'stub' and 'host_pickup_required' both mean the work was not executed
    # in-process; surface them honestly as 'deferred_to_host' so governance can
    # block workflows that never had their pack work actually run.
    _raw_skill_status = (result.get("status", "done")
                         if isinstance(result, dict) else "done")
    _skill_status = ("deferred_to_host"
                     if _raw_skill_status in ("stub", "host_pickup_required")
                     else _raw_skill_status)
    return SquadResult(
        envelopes=[decision, *emitted],
        artifacts=[{"kind": shim["artifact_kind"], "raw": result, "persisted": write_result}],
        status=_skill_status,
        host_pickup_pending=host_pickup,
    )


# ---------- enrichment helpers ----------

def _mcp_call_safe(
    dispatcher: Dispatcher,
    server: str,
    tool: str,
    args: dict[str, Any],
    *,
    squad_id: str | None = None,
    on_error: "Callable[[str, str, str, int], None] | None" = None,
    idempotent: bool = False,
) -> dict[str, Any] | None:
    """Best-effort MCP call. Returns the inner result dict, or None on any failure.

    The dispatchers wrap the daemon response as
    `{"status": "done", "tool": ..., "result": {...}}`; we unwrap that here.

    WS3b — idempotency-aware retry:
      idempotent=True  → retry exactly once on exception, with a small deterministic
                         jitter (derived from server+tool name, not wallclock).
      idempotent=False → single attempt; never retry, so non-idempotent ops
                         (start_run, finalize_run, venom-class, writes) cannot
                         double-execute.

    When `on_error` is supplied it is invoked on every failed attempt with
    (server, tool, repr(exc), attempt_index) so callers can increment counters
    / emit telemetry. The supervisor wires this to
    `state.error_counters["mcp_failure:<server>"]` so postcheck can surface
    mcp_disconnect:<server> at the configured threshold.

    Do not widen the swallow path; to ignore a failure for one call pass on_error=None explicitly so the intent is auditable.
    """
    attempts = (1, 2) if idempotent else (1,)
    for attempt in attempts:
        try:
            envelope = dispatcher.call_mcp(server, tool, args,
                                           squad_id=squad_id)
        except Exception as exc:
            exc_repr = repr(exc)
            if on_error is not None:
                try:
                    on_error(server, tool, exc_repr, attempt)
                except Exception:
                    pass
            if idempotent and attempt == 1:
                # Fix 6: deterministic jitter via SHA-256; no process-salted
                # hash() — same (server, tool) pair always waits the same
                # amount so replays are stable.
                import hashlib as _hashlib
                import time as _time
                _seed = (server + tool).encode()
                _n = int.from_bytes(
                    _hashlib.sha256(_seed).digest()[:4], "big"
                ) % 100
                _jitter = 0.05 + _n / 1000.0
                _time.sleep(_jitter)
            continue
        if not isinstance(envelope, dict):
            return None
        if envelope.get("status") not in ("done", None):
            return None
        inner = envelope.get("result", envelope)
        return inner if isinstance(inner, dict) else None
    return None


def _record_mcp_failure(state: "HydraState | None") -> "Callable[[str, str, str, int], None] | None":
    """Build an on_error callback bound to `state.error_counters`.

    Returns None when state is None (test/CLI paths that don't carry state),
    so _mcp_call_safe falls back to its pre-existing silent behavior.
    """
    if state is None:
        return None

    def _cb(server: str, _tool: str, _exc_repr: str, _attempt: int) -> None:
        key = f"mcp_failure:{server}"
        state.error_counters[key] = state.error_counters.get(key, 0) + 1

    return _cb


def _domain_for(pack: SquadPack, inbound: HydraEnvelope) -> str:
    industries = getattr(inbound.constraints, "industries", []) or []
    if industries:
        return industries[0]
    if pack.industries:
        return pack.industries[0]
    return "general"


def _phase_for(inbound: HydraEnvelope) -> str:
    # CreativeBrief envelopes may carry a valid output phase; intermediate
    # dispatcher records belong to the RLM `brief` phase by default.
    phase = getattr(inbound, "phase", None)
    return phase if phase in {"launch", "photo", "brand", "brief", "pr", "paid", "seo", "governance"} else "brief"


def _render_session_md(title: str, prompt: str, result: dict[str, Any]) -> str:
    summary = (result or {}).get("summary", "")
    return (
        f"# {title}\n\n"
        f"## Prompt\n\n```\n{prompt}\n```\n\n"
        f"## Host-pickup result\n\n"
        f"- status: {(result or {}).get('status', 'unknown')}\n"
        f"- summary: {summary}\n\n"
        f"## Raw\n\n```json\n{result}\n```\n"
    )


def _via_subprocess(
    state: HydraState,
    pack: SquadPack,
    inbound: HydraEnvelope,
    dispatcher: Dispatcher,
) -> SquadResult:
    invoke = pack.invoke or {}
    cmd = invoke.get("argv", [])
    if not cmd:
        return SquadResult(
            envelopes=[], artifacts=[], status="failed",
            rationale="entrypoint=subprocess but invoke.argv missing",
        )
    try:
        result = dispatcher.spawn_subprocess(cmd)
    except Exception as e:
        return SquadResult(
            envelopes=[], artifacts=[], status="failed",
            rationale=f"subprocess failed: {e!r}",
        )
    decision = DecisionRecord(
        workflow_id=inbound.workflow_id,
        parent_id=inbound.id,
        origin_squad=pack.slug,
        target_squad=inbound.origin_squad,
        decision=f"{pack.name} subprocess complete",
        rationale=str(result.get("stdout", ""))[:1000],
        artifacts=[],
    )
    return SquadResult(
        envelopes=[decision],
        artifacts=[{"kind": "subprocess_result", "raw": result}],
        status="done",
    )


def abort_open_pp_runs(
    state: "HydraState",
    dispatcher: Dispatcher,
    *,
    reason: str = "supervisor_surfaced",
) -> list[dict[str, str]]:
    """B7 — release pp-harness locks for any open runs tracked on state.

    Called from `node_postcheck` ONLY when the workflow surfaces. Iterates
    `state.open_pp_runs` and emits `pp_harness.finalize_run(run_id, status=
    "aborted", reason=<reason>)` for each entry. Returns the list of entries
    that were drained so callers can emit a trace event.

    Fail-soft on every MCP call — a daemon-side error during cleanup must
    NOT mask the original surface reason. Entries that fail to finalize
    are left on `state.open_pp_runs` so an operator-driven `force_unlock`
    (see pair-programmer P3) can still salvage the project lock.
    """
    drained: list[dict[str, str]] = []
    remaining: list[dict[str, str]] = []
    for entry in list(state.open_pp_runs):
        run_id = entry.get("run_id")
        project_path = entry.get("project_path")
        if not run_id:
            continue
        try:
            # F30: FinalizeRunSchema strips 'reason'/'project_path' keys;
            # embed the reason in summary_md so it is preserved in the ledger.
            env = dispatcher.call_mcp(
                "pp_harness",
                "finalize_run",
                {
                    "run_id": run_id,
                    "status": "aborted",
                    "summary_md": f"abort_open_pp_runs: {reason}",
                },
                squad_id="engineering",
            )
        except Exception:  # noqa: BLE001 — leave the entry so force_unlock can salvage
            remaining.append(entry)
            continue

        # WS3a/Fix 4 — only count as drained when the MCP envelope indicates
        # unambiguous success:
        #   - outer status in {done, ok, complete}         (envelope transport OK)
        #   - inner result has no "error" field            (no daemon-side error)
        #   - inner result status (if present) is NOT a failure
        #     i.e. not in {failed, error, surfaced}
        # "outer done + inner {status:failed}" is NOT a successful drain.
        _FAILURE_STATUSES = {"failed", "error", "surfaced"}
        env_status = env.get("status") if isinstance(env, dict) else None
        inner = env.get("result", {}) if isinstance(env, dict) else {}
        if not isinstance(inner, dict):
            inner = {}
        inner_error = inner.get("error")
        inner_status = inner.get("status")
        success = (
            env_status in {"done", "ok", "complete"}
            and not inner_error
            and inner_status not in _FAILURE_STATUSES
        )
        if success:
            drained.append(entry)
        else:
            remaining.append(entry)

    # Replace in place so the LangGraph reducer sees the assignment as a
    # full overwrite — `Annotated[..., _append]` would otherwise concat the
    # original list with whatever we set, producing duplicates.
    state.open_pp_runs = remaining
    return drained
