"""BrokerDispatcher: attended-mode dispatcher that prefers the gateway broker.

Drop-in for ``MCPStdioDispatcher`` on the attended path. Each ``call_mcp`` is
sent to the loopback gateway broker (``gateway_broker.request``). The
RBAC/venom pre-check, the per-tool timeout and the stdio fallback are all
reused from one internal ``MCPStdioDispatcher`` -- no logic is copied.

Outcome handling (W3.5):
  ok            -> decode the response like ``_extract_mcp_result`` does
  absent        -> nothing was sent; fall back to stdio exactly once
  auth_failed   -> raise BrokerDispatchError, no fallback, no retry
  indeterminate -> raise BrokerDispatchError, no fallback, no retry (the call
                   may already have executed, so replaying it is unsafe)
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
from pathlib import Path
from typing import Any

from . import gateway_broker
from .dispatcher import MCPStdioDispatcher

logger = logging.getLogger(__name__)


class BrokerDispatchError(RuntimeError):
    """A broker call that must not be retried or replayed on stdio."""

    def __init__(self, kind: str, payload: dict[str, Any]) -> None:
        super().__init__(f"broker dispatch {kind}: {payload}")
        self.kind = kind
        self.payload = payload


def _decode_response(response: Any) -> Any:
    """Decode one broker response like ``_extract_mcp_result`` decodes a block."""
    if isinstance(response, str):
        try:
            return json.loads(response)
        except (json.JSONDecodeError, TypeError):
            return response
    return response


class BrokerDispatcher:
    live_execution = True

    def __init__(self, project_root: Path, *, verbose: bool = False) -> None:
        self.project_root = Path(project_root)
        self.verbose = verbose
        self._squad_packs: dict[str, Any] = {}
        self._stdio = MCPStdioDispatcher(self.project_root, verbose=verbose)
        self._stdio_used = False

    def set_squad_packs(self, packs: dict[str, Any]) -> None:
        self._squad_packs = packs
        self._stdio.set_squad_packs(packs)

    @staticmethod
    def _drive(coro_factory: Any) -> Any:
        """Run an async broker request to completion from sync code.

        ``asyncio.run`` when this thread has no running loop; otherwise on a
        worker thread (which has none), as ``MCPStdioDispatcher._run`` does.
        """
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(coro_factory())
        box: dict[str, Any] = {}

        def _worker() -> None:
            try:
                box["value"] = asyncio.run(coro_factory())
            except BaseException as exc:  # noqa: BLE001 — re-raised on caller
                box["error"] = exc

        t = threading.Thread(target=_worker, name="hydra-broker-run", daemon=True)
        t.start()
        t.join()
        if "error" in box:
            raise box["error"]
        return box["value"]

    def call_mcp(self, server: str, tool: str, args: dict[str, Any],
                 *, squad_id: str | None = None) -> Any:
        refusal = self._stdio._precheck(server, tool, args, squad_id)
        if refusal is not None:
            return refusal
        timeout = (self._stdio._resolve_tool_timeout(server, tool)
                   + self._stdio._overall_overhead())
        payload = {"server": server, "tool": tool, "args": args}
        outcome = self._drive(lambda: gateway_broker.request(
            "call", payload, os.environ, call_timeout=timeout))
        if outcome.kind == "ok":
            return _decode_response(outcome.response)
        if outcome.kind == "absent":
            logger.warning(
                "dispatch.broker_fallback server=%s tool=%s reason=%s",
                server, tool, outcome.reason,
                extra={"event": "dispatch.broker_fallback", "server": server,
                       "tool": tool, "reason": outcome.reason},
            )
            self._stdio_used = True
            return self._stdio.call_mcp(server, tool, args, squad_id=squad_id)
        raise BrokerDispatchError(
            outcome.kind, gateway_broker.outcome_refusal(outcome, server, tool))

    def close_pooled_sessions(self, *, timeout_s: float = 1.5) -> None:
        """Best-effort; only the stdio fallback ever holds pooled sessions."""
        if not self._stdio_used:
            return
        try:
            self._stdio.close_pooled_sessions(timeout_s=timeout_s)
        except Exception:  # noqa: BLE001 — never raise from a best-effort close
            pass
