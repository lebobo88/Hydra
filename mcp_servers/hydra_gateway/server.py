"""Hydra Gateway — unified MCP server proxying all backend servers.

Consolidates 16 individual MCP server registrations into 1. Claude Code
registers only `hydra_gateway`; it discovers backends from
``~/.hydra/backends.json`` and proxies tool calls to them.

Backend tools are exposed under their original server-qualified names:
``{server}__{tool_name}`` → Claude sees ``mcp__hydra_gateway__{server}__{tool_name}``.
(Plugin-provided, it is ``mcp__plugin_<plugin>_hydra_gateway__...``; see ``hydra_core.tool_names``.)

Also exposes 6 gateway meta-tools for search/describe/navigate/health.

Architecture:
- AsyncBackendPool manages long-lived async MCP client sessions
- Reads ~/.hydra/backends.json (NOT ~/.claude.json — avoids circular dep)
- Self-excludes hydra_gateway/hydra_toolshed entries to prevent recursion
- Per-backend failure isolation: one backend down doesn't affect others
"""
from __future__ import annotations

import asyncio
import atexit
import contextlib
import copy
import dataclasses
import json
import logging
import os
import secrets
import socket
import sys
import threading
import time
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

import anyio

logger = logging.getLogger(__name__)

_HERE = Path(__file__).resolve()
sys.path.insert(0, str(_HERE.parents[2]))

from hydra_core.backends_env import expand_spec_env  # noqa: E402
from hydra_core.control_plane_timeouts import (  # noqa: E402
    GATEWAY_MARGIN_S,
    HYDRA_CONTROL_LONG_VERBS,
    finalize_timeout_s,
)
from hydra_core.dispatcher import BACKEND_REGISTRY, _load_backend_registry, _strip_comments  # noqa: E402
from hydra_core import gateway_broker  # noqa: E402
from hydra_core import gateway_identity  # noqa: E402
from hydra_core import gateway_runtime  # noqa: E402
from hydra_core.gateway_runtime import GatewayCallContext, emit_event, governed_call  # noqa: E402
from hydra_core.toolshed import build_default_shed, ProgressiveDisclosureTree  # noqa: E402
from hydra_core.squad_loader import discover_squads  # noqa: E402
from hydra_core.router import compute_tool_scope  # noqa: E402

_SELF_NAMES = frozenset({"hydra_gateway", "hydra_toolshed"})
# Defense-in-depth headroom for a backend's first cold open (e.g. a daemon that
# loads a large on-disk store before answering initialize). The real fix is
# backend-side boot speed; this just stops a borderline cold start from being
# marked failed. Per-server locking (see _connect) prevents concurrent callers
# from all paying this latency at once.
#
# RA-2: env-tunable default via HYDRA_GATEWAY_CONNECT_TIMEOUT_S (fail-soft
# parse via _env_float). Per-backend override from spec key "connect_timeout_s"
# in backends.json takes priority over the env var (resolved at call time via
# AsyncBackendPool._connect_timeout_for).
_CONNECT_TIMEOUT_DEFAULT = 20.0


def _env_float(name: str, default: float) -> float:
    """Read a positive float from the environment, falling back to ``default``.

    Invalid, non-positive, or NaN values fall back to the default so a typo in
    an override env var can never *disable* a timeout (e.g. set it to 0 and
    wedge every call). Read live (not cached at import) so an operator can
    export a new value and have it apply to the next call.
    """
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    if value <= 0.0 or value != value:  # reject <=0 and NaN
        return default
    return value


