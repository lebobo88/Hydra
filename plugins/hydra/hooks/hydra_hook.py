#!/usr/bin/env python3
"""Hydra attended-dispatch audit hook (Hydra#86) -- Claude Code Agent hook.

Stdlib only. Deliberately imports NOTHING from ``hydra_core`` -- this file
must run standalone (``sys.executable -I path/to/hydra_hook.py``) outside
the repo, with no ``hydra_core`` on ``sys.path``. Several of the constants
and small helpers below are therefore hand-mirrored copies of the
equivalent ``hydra_core`` logic (``dispatch_seam.canonical_prompt_text``,
``host_bridge.cursor_path``, the ticket/cursor schema ints, the native-lead
table) rather than imports. A test suite pins each mirrored copy against
the real thing so the two cannot silently drift.

Invocation: ``python hydra_hook.py pre`` or ``python hydra_hook.py post``.
Falls back to the stdin payload's ``hook_event_name`` when argv has no
mode. ``main()`` catches every exception and always returns 0 -- this is
an audit-only hook; it must never block or crash a real Agent dispatch.

Audit mode: this hook never grants or denies a dispatch. It only records
what WOULD have happened (ticket match/deny, prompt match) for later
reconciliation, and optionally emits a stdout ``updatedInput`` payload
when ``HYDRA_HOOK_REPLACE_PROMPT=1`` and the live ticket's pending prompt
disagrees with what the spawn is about to send.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# --------------------------------------------------------------------------- #
# Mirrored schema constants (pinned against hydra_core by a test)            #
# --------------------------------------------------------------------------- #

TICKET_SCHEMA: int = 1
CURSOR_SCHEMA: int = 1

# --------------------------------------------------------------------------- #
# Governed-type table                                                        #
# --------------------------------------------------------------------------- #

BARE_GOVERNED: frozenset[str] = frozenset({
    "engineer",
    "judge-cross-vendor",
    "judge-same-vendor",
    "plan-author",
})

# Mirrors {p.qualified_lead_agent for p in native_packs.NATIVE_PACKS.values()}.
# A test pins this literal against the real import.
NATIVE_LEADS: frozenset[str] = frozenset({
    "hydra:plan-author",
    "executive-suite:boardroom",
    "rlm-creative:calliope",
    "senate:general-counsel",
    "rlm-gaming:the-director",
    "marketbliss:marketing-supervisor",
})


# Mirrors {p.plugin for s, p in native_packs.NATIVE_PACKS.items() if s != 'planning'}.
# Fast path for QUALIFIED agent types only; pinned by a parity test. Eligibility,
# adoption and staleness are decided by the engine (``consult open --agent-type``).
CONSULT_PLUGINS: frozenset[str] = frozenset({
    "executive-suite", "marketbliss", "rlm-creative", "rlm-gaming", "senate",
})

# Claude Code built-in agent types: never offered to the consult engine.
CLAUDE_BUILTIN_AGENT_TYPES: frozenset[str] = frozenset({
    "general-purpose", "Explore", "Plan", "claude-code-guide",
    "statusline-setup", "web-fetch", "claude",
})


def normalize(t: Any) -> str:
    """Strip one leading ``'hydra:'`` and nothing else."""
    if not isinstance(t, str):
        return ""
    if t.startswith("hydra:"):
        return t[len("hydra:"):]
    return t


_GOVERNED_NORMALIZED: frozenset[str] = frozenset(
    normalize(x) for x in (BARE_GOVERNED | NATIVE_LEADS)
)


def is_governed(t: Any) -> bool:
    return normalize(t) in _GOVERNED_NORMALIZED


# --------------------------------------------------------------------------- #
# Safe-metadata policy                                                       #
# --------------------------------------------------------------------------- #

_SAFE_STR_RE: re.Pattern[str] = re.compile(r"^[A-Za-z0-9._:\-\[\]]+$")


def _safe_num(v: Any) -> int | float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return v
    return None


def _safe_str(v: Any) -> str | None:
    if not isinstance(v, str):
        return None
    if not (1 <= len(v) <= 128):
        return None
    if not _SAFE_STR_RE.fullmatch(v):
        return None
    return v


# --------------------------------------------------------------------------- #
# Mirrored dispatch_seam / host_bridge helpers                               #
# --------------------------------------------------------------------------- #

def canonical_prompt_text(action: dict[str, Any]) -> str:
    """Byte-for-byte mirror of ``dispatch_seam.canonical_prompt_text``."""
    parts: list[str] = []
    for key in ("prompt", "instructions", "artifact_text"):
        val = action.get(key)
        if isinstance(val, str):
            parts.append(f"{key}\n{len(val)}\n{val}\n")
    return "".join(parts)


def cursor_path(project_root: str | Path, workflow_id: str, run_id: str) -> Path:
    """Mirror of ``host_bridge.cursor_path``."""
    safe_run = "".join(c for c in str(run_id) if c.isalnum() or c in "-_") or "run"
    return (Path(project_root) / ".hydra" / str(workflow_id)
            / "attended" / f"{safe_run}.json")


# --------------------------------------------------------------------------- #
# Write confinement                                                          #
# --------------------------------------------------------------------------- #

def _write_confined(root: Path, filename: str, text: str) -> None:
    """Append ``text`` to ``<root>/.hydra/<filename>``, refusing the write if
    either ``<root>/.hydra`` itself or the final target resolves (via
    realpath) outside the project root / the ``.hydra`` directory. Never
    raises. ``<root>/.hydra`` is created only after confirming its would-be
    realpath lands inside the project root -- this also holds when
    ``<root>/.hydra`` is (or would resolve through) a symlink or junction to
    an outside directory."""
    try:
        root_real = os.path.normcase(os.path.realpath(str(root)))
        hydra_dir = root / ".hydra"

        try:
            hydra_real_precreate = os.path.normcase(os.path.realpath(str(hydra_dir)))
        except Exception:
            return
        if hydra_real_precreate == root_real:
            return
        try:
            if os.path.commonpath([root_real, hydra_real_precreate]) != root_real:
                return
        except ValueError:
            return

        os.makedirs(str(hydra_dir), exist_ok=True)

        try:
            hydra_real = os.path.normcase(os.path.realpath(str(hydra_dir)))
        except Exception:
            return
        if hydra_real == root_real:
            return
        try:
            if os.path.commonpath([root_real, hydra_real]) != root_real:
                return
        except ValueError:
            return

        target = hydra_dir / filename
        try:
            target_real = os.path.normcase(os.path.realpath(str(target)))
        except Exception:
            return
        if target_real == hydra_real:
            return
        try:
            if os.path.commonpath([hydra_real, target_real]) != hydra_real:
                return
        except ValueError:
            return

        with open(str(target), "a", encoding="utf-8") as f:
            f.write(text)
    except Exception:
        return


def _append_jsonl(root: Path, filename: str, obj: dict[str, Any]) -> None:
    try:
        text = json.dumps(obj, ensure_ascii=False) + "\n"
    except Exception:
        return
    _write_confined(root, filename, text)


# --------------------------------------------------------------------------- #
# Shape recorder                                                             #
# --------------------------------------------------------------------------- #

_SHAPE_KEY_RE: re.Pattern[str] = re.compile(r"^[A-Za-z0-9_]{1,64}$")


def _shape_of(value: Any) -> Any:
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            key_out = k if (isinstance(k, str) and _SHAPE_KEY_RE.fullmatch(k)) else "<key>"
            if key_out in out:
                continue
            out[key_out] = _shape_of(v)
        return out
    if isinstance(value, list):
        return [_shape_of(v) for v in value]
    if value is None:
        return "NoneType"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "str"
    return type(value).__name__


def _maybe_record_shapes(
    root: Path, mode: str, payload: dict[str, Any], environ: dict[str, str],
) -> None:
    if environ.get("HYDRA_HOOK_RECORD_SHAPES") != "1":
        return
    record = {"event": mode, "shape": _shape_of(payload)}
    _append_jsonl(root, "hydra_hook.shapes.jsonl", record)


# --------------------------------------------------------------------------- #
# Ticket lookup                                                              #
# --------------------------------------------------------------------------- #

def _parse_aware_dt(s: Any) -> datetime:
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        raise ValueError("naive datetime")
    return dt


def _validate_ticket(data: Any) -> dict[str, Any] | None:
    if not isinstance(data, dict):
        return None
    if data.get("schema") != TICKET_SCHEMA:
        return None
    if data.get("mode") != "audit":
        return None
    for key in ("workflow_id", "run_id", "call_key", "ticket_id", "agent_type",
                "prompt_sha256"):
        if not isinstance(data.get(key), str):
            return None
    try:
        created = _parse_aware_dt(data["created_at"])
        expires = _parse_aware_dt(data["expires_at"])
    except Exception:
        return None
    return {"raw": data, "created": created, "expires": expires}


def resolve_ticket(
    root: Path, subagent_type: str, now: datetime,
) -> tuple[str, str | None, dict[str, Any] | None, int]:
    """Returns ``(decision, reason, ticket, live_candidates)``.

    ``decision`` is ``'found'`` or ``'would_deny'``; ``reason`` is set for
    ``'would_deny'`` (one of ``expired``, ``type_mismatch``, ``unreadable``,
    ``no_ticket``) and ``None`` for ``'found'``. ``ticket`` is the selected
    ticket's raw dict, or ``None``."""
    norm_target = normalize(subagent_type)
    live_matches: list[tuple[datetime, str, dict[str, Any]]] = []
    has_expired_match = False
    other_type_live = False
    any_invalid = False

    # #226: read ONLY the live index; never scan per-workflow history.
    index_dir = root / ".hydra" / "_tickets"
    try:
        paths = sorted(index_dir.glob("*.json"))
    except Exception:
        paths = []

    for p in paths:
        try:
            with open(str(p), "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            any_invalid = True
            continue
        parsed = _validate_ticket(data)
        if parsed is None:
            any_invalid = True
            continue
        raw = parsed["raw"]
        t_norm = normalize(raw.get("agent_type", ""))
        is_live = parsed["expires"] > now
        if t_norm == norm_target:
            if is_live:
                live_matches.append((parsed["created"], raw["ticket_id"], raw))
            else:
                has_expired_match = True
        else:
            if is_live:
                other_type_live = True

    if live_matches:
        best = min(live_matches, key=lambda item: (-item[0].timestamp(), item[1]))
        return "found", None, best[2], len(live_matches)
    if has_expired_match:
        return "would_deny", "expired", None, 0
    if other_type_live:
        return "would_deny", "type_mismatch", None, 0
    if any_invalid:
        return "would_deny", "unreadable", None, 0
    return "would_deny", "no_ticket", None, 0


def _check_prompt(
    root: Path, ticket: dict[str, Any], tool_input: dict[str, Any],
) -> tuple[str, bool | None, bool, dict[str, Any] | None]:
    """Returns ``(prompt_check, prompt_match, would_replace, pending_action)``.

    ``workflow_id``/``run_id`` are validated against the safe-metadata policy
    before being used to build the cursor path. An identifier that fails the
    policy (whitespace, oversized, or containing characters outside the safe
    charset) is never used for path construction; the cursor load is skipped
    entirely and this reports ``'cursor_unavailable'``, same as a missing
    cursor file."""
    safe_workflow_id = _safe_str(ticket.get("workflow_id"))
    safe_run_id = _safe_str(ticket.get("run_id"))
    if safe_workflow_id is None or safe_run_id is None:
        return "cursor_unavailable", None, False, None

    try:
        cpath = cursor_path(root, safe_workflow_id, safe_run_id)
        with open(str(cpath), "r", encoding="utf-8") as f:
            cursor = json.load(f)
    except Exception:
        return "cursor_unavailable", None, False, None

    if not isinstance(cursor, dict) or cursor.get("schema") != CURSOR_SCHEMA:
        return "cursor_schema_mismatch", None, False, None

    pending_action = cursor.get("pending_action")
    if not isinstance(pending_action, dict):
        return "cursor_unavailable", None, False, None

    if pending_action.get("call_key") != ticket.get("call_key"):
        return "call_key_mismatch", None, False, None

    try:
        computed = hashlib.sha256(
            canonical_prompt_text(pending_action).encode("utf-8", errors="surrogatepass")
        ).hexdigest()
    except Exception:
        return "cursor_hash_mismatch", None, False, None

    if computed != ticket.get("prompt_sha256"):
        return "cursor_hash_mismatch", None, False, None

    prompt_match = tool_input.get("prompt") == pending_action.get("prompt")
    would_replace = not prompt_match
    return "verified", prompt_match, would_replace, pending_action


# --------------------------------------------------------------------------- #
# Pre / post handlers                                                        #
# --------------------------------------------------------------------------- #

def _handle_pre(
    root: Path, payload: dict[str, Any], tool_input: dict[str, Any],
    subagent_type: str, environ: dict[str, str],
) -> int:
    if not is_governed(subagent_type):
        return _consult_pre(root, payload, tool_input, subagent_type, environ)

    now = datetime.now(timezone.utc)
    decision, reason, ticket, live_candidates = resolve_ticket(root, subagent_type, now)

    prompt_check: str | None = None
    prompt_match: bool | None = None
    would_replace = False
    pending_action: dict[str, Any] | None = None
    if decision == "found" and ticket is not None:
        prompt_check, prompt_match, would_replace, pending_action = _check_prompt(
            root, ticket, tool_input)

    line = {
        "event": "pre",
        "ts": now.isoformat(),
        "tool_use_id": _safe_str(payload.get("tool_use_id")),
        "subagent_type": _safe_str(subagent_type),
        "decision": decision,
        "reason": reason,
        "ticket_id": _safe_str(ticket.get("ticket_id")) if ticket else None,
        "workflow_id": _safe_str(ticket.get("workflow_id")) if ticket else None,
        "run_id": _safe_str(ticket.get("run_id")) if ticket else None,
        "call_key": _safe_str(ticket.get("call_key")) if ticket else None,
        "live_candidates": live_candidates,
        "prompt_match": prompt_match,
        "would_replace": would_replace,
        "prompt_check": prompt_check,
    }
    _append_jsonl(root, "hydra_hook.audit.jsonl", line)

    if (environ.get("HYDRA_HOOK_REPLACE_PROMPT") == "1" and would_replace
            and pending_action is not None):
        updated_input = dict(tool_input)
        updated_input["prompt"] = pending_action.get("prompt")
        out = {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "updatedInput": updated_input,
            }
        }
        try:
            sys.stdout.write(json.dumps(out))
        except Exception:
            pass
    if decision == "found" and ticket is not None:
        return 0
    # No live ticket: the spawn is ungoverned; the consult tier decides (W4.2 s2b).
    return _consult_pre(root, payload, tool_input, subagent_type, environ)


