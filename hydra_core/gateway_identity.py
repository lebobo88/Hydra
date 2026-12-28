"""Gateway caller identity: signed stamps and read-only ticket resolution (W3.2, Hydra#95).

The Hydra PreToolUse hook stamps every ``mcp__hydra_gateway__*`` call with a
signed ``_hydra_ctx`` object. The gateway strips it, verifies it, and resolves
it to a squad by reading the attended dispatch ticket the stamp names. This
module holds the pure, stdlib-only pieces: mode, canonical JSON, key handling,
stamp signing and verification, and identity resolution. It emits no
telemetry; callers emit.

Binding. The stamp binds a live ticket to an agent_type. It does not bind a per-spawn agent_id, because tickets do not record one; agent_id is carried for audit only.

Guarantee (operator decision OD1, recorded 2026-11-30): A gateway call is attributed to a squad only when it carries a stamp signed by the Hydra stamping hook. An agent cannot forge such a stamp unless it can read the identity key file or start its own Claude Code session. On native Windows, any agent with shell access can do both. Enforce mode is a policy control that stops accidental and casual cross-squad calls. It is not a hard security boundary against a shell-capable agent.

Residual risk (D2). On native Windows no Claude Code control stops an agent with shell access from reading the key: the sandbox covers shell commands
only, and "On native Windows, Claude Code runs commands unsandboxed." This
module can check only that the key is a regular, non-reparse-point file of
exactly 32 bytes; it cannot inspect ACLs with the stdlib. On POSIX it also
refuses a key that is group/world accessible or owned by another user.

Operator settings (configured by the operator; plugins cannot ship them).

* A speed bump, not a security boundary: in user or managed settings add the
  permissions.deny rules ``Read(~/.hydra/gateway_identity.key)``,
  ``Edit(~/.hydra/gateway_identity.key)`` and ``Bash(*gateway_identity.key*)``
  (and the equivalents for any custom key path override). They stop the
  Read and Edit tools and casual shell use only; a script that opens the file
  itself gets past them.
* Stronger setup, WSL2 only: run Claude Code, the hook, the gateway and the key
  inside WSL2 with ``sandbox.filesystem.denyRead`` on the key path,
  ``allowUnsandboxedCommands: false`` and ``failIfUnavailable: true``, all
  locked in managed settings. The sandbox covers shell commands only, so the
  Read and Edit deny rules still cover the file tools.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from .dispatch_seam import TICKET_SCHEMA
from .tool_names import DEFAULT_PLUGIN, GATEWAY_PREFIX, plugin_prefix

IDENTITY_MODE_ENV: str = "HYDRA_GATEWAY_IDENTITY_MODE"
PATH_ENV_NAME: str = "HYDRA_GATEWAY_IDENTITY_KEY_PATH"
SKEW_ENV: str = "HYDRA_GATEWAY_IDENTITY_SKEW_S"
TICKET_ROOT_ENV: str = "HYDRA_GATEWAY_TICKET_ROOT"
STAMP_FIELD = "_hydra_ctx"
ID_FILENAME = "gateway_identity.key"
ID_SIZE = 32
STAMP_VERSION = 1
TOOL_PREFIX = GATEWAY_PREFIX
_MODES = ("off", "audit", "enforce")
_FALLBACK_MAIN_AGENTS = frozenset({"hydra-plaza"})
_TICKET_ID_RE = re.compile(r"^[0-9a-f]{32,128}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX32_RE = re.compile(r"^[0-9a-f]{32}$")
_REPARSE_POINT = 0x400


# --------------------------------------------------------------------------- #
# (a) mode                                                                    #
# --------------------------------------------------------------------------- #

def identity_mode(environ: Mapping[str, str]) -> str:
    """'off', 'audit' or 'enforce'; unset, empty or unrecognised -> 'audit'."""
    raw = environ.get(IDENTITY_MODE_ENV)
    if isinstance(raw, str):
        v = raw.strip().lower()
        if v in _MODES:
            return v
    return "audit"


# --------------------------------------------------------------------------- #
# (b)/(c) stamp stripping and canonical JSON                                  #
# --------------------------------------------------------------------------- #

def strip_stamp(arguments: Any) -> tuple[Any, Any]:
    """Return ``(clean_args, raw_stamp | None)``; removes only the top-level
    ``_hydra_ctx``, never mutates the input, leaves nested values alone."""
    if not isinstance(arguments, dict):
        return arguments, None
    clean = {k: v for k, v in arguments.items() if k != STAMP_FIELD}
    return clean, arguments.get(STAMP_FIELD)


def canonical_json(obj: Any) -> str:
    """Same settings as hydra_core/auth/capability.py plus allow_nan=False."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def args_digest(clean_args: Any) -> str:
    return hashlib.sha256(canonical_json(clean_args).encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
# (d) key handling                                                            #
# --------------------------------------------------------------------------- #

def key_path(environ: Mapping[str, str]) -> Path:
    explicit = environ.get(PATH_ENV_NAME)
    if explicit:
        return Path(explicit)
    home = environ.get("HYDRA_HOME")
    if home:
        return Path(home) / ID_FILENAME
    return Path.home() / ".hydra" / ID_FILENAME


def key_permission_problem(st_mode: int, st_uid: int, euid: int,
                           posix: bool) -> str | None:
    """Pure permission check; ``'key_insecure'`` or ``None``."""
    if not stat.S_ISREG(st_mode):
        return "key_insecure"
    if posix:
        if st_mode & 0o077:
            return "key_insecure"
        if st_uid != euid:
            return "key_insecure"
    return None


def _read_raw(path: Path) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags)
    try:
        chunks = []
        total = 0
        while total <= ID_SIZE:
            b = os.read(fd, ID_SIZE + 1 - total)
            if not b:
                break
            chunks.append(b)
            total += len(b)
        return b"".join(chunks)
    finally:
        os.close(fd)