def _coerce_timeout_seconds(value: Any, *, milliseconds: bool) -> float | None:
    """Parse a caller-supplied timeout into positive seconds, or ``None``.

    Accepts int / float / numeric-string; ignores bools, ``None``, junk, and
    non-positive / NaN values. With ``milliseconds=True`` the value is divided
    by 1000. Defensive on purpose: a caller's ``timeout_ms`` arrives through the
    permissive MCP boundary and ``_coerce_args_to_schema`` leaves an unknown
    ``timeout_s`` as a raw string.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        parsed = float(value)
    elif isinstance(value, str):
        try:
            parsed = float(value.strip())
        except (TypeError, ValueError):
            return None
    else:
        return None
    if parsed <= 0.0 or parsed != parsed:  # reject <=0 and NaN
        return None
    if milliseconds:
        parsed /= 1000.0
    return parsed if parsed > 0.0 else None


class AsyncBackendPool:
    """Manages async MCP client sessions to backend servers.

    Each backend gets its own AsyncExitStack so a crash in one backend's
    transport never cascades to others. CancelledError (not a subclass of
    Exception in Python 3.11+) is caught explicitly to prevent it from
    escaping into the MCP SDK's task group and crashing the gateway.
    """

    def __init__(self, specs: dict[str, dict[str, Any]]) -> None:
        self._specs = {k: v for k, v in specs.items() if k not in _SELF_NAMES}
        self._stacks: dict[str, AsyncExitStack] = {}
        self._sessions: dict[str, Any] = {}
        self._tool_cache: dict[str, list[dict[str, Any]]] = {}
        self._failed: set[str] = set()
        # Per-server connect lock: serializes connect attempts for one backend so
        # two concurrent callers can't race two child spawns / two sessions.
        self._locks: dict[str, asyncio.Lock] = {}
        # Per-server generation token: only the current generation may commit to
        # _sessions/_stacks/_failed. A connect that times out bumps the
        # generation so a late-completing (cancelled) attempt can't resurrect a
        # stale session after we've already marked the backend failed.
        self._generation: dict[str, int] = {}

    @property
    def server_names(self) -> list[str]:
        return sorted(self._specs.keys())

    async def _teardown_backend(self, server: str) -> None:
        """Tear down a single backend's stack, session, and cache."""
        self._sessions.pop(server, None)
        self._tool_cache.pop(server, None)
        stack = self._stacks.pop(server, None)
        if stack:
            try:
                await stack.aclose()
            except (asyncio.CancelledError, Exception):
                pass

    async def _do_connect(self, server: str, gen: int) -> Any:
        """Internal: open a stdio session in its own async context.

        Runs as a standalone coroutine (via ensure_future) so that the
        anyio task groups inside stdio_client don't nest inside the MCP
        handler's cancel scope — that nesting causes RuntimeError:
        'Attempted to exit a cancel scope that isn't the current task's
        current cancel scope'.

        ``gen`` is the connect generation captured by the caller. Shared state
        is only committed if this attempt is still current — a superseded
        attempt (its caller timed out and bumped the generation) tears its own
        transport down instead of resurrecting a stale session.
        """
        try:
            from mcp import ClientSession, StdioServerParameters
            from mcp.client.stdio import stdio_client
        except ImportError:
            return None

        # E2-5: resolve ${VAR} / ${VAR:-default} references so a secret can live
        # in the launching environment instead of inline in backends.json.
        spec = expand_spec_env(self._specs[server], server=server)
        params = StdioServerParameters(
            command=spec["command"],
            args=list(spec.get("args", [])),
            env=spec.get("env"),
            cwd=spec.get("cwd"),
        )
        stack = AsyncExitStack()
        try:
            transport = await stack.enter_async_context(stdio_client(params))
            read, write = transport
            session = await stack.enter_async_context(
                ClientSession(read, write)
            )
            await session.initialize()
            if self._generation.get(server) != gen:
                # Superseded (caller timed out / a newer attempt started). Do
                # not commit — close this transport and bail.
                await stack.aclose()
                return None
            self._stacks[server] = stack
            self._sessions[server] = session
            self._failed.discard(server)
            logger.info("Connected to backend: %s", server)
            return session
        except (TimeoutError, asyncio.CancelledError, Exception) as exc:
            logger.warning("Failed to connect to %s: %s", server, exc)
            if self._generation.get(server) == gen:
                self._failed.add(server)
            try:
                await stack.aclose()
            except (asyncio.CancelledError, Exception):
                pass
            return None

    def _lock_for(self, server: str) -> asyncio.Lock:
        lock = self._locks.get(server)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[server] = lock
        return lock

    def _connect_timeout_for(self, server: str) -> float:
        """Resolve the connect / list_tools timeout for one backend (seconds).

        Priority (low → high):
        1. Module default (``_CONNECT_TIMEOUT_DEFAULT`` = 20 s)
        2. ``HYDRA_GATEWAY_CONNECT_TIMEOUT_S`` env var — fail-soft via
           ``_env_float`` (non-positive / NaN / unparseable → default)
        3. Per-backend ``connect_timeout_s`` key in the backend's spec
           from ``backends.json`` — parsed via ``_coerce_timeout_seconds``
           (non-positive / NaN / unparseable → ignored, env/default wins)

        All three sources are read at call time (not cached) so an operator
        can change an env var or restart with a new backends.json without
        restarting the gateway process.
        """
        base = _env_float("HYDRA_GATEWAY_CONNECT_TIMEOUT_S", _CONNECT_TIMEOUT_DEFAULT)
        spec = self._specs.get(server, {})
        raw_override = spec.get("connect_timeout_s")
        if raw_override is not None:
            parsed = _coerce_timeout_seconds(raw_override, milliseconds=False)
            if parsed is not None:
                return parsed
        return base

    async def _connect(self, server: str) -> Any:
        """Open a stdio session to a backend. Returns the ClientSession.

        Serialized per-server by a lock so concurrent callers don't spawn
        duplicate children. The actual connection runs in a separate asyncio
        Task so that the anyio cancel scopes from stdio_client don't interleave
        with the MCP SDK's handler cancel scopes.
        """
        if server in self._sessions:
            return self._sessions[server]
        if server not in self._specs:
            return None

        async with self._lock_for(server):
            # Re-check under the lock: a concurrent caller may have connected
            # while we waited.
            if server in self._sessions:
                return self._sessions[server]

            await self._teardown_backend(server)
            gen = self._generation.get(server, 0) + 1
            self._generation[server] = gen

            try:
                task = asyncio.ensure_future(self._do_connect(server, gen))
                return await asyncio.wait_for(task, timeout=self._connect_timeout_for(server))
            except (TimeoutError, asyncio.TimeoutError):
                task.cancel()
                # Bump the generation so a late-completing attempt won't commit.
                self._generation[server] = gen + 1
                logger.warning("Timeout connecting to %s", server)
                self._failed.add(server)
                return None
            except (asyncio.CancelledError, Exception) as exc:
                self._generation[server] = gen + 1
                logger.warning("Failed to connect to %s: %s", server, exc)
                self._failed.add(server)
                return None

    async def list_tools(self, server: str) -> list[dict[str, Any]]:
        """Get tool list from a backend (cached after first successful call)."""
        if server in self._tool_cache:
            return self._tool_cache[server]

        session = await self._connect(server)
        if session is None:
            return []

        try:
            task = asyncio.ensure_future(session.list_tools())
            result = await asyncio.wait_for(task, timeout=self._connect_timeout_for(server))
            tools = [
                {
                    "name": t.name,
                    "description": getattr(t, "description", t.name) or t.name,
                    "inputSchema": getattr(t, "inputSchema", {"type": "object"}),
                }
                for t in result.tools
            ]
            self._tool_cache[server] = tools
            return tools
        except (TimeoutError, asyncio.TimeoutError, asyncio.CancelledError, Exception) as exc:
            logger.warning("list_tools failed for %s: %s", server, exc)
            # Drop the (now-suspect) session BEFORE marking failed so the backend
            # is never simultaneously in `connected` and `failed` (the flapping
            # display). Teardown removes session/stack/cache first.
            await self._teardown_backend(server)
            self._failed.add(server)
            return []

    # Per-tool-class wall-clock caps. All three are env-overridable and read
    # LIVE in _resolve_tool_timeout (not cached at import) so an operator can
    # raise them without restarting the gateway:
    #   HYDRA_GATEWAY_TOOL_TIMEOUT_S       — ordinary/quick tools (default 120s)
    #   HYDRA_GATEWAY_LONG_TOOL_TIMEOUT_S  — LLM generate/critique (default 3000s)
    #   HYDRA_GATEWAY_MAX_TOOL_TIMEOUT_S   — hard ceiling on any caller override
    #
    # The flat 120s ceiling used to truncate cross-vendor codex/gemini judge &
    # generate calls on large artifacts (they legitimately run for minutes). A
    # caller may extend a single call with timeout_ms (preferred — it is also in
    # the pp critique/generate schemas, so the same value flows to the backend
    # CLI runner) or timeout_s; the request only ever *raises* the base and is
    # clamped to the hard max so a hung backend can never wedge the gateway
    # forever. The long timeout does NOT hold the per-server connect lock, but a
    # genuinely hung in-flight call occupies that backend's shared session until
    # the cap fires (call_tool then tears the backend down).
    _DEFAULT_TOOL_TIMEOUT = 120.0
    # Raised from 1800 → 3000 to exceed the HYDRA_SUBMIT_TIMEOUT_S default
    # (1800 s) so the hydra_control in-band timeout always fires before the
    # gateway hard-preempts and tears down the backend.
    _DEFAULT_LONG_TOOL_TIMEOUT = 3000.0
    _DEFAULT_MAX_TOOL_TIMEOUT = 3600.0

    # Backend tools whose FINAL dotted segment names an LLM generate/critique
    # call get the long default. Classified the same way as _is_idempotent_tool
    # so "pp_codex.critique" / "pp_agy.generate" resolve by "critique" /
    # "generate" rather than a substring match on the whole name.
    _LONG_TOOL_FINAL_SEGMENTS: frozenset[str] = frozenset({
        "generate", "critique", "best_of",
    })

    # Control-plane workflow tools proxied to hydra_control run a synchronous
    # `python -m hydra_core.cli` subprocess whose OWN cap is generous
    # (HYDRA_PLAN_TIMEOUT_S=180 / STEP=900 / SUBMIT=1800 / FINALIZE=600). Those subprocess caps
    # return a clean in-band {ok:false, error:*_timeout}; the gateway must NOT
    # preempt them with its short 120s default (which instead returns a hard
    # `failed` AND tears the backend down — the observed 4/4 planner timeouts).
    # Classify these by final dotted segment so the gateway cap (long default,
    # 3000s ceiling) always exceeds the subprocess cap. Names come from
    # hydra_control's tool table: "hydra.workflow.plan|step|submit_host_result|
    # submit_envelopes|launch|resume" → final segments below.
    # Four more hydra_control verbs get the long class by FULL tool name (see
    # hydra_core.control_plane_timeouts.HYDRA_CONTROL_LONG_VERBS): finalize,
    # repo.resolve, cockpit.audit, envelope.record. They are not listed here
    # because "resolve" etc. would wrongly lengthen other backends' tools.
    _CONTROL_PLANE_FINAL_SEGMENTS: frozenset[str] = frozenset({
        "plan", "step", "submit_host_result", "submit_envelopes",
        "launch", "resume",
    })

    # Fix 1b (revised): classify by the FINAL dotted segment of the tool name,
    # not by substring/suffix on the whole string.
    #
    # Example: "eights.governance.ceiling.tick" -> final segment "tick"
    #          "pp.workflows_list"              -> final segment "workflows_list"
    #          "es.roster.list"                 -> final segment "list"
    #
    # IDEMPOTENT final segments — curated, confirmed read-only operations.
    # Any final segment NOT in this allow-list is non-idempotent by default.
    _IDEMPOTENT_FINAL_SEGMENTS: frozenset[str] = frozenset({
        "list", "get", "search", "read", "ping", "describe",
        "discover", "health", "scope", "status_get",
        # compound read-only names used as final segments in some backends
        "workflows_list", "workflow_status_get", "memory_search",
        "atlas_query", "schema_inspect", "roster_query",
        "attestation_get", "catalogue", "catalog",
        # F32-H / fable-audit-2 Phase 3a finding 4: venom.cross_check and
        # telemetry.tail are read-only; classify them as idempotent so
        # transient-error retry semantics apply. envelope.record is a mutator
        # (left in _NON_IDEMPOTENT_FINAL_SEGMENTS via absence).
        "cross_check", "tail",
    })

    # NON-IDEMPOTENT override — wins regardless of the allow-list.
    # If the final segment is in this set, single-attempt no matter what.
    # "tick" mutates the shared loop counter (eights.governance.ceiling.tick);
    # "status" alone is too ambiguous and excluded from the allow-list above.
    _NON_IDEMPOTENT_FINAL_SEGMENTS: frozenset[str] = frozenset({
        "tick", "charge", "commit", "propose", "write", "send",
        "execute", "create", "update", "delete", "reset", "register",
        "attest", "request", "resolve", "unfreeze", "rollback",
        "approve", "promote", "scaffold", "isolate", "release",
        # whole-name non-idempotent tools (no dots — they ARE the final segment)
        "start_run", "finalize_run", "send_response", "execute_approved",
        "evolution_commit", "evolution_propose",
    })

    @staticmethod
    def _is_idempotent_tool(tool: str) -> bool:
        """Return True iff the tool is safe to retry on transient error.

        Classification is based on the FINAL dotted segment of the tool name
        so that "eights.governance.ceiling.tick" is classified by "tick" (a
        mutator) rather than by a suffix match on the full string (which would
        incorrectly match the "tick" suffix in the old endswith approach).

        Decision order:
          1. Final segment in _NON_IDEMPOTENT_FINAL_SEGMENTS -> False (mutator wins)
          2. Final segment in _IDEMPOTENT_FINAL_SEGMENTS -> True
          3. Otherwise -> False (deny by default)
        """
        final = tool.lower().split(".")[-1]
        if final in AsyncBackendPool._NON_IDEMPOTENT_FINAL_SEGMENTS:
            return False
        return final in AsyncBackendPool._IDEMPOTENT_FINAL_SEGMENTS

    def _resolve_tool_timeout(self, server: str, tool: str,
                              args: dict[str, Any]) -> float:
        """Resolve the wall-clock cap (seconds) for one proxied tool call.

        base = the long default when the tool's final dotted segment is an LLM
        generate/critique call, else the short default (both env-overridable,
        read live). A caller may extend a single call via ``timeout_ms``
        (preferred) or ``timeout_s`` in ``args``; the request only ever *raises*
        the base, and the result is clamped to the env-overridable hard max (and
        floored at the short default so a misconfigured long<short env can't drop
        a call below the ordinary cap).

        The four hydra_control verbs in HYDRA_CONTROL_LONG_VERBS are matched by
        FULL tool name and get at least the long class; ``hydra.workflow.finalize``
        also gets at least ``finalize_timeout_s() + GATEWAY_MARGIN_S`` (read
        live), so the hydra_control in-band cap fires first.
        """
        final = tool.lower().split(".")[-1]
        short = _env_float("HYDRA_GATEWAY_TOOL_TIMEOUT_S",
                           self._DEFAULT_TOOL_TIMEOUT)
        long = _env_float("HYDRA_GATEWAY_LONG_TOOL_TIMEOUT_S",
                          self._DEFAULT_LONG_TOOL_TIMEOUT)
        hard_max = _env_float("HYDRA_GATEWAY_MAX_TOOL_TIMEOUT_S",
                              self._DEFAULT_MAX_TOOL_TIMEOUT)
        base = (long if final in self._LONG_TOOL_FINAL_SEGMENTS
                or final in self._CONTROL_PLANE_FINAL_SEGMENTS
                else short)
        # Full-name rule for hydra_control verbs (not final-segment based).
        full = tool.lower()
        if full in HYDRA_CONTROL_LONG_VERBS:
            base = max(base, long)
            if full == "hydra.workflow.finalize":
                base = max(base, finalize_timeout_s() + GATEWAY_MARGIN_S)

        override: float | None = None
        if isinstance(args, dict):
            override = _coerce_timeout_seconds(args.get("timeout_ms"),
                                               milliseconds=True)
            if override is None:
                override = _coerce_timeout_seconds(args.get("timeout_s"),
                                                   milliseconds=False)
        if override is not None:
            base = max(base, override)
        # Never below the short floor; never above the hard ceiling. Normalize a
        # misconfigured hard_max < short up to short so an undersized cap can't
        # regress ordinary tools below their own class default.
        hard_max = max(hard_max, short)
        return min(max(base, short), hard_max)

    async def _do_call(self, session: Any, tool: str,
                       args: dict[str, Any]) -> Any:
        """Run session.call_tool in its own coroutine context."""
        return await session.call_tool(tool, args)

    async def call_tool(self, server: str, tool: str,
                        args: dict[str, Any]) -> dict[str, Any]:
        """Forward a tool call to a backend.

        Retries once on stale session ONLY for idempotent (read-only) tools.
        Non-idempotent tools (start_run, finalize_run, writes, venom-class,
        evolution_commit, execute_approved, send_response) get a single attempt
        so that a transport hiccup never double-executes a side-effecting call.
        """
        idempotent = self._is_idempotent_tool(tool)
        max_attempts = 2 if idempotent else 1
        for attempt in range(max_attempts):
            session = await self._connect(server)
            if session is None:
                return {
                    "status": "failed",
                    "error": f"backend {server!r} not connected",
                }
            try:
                effective_timeout = self._resolve_tool_timeout(server, tool, args)
                task = asyncio.ensure_future(self._do_call(session, tool, args))
                result = await asyncio.wait_for(task, timeout=effective_timeout)
                return _extract_result(result)
            except (TimeoutError, asyncio.TimeoutError):
                task.cancel()
                await self._teardown_backend(server)
                self._failed.add(server)
                return {
                    "status": "failed",
                    "error": f"tool {tool} on {server} timed out after {effective_timeout}s",
                    "server": server,
                    "tool": tool,
                }
            except (asyncio.CancelledError, Exception) as exc:
                await self._teardown_backend(server)
                self._failed.add(server)
                if idempotent and attempt == 0:
                    logger.info("Retrying idempotent %s.%s after failure: %s",
                                server, tool, exc)
                    continue
                return {
                    "status": "failed",
                    "error": f"{type(exc).__name__}: {exc}",
                    "server": server,
                    "tool": tool,
                }
        return {"status": "failed", "error": f"exhausted retries for {server}.{tool}"}

    async def discover_all_tools(self) -> list[dict[str, Any]]:
        """Discover tools from all backends. Returns namespaced tool list."""
        all_tools: list[dict[str, Any]] = []
        for server in self.server_names:
            backend_tools = await self.list_tools(server)
            for t in backend_tools:
                all_tools.append({
                    "name": f"{server}__{t['name']}",
                    "description": f"[{server}] {t.get('description', t['name'])}",
                    "inputSchema": t.get("inputSchema", {"type": "object"}),
                    "_backend_server": server,
                    "_backend_tool": t["name"],
                })
        return all_tools

    async def health(self) -> dict[str, Any]:
        return {
            "registered": self.server_names,
            "connected": sorted(self._sessions.keys()),
            "failed": sorted(self._failed),
            "cached_tool_counts": {s: len(t) for s, t in self._tool_cache.items()},
        }

    async def close(self) -> None:
        """Shut down all backend connections independently."""
        for server in list(self._stacks):
            try:
                await self._teardown_backend(server)
            except (asyncio.CancelledError, Exception) as exc:
                logger.warning("Error closing %s: %s", server, exc)
        self._stacks.clear()
        self._sessions.clear()
        self._tool_cache.clear()