def _usage_fields(tool_response: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if not isinstance(tool_response, dict):
        out.update({
            "total_tokens": None, "input_tokens": None, "output_tokens": None,
            "cache_creation_input_tokens": None, "cache_read_input_tokens": None,
            "total_duration_ms": None, "total_tool_use_count": None,
            "resolved_model": None,
            "status": None, "agent_id": None,
            "usage_status": "usage_unavailable",
            "reason": "no_usage_in_response",
        })
        return out

    status_raw = tool_response.get("status")
    usage = tool_response.get("usage")

    if status_raw == "async_launched":
        usage_status, reason = "usage_unavailable", "async_launched"
    elif isinstance(usage, dict):
        usage_status, reason = "recorded", None
    else:
        usage_status, reason = "usage_unavailable", "no_usage_in_response"

    if usage_status == "usage_unavailable":
        out.update({
            "total_tokens": None, "input_tokens": None, "output_tokens": None,
            "cache_creation_input_tokens": None, "cache_read_input_tokens": None,
            "total_duration_ms": None, "total_tool_use_count": None,
            "resolved_model": None,
        })
    else:
        u = usage if isinstance(usage, dict) else {}
        out.update({
            "total_tokens": _safe_num(tool_response.get("totalTokens")),
            "input_tokens": _safe_num(u.get("input_tokens")),
            "output_tokens": _safe_num(u.get("output_tokens")),
            "cache_creation_input_tokens": _safe_num(u.get("cache_creation_input_tokens")),
            "cache_read_input_tokens": _safe_num(u.get("cache_read_input_tokens")),
            "total_duration_ms": _safe_num(tool_response.get("totalDurationMs")),
            "total_tool_use_count": _safe_num(tool_response.get("totalToolUseCount")),
            "resolved_model": _safe_str(tool_response.get("resolvedModel")),
        })

    out["status"] = _safe_str(status_raw)
    out["agent_id"] = _safe_str(tool_response.get("agentId"))
    out["usage_status"] = usage_status
    if reason is not None:
        out["reason"] = reason
    return out


def _handle_post(
    root: Path, payload: dict[str, Any], tool_input: dict[str, Any],
    subagent_type: str, environ: dict[str, str],
) -> int:
    tool_response = payload.get("tool_response")
    usage_line = _usage_fields(tool_response)
    if not is_governed(subagent_type):
        _consult_post(root, payload, subagent_type, tool_response, usage_line, environ)
        return 0

    now = datetime.now(timezone.utc)
    decision, reason, ticket, live_candidates = resolve_ticket(root, subagent_type, now)
    del decision, reason, live_candidates  # post audit line does not carry these

    line: dict[str, Any] = {
        "event": "post",
        "ts": now.isoformat(),
        "usage_scope": "final_request_only",
        "tool_use_id": _safe_str(payload.get("tool_use_id")),
        "ticket_id": _safe_str(ticket.get("ticket_id")) if ticket else None,
    }
    line.update(usage_line)
    _append_jsonl(root, "hydra_hook.audit.jsonl", line)
    _consult_post(root, payload, subagent_type, tool_response, usage_line, environ)
    return 0


# --------------------------------------------------------------------------- #
# Gateway identity stamping (W3.2, Hydra#95)                                 #
# --------------------------------------------------------------------------- #
# Minimal hand-mirrored copy of hydra_core.gateway_identity's signing side
# (canonical JSON, key path/load/ensure, sign, main-agent set). A test pins
# byte-for-byte parity; the hook must stay stdlib-only.

GATEWAY_TOOL_PREFIX: str = "mcp__hydra_gateway__"
GATEWAY_PLUGIN_TOOL_PREFIX: str = "mcp__plugin_hydra_hydra_gateway__"
# Mirrors hydra_core.tool_names.GATEWAY_PREFIX_RE (Hydra#272): both forms.
GATEWAY_PREFIX_RE: re.Pattern[str] = re.compile(
    r"^mcp__(?:plugin_[A-Za-z0-9-]+(?:_[A-Za-z0-9-]+)*_)?hydra_gateway__")
GATEWAY_SERVER_NAME: str = "hydra_gateway"
STAMP_FIELD: str = "_hydra_ctx"
IDENTITY_MODE_ENV: str = "HYDRA_GATEWAY_IDENTITY_MODE"
KEY_PATH_ENV: str = "HYDRA_GATEWAY_IDENTITY_KEY_PATH"
MCP_SOURCES_ENV: str = "HYDRA_GATEWAY_MCP_SOURCES"
_DEFAULT_MCP_SOURCES: frozenset[str] = frozenset({"user", "local"})
_KEY_FILENAME = "gateway_identity.key"
_KEY_SIZE = 32
_STAMP_VERSION = 1
_REPARSE_POINT = 0x400
_FALLBACK_MAIN_AGENTS: frozenset[str] = frozenset({"hydra-plaza"})


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True, allow_nan=False)