def ensure_key(path: Path | str) -> bytes:
    """Create the 32-byte key atomically if absent; return the winning key.

    Temp file (O_CREAT|O_EXCL, 0o600) -> fsync -> os.link (POSIX) or
    os.rename (Windows) to the final path, both of which fail if it exists.
    The loser of a race re-reads the winner's key. Raises ValueError (without
    key material) if the final file is not exactly 32 bytes."""
    final = Path(path)
    final.parent.mkdir(parents=True, exist_ok=True)
    if not os.path.lexists(final):
        tmp = final.with_name(f".{final.name}.{secrets.token_hex(6)}.tmp")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        fd = os.open(str(tmp), flags, 0o600)
        try:
            try:
                os.write(fd, secrets.token_bytes(ID_SIZE))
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
    material = _read_raw(final)
    if len(material) != ID_SIZE:
        raise ValueError("key_invalid")
    return material


def load_key(path: Path | str,
             environ: Mapping[str, str] | None = None) -> tuple[bytes | None, str | None]:
    """Return ``(key, None)`` or ``(None, problem)``; problem is one of
    ``no_key``, ``key_insecure``, ``key_invalid``. Never returns or logs key
    material in the problem string."""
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
        posix = os.name != "nt"
        euid = os.geteuid() if hasattr(os, "geteuid") else st.st_uid
        problem = key_permission_problem(st.st_mode, st.st_uid, euid, posix)
        if problem:
            return None, problem
        if st.st_size != ID_SIZE:
            return None, "key_invalid"
        material = _read_raw(p)
    except FileNotFoundError:
        return None, "no_key"
    except OSError:
        return None, "key_insecure"
    if len(material) != ID_SIZE:
        return None, "key_invalid"
    return material, None


# --------------------------------------------------------------------------- #
# (e) signing                                                                 #
# --------------------------------------------------------------------------- #

def _signed_body(stamp: Mapping[str, Any]) -> bytes:
    body = {k: stamp[k] for k in ("v", "caller", "ticket_id", "agent_type",
                                  "child_session", "tool", "args_sha256",
                                  "iat", "nonce")}
    return canonical_json(body).encode("utf-8")


def sign_stamp(key: bytes, *, caller: str, ticket_id: str | None,
               agent_type: str | None, agent_id: str | None,
               child_session: bool, tool: str, clean_args: Any,
               iat: int, nonce: str) -> dict[str, Any]:
    stamp: dict[str, Any] = {
        "v": STAMP_VERSION,
        "caller": caller,
        "ticket_id": ticket_id,
        "agent_type": agent_type,
        "agent_id": agent_id,
        "child_session": child_session,
        "tool": tool,
        "args_sha256": args_digest(clean_args),
        "iat": iat,
        "nonce": nonce,
    }
    stamp["sig"] = hmac.new(key, _signed_body(stamp), hashlib.sha256).hexdigest()
    return stamp


# --------------------------------------------------------------------------- #
# (f) verification                                                            #
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class StampCheck:
    ok: bool
    reason: str | None
    claims: dict[str, Any] | None = None


def expected_tool_names(name: str,
                        plugin: str = DEFAULT_PLUGIN) -> tuple[str, ...]:
    """Host-visible names for gateway tool ``name``: gateway form, then
    ``plugin``'s plugin form, each followed by its sanitised variant."""
    names: list[str] = []
    for prefix in (TOOL_PREFIX, plugin_prefix(plugin)):
        raw = prefix + name
        names += (raw, re.sub(r"[^A-Za-z0-9_-]", "_", raw))
    return tuple(dict.fromkeys(names))


_REQUIRED_KEYS = ("v", "caller", "ticket_id", "agent_type", "agent_id",
                  "child_session", "tool", "args_sha256", "iat", "nonce", "sig")