GATEWAY_SCHEMA_CACHE = Path.home() / ".hydra" / "gateway_schemas.json"


def _load_schema_cache(path: Path = GATEWAY_SCHEMA_CACHE) -> dict[str, dict[str, Any]]:
    """Load ``{server: {tool_name: inputSchema}}`` written by ``refresh_schemas``.

    Missing/corrupt cache is non-fatal — the gateway falls back to the
    hand-seeded ``SCHEMA_OVERRIDES`` and then ``{"type":"object"}``."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        server: tools
        for server, tools in data.items()
        if isinstance(tools, dict)
    }


_SCHEMA_SHAPE_KEYS = ("properties", "$ref", "anyOf", "oneOf", "allOf",
                      "patternProperties")


def _schema_is_informative(schema: Any) -> bool:
    """True when ``schema`` actually declares an argument shape.

    A bare ``{"type": "object"}`` — or the ``{"type":"object","properties":{},
    "required":null}`` placeholder some backends emit before their tool
    definitions are wired — carries no parameter information. Treating those
    as "present" lets a placeholder clobber a real schema, which is how
    ``pp_codex``/``pp_agy`` ``critique``/``generate`` reached hosts with no
    discoverable ``cwd`` argument (E2-39).
    """
    if not isinstance(schema, dict) or not schema:
        return False
    return any(schema.get(key) for key in _SCHEMA_SHAPE_KEYS)


def _resolve_tool_schema(cached: Any, seeded: Any) -> dict[str, Any]:
    """Pick the advertised schema for one tool.

    The backend-published (cached) schema wins whenever it declares real
    parameters. A placeholder never overwrites an informative hand-seeded
    schema; when neither declares parameters the cached value is still
    preferred so genuinely parameterless tools keep their published shape.
    """
    if _schema_is_informative(cached):
        return cached
    if _schema_is_informative(seeded):
        return seeded
    if isinstance(cached, dict) and cached:
        return cached
    if isinstance(seeded, dict) and seeded:
        return seeded
    return {"type": "object"}


def _apply_schema_cache_to_shed(shed: Any,
                                schema_cache: dict[str, dict[str, Any]]) -> None:
    """Overlay warmed schemas onto the ToolShed catalog entries in place, so
    the progressive-disclosure meta-tools (``gateway.describe`` /
    ``gateway.navigate``) resolve the same real schemas the gateway advertises.
    An informative cache entry wins over a hand-seeded ``input_schema``; a
    placeholder cache entry does not (see ``_resolve_tool_schema``). Catalog
    and ``_by_key`` share entry objects, so a single mutation updates both
    views."""
    if not schema_cache:
        return
    for server_name, entries in shed._catalog.items():
        cached_for_server = schema_cache.get(server_name, {})
        if not cached_for_server:
            continue
        for entry in entries:
            cached = cached_for_server.get(entry.name)
            if cached is None:
                continue
            entry.input_schema = _resolve_tool_schema(cached, entry.input_schema)


_COERCE_SENTINEL = object()


def _coerce_scalar(val: str, declared: Any) -> Any:
    """Lossless cast of a string to a declared scalar JSON type, or sentinel."""
    types = declared if isinstance(declared, list) else [declared]
    if "string" in types:            # caller intends a string — leave it
        return _COERCE_SENTINEL
    s = val.strip()
    if "integer" in types:
        try:
            return int(s)
        except ValueError:
            return _COERCE_SENTINEL
    if "number" in types:
        try:
            return float(s)
        except ValueError:
            return _COERCE_SENTINEL
    if "boolean" in types:
        low = s.lower()
        if low in ("true", "1", "yes"):
            return True
        if low in ("false", "0", "no"):
            return False
    return _COERCE_SENTINEL


def _coerce_args_to_schema(args: Any, schema: Any) -> Any:
    """Best-effort defensive guard: cast top-level string args to the scalar
    type declared by the advertised schema (e.g. ``"3"`` → ``3`` for an
    integer param). Only touches scalar properties with a lossless cast;
    objects, arrays, and unknown-typed values pass through untouched. This
    makes numeric params survive even when a caller serialized them as a
    string despite a correct schema."""
    if not isinstance(args, dict) or not isinstance(schema, dict):
        return args
    props = schema.get("properties")
    if not isinstance(props, dict):
        return args
    out: dict[str, Any] = dict(args)
    for key, val in args.items():
        if not isinstance(val, str):
            continue
        prop = props.get(key)
        if not isinstance(prop, dict):
            continue
        coerced = _coerce_scalar(val, prop.get("type"))
        if coerced is not _COERCE_SENTINEL:
            out[key] = coerced
    return out


def _extract_result(result: Any) -> dict[str, Any]:
    content = getattr(result, "content", None)
    if not content:
        return {"status": "done", "result": str(result)}
    out: list[Any] = []
    for c in content:
        text = getattr(c, "text", None)
        if text is None:
            out.append(str(c))
            continue
        try:
            out.append(json.loads(text))
        except (json.JSONDecodeError, TypeError):
            out.append(text)
    payload = out[0] if len(out) == 1 else out
    return {"status": "done", "result": payload}


# ---------- Meta-tool schemas ----------

META_TOOL_SCHEMAS = {
    "gateway.discover": {
        "description": "List available backend servers, squads, and tool categories.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "server": {"type": "string"},
                "squad": {"type": "string"},
            },
        },
    },
    "gateway.search": {
        "description": "Search tools by keyword across all backend servers.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "server": {"type": "string"},
                "limit": {"type": "integer", "default": 10},
            },
            "required": ["query"],
        },
    },
    "gateway.describe": {
        "description": "Get full schema for a specific backend tool.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "server": {"type": "string"},
                "tool_name": {"type": "string"},
            },
            "required": ["server", "tool_name"],
        },
    },
    "gateway.navigate": {
        "description": "Progressive disclosure: navigate the tool tree. Path: '' (squads) → 'squad' (servers) → 'server' (categories) → 'server/category' (tools) → 'server/category/tool' (schema).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
            },
        },
    },
    "gateway.scope": {
        "description": "Compute intent-based tool scope for a goal.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "goal": {"type": "string"},
                "squads": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["goal"],
        },
    },
    "gateway.health": {
        "description": "Check gateway health: backend connections, tool counts, failures.",
        "inputSchema": {"type": "object", "properties": {}},
    },
}


# ---------- MCP Server ----------

def _build_static_tool_list(
    shed: Any,
    specs: dict[str, dict[str, Any]],
    schema_cache: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Build the tool list from the static toolshed catalog.

    No live connections needed — the toolshed catalogs tools across
    16 backends. Tools are namespaced as ``{server}__{tool_name}`` so
    Claude sees ``mcp__hydra_gateway__{server}__{tool_name}``.
    (Plugin form: ``mcp__plugin_<plugin>_hydra_gateway__{server}__{tool_name}``.)

    Only tools whose server has a matching entry in ``backends.json``
    (the ``specs`` dict) are advertised. If no backends are configured,
    nothing is advertised (prevents false-advertising dead tools).

    The advertised ``inputSchema`` is resolved in priority order:
    ``schema_cache`` (real schemas fetched offline by ``refresh_schemas``)
    → ``entry.input_schema`` (hand-seeded ``SCHEMA_OVERRIDES``) →
    ``{"type":"object"}`` (last-resort when a backend was never refreshed).
    A cache entry that declares no parameters is treated as a placeholder and
    yields to an informative hand-seed rather than overwriting it (E2-39).
    A bare ``{"type":"object"}`` strips param types and makes nested
    objects / numeric args mangle on the proxy hop, so a real schema here
    is what keeps writes like ``eights.memory.add`` and numeric params like
    ``start_run(n=3)`` intact.

    Live backends are connected on-demand only when ``call_tool`` is
    invoked. This avoids startup latency and async context conflicts.
    """
    schema_cache = schema_cache or {}
    filtered = {k for k in specs if k not in _SELF_NAMES}
    if not filtered:
        return []
    tools: list[dict[str, Any]] = []
    for server_name in sorted(shed._catalog.keys()):
        if server_name not in filtered:
            continue
        cached_for_server = schema_cache.get(server_name, {})
        for entry in shed._catalog.get(server_name, []):
            schema = _resolve_tool_schema(cached_for_server.get(entry.name),
                                          entry.input_schema)
            tools.append({
                "name": f"{server_name}__{entry.name}",
                "description": f"[{server_name}] {entry.description}",
                "inputSchema": schema,
                "_backend_server": server_name,
                "_backend_tool": entry.name,
            })
    return tools