def _args_digest(clean_args: Any) -> str:
    return hashlib.sha256(_canonical_json(clean_args).encode("utf-8")).hexdigest()


def _key_path(environ: Any) -> Path:
    explicit = environ.get(KEY_PATH_ENV)
    if explicit:
        return Path(explicit)
    home = environ.get("HYDRA_HOME")
    if home:
        return Path(home) / _KEY_FILENAME
    return Path.home() / ".hydra" / _KEY_FILENAME


def _read_raw_key(path: Path) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags)
    try:
        chunks: list[bytes] = []
        total = 0
        while total <= _KEY_SIZE:
            b = os.read(fd, _KEY_SIZE + 1 - total)
            if not b:
                break
            chunks.append(b)
            total += len(b)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _ensure_key(path: Path) -> bytes:
    """Create the 32-byte key atomically if absent; return the winning key."""
    final = Path(path)
    final.parent.mkdir(parents=True, exist_ok=True)
    if not os.path.lexists(final):
        tmp = final.with_name(f".{final.name}.{secrets.token_hex(6)}.tmp")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        fd = os.open(str(tmp), flags, 0o600)
        try:
            try:
                os.write(fd, secrets.token_bytes(_KEY_SIZE))
                os.fsync(fd)
            finally:
                os.close(fd)
            try:
                if os.name == "nt":
                    os.rename(str(tmp), str(final))
                else:
                    os.link(str(tmp), str(final))
            except FileExistsError:
                pass
        finally:
            try:
                os.remove(str(tmp))
            except FileNotFoundError:
                pass
    material = _read_raw_key(final)
    if len(material) != _KEY_SIZE:
        raise ValueError("key_invalid")
    return material