DEFAULT_SKEW_S = 120


def effective_skew(skew_s: int | None = None,
                   environ: Mapping[str, str] | None = None) -> int:
    """Explicit positive int argument, then SKEW_ENV, then 120. Invalid or
    non-positive values fall back to the next source / the default."""
    if isinstance(skew_s, int) and not isinstance(skew_s, bool) and skew_s > 0:
        return skew_s
    env = os.environ if environ is None else environ
    raw = env.get(SKEW_ENV)
    if isinstance(raw, str):
        try:
            v = int(raw.strip())
        except ValueError:
            return DEFAULT_SKEW_S
        if v > 0:
            return v
    return DEFAULT_SKEW_S


def _opt_str(v: Any) -> bool:
    return v is None or isinstance(v, str)


def _well_formed(s: Any) -> bool:
    if not isinstance(s, dict):
        return False
    if not all(k in s for k in _REQUIRED_KEYS):
        return False
    if s.get("v") != STAMP_VERSION or isinstance(s.get("v"), bool):
        return False
    if s.get("caller") not in ("orchestrator", "subagent"):
        return False
    if not (_opt_str(s.get("ticket_id")) and _opt_str(s.get("agent_type"))
            and _opt_str(s.get("agent_id"))):
        return False
    if not isinstance(s.get("child_session"), bool):
        return False
    if not isinstance(s.get("tool"), str):
        return False
    iat = s.get("iat")
    if not isinstance(iat, int) or isinstance(iat, bool):
        return False
    for k, rx in (("args_sha256", _HEX64_RE), ("nonce", _HEX32_RE),
                  ("sig", _HEX64_RE)):
        val = s.get(k)
        if not isinstance(val, str) or not rx.match(val):
            return False
    return True


class StampVerifier:
    """Verifies stamps in the D1 order. Thread-safe."""

    def __init__(self, key_loader: Callable[[], tuple[bytes | None, str | None]],
                 skew_s: int | None = None, max_nonces: int = 65536,
                 clock: Callable[[], float] = time.time,
                 environ: Mapping[str, str] | None = None) -> None:
        self._key_loader = key_loader
        self._skew = effective_skew(skew_s, environ)
        self._max = max_nonces
        self._clock = clock
        self._nonces: "OrderedDict[str, float]" = OrderedDict()  # nonce -> expiry
        self._lock = threading.Lock()

    def nonce_count(self) -> int:
        with self._lock:
            return len(self._nonces)

    def verify(self, raw_stamp: Any, called_tool_name: str,
               clean_args: Any) -> StampCheck:
        material, problem = self._key_loader()
        if material is None:
            return StampCheck(False, problem or "no_key")
        if not _well_formed(raw_stamp):
            return StampCheck(False, "malformed_stamp")
        expect = hmac.new(material, _signed_body(raw_stamp),
                          hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expect, raw_stamp["sig"]):
            return StampCheck(False, "bad_signature")
        claims = {k: raw_stamp[k] for k in (
            "v", "caller", "ticket_id", "agent_type", "agent_id",
            "child_session", "tool", "iat", "nonce")}
        if raw_stamp["tool"] not in expected_tool_names(called_tool_name):
            return StampCheck(False, "tool_mismatch", claims)
        try:
            digest = args_digest(clean_args)
        except (ValueError, TypeError):
            return StampCheck(False, "args_mismatch", claims)
        if not hmac.compare_digest(digest, raw_stamp["args_sha256"]):
            return StampCheck(False, "args_mismatch", claims)
        now = self._clock()
        iat = raw_stamp["iat"]
        if not (now - self._skew <= iat <= now + self._skew):
            return StampCheck(False, "stale", claims)
        nonce = raw_stamp["nonce"]
        with self._lock:
            for n in [n for n, exp in self._nonces.items() if exp < now]:
                del self._nonces[n]
            if nonce in self._nonces:
                return StampCheck(False, "replayed", claims)
            if len(self._nonces) >= self._max:
                return StampCheck(False, "nonce_cache_full", claims)
            self._nonces[nonce] = iat + self._skew
        return StampCheck(True, None, claims)


# --------------------------------------------------------------------------- #
# (g) main agents                                                             #
# --------------------------------------------------------------------------- #

def _normalize(t: Any) -> str:
    """Hook semantics: strip one leading ``'hydra:'`` and nothing else."""
    if not isinstance(t, str):
        return ""
    return t[len("hydra:"):] if t.startswith("hydra:") else t


def main_agent_types(settings_path: Path | str) -> set[str]:
    try:
        data = json.loads(Path(settings_path).read_text(encoding="utf-8"))
        agent = data.get("agent") if isinstance(data, dict) else None
        if not isinstance(agent, str) or not agent:
            return set(_FALLBACK_MAIN_AGENTS)
        return {_normalize(agent), _normalize("hydra:hydra-plaza")}
    except Exception:
        return set(_FALLBACK_MAIN_AGENTS)


