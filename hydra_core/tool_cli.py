"""W3.3 `hydra tool` commands (Hydra#96): list | describe | call.

Design: ``docs/design/w3-3-tool-cli-broker.md``. The CLI never decides policy.
It sends one request to a live gateway over the authenticated loopback broker.
Only when no broker answers BEFORE dispatch may it fall back to an in-process
core (``route='cli'``, unbound). Once a request frame has been written the
outcome is final: ``indeterminate`` exits 2 with no fallback and no retry.

Seams (monkeypatched in tests): ``_try_broker``, ``_handle_outcome``,
``_make_stdio_pool``, ``_call_timeout``.

Environment knobs: ``HYDRA_TOOL_FALLBACK=off`` disables the in-process
fallback; ``HYDRA_TOOL_CALL_TIMEOUT_S`` sets the post-dispatch timeout.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any, Mapping

from hydra_core import gateway_broker, gateway_identity, gateway_runtime
from hydra_core.gateway_broker import BrokerError, BrokerOutcome
from hydra_core.strict_json import dumps_tool_response_safe

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2

DEFAULT_CALL_TIMEOUT_S = 300.0


def _call_timeout() -> float:
    """Seconds the client waits for a broker response after dispatch."""
    raw = os.environ.get("HYDRA_TOOL_CALL_TIMEOUT_S", "").strip()
    try:
        value = float(raw) if raw else DEFAULT_CALL_TIMEOUT_S
    except ValueError:
        return DEFAULT_CALL_TIMEOUT_S
    return value if 0 < value < float("inf") else DEFAULT_CALL_TIMEOUT_S


def _make_stdio_pool(specs: dict[str, dict[str, Any]]) -> Any:
    """Build the in-process stdio backend pool (fallback path only)."""
    from mcp_servers.hydra_gateway import server as gw
    return gw.AsyncBackendPool(specs)


def _try_broker(op: str, payload: Any, environ: Mapping[str, str]) -> BrokerOutcome:
    """One broker attempt (newest live gateway first); classified per D3."""
    return asyncio.run(gateway_broker.request(
        op, payload, environ, call_timeout=_call_timeout()))


def _print(text: str) -> None:
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def _print_outcome_refusal(outcome: BrokerOutcome, server: str, tool: str) -> None:
    _print(dumps_tool_response_safe(
        gateway_broker.outcome_refusal(outcome, server, tool), label="cli_refusal"))


def _usage_error(message: str) -> int:
    # Fixed text only: user-supplied input is never echoed.
    sys.stderr.write(f"hydra tool: {message}\n")
    return EXIT_USAGE


def _parse_json_args(raw: list[str], stdin: Any) -> dict[str, Any] | None:
    """One JSON object, positional or '-' for stdin. None means invalid."""
    if len(raw) > 1:
        return None
    if not raw:
        return {}
    text = raw[0]
    if text == "-":
        try:
            text = stdin.read()
        except (OSError, ValueError):
            return None

    def _reject(_: str) -> Any:
        raise ValueError("non-finite number")

    try:
        parsed = json.loads(text, parse_constant=_reject)
    except (ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _fallback_allowed(no_fallback: bool, environ: Mapping[str, str]) -> bool:
    if no_fallback:
        return False
    return str(environ.get("HYDRA_TOOL_FALLBACK", "")).strip().lower() != "off"


def _output_of(op: str, response: Any) -> tuple[str, bool]:
    """(text to print, is_failure). Text responses are printed exactly."""
    if isinstance(response, str):
        try:
            parsed = json.loads(response)
        except ValueError:
            return response, False
        return response, gateway_runtime._is_failure(parsed)
    return dumps_tool_response_safe(response, label=f"cli_{op}"), False


def _identity(op: str, payload: Any) -> tuple[str, str]:
    if op == "call" and isinstance(payload, dict):
        return str(payload.get("server", "")), str(payload.get("tool", ""))
    if op == "describe" and isinstance(payload, dict):
        return str(payload.get("server", "")), str(payload.get("tool_name", ""))
    return "gateway", op


async def _fallback_dispatch(op: str, payload: Any, environ: Mapping[str, str]) -> Any:
    from mcp_servers.hydra_gateway import server as gw
    specs = gw._load_backend_registry()
    pool = _make_stdio_pool(specs)
    try:
        root = Path(gw.__file__).resolve().parents[2]
        core = gw.build_gateway_core(specs, root, pool=pool)
        server, tool = _identity(op, payload)
        # The args are never part of the event: identifiers and mode only.
        gateway_runtime.emit_event(core.gctx, "gateway.cli.fallback", {
            "server": server, "tool": tool,
            "identity_mode": gateway_identity.identity_mode(environ),
            "child_session_marker":
                str(environ.get("CLAUDE_CODE_CHILD_SESSION", "")) == "1"})
        if op == "list":
            return core.list_tools_payload()
        if op == "describe":
            return await core.dispatch("gateway.describe", payload, route="cli")
        return await core.dispatch(f"{server}__{tool}", payload["args"], route="cli")
    finally:
        close = getattr(pool, "close", None)
        if close is not None:
            await close()


def _run_fallback(op: str, payload: Any, environ: Mapping[str, str]) -> int:
    server, tool = _identity(op, payload)
    try:
        response = asyncio.run(asyncio.wait_for(
            _fallback_dispatch(op, payload, environ), _call_timeout()))
    except ImportError:
        _print_outcome_refusal(
            BrokerOutcome("absent", reason="fallback_unavailable"), server, tool)
        return EXIT_USAGE
    except Exception as exc:  # noqa: BLE001 - class name only, never args
        _print(dumps_tool_response_safe(
            {"status": "failed", "error": type(exc).__name__, "tool": tool},
            label="cli_fallback_error"))
        return EXIT_FAILED
    text, failed = _output_of(op, response)
    _print(text)
    return EXIT_FAILED if failed else EXIT_OK


def _handle_outcome(outcome: BrokerOutcome, op: str, payload: Any,
                    environ: Mapping[str, str], no_fallback: bool) -> int:
    server, tool = _identity(op, payload)
    if outcome.kind == "ok":
        text, failed = _output_of(op, outcome.response)
        _print(text)
        return EXIT_FAILED if failed else EXIT_OK
    if outcome.kind in ("auth_failed", "indeterminate"):
        # indeterminate: the request frame was written, so the tool may have
        # run. Never fall back, never retry.
        _print_outcome_refusal(outcome, server, tool)
        return EXIT_USAGE
    if not _fallback_allowed(no_fallback, environ):
        _print_outcome_refusal(outcome, server, tool)
        return EXIT_USAGE
    return _run_fallback(op, payload, environ)


def cmd_tool(args: Any) -> int:
    """Entry point for ``hydra tool ...`` (argparse namespace from cli.main)."""
    environ = os.environ
    no_fallback = bool(getattr(args, "no_fallback", False))
    sub = args.toolcmd
    if getattr(args, "tool_junk", False):
        return _usage_error("invalid arguments")
    if sub == "list":
        op, payload = "list", {}
    elif sub == "describe":
        if not args.server or not args.tool:
            return _usage_error("server and tool must be non-empty")
        op, payload = "describe", {"server": args.server, "tool_name": args.tool}
    elif sub == "call":
        if not args.server or not args.tool:
            return _usage_error("server and tool must be non-empty")
        parsed = _parse_json_args(list(args.json_args), sys.stdin)
        if parsed is None:
            return _usage_error("arguments must be a single JSON object or '-'")
        op, payload = "call", {"server": args.server, "tool": args.tool,
                               "args": parsed}
    else:
        return _usage_error("unknown tool command")
    try:
        outcome = _try_broker(op, payload, environ)
    except BrokerError:
        return _usage_error("request could not be encoded")
    return _handle_outcome(outcome, op, payload, environ, no_fallback)