def _load_key(path: Path) -> tuple[bytes | None, str | None]:
    """``(key, None)`` or ``(None, problem)``; never carries key material in
    the problem string."""
    p = Path(path)
    try:
        st = os.lstat(str(p))
    except FileNotFoundError:
        return None, "no_key"
    except OSError:
        return None, "key_insecure"
    try:
        if stat.S_ISLNK(st.st_mode):
            return None, "key_insecure"
        if getattr(st, "st_file_attributes", 0) & _REPARSE_POINT:
            return None, "key_insecure"
        if not stat.S_ISREG(st.st_mode):
            return None, "key_insecure"
        if os.name != "nt":
            euid = os.geteuid() if hasattr(os, "geteuid") else st.st_uid
            if (st.st_mode & 0o077) or st.st_uid != euid:
                return None, "key_insecure"
        if st.st_size != _KEY_SIZE:
            return None, "key_invalid"
        material = _read_raw_key(p)
    except FileNotFoundError:
        return None, "no_key"
    except OSError:
        return None, "key_insecure"
    if len(material) != _KEY_SIZE:
        return None, "key_invalid"
    return material, None


def _sign(key: bytes, *, caller: str, ticket_id: str | None,
          agent_type: str | None, agent_id: str | None, child_session: bool,
          tool: str, clean_args: Any, iat: int, nonce: str) -> dict[str, Any]:
    stamp: dict[str, Any] = {
        "v": _STAMP_VERSION,
        "caller": caller,
        "ticket_id": ticket_id,
        "agent_type": agent_type,
        "agent_id": agent_id,
        "child_session": child_session,
        "tool": tool,
        "args_sha256": _args_digest(clean_args),
        "iat": iat,
        "nonce": nonce,
    }
    body = {k: stamp[k] for k in ("v", "caller", "ticket_id", "agent_type",
                                  "child_session", "tool", "args_sha256",
                                  "iat", "nonce")}
    stamp["sig"] = hmac.new(key, _canonical_json(body).encode("utf-8"),
                            hashlib.sha256).hexdigest()
    return stamp


def _main_agent_types(settings_path: Path | str | None = None) -> set[str]:
    if settings_path is None:
        settings_path = Path(__file__).resolve().parents[1] / "settings.json"
    try:
        data = json.loads(Path(settings_path).read_text(encoding="utf-8"))
        agent = data.get("agent") if isinstance(data, dict) else None
        if not isinstance(agent, str) or not agent:
            return set(_FALLBACK_MAIN_AGENTS)
        return {normalize(agent), normalize("hydra:hydra-plaza")}
    except Exception:
        return set(_FALLBACK_MAIN_AGENTS)


def _mcp_sources(environ: Any) -> set[str]:
    raw = environ.get(MCP_SOURCES_ENV)
    if raw is None:
        return set(_DEFAULT_MCP_SOURCES)
    return {item.strip() for item in str(raw).split(",") if item.strip()}


def _append_jsonl_strict(root: Path, filename: str, obj: dict[str, Any]) -> None:
    """Like ``_append_jsonl`` but raises on any failure or confinement refusal
    (a stamp-branch audit write failure is an internal error)."""
    text = json.dumps(obj, ensure_ascii=False) + "\n"
    root_real = os.path.normcase(os.path.realpath(str(root)))
    hydra_dir = root / ".hydra"
    pre = os.path.normcase(os.path.realpath(str(hydra_dir)))
    if pre == root_real or os.path.commonpath([root_real, pre]) != root_real:
        raise OSError("audit dir escapes project root")
    os.makedirs(str(hydra_dir), exist_ok=True)
    target = hydra_dir / filename
    target_real = os.path.normcase(os.path.realpath(str(target)))
    if target_real == pre or os.path.commonpath([pre, target_real]) != pre:
        raise OSError("audit file escapes .hydra")
    with open(str(target), "a", encoding="utf-8") as f:
        f.write(text)


def _classify_gateway_call(
    payload: dict[str, Any], environ: Any, root: Path | None, now: datetime,
) -> tuple[str, str | None, dict[str, Any]]:
    """Returns ``(decision, reason, claims)``; decision is ``orchestrator``,
    ``subagent`` or ``unbound``."""
    # Plugin-form names never bind, whatever mcp_server claims (Hydra#273).
    name = payload.get("tool_name")
    if (isinstance(name, str) and GATEWAY_PREFIX_RE.match(name)
            and not name.startswith(GATEWAY_TOOL_PREFIX)):
        return "unbound", "plugin_form_deferred", {}
    server = payload.get("mcp_server")
    if (not isinstance(server, dict) or not isinstance(server.get("name"), str)
            or not server.get("name")):
        return "unbound", "no_mcp_server", {}
    if server.get("name") != GATEWAY_SERVER_NAME:
        return "unbound", "mcp_server_name", {}
    source = server.get("source")
    if not isinstance(source, str) or source not in _mcp_sources(environ):
        return "unbound", "mcp_server_source", {}

    raw_id = payload.get("agent_id")
    raw_type = payload.get("agent_type")
    agent_id = _safe_str(raw_id)
    if raw_id is not None and agent_id is None:
        return "unbound", "unsafe_agent_id", {}
    agent_type = _safe_str(raw_type)
    if raw_type is not None and agent_type is None:
        return "unbound", "unsafe_agent_type", {}

    if agent_id is None:
        if agent_type is None or normalize(agent_type) in _main_agent_types():
            return "orchestrator", None, {
                "ticket_id": None, "agent_type": agent_type, "agent_id": None}
        return "unbound", "unknown_agent_type", {}

    if agent_type is None:
        return "unbound", "unsafe_agent_type", {}
    if root is None:
        return "unbound", "no_project_dir", {}
    decision, _reason, ticket, live = resolve_ticket(root, agent_type, now)
    if decision != "found" or ticket is None:
        return "unbound", "no_ticket", {}
    if live != 1:
        return "unbound", "ambiguous_candidates", {}
    return "subagent", None, {
        "ticket_id": ticket["ticket_id"], "agent_type": agent_type,
        "agent_id": agent_id}