def _gateway_call_ctx(
    shed: Any, packs: Any, call_backend: Any, project_root: Path,
) -> GatewayCallContext:
    """Build the governed-call context for this gateway.

    Catalog = the full static ToolShed catalog (server -> {entry.name}).
    ``squad_id`` is None (no caller-identity stamping) so RBAC is skipped under
    strict=False. Module-level so tests can substitute a ctx.
    """
    catalog = {server: {e.name for e in entries}
               for server, entries in shed._catalog.items()}
    return GatewayCallContext(
        call_backend=call_backend, catalog=catalog, squad_id=None,
        packs=packs, project_root=project_root,
    )


_IDENTITY_VERIFIER: Any = None
_IDENTITY_VERIFIER_LOCK = threading.Lock()


def _identity_verifier() -> Any:
    """Process-wide StampVerifier, built lazily; the key is created on first need."""
    global _IDENTITY_VERIFIER
    with _IDENTITY_VERIFIER_LOCK:
        if _IDENTITY_VERIFIER is None:
            try:
                gateway_identity.ensure_key(gateway_identity.key_path(os.environ))
            except (OSError, ValueError):
                pass  # load_key reports the problem on each verify
            _IDENTITY_VERIFIER = gateway_identity.StampVerifier(
                lambda: gateway_identity.load_key(gateway_identity.key_path(os.environ)),
                environ=os.environ)
        return _IDENTITY_VERIFIER