# --------------------------------------------------------------------------- #
# (h) resolution                                                              #
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class IdentityResolution:
    kind: str  # orchestrator | verified | missing | mismatch
    squad_id: str | None = None
    ticket_id: str | None = None
    reason: str | None = None
    agent_id: str | None = None
    child_session: bool | None = None


def _aware(s: Any) -> datetime:
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        raise ValueError("naive datetime")
    return dt


def _validate_ticket(data: Any) -> dict[str, Any] | None:
    """Same rules as hydra_hook._validate_ticket."""
    if not isinstance(data, dict):
        return None
    if data.get("schema") != TICKET_SCHEMA or data.get("mode") != "audit":
        return None
    for k in ("workflow_id", "run_id", "call_key", "ticket_id", "agent_type",
              "prompt_sha256"):
        if not isinstance(data.get(k), str):
            return None
    try:
        _aware(data["created_at"])
        return {"raw": data, "expires": _aware(data["expires_at"])}
    except Exception:
        return None


def _as_datetime(now: Any) -> datetime:
    if isinstance(now, datetime):
        return now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    return datetime.fromtimestamp(float(now), tz=timezone.utc)


def _load_json(p: Path) -> Any:
    with open(str(p), "r", encoding="utf-8") as f:
        return json.load(f)


def resolve_identity(check: StampCheck | None, ticket_root: Path | str,
                     now: Any, known_squads: Any,
                     main_agents: Any) -> IdentityResolution:
    """Read-only; never raises. ``child_session`` is reported from the signed
    claims when the signature verified and never affects ``kind``."""
    try:
        return _resolve(check, Path(ticket_root), _as_datetime(now),
                        known_squads, main_agents)
    except Exception:
        return IdentityResolution("mismatch", reason="unknown_ticket")


def _resolve(check: StampCheck | None, root: Path, now: datetime,
             known_squads: Any, main_agents: Any) -> IdentityResolution:
    if check is None:
        return IdentityResolution("missing")
    claims = check.claims or None
    child = claims.get("child_session") if claims else None
    agent_id = claims.get("agent_id") if claims else None
    tid = claims.get("ticket_id") if claims else None

    def mismatch(reason: str) -> IdentityResolution:
        return IdentityResolution("mismatch", None, tid, reason, agent_id, child)

    if not check.ok:
        return mismatch(check.reason or "bad_signature")
    if claims is None:
        return mismatch("malformed_stamp")
    atype = claims.get("agent_type")
    if claims.get("caller") == "orchestrator":
        mains = {_normalize(m) for m in main_agents}
        if atype is None or _normalize(atype) in mains:
            return IdentityResolution("orchestrator", None, tid, None,
                                      agent_id, child)
        return mismatch("orchestrator_agent_type")

    # caller == subagent
    if not isinstance(tid, str) or not _TICKET_ID_RE.match(tid):
        return mismatch("bad_ticket_id")
    norm_target = _normalize(atype)
    live_same_type = 0
    found_raw: Any = None
    # #226: read ONLY the live index; never scan per-workflow history.
    for p in sorted((root / ".hydra" / "_tickets").glob("*.json")):
        try:
            data = _load_json(p)
        except Exception:
            continue
        if isinstance(data, dict) and data.get("ticket_id") == tid:
            found_raw = data
        parsed = _validate_ticket(data)
        if (parsed and parsed["expires"] > now
                and _normalize(parsed["raw"]["agent_type"]) == norm_target):
            live_same_type += 1
    if found_raw is None:
        return mismatch("unknown_ticket")
    parsed = _validate_ticket(found_raw)
    if parsed is None:
        return mismatch("invalid_ticket")
    ticket = parsed["raw"]
    if parsed["expires"] <= now:
        return mismatch("expired")
    if _normalize(ticket["agent_type"]) != norm_target:
        return mismatch("agent_mismatch")
    squad = ticket.get("squad_slug")
    if not isinstance(squad, str) or not squad:
        return mismatch("no_squad")
    if squad not in known_squads:
        return mismatch("unknown_squad")
    if live_same_type > 1:
        return mismatch("ambiguous_candidates")
    return IdentityResolution("verified", squad, tid, None, agent_id, child)


# --------------------------------------------------------------------------- #
# (i) ticket root                                                             #
# --------------------------------------------------------------------------- #

def ticket_root(environ: Mapping[str, str], default: Path | str) -> Path:
    for name in (TICKET_ROOT_ENV, "CLAUDE_PROJECT_DIR"):
        v = environ.get(name)
        if v:
            return Path(v)
    return Path(default)