def _handle_gateway_pre(
    payload: dict[str, Any], tool_name: str, environ: Any,
) -> int:
    """Stamp (or strip) ``_hydra_ctx`` on a ``mcp__hydra_gateway__*`` call.
    Plugin-form calls arrive here too but stay unbound (Hydra#272/#273).
    Any exception -> stderr note + exit 2 (the hooks.json entry is
    ``onFailure: block``). Never prints key material."""
    try:
        raw_input = payload.get("tool_input")
        if raw_input is None:
            raw_input = {}
        if not isinstance(raw_input, dict):
            return 0
        clean = {k: v for k, v in raw_input.items() if k != STAMP_FIELD}
        had_stamp = STAMP_FIELD in raw_input

        def emit(updated: dict[str, Any]) -> None:
            out = {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                          "updatedInput": updated}}
            sys.stdout.write(json.dumps(out))

        if str(environ.get(IDENTITY_MODE_ENV, "")).strip().lower() == "off":
            if had_stamp:
                emit(clean)
            return 0

        root_raw = environ.get("CLAUDE_PROJECT_DIR")
        root = Path(root_raw) if root_raw else None
        if root is not None:
            _maybe_record_shapes(root, "pre", payload, environ)

        now = datetime.now(timezone.utc)
        decision, reason, claims = _classify_gateway_call(payload, environ, root, now)
        child_session = "CLAUDE_CODE_CHILD_SESSION" in environ

        stamp: dict[str, Any] | None = None
        if decision != "unbound":
            key, problem = _load_key(_key_path(environ))
            if key is None and problem == "no_key":
                _ensure_key(_key_path(environ))
                key, problem = _load_key(_key_path(environ))
            if key is None:
                raise RuntimeError(problem or "no_key")
            stamp = _sign(
                key, caller=decision, ticket_id=claims["ticket_id"],
                agent_type=claims["agent_type"], agent_id=claims["agent_id"],
                child_session=child_session, tool=tool_name, clean_args=clean,
                iat=int(time.time()), nonce=secrets.token_hex(16))

        if root is not None:
            server = payload.get("mcp_server")
            line: dict[str, Any] = {
                "event": "gateway_stamp",
                "decision": decision,
                "child_session": child_session,
                "mcp_source": (_safe_str(server.get("source"))
                               if isinstance(server, dict) else None),
            }
            if decision == "unbound":
                line["reason"] = reason
            _append_jsonl_strict(root, "hydra_hook.audit.jsonl", line)

        if stamp is not None:
            updated = dict(raw_input)
            updated[STAMP_FIELD] = stamp
            emit(updated)
        elif had_stamp:
            emit(clean)
        return 0
    except Exception as exc:
        try:
            sys.stderr.write(
                f"hydra_hook: gateway stamp failed: {type(exc).__name__}\n")
        except Exception:
            pass
        return 2


# --------------------------------------------------------------------------- #
# Consult scope enforcement (W4.2 s2a, Hydra#100)                            #
# --------------------------------------------------------------------------- #
# Hand-mirrored consult constants/rules; tests pin each against the engine.

CONSULT_STATE_VERSION: int = 1
CONSULT_STATE_PARTS: tuple[str, ...] = (".hydra", "consults", "state.json")
CONSULT_TTL_DEFAULT_S: int = 1800
CONSULT_TTL_ENV: str = "HYDRA_CONSULT_TTL_S"
CLI_TIMEOUT_ENV: str = "HYDRA_HOOK_CLI_TIMEOUT_S"
CLI_TIMEOUT_DEFAULT_S: float = 20.0

_PINNED_READONLY_BUILTINS: tuple[str, ...] = (
    "Glob", "Grep", "Read", "WebFetch", "WebSearch")

# Mirrors consult_scope.CURATED_READONLY_MCP (server, tool) pairs.
_CURATED_READONLY_MCP_PAIRS: tuple[tuple[str, str], ...] = (
    ("eights", "eights.memory.get"),
    ("eights", "eights.memory.search"),
    ("executive_suite", "es.agent.get"),
    ("executive_suite", "es.command.get"),
    ("executive_suite", "es.command.list"),
    ("executive_suite", "es.output.read"),
    ("executive_suite", "es.ping"),
    ("executive_suite", "es.roster.list"),
    ("executive_suite", "es.skill.get"),
    ("executive_suite", "es.skill.list"),
    ("hydra_memory", "hydra-mem.hitl_pending"),
    ("hydra_memory", "hydra-mem.list_workflow"),
    ("hydra_memory", "hydra-mem.ping"),
    ("hydra_memory", "hydra-mem.query_eights"),
    ("hydra_memory", "hydra-mem.read_episodic"),
    ("hydra_memory", "hydra-mem.semantic_search"),
    ("hydra_memory", "hydra-mem.squad_list"),
    ("hydra_memory", "hydra-mem.workflow_status"),
    ("hydra_memory", "hydra-mem.workflows_list"),
    ("rlm_gaming", "rlmgaming.agent.get"),
    ("rlm_gaming", "rlmgaming.agent.list"),
    ("rlm_gaming", "rlmgaming.command.get"),
    ("rlm_gaming", "rlmgaming.command.list"),
    ("rlm_gaming", "rlmgaming.output.read"),
    ("rlm_gaming", "rlmgaming.ping"),
    ("rlm_gaming", "rlmgaming.skill.get"),
    ("rlm_gaming", "rlmgaming.skill.list"),
)


def _cc_visible(server: str, tool: str) -> tuple[str, str, str]:
    """Direct, gateway and 'hydra' plugin forms."""
    t = tool.replace(".", "_").replace("-", "_")
    return (f"mcp__{server}__{t}", f"{GATEWAY_TOOL_PREFIX}{server}__{t}",
            f"{GATEWAY_PLUGIN_TOOL_PREFIX}{server}__{t}")


READONLY_TOOL_NAMES: frozenset[str] = frozenset(
    set(_PINNED_READONLY_BUILTINS)
    | {n for s, t in _CURATED_READONLY_MCP_PAIRS for n in _cc_visible(s, t)})

_CONSULT_ID_RE: re.Pattern[str] = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def _consult_ttl_s(environ: Any = None) -> float:
    env = os.environ if environ is None else environ
    try:
        v = float(env.get(CONSULT_TTL_ENV, CONSULT_TTL_DEFAULT_S))
    except (ValueError, TypeError):
        return float(CONSULT_TTL_DEFAULT_S)
    return v if math.isfinite(v) and v >= 0 else float(CONSULT_TTL_DEFAULT_S)


def _consult_enforced(entry: Any, now: datetime, environ: Any = None) -> bool:
    """Mirror of the engine rule: open AND (bound OR unbound-within-TTL)."""
    if not isinstance(entry, dict) or entry.get("status") != "open":
        return False
    if entry.get("spawn_id"):
        return True
    raw = entry.get("opened_at")
    if not isinstance(raw, str):
        return False
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (now - dt).total_seconds() <= _consult_ttl_s(environ)


def _consult_type_matches(entry_type: str, requested: str) -> bool:
    def strip(t: str) -> str:
        return t[len("hydra:"):] if t.startswith("hydra:") else t
    if entry_type == requested or strip(entry_type) == strip(requested):
        return True
    return entry_type.split(":")[-1] == requested.split(":")[-1]