OPERATOR_CAPABILITY_FIELD = "_hydra_operator_capability"


def _pop_operator_capability(clean_args: Any) -> tuple[Any, Any]:
    """Remove the reserved capability arg; it never reaches a backend."""
    if not isinstance(clean_args, dict) or OPERATOR_CAPABILITY_FIELD not in clean_args:
        return clean_args, None
    rest = {k: v for k, v in clean_args.items() if k != OPERATOR_CAPABILITY_FIELD}
    return rest, clean_args[OPERATOR_CAPABILITY_FIELD]


def _advertised_schema(schema: Any, gate_clearing: bool = False) -> Any:
    """Deep copy of ``schema`` for list_tools. A top-level additionalProperties:false
    schema gets an optional ``_hydra_ctx`` object property so the SDK's input
    validation accepts the stamp. The routing copy and catalog are untouched."""
    out = copy.deepcopy(schema)
    if isinstance(out, dict) and out.get("additionalProperties") is False:
        props = out.get("properties")
        if not isinstance(props, dict):
            props = {}
            out["properties"] = props
        props.setdefault(gateway_identity.STAMP_FIELD, {"type": "object"})
        if gate_clearing:
            props.setdefault(OPERATOR_CAPABILITY_FIELD, {"type": "object"})
    return out