def _resolve_hydra_root(environ: Any) -> Path | None:
    cands: list[Any] = [environ.get("HYDRA_REPO"), environ.get("CLAUDE_PROJECT_DIR")]
    try:
        cands.append(Path(__file__).resolve().parents[3])
    except Exception:
        pass
    for c in cands:
        if not c:
            continue
        try:
            p = Path(c)
            if (p / "hydra_core" / "__init__.py").is_file():
                return p
        except Exception:
            continue
    return None


def _run_cli(args: list[str], root: Any, timeout: Any = None) -> dict[str, Any]:
    """Run ``hydra_core.cli --project <root> consult <args>``. Never raises;
    returns the parsed JSON object, or ``{"ok": False, "error": <reason>}``."""
    env = dict(os.environ)
    hydra_root = _resolve_hydra_root(env)
    if hydra_root is None:
        return {"ok": False, "error": "hydra_core_unavailable"}
    if timeout is None:
        try:
            timeout = float(env.get(CLI_TIMEOUT_ENV, CLI_TIMEOUT_DEFAULT_S))
        except ValueError:
            timeout = CLI_TIMEOUT_DEFAULT_S
    prior = env.get("PYTHONPATH")
    env["PYTHONPATH"] = str(hydra_root) + (os.pathsep + prior if prior else "")
    cmd = [sys.executable, "-m", "hydra_core.cli", "--project", str(root),
           "consult", *args]
    try:
        proc = subprocess.run(cmd, cwd=str(root), env=env, timeout=timeout,
                              capture_output=True, text=True, encoding="utf-8")
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "cli_timeout"}
    except OSError:
        return {"ok": False, "error": "cli_oserror"}
    if proc.returncode != 0:
        # The CLI prints its typed refusal as JSON before exiting 1; keep it.
        try:
            refusal = json.loads((proc.stdout or "").strip())
        except ValueError:
            refusal = None
        if (isinstance(refusal, dict) and refusal.get("ok") is False
                and isinstance(refusal.get("error"), str)):
            return refusal
        return {"ok": False, "error": "cli_nonzero_exit"}
    out = (proc.stdout or "").strip()
    try:
        data = json.loads(out)
    except ValueError:
        try:
            data = json.loads(out.splitlines()[-1])
        except (ValueError, IndexError):
            return {"ok": False, "error": "cli_bad_json"}
    if not isinstance(data, dict):
        return {"ok": False, "error": "cli_bad_json"}
    return data


def _append_hook_attempt(root: Path, cid: str, tool: str,
                         tool_use_id: str | None) -> None:
    """Stdlib append-only fallback; raises on any failure/confinement refusal.
    Carries no command text."""
    if not _CONSULT_ID_RE.fullmatch(cid):
        raise ValueError("bad consult id")
    line = json.dumps({"tool": tool, "tool_use_id": tool_use_id,
                       "ts": datetime.now(timezone.utc).isoformat()},
                      ensure_ascii=False) + "\n"
    root_real = os.path.normcase(os.path.realpath(str(root)))
    cons = root / ".hydra" / "consults"
    cons_real = os.path.normcase(os.path.realpath(str(cons)))
    if cons_real == root_real or os.path.commonpath([root_real, cons_real]) != root_real:
        raise OSError("consults dir escapes project root")
    target_dir = cons / cid
    dir_real = os.path.normcase(os.path.realpath(str(target_dir)))
    if dir_real == cons_real or os.path.commonpath([cons_real, dir_real]) != cons_real:
        raise OSError("consult dir escapes consults")
    os.makedirs(str(target_dir), exist_ok=True)
    target = target_dir / "hook_attempts.jsonl"
    target_real = os.path.normcase(os.path.realpath(str(target)))
    if target_real == dir_real or os.path.commonpath([dir_real, target_real]) != dir_real:
        raise OSError("attempt file escapes consult dir")
    with open(str(target), "a", encoding="utf-8") as f:
        f.write(line)


_monotonic = time.monotonic
ATTRIB_BUDGET_ENV: str = "HYDRA_HOOK_ATTRIB_BUDGET_S"
ATTRIB_BUDGET_DEFAULT_S: float = 20.0
ATTRIB_BUDGET_MAX_S: float = 20.0
CONSULT_STORED_STATUSES: frozenset[str] = frozenset({"open", "escalated", "closed"})


def _env_float(environ: Any, name: str, default: float) -> float:
    try:
        v = float(environ.get(name, default))
    except (ValueError, TypeError):
        return default
    return v if math.isfinite(v) and v >= 0 else default


def _attrib_budget(environ: Any) -> float:
    """Effective attribution budget: env value clamped to ATTRIB_BUDGET_MAX_S;
    invalid or non-positive values fall back to the default."""
    v = _env_float(environ, ATTRIB_BUDGET_ENV, ATTRIB_BUDGET_DEFAULT_S)
    if v <= 0:
        v = ATTRIB_BUDGET_DEFAULT_S
    return min(v, ATTRIB_BUDGET_MAX_S)


def _remaining_before_launch(deadline: float | None, fallback: float) -> float:
    """Time left immediately before launching the CLI (monotonic clock)."""
    if deadline is None:
        return fallback
    return deadline - _monotonic()


def _record_scope_attempt(root: Path, cid: str, tool: str,
                          tool_use_id: str | None, command: str | None,
                          deadline: float | None = None,
                          environ: Any = None) -> None:
    """Record one attempt via the CLI, else the jsonl fallback. Any failure
    (temp file, CLI, deadline) falls back; never raises."""
    env = os.environ if environ is None else environ
    tmpdir: str | None = None
    ok = False
    try:
        per_call = min(_env_float(env, CLI_TIMEOUT_ENV, CLI_TIMEOUT_DEFAULT_S),
                       ATTRIB_BUDGET_MAX_S)
        if deadline is not None:
            per_call = min(per_call, deadline - _monotonic())
        if per_call > 0.5:
            args = ["attempt", cid, "--tool", tool]
            if command is not None:
                tmpdir = tempfile.mkdtemp(prefix="hydra-scope-")
                cmd_path = os.path.join(tmpdir, "command.txt")
                with open(cmd_path, "w", encoding="utf-8") as f:
                    f.write(command)
                args += ["--command", "@" + cmd_path]
            if tool_use_id is not None:
                args += ["--tool-use-id", tool_use_id]
            # Preparation may have consumed the deadline: recompute.
            launch_t = min(per_call, _remaining_before_launch(deadline, per_call))
            if launch_t > 0.5:
                res = _run_cli(args, root, launch_t)
                ok = isinstance(res, dict) and res.get("ok") is True
    except Exception:
        ok = False
    finally:
        if tmpdir is not None:
            shutil.rmtree(tmpdir, ignore_errors=True)
    if not ok:
        try:
            _append_hook_attempt(root, cid, tool, tool_use_id)
        except Exception:
            pass


def _validate_consult_state(entries: dict[Any, Any]) -> bool:
    for e in entries.values():
        if not isinstance(e, dict):
            return False
        status = e.get("status")
        if not isinstance(status, str) or status not in CONSULT_STORED_STATUSES:
            return False
        cid = e.get("consult_id")
        if not isinstance(cid, str) or not _CONSULT_ID_RE.fullmatch(cid):
            return False
        if "agent_type" in e and not isinstance(e["agent_type"], str):
            return False
    return True


def _scope_deny(reason: str) -> int:
    out = {"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny",
        "permissionDecisionReason": f"hydra consult scope: {reason}"}}
    try:
        sys.stdout.write(json.dumps(out))
    except Exception:
        pass
    return 0


def _scope_tool_args(payload: dict[str, Any]) -> tuple[str, str | None, str | None]:
    raw = payload.get("tool_name")
    tool = raw if (isinstance(raw, str) and 1 <= len(raw) <= 200
                   and re.fullmatch(r"[A-Za-z0-9_.:\-]+", raw)
                   and not raw.startswith("-")) else "unknown_tool"
    tuid = _safe_str(payload.get("tool_use_id"))
    if tuid is not None and tuid.startswith("-"):
        tuid = None
    command: str | None = None
    ti = payload.get("tool_input")
    if isinstance(ti, dict) and isinstance(ti.get("command"), str):
        command = ti["command"]
    return tool, tuid, command


def _handle_scope(payload: dict[str, Any], environ: Any) -> int:
    agent_id = payload.get("agent_id")
    if agent_id is None or agent_id == "":
        return 0  # main session: consult logic never denies, no file I/O
    try:
        root_raw = environ.get("CLAUDE_PROJECT_DIR")
        if not root_raw:
            return 0
        root = Path(root_raw)
        _maybe_record_shapes(root, "scope", payload, environ)

        try:
            with open(str(root.joinpath(*CONSULT_STATE_PARTS)), "r",
                      encoding="utf-8") as f:
                state = json.load(f)
        except FileNotFoundError:
            return 0
        entries = state.get("entries") if isinstance(state, dict) else None
        if not isinstance(entries, dict) or not _validate_consult_state(entries):
            return _scope_deny("consult_state_unreadable")

        now = datetime.now(timezone.utc)
        enforced = [e for e in entries.values()
                    if _consult_enforced(e, now, environ)
                    and isinstance(e.get("consult_id"), str)]
        atype = _safe_str(payload.get("agent_type"))
        tool_raw = payload.get("tool_name")
        readonly = isinstance(tool_raw, str) and tool_raw in READONLY_TOOL_NAMES
        tool, tuid, command = _scope_tool_args(payload)

        def deny(reason: str, targets: list[dict[str, Any]]) -> int:
            deadline = _monotonic() + _attrib_budget(environ)
            for e in targets:
                cid = e["consult_id"]
                try:
                    if not readonly:
                        _record_scope_attempt(root, cid, tool, tuid, command,
                                              deadline, environ)
                except Exception:
                    pass
                _append_jsonl(root, "hydra_hook.audit.jsonl", {
                    "consult_id": _safe_str(cid), "tool_use_id": tuid,
                    "agent_type": atype, "decision": "deny",
                    "reason": reason, "trigger": "scope"})
            return _scope_deny(reason)

        if atype is None:
            if not enforced:
                return 0
            return deny("consult_identity_missing", enforced)
        matches = [e for e in enforced
                   if _consult_type_matches(str(e.get("agent_type", "")), atype)]
        if not matches:
            return 0
        ticket_decision = resolve_ticket(root, atype, now)[0]
        if len(matches) >= 2 or ticket_decision == "found":
            return deny("consult_ambiguous", matches)
        if readonly:
            return 0
        return deny("consult_write_attempt", matches)
    except Exception:
        return _scope_deny("consult_scope_internal_error")


# --------------------------------------------------------------------------- #
# Consult open/close at Agent Pre/PostToolUse (W4.2 s2b, Hydra#100)          #
# --------------------------------------------------------------------------- #

_REASON_CAP = 400


def _one_line(text: Any, cap: int = _REASON_CAP) -> str:
    return " ".join(str(text).split())[:cap]


def _pre_deny(reason: str) -> int:
    out = {"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny",
        "permissionDecisionReason": f"hydra consult: {_one_line(reason)}"}}
    try:
        sys.stdout.write(json.dumps(out))
    except Exception:
        pass
    return 0


def _consult_audit(root: Path, cid: Any, tuid: Any, atype: Any,
                   decision: str, reason: Any, trigger: str) -> None:
    """Consult audit line: ids and tokens only, never prompt/answer/goal text."""
    try:
        _append_jsonl(root, "hydra_hook.audit.jsonl", {
            "consult_id": _safe_str(cid), "tool_use_id": _safe_str(tuid),
            "agent_type": _safe_str(atype), "decision": decision,
            "reason": _safe_str(reason), "trigger": trigger})
    except Exception:
        pass


def _consult_pre(
    root: Path, payload: dict[str, Any], tool_input: dict[str, Any],
    subagent_type: str, environ: Any,
) -> int:
    """Unticketed Agent spawn. Deny on any internal error (never allow/empty)."""
    tuid = payload.get("tool_use_id")
    try:
        if normalize(subagent_type) in BARE_GOVERNED:
            reason = f"ungoverned_spawn:{subagent_type}"
            _consult_audit(root, None, tuid, subagent_type, "deny", reason, "pre")
            return _pre_deny(reason)
        if subagent_type in CLAUDE_BUILTIN_AGENT_TYPES:
            return 0
        if ":" in subagent_type and subagent_type.split(":", 1)[0] not in CONSULT_PLUGINS:
            return 0
        spawn_id = _safe_str(tuid)
        if spawn_id is None or spawn_id.startswith("-"):
            _consult_audit(root, None, tuid, subagent_type, "deny",
                           "missing_tool_use_id", "pre")
            return _pre_deny("missing_tool_use_id: cannot bind a consult to this spawn")
        prompt = tool_input.get("prompt")
        tmpdir = tempfile.mkdtemp(prefix="hydra-consult-")
        try:
            qpath = os.path.join(tmpdir, "question.txt")
            with open(qpath, "w", encoding="utf-8") as f:
                f.write(prompt if isinstance(prompt, str) else "")
            res = _run_cli(["open", "--agent-type", subagent_type,
                            "--spawn-id", spawn_id, "--question", "@" + qpath], root)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)
        if not isinstance(res, dict):
            res = {"ok": False, "error": "cli_bad_json"}
        if res.get("ok") is not True:
            err = res.get("error")
            if err == "not_a_consult_head":
                _consult_audit(root, None, tuid, subagent_type, "allow",
                               "not_a_consult_head", "pre")
                return 0
            err_s = err if isinstance(err, str) else "consult_open_failed"
            bits = [err_s]
            for k in ("hint", "consult_id"):
                if isinstance(res.get(k), str):
                    bits.append(res[k])
            if isinstance(res.get("consult_ids"), list):
                bits.append("consult_ids=" + ",".join(str(x) for x in res["consult_ids"]))
            _consult_audit(root, res.get("consult_id"), tuid, subagent_type,
                           "deny", err_s, "pre")
            return _pre_deny(" | ".join(bits))
        cid = res.get("consult_id")
        if res.get("escalate") is True:
            esc = res.get("escalation")
            goal = esc.get("goal") if isinstance(esc, dict) else None
            _consult_audit(root, cid, tuid, subagent_type, "deny", "escalate", "pre")
            return _pre_deny(f"escalate: run as a full workflow instead: {goal}")
        new_prompt = res.get("prompt")
        if res.get("escalate") is not False or not isinstance(new_prompt, str):
            _consult_audit(root, cid, tuid, subagent_type, "deny",
                           "consult_open_bad_result", "pre")
            return _pre_deny("consult_open_bad_result")
        updated = dict(tool_input)
        updated["prompt"] = new_prompt
        updated["run_in_background"] = False
        out = {"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "allow",
            "updatedInput": updated}}
        sys.stdout.write(json.dumps(out))
        _consult_audit(root, cid, tuid, subagent_type, "allow", "opened", "pre")
        return 0
    except Exception:
        try:
            _consult_audit(root, None, tuid, subagent_type, "deny",
                           "consult_pre_internal_error", "pre")
        except Exception:
            pass
        return _pre_deny("consult_pre_internal_error")