def _resolve_call_identity(
    name: str, raw_stamp: Any, clean_args: Any, gctx: GatewayCallContext,
    server_name: str | None, tool_name: str | None,
    packs: Any, project_root: Path,
) -> GatewayCallContext:
    """Identity resolution; returns the per-call ctx. ``off`` and ``audit``
    never change a call outcome. ``enforce`` (read per call) sets
    ``identity_denial`` for a missing/mismatched stamp, switches a verified
    squad to ``rbac_mode='enforce'``, and never refuses an orchestrator stamp
    (D8: ``child_session`` is reported, never acted on). Cancellation passes
    through."""
    mode = "audit"
    try:
        mode = gateway_identity.identity_mode(os.environ)
        if mode == "off":
            return gctx
        check = None
        if raw_stamp is not None:
            check = _identity_verifier().verify(raw_stamp, name, clean_args)
        else:
            _identity_verifier()
        res = gateway_identity.resolve_identity(
            check,
            gateway_identity.ticket_root(os.environ, project_root),
            time.time(), set(packs),
            gateway_identity.main_agent_types(
                project_root / "plugins" / "hydra" / "settings.json"))
        if res.kind == "orchestrator":
            return gctx
        if res.kind == "verified":
            emit_event(gctx, "gateway.identity.verified", {
                "server": server_name, "tool": tool_name,
                "squad_id": res.squad_id, "agent_id": res.agent_id,
                "child_session": res.child_session})
            return dataclasses.replace(
                gctx, squad_id=res.squad_id,
                rbac_mode="enforce" if mode == "enforce" else "shadow")
        if res.kind == "missing":
            emit_event(gctx, "gateway.identity.missing", {"child_session": None})
            reason = "missing"
        else:
            emit_event(gctx, "gateway.identity.mismatch", {
                "reason": res.reason, "ticket_id": res.ticket_id,
                "child_session": res.child_session})
            reason = res.reason or "bad_signature"
        if mode == "enforce":
            return dataclasses.replace(gctx, identity_denial=reason)
        return gctx
    except Exception:  # noqa: BLE001 - audit never changes an outcome; enforce fails closed
        logger.warning("gateway identity resolution failed for %s", name, exc_info=True)
        if mode == "enforce":
            return dataclasses.replace(gctx, identity_denial="identity_error")
        return gctx


def _cli_raw_stamp(arguments: Any) -> tuple[Any, None]:
    """W3.3 D2: the CLI/broker route is unbound. Strip any ``_hydra_ctx`` from
    the client args, discard it unverified, and return ``raw_stamp=None``."""
    clean_args, _discarded = gateway_identity.strip_stamp(arguments)
    return clean_args, None