def _response_text(tool_response: Any) -> str:
    """Join the text blocks of an Agent tool_response (never raises)."""
    if isinstance(tool_response, str):
        return tool_response
    if not isinstance(tool_response, dict):
        return ""
    content = tool_response.get("content")
    if isinstance(content, str):
        return content
    parts: list[str] = []
    if isinstance(content, list):
        for b in content:
            if isinstance(b, dict) and b.get("type") == "text" \
                    and isinstance(b.get("text"), str):
                parts.append(b["text"])
            elif isinstance(b, str):
                parts.append(b)
    return "\n".join(parts)


def _int_or_zero(v: Any) -> int:
    return int(v) if isinstance(v, (int, float)) and math.isfinite(v) and v > 0 else 0


def _consult_post(
    root: Path, payload: dict[str, Any], subagent_type: str,
    tool_response: Any, usage: dict[str, Any], environ: Any,
) -> None:
    """Close the consult bound to this spawn. Never emits a decision; never raises."""
    tmpdir: str | None = None
    try:
        tuid = payload.get("tool_use_id")
        if not isinstance(tuid, str) or not tuid:
            return
        with open(str(root.joinpath(*CONSULT_STATE_PARTS)), "r", encoding="utf-8") as f:
            state = json.load(f)
        entries = state.get("entries") if isinstance(state, dict) else None
        if not isinstance(entries, dict):
            return
        cid: str | None = None
        for e in entries.values():
            if (isinstance(e, dict) and e.get("spawn_id") == tuid
                    and e.get("status") == "open"
                    and isinstance(e.get("consult_id"), str)
                    and _CONSULT_ID_RE.fullmatch(e["consult_id"])):
                cid = e["consult_id"]
                break
        if cid is None:
            return
        tmpdir = tempfile.mkdtemp(prefix="hydra-consult-")
        apath = os.path.join(tmpdir, "answer.txt")
        with open(apath, "w", encoding="utf-8") as f:
            f.write(_response_text(tool_response))
        args = ["close", cid, "--answer", "@" + apath]
        if usage.get("usage_status") == "recorded":
            cw = _int_or_zero(usage.get("cache_creation_input_tokens"))
            cr = _int_or_zero(usage.get("cache_read_input_tokens"))
            tin = _int_or_zero(usage.get("input_tokens")) + cw + cr
            model = usage.get("resolved_model")
            args += ["--model", model if isinstance(model, str) else "",
                     "--tokens-in", str(tin),
                     "--tokens-out", str(_int_or_zero(usage.get("output_tokens"))),
                     "--cache-write-tokens", str(cw), "--cache-read-tokens", str(cr)]
        else:
            reason = usage.get("reason")
            args += ["--usage-missing", "--usage-reason",
                     reason if isinstance(reason, str) else "no_usage_in_response"]
        res = _run_cli(args, root)
        status = res.get("status") if isinstance(res, dict) else None
        err = res.get("error") if isinstance(res, dict) else None
        ok = isinstance(res, dict) and res.get("ok") is True
        _consult_audit(root, cid, tuid, subagent_type,
                       "close" if ok else "close_failed",
                       status if ok else err, "post")
    except Exception:
        pass
    finally:
        if tmpdir is not None:
            shutil.rmtree(tmpdir, ignore_errors=True)


# --------------------------------------------------------------------------- #
# Entry point                                                                #
# --------------------------------------------------------------------------- #

def _parse_payload(raw: str) -> dict[str, Any] | None:
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    return data


def _mode_from_argv_or_payload(argv: list[str], payload: dict[str, Any]) -> str | None:
    if len(argv) > 1 and argv[1] in ("pre", "post", "scope"):
        return argv[1]
    event = payload.get("hook_event_name")
    if event == "PreToolUse":
        return "pre"
    if event == "PostToolUse":
        return "post"
    return None


def main(
    argv: list[str] | None = None,
    stdin_text: str | None = None,
    environ: dict[str, str] | None = None,
) -> int:
    try:
        if argv is None:
            argv = sys.argv
        if environ is None:
            environ = os.environ  # type: ignore[assignment]
        if stdin_text is None:
            stdin_text = sys.stdin.read()

        payload = _parse_payload(stdin_text)
        if payload is None:
            return 0

        mode = _mode_from_argv_or_payload(argv, payload)
        if mode == "scope":
            return _handle_scope(payload, environ)
        if mode not in ("pre", "post"):
            return 0

        tool_name = payload.get("tool_name")
        if (mode == "pre" and isinstance(tool_name, str)
                and GATEWAY_PREFIX_RE.match(tool_name)):
            return _handle_gateway_pre(payload, tool_name, environ)

        root_raw = environ.get("CLAUDE_PROJECT_DIR")
        if not root_raw:
            return 0
        root = Path(root_raw)

        if tool_name is not None and tool_name != "Agent":
            return 0

        tool_input = payload.get("tool_input")
        _maybe_record_shapes(root, mode, payload, environ)  # type: ignore[arg-type]

        if not isinstance(tool_input, dict):
            return 0

        subagent_type = tool_input.get("subagent_type")
        if not isinstance(subagent_type, str) or not subagent_type:
            return 0

        if mode == "pre":
            return _handle_pre(root, payload, tool_input, subagent_type, environ)  # type: ignore[arg-type]
        return _handle_post(root, payload, tool_input, subagent_type, environ)  # type: ignore[arg-type]
    except Exception:
        return 0


if __name__ == "__main__":
    sys.exit(main())