class GatewayCore:
    """Per-call gateway logic shared by the MCP handler and the CLI broker."""

    def __init__(self, *, specs: dict[str, dict[str, Any]], project_root: Path,
                 pool: Any, shed: Any, packs: Any, tree: Any,
                 cached_tools: list[dict[str, Any]],
                 tool_routing: dict[str, tuple[str, str]],
                 tool_schemas: dict[str, dict[str, Any]],
                 gctx: GatewayCallContext) -> None:
        self.specs = specs
        self.project_root = project_root
        self.pool = pool
        self.shed = shed
        self.packs = packs
        self.tree = tree
        self.cached_tools = cached_tools
        self._tool_routing = tool_routing
        self._tool_schemas = tool_schemas
        self.gctx = gctx

    def _is_gate_clearing(self, name: str) -> bool:
        from hydra_core import gate_clearing
        routed = self._tool_routing.get(name)
        return bool(routed) and gate_clearing.is_gate_clearing(*routed)

    def list_tools_payload(self) -> list[dict[str, Any]]:
        """Advertised tools (backend-routed then meta) as plain dicts."""
        tools: list[dict[str, Any]] = [
            {
                "name": pt["name"],
                "description": pt["description"],
                "inputSchema": _advertised_schema(
                    pt.get("inputSchema", {"type": "object"}),
                    self._is_gate_clearing(pt["name"])),
            }
            for pt in self.cached_tools
        ]
        for name, schema in META_TOOL_SCHEMAS.items():
            tools.append({
                "name": name,
                "description": schema["description"],
                "inputSchema": _advertised_schema(schema["inputSchema"]),
            })
        return tools

    async def dispatch(self, name: str, arguments: Any, *, route: str) -> str:
        """Return the exact JSON text of a tool call. ``route='mcp'`` verifies
        the client stamp; ``route='cli'`` discards it and resolves unbound."""
        if route == "cli":
            clean_args, raw_stamp = _cli_raw_stamp(arguments)
        else:
            # W3.2: the stamp never reaches a backend or meta-tool; strip it first.
            clean_args, raw_stamp = gateway_identity.strip_stamp(arguments)
        clean_args, operator_capability = _pop_operator_capability(clean_args)
        gctx = (self.gctx if operator_capability is None
                else dataclasses.replace(
                    self.gctx, operator_capability=operator_capability))
        packs = self.packs
        project_root = self.project_root
        if name in META_TOOL_SCHEMAS:
            try:
                meta_ctx = _resolve_call_identity(
                    name, raw_stamp, clean_args, gctx,
                    "gateway", name, packs, project_root)
                if meta_ctx.identity_denial is not None:
                    result = gateway_runtime.identity_refusal(
                        "gateway", name, meta_ctx.identity_denial,
                        gateway_runtime.identity_denial_message(
                            meta_ctx.identity_denial), meta_ctx)
                else:
                    result = await _handle_meta_tool(
                        name, clean_args, self.pool, self.shed, packs, self.tree)
            except (asyncio.CancelledError, Exception) as exc:
                logger.error("meta-tool %s failed: %s", name, exc, exc_info=True)
                result = {"status": "failed", "error": f"{type(exc).__name__}: {exc}"}
            from hydra_core.strict_json import dumps_tool_response_safe
            return dumps_tool_response_safe(result, label=f"tool_response:{name}")

        # P1.4: guard the backend-routed calls the same way the meta-tool branch
        # above is guarded. pool.call_tool contains its own timeouts/errors into
        # failed dicts, but cancelling a wedged in-flight call_tool can surface an
        # anyio cancel-scope RuntimeError ("Attempted to exit a cancel scope...")
        # asynchronously during teardown. If that escapes this handler it
        # propagates into server.run and closes the WHOLE gateway stdio loop
        # ("Connection closed" -> forced /mcp reconnect). Contain it to THIS call.
        try:
            routed = self._tool_routing.get(name)
            if routed:
                backend_server, backend_tool = routed
                call_ctx = _resolve_call_identity(
                    name, raw_stamp, clean_args, gctx,
                    backend_server, backend_tool, packs, project_root)
                # Defensive coercion: cast string scalars to the advertised type
                # so numeric/boolean params survive even if a caller sent a string.
                arguments = _coerce_args_to_schema(
                    clean_args, self._tool_schemas.get(name))
                result = await governed_call(
                    backend_server, backend_tool, arguments, call_ctx)
                from hydra_core.strict_json import dumps_tool_response_safe
                return dumps_tool_response_safe(result, label=f"tool_response:{name}")

            # Fallback for dynamically-discovered tools not in the static catalog
            if "__" in name:
                parts = name.split("__", 1)
                if len(parts) == 2:
                    call_ctx = _resolve_call_identity(
                        name, raw_stamp, clean_args, gctx,
                        parts[0], parts[1], packs, project_root)
                    # W3.1: the fallback is governed too -- an uncatalogued
                    # server__tool is refused (gateway.catalog_refused).
                    result = await governed_call(
                        parts[0], parts[1], clean_args, call_ctx)
                    from hydra_core.strict_json import dumps_tool_response_safe
                    return dumps_tool_response_safe(result, label=f"tool_response:{name}")
        except (asyncio.CancelledError, Exception) as exc:
            logger.error("gateway call_tool %s failed: %s", name, exc, exc_info=True)
            return json.dumps({
                "status": "failed",
                "error": f"{type(exc).__name__}: {exc}",
                "tool": name,
            }, default=str)

        return json.dumps({
            "status": "failed",
            "error": f"unknown tool: {name}. Use gateway.search to find tools.",
        })


def build_gateway_core(
    specs: dict[str, dict[str, Any]], project_root: Path, *, pool: Any,
) -> GatewayCore:
    """Build the shared gateway core (catalog, routing, governed ctx)."""
    shed = build_default_shed()
    packs = discover_squads(project_root)
    tree = ProgressiveDisclosureTree(shed, packs)

    # Build tool list from static catalog -- no live connections at startup.
    # Backends are connected on-demand when call_tool is invoked. The schema
    # cache (warmed offline by refresh_schemas) overlays real backend schemas
    # so advertised tools carry typed params; absent a cache we fall back to
    # the hand-seeded SCHEMA_OVERRIDES, then {"type":"object"}.
    schema_cache = _load_schema_cache()
    # Overlay warmed schemas onto the shed so describe/navigate match the
    # advertised list, then build the advertised tool list.
    _apply_schema_cache_to_shed(shed, schema_cache)
    cached_tools = _build_static_tool_list(shed, specs, schema_cache)

    # Explicit routing lookup: tool display name -> (backend_server, backend_tool).
    # Avoids fragile string splitting on "__".
    tool_routing: dict[str, tuple[str, str]] = {
        pt["name"]: (pt["_backend_server"], pt["_backend_tool"])
        for pt in cached_tools
    }
    # Display name -> advertised inputSchema, for the defensive coercion guard.
    tool_schemas: dict[str, dict[str, Any]] = {
        pt["name"]: pt.get("inputSchema", {}) for pt in cached_tools
    }
    # W3.1: every backend call goes through governed_call (catalog -> RBAC ->
    # venom -> backend). The backend proxy (timeouts, cancel handling) is the
    # unchanged pool.call_tool.
    gctx = _gateway_call_ctx(shed, packs, pool.call_tool, project_root)
    return GatewayCore(
        specs=specs, project_root=project_root, pool=pool, shed=shed,
        packs=packs, tree=tree, cached_tools=cached_tools,
        tool_routing=tool_routing, tool_schemas=tool_schemas, gctx=gctx)


# --------------------------------------------------------------------------- #
# W3.3 broker wiring (Hydra#96). The broker authenticates the transport only;
# every call it serves goes through GatewayCore.dispatch(route='cli').
# --------------------------------------------------------------------------- #

_WINERROR_REFUSED = 10061


def _probe_endpoint(host: str, port: int, timeout: float = 0.5) -> str:
    """Classify a TCP connect: 'refused' (definitive), 'timeout' or 'other'.

    Test seam. Only 'refused' lets the stale sweep remove a file; a live
    listener, a timeout and every other error all map to a keep.
    """
    try:
        sock = socket.create_connection((host, port), timeout=timeout)
    except ConnectionRefusedError:
        return "refused"
    except (TimeoutError, socket.timeout):
        return "timeout"
    except OSError as exc:
        return "refused" if getattr(exc, "winerror", None) == _WINERROR_REFUSED else "other"
    try:
        sock.close()
    except OSError:
        pass
    return "other"


def _sweep_stale_endpoints(environ: dict[str, str] | Any) -> None:
    """Remove another instance's endpoint file ONLY on a definitive refusal.

    Never touches this pid's file and never uses os.kill.
    """
    own_pid = os.getpid()
    for cand in gateway_broker.read_candidates(environ):
        ep = cand.endpoint
        if ep is None or ep.pid == own_pid:
            continue
        if _probe_endpoint(ep.host, ep.port, 0.5) == "refused":
            gateway_broker.remove_endpoint(cand.path)


class _BrokerHandle:
    """A running broker plus its endpoint file; torn down in run()'s finally."""

    def __init__(self, listener: Any, path: Path) -> None:
        self.listener = listener
        self.path = path
        self._backstop = lambda: gateway_broker.remove_endpoint(self.path)
        atexit.register(self._backstop)

    def disarm(self) -> None:
        atexit.unregister(self._backstop)


def _broker_handler(core: GatewayCore) -> Any:
    """Map broker ops onto the shared core. Payload errors never raise."""

    def _bad(msg: str) -> str:
        from hydra_core.strict_json import dumps_tool_response_safe
        return dumps_tool_response_safe(
            {"status": "failed", "error": msg}, label="broker_response")

    async def handler(op: str, payload: Any) -> Any:
        if op == "list":
            return core.list_tools_payload()
        if not isinstance(payload, dict):
            return _bad("invalid payload")
        if op == "call":
            server, tool, args = payload.get("server"), payload.get("tool"), payload.get("args", {})
            if not isinstance(server, str) or not isinstance(tool, str)                     or not isinstance(args, dict):
                return _bad("invalid call payload")
            return await core.dispatch(f"{server}__{tool}", args, route="cli")
        if op == "describe":
            return await core.dispatch("gateway.describe", payload, route="cli")
        return _bad("unknown op")

    return handler


async def _start_broker(core: GatewayCore, environ: Any) -> _BrokerHandle | None:
    """Sweep, serve, then write the endpoint file LAST. Fail-soft: any failure
    emits gateway.broker.start_failed (error class only) and leaves no file."""
    if str(environ.get("HYDRA_GATEWAY_BROKER", "")).strip().lower() == "off":
        return None
    listener = None
    try:
        try:
            await asyncio.to_thread(_sweep_stale_endpoints, environ)
        except Exception:  # a sweep problem never blocks the broker
            logger.debug("stale endpoint sweep failed", exc_info=True)
        token = secrets.token_bytes(gateway_broker.TOKEN_BYTES).hex()
        listener = await gateway_broker.serve(_broker_handler(core), token)
        instance_id = secrets.token_hex(8)
        try:
            path = gateway_broker.write_endpoint(
                environ, token, listener.port, instance_id)
        except BaseException:
            await listener.close()
            listener = None
            raise
    except Exception as exc:
        if listener is not None:
            with contextlib.suppress(Exception):
                await listener.close()
        emit_event(core.gctx, "gateway.broker.start_failed",
                   {"error_class": type(exc).__name__})
        return None
    emit_event(core.gctx, "gateway.broker.started",
               {"port": listener.port, "instance_id": instance_id})
    return _BrokerHandle(listener, path)


def main() -> None:
    try:
        from mcp.server import Server
        from mcp.server.stdio import stdio_server
        import mcp.types as t
    except ImportError:
        sys.stderr.write("hydra-gateway: mcp SDK required. pip install mcp\n")
        sys.exit(1)

    specs = _load_backend_registry()

    project_root = _HERE.parents[2]
    # The pool handles on-demand connections for call_tool proxying.
    pool = AsyncBackendPool(specs)
    core = build_gateway_core(specs, project_root, pool=pool)

    server = Server("hydra-gateway")

    @server.list_tools()
    async def _list_tools():
        return [t.Tool(**tp) for tp in core.list_tools_payload()]

    @server.call_tool()
    async def _call_tool(name: str, arguments: dict):
        return [t.TextContent(
            type="text", text=await core.dispatch(name, arguments, route="mcp"))]

    async def run() -> None:
        broker = await _start_broker(core, os.environ)
        try:
            async with stdio_server() as (r, w):
                try:
                    await server.run(r, w, server.create_initialization_options())
                except (asyncio.CancelledError, Exception) as exc:
                    logger.critical("Gateway server exiting: %s", exc, exc_info=True)
        finally:
            try:
                if broker is not None:
                    try:
                        await broker.listener.close()
                    finally:
                        gateway_broker.remove_endpoint(broker.path)
                        broker.disarm()
            finally:
                await pool.close()

    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass


async def _handle_meta_tool(
    name: str,
    args: dict[str, Any],
    pool: AsyncBackendPool,
    shed: Any,
    packs: dict,
    tree: Any,
) -> dict[str, Any]:
    if name == "gateway.health":
        return await pool.health()

    if name == "gateway.discover":
        squad_filter = args.get("squad")
        if squad_filter and squad_filter in packs:
            from hydra_core.tool_scope import squad_tool_manifest
            return squad_tool_manifest(packs[squad_filter])
        # Probe backends concurrently — list_tools already enforces a per-call
        # timeout, and _connect serializes per server, so one slow/cold backend
        # no longer blocks the whole sweep behind it.
        names = pool.server_names

        async def _probe(s: str) -> dict[str, Any]:
            try:
                tools = await pool.list_tools(s)
                return {"server": s, "tool_count": len(tools)}
            except (asyncio.CancelledError, Exception) as exc:
                logger.warning("discover failed for %s: %s", s, exc)
                return {"server": s, "tool_count": 0, "error": str(exc)}

        server_info = list(
            await asyncio.gather(*(_probe(s) for s in names))
        )
        return {
            "servers": server_info,
            "squads": [
                {"slug": s, "name": p.name, "entrypoint": p.entrypoint}
                for s, p in sorted(packs.items())
            ],
        }

    if name == "gateway.search":
        results = shed.search(
            args.get("query", ""),
            server=args.get("server"),
            limit=int(args.get("limit", 10)),
        )
        return {
            "results": [
                {"server": r.server, "name": r.name,
                 "description": r.description, "relevance": r.relevance_score}
                for r in results
            ],
        }

    if name == "gateway.describe":
        entry = shed.describe(args.get("server", ""), args.get("tool_name", ""))
        return entry or {"error": "not_found"}

    if name == "gateway.navigate":
        return tree.navigate(args.get("path", ""))

    if name == "gateway.scope":
        ts = compute_tool_scope(
            args.get("goal", ""),
            args.get("squads", []),
            packs,
            toolshed=shed,
        )
        return {
            "relevant_tools": list(ts.relevant_tools),
            "relevant_categories": list(ts.relevant_categories),
            "intent_keywords": list(ts.intent_keywords),
        }

    return {"error": f"unknown meta-tool: {name}"}


if __name__ == "__main__":
    main()
