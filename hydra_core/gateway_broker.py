"""W3.3 gateway broker: loopback transport with a mutual HMAC handshake.

Stdlib and asyncio only. Design: ``docs/design/w3-3-tool-cli-broker.md``
(D1 authentication, D3 outcome classes).

Wire protocol (one request per connection, each frame is a 4-byte big-endian
length followed by canonical JSON, UTF-8):

1. server -> client  ``hello{v, type, server_nonce}``
2. client -> server  ``request{v, type, client_nonce, mac, request}``
3. server -> client  ``response{v, type, mac, response}``

The token never crosses the socket. It is used only as an HMAC key and is
never logged, formatted or placed in an exception string.

Endpoint-file trust: every directory from the Hydra home down to the broker dir
is validated by ``_dir_chain_problem`` (no symlink/junction; POSIX owner and
write bits) on both discovery and creation. Each endpoint file is opened first (O_NOFOLLOW where available), then the
OPENED descriptor is fstat-ed (regular file, owner, no group/other bits) and
the credentials are read from that same descriptor, so there is no
check-then-open window.

Residual risk (Windows): nt has no dir_fd, so there the chain is checked by
lstat/reparse-point and the check-to-open window REMAINS (POSIX walks and
operates by directory descriptors). No ACL code is added here. Per the approved plan's
non-goals ("Windows ACL manipulation") the endpoint file relies on ``~/.hydra``
inheriting the user-only profile ACL; this is an accepted, documented risk. See
the "Residual risk" section of ``docs/design/w3-3-tool-cli-broker.md``.

The module emits no telemetry.
"""
from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import errno
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import secrets
import stat
import struct
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping

from hydra_core.gateway_identity import canonical_json, key_permission_problem
from hydra_core.gateway_runtime import refusal

_log = logging.getLogger(__name__)

PROTOCOL_VERSION = 1
LOOPBACK_HOST = "127.0.0.1"
MAX_REQUEST_FRAME = 4 * 1024 * 1024
MAX_RESPONSE_FRAME = 32 * 1024 * 1024
HANDSHAKE_TIMEOUT = 5.0
TOKEN_BYTES = 32
NONCE_BYTES = 16
_ENDPOINT_MAX = 64 * 1024
DIR_INSECURE = "broker_dir_insecure"

# Test seam: the single place an endpoint file is opened.
_os_open = os.open

CODE_UNAVAILABLE = "gateway.broker_unavailable"
CODE_AUTH_FAILED = "gateway.broker_auth_failed"
CODE_INDETERMINATE = "gateway.broker_indeterminate"

Handler = Callable[[str, Any], Awaitable[Any]]


class BrokerError(Exception):
    """Broker protocol/usage error. Messages are fixed strings: no token, no args."""


class FrameTooLarge(BrokerError):
    pass


# --------------------------------------------------------------------------- #
# (a) frames                                                                  #
# --------------------------------------------------------------------------- #

def encode_frame(obj: Any, cap: int) -> bytes:
    body = canonical_json(obj).encode("utf-8")
    if len(body) > cap:
        raise FrameTooLarge("frame exceeds size cap")
    return struct.pack(">I", len(body)) + body


async def read_frame(reader: asyncio.StreamReader, cap: int) -> Any:
    header = await reader.readexactly(4)
    (length,) = struct.unpack(">I", header)
    if length > cap:
        raise FrameTooLarge("frame exceeds size cap")
    body = await reader.readexactly(length)
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise BrokerError("malformed frame") from None


# --------------------------------------------------------------------------- #
# (b) MACs                                                                    #
# --------------------------------------------------------------------------- #

def new_token() -> str:
    return secrets.token_hex(TOKEN_BYTES)


def _digest(obj: Any) -> str:
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()


def _mac(token: str, role: str, server_nonce: str, client_nonce: str,
         *digests: str) -> str:
    msg = "|".join(("hydra-broker-v1", role, server_nonce, client_nonce, *digests))
    return hmac.new(bytes.fromhex(token), msg.encode("utf-8"), hashlib.sha256).hexdigest()


def mac_client(token: str, server_nonce: str, client_nonce: str, request: Any) -> str:
    """Client MAC, bound to both nonces and the request digest."""
    return _mac(token, "client", server_nonce, client_nonce, _digest(request))


def mac_server(token: str, server_nonce: str, client_nonce: str, request: Any,
               response: Any) -> str:
    """Server MAC, bound to both nonces, the request digest and the response digest."""
    return _mac(token, "server", server_nonce, client_nonce, _digest(request),
                _digest(response))


def _verify_client_mac(token: str, server_nonce: str, client_nonce: str,
                       request: Any, mac: Any) -> bool:
    if not isinstance(mac, str):
        return False
    expected = mac_client(token, server_nonce, client_nonce, request)
    return hmac.compare_digest(expected.encode("ascii"), mac.encode("utf-8", "replace"))


def _verify_server_mac(token: str, server_nonce: str, client_nonce: str,
                       request: Any, response: Any, mac: Any) -> bool:
    if not isinstance(mac, str):
        return False
    expected = mac_server(token, server_nonce, client_nonce, request, response)
    return hmac.compare_digest(expected.encode("ascii"), mac.encode("utf-8", "replace"))


def _is_hex(value: Any, nbytes: int) -> bool:
    if not isinstance(value, str) or len(value) != nbytes * 2:
        return False
    try:
        bytes.fromhex(value)
    except ValueError:
        return False
    return True


# --------------------------------------------------------------------------- #
# (c) server                                                                  #
# --------------------------------------------------------------------------- #

class BrokerServer:
    """A running broker listener."""

    def __init__(self, server: asyncio.AbstractServer, host: str, port: int,
                 tasks: set[asyncio.Task[Any]]) -> None:
        self._server = server
        self.host = host
        self.port = port
        self._tasks = tasks

    async def close(self) -> None:
        self._server.close()
        for t in list(self._tasks):
            t.cancel()
        for t in list(self._tasks):
            with contextlib.suppress(BaseException):
                await t
        with contextlib.suppress(Exception):
            await self._server.wait_closed()


def _peer_is_loopback(peername: Any) -> bool:
    try:
        return ipaddress.ip_address(peername[0]).is_loopback
    except (TypeError, IndexError, ValueError):
        return False


async def _handle_connection(handler: Handler, token: str, handshake_timeout: float,
                             reader: asyncio.StreamReader,
                             writer: asyncio.StreamWriter) -> None:
    try:
        if not _peer_is_loopback(writer.get_extra_info("peername")):
            return
        server_nonce = secrets.token_hex(NONCE_BYTES)
        writer.write(encode_frame({"v": PROTOCOL_VERSION, "type": "hello",
                                   "server_nonce": server_nonce}, MAX_REQUEST_FRAME))
        await asyncio.wait_for(writer.drain(), handshake_timeout)
        msg = await asyncio.wait_for(read_frame(reader, MAX_REQUEST_FRAME),
                                     handshake_timeout)
        if (not isinstance(msg, dict) or msg.get("v") != PROTOCOL_VERSION
                or msg.get("type") != "request"
                or not _is_hex(msg.get("client_nonce"), NONCE_BYTES)):
            return
        request = msg.get("request")
        if (not isinstance(request, dict) or not isinstance(request.get("op"), str)
                or "payload" not in request):
            return
        # Authentication happens here, strictly BEFORE the handler runs.
        if not _verify_client_mac(token, server_nonce, msg["client_nonce"], request,
                                  msg.get("mac")):
            return
        response = await handler(request["op"], request["payload"])
        frame = encode_frame(
            {"v": PROTOCOL_VERSION, "type": "response",
             "mac": mac_server(token, server_nonce, msg["client_nonce"], request,
                               response),
             "response": response}, MAX_RESPONSE_FRAME)
        writer.write(frame)
        await writer.drain()
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # one connection never takes the broker down
        _log.debug("broker connection ended: %s", type(exc).__name__)
    finally:
        with contextlib.suppress(Exception):
            writer.close()


async def serve(handler: Handler, token: str, *, host: str = LOOPBACK_HOST,
                port: int = 0,
                handshake_timeout: float = HANDSHAKE_TIMEOUT) -> BrokerServer:
    """Start the loopback broker. Refuses any host other than ``127.0.0.1``."""
    if host != LOOPBACK_HOST:
        raise BrokerError("broker only binds 127.0.0.1")
    if not _is_hex(token, TOKEN_BYTES):
        raise BrokerError("invalid broker token")
    tasks: set[asyncio.Task[Any]] = set()

    async def _on_connect(reader: asyncio.StreamReader,
                          writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            tasks.add(task)
        try:
            await _handle_connection(handler, token, handshake_timeout, reader, writer)
        finally:
            if task is not None:
                tasks.discard(task)

    server = await asyncio.start_server(_on_connect, host=LOOPBACK_HOST, port=port)
    sockname = server.sockets[0].getsockname() if server.sockets else None
    if not sockname or sockname[0] != LOOPBACK_HOST:
        server.close()
        with contextlib.suppress(Exception):
            await server.wait_closed()
        raise BrokerError("broker bound a non-loopback address")
    return BrokerServer(server, sockname[0], int(sockname[1]), tasks)


# --------------------------------------------------------------------------- #
# (d) endpoint files                                                          #
# --------------------------------------------------------------------------- #

@dataclasses.dataclass(frozen=True)
class Endpoint:
    v: int
    pid: int
    host: str
    port: int
    instance_id: str
    started_at: float
    token: str = dataclasses.field(repr=False)

    def __repr__(self) -> str:
        return (f"Endpoint(pid={self.pid}, host={self.host!r}, port={self.port}, "
                f"instance_id={self.instance_id!r}, token=<redacted>)")

    __str__ = __repr__


@dataclasses.dataclass(frozen=True)
class Candidate:
    path: Path
    mtime_ns: int
    endpoint: Endpoint | None
    problem: str | None  # set => auth_failed candidate

    def __repr__(self) -> str:
        return f"Candidate(path={str(self.path)!r}, problem={self.problem!r})"


def hydra_home(environ: Mapping[str, str]) -> Path:
    home = environ.get("HYDRA_HOME")
    return Path(home) if home else Path.home() / ".hydra"


def broker_dir(environ: Mapping[str, str]) -> Path:
    return hydra_home(environ) / "broker"


_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


# Descriptor-relative traversal needs dir_fd support plus O_DIRECTORY/O_NOFOLLOW
# (POSIX). On nt there is no dir_fd: the lstat/reparse-point walk is used and the
# check-to-open window REMAINS there (documented residual risk).
_DIRFD = (os.open in os.supports_dir_fd and hasattr(os, "O_DIRECTORY")
          and hasattr(os, "O_NOFOLLOW"))
_DIR_FLAGS = (os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
              | getattr(os, "O_CLOEXEC", 0))


def _one_dir_problem(p: Path) -> str | None:
    """lstat-based check of ``p`` (nt / no-dir_fd path); None if absent."""
    try:
        st = os.lstat(p)
    except FileNotFoundError:
        return None  # creation walks the missing tail itself
    except OSError:
        return f"{DIR_INSECURE}: cannot stat {p}"
    if os.path.islink(p):
        return f"{DIR_INSECURE}: symlink in directory chain at {p}"
    return _stat_problem(st, p)


def _stat_problem(st: os.stat_result, p: Path) -> str | None:
    """Reason string naming ``p`` if its stat is not a plain, trusted directory."""
    if stat.S_ISLNK(st.st_mode):
        return f"{DIR_INSECURE}: symlink in directory chain at {p}"
    if os.name == "nt" and getattr(st, "st_file_attributes", 0) & _REPARSE:
        return f"{DIR_INSECURE}: junction/reparse point in directory chain at {p}"
    if not stat.S_ISDIR(st.st_mode):
        return f"{DIR_INSECURE}: not a directory: {p}"
    if os.name == "posix":
        if st.st_uid not in (os.geteuid(), 0):
            return f"{DIR_INSECURE}: foreign owner of {p}"
        if st.st_mode & 0o022 and not st.st_mode & stat.S_ISVTX:
            return f"{DIR_INSECURE}: group/other-writable without sticky bit: {p}"
    return None


def _chain_dirs(home: Path, bdir: Path) -> list[Path] | None:
    try:
        rel = bdir.relative_to(home)
    except ValueError:
        return None
    out = [home]
    for part in rel.parts:
        out.append(out[-1] / part)
    return out


def _walk_chain_path(chain: list[Path], create: bool) -> str | None:
    """nt / no-dir_fd walk: pathname lstat checks (check-to-open window remains)."""
    for p in chain[:-1] if create else chain:  # vet before creating beneath
        problem = _one_dir_problem(p)
        if problem:
            return problem
    if not create:
        return None
    chain[0].parent.mkdir(parents=True, exist_ok=True)
    for p in chain:
        if not os.path.lexists(p):
            os.mkdir(p, 0o700)
    if os.name == "posix":
        st = os.lstat(chain[-1])
        if stat.S_ISDIR(st.st_mode) and st.st_uid == os.geteuid():
            os.chmod(chain[-1], 0o700)
    return next(filter(None, map(_one_dir_problem, chain)), None)


def _walk_chain_fd(chain: list[Path], create: bool) -> tuple[str | None, int | None]:
    """POSIX walk by directory descriptors; returns ``(problem, broker_dir_fd)``.

    Each component is opened relative to its parent's fd with O_NOFOLLOW|O_DIRECTORY
    and validated by fstat of that fd, so nothing can be swapped between the check
    and the use. A missing component yields ``(None, None)`` unless ``create``.
    """
    fd: int | None = None
    try:
        for i, p in enumerate(chain):
            last = i == len(chain) - 1
            try:
                if fd is None:
                    if create and not os.path.lexists(p):
                        p.parent.mkdir(parents=True, exist_ok=True)
                        with contextlib.suppress(FileExistsError):
                            os.mkdir(p, 0o700)
                    nfd = os.open(p, _DIR_FLAGS)
                else:
                    if create:
                        with contextlib.suppress(FileExistsError):
                            os.mkdir(p.name, 0o700, dir_fd=fd)
                    nfd = os.open(p.name, _DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                return None, None
            except OSError as exc:  # ELOOP / ENOTDIR: symlink or non-directory
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    return (f"{DIR_INSECURE}: symlink or non-directory in directory "
                            f"chain at {p}"), None
                return f"{DIR_INSECURE}: cannot open {p}", None
            old, fd = fd, nfd
            if old is not None:
                os.close(old)
            st = os.fstat(fd)
            if last and create and stat.S_ISDIR(st.st_mode) and st.st_uid == os.geteuid():
                os.fchmod(fd, 0o700)  # normalise the broker dir mode, then vet it
                st = os.fstat(fd)
            problem = _stat_problem(st, p)
            if problem:
                return problem, None
        held, fd = fd, None
        return None, held
    finally:
        if fd is not None:
            os.close(fd)


def _dir_chain_problem(home: Path, broker_dir: Path, *, create: bool = False,
                       held: list[int] | None = None) -> str | None:
    """Walk ``home`` -> ``broker_dir``; return a reason naming the offending dir, or None.

    No directory in the chain may be a symlink or (nt) junction/reparse point. On
    POSIX each must be owned by the current user or root and not be group/other
    writable unless sticky. On nt the user-only ACL is inherited from the profile
    (accepted residual risk), so only link/junction checks apply.

    Where descriptors are supported the walk is descriptor-relative and, when
    ``held`` is given and the chain is secure, the open broker-dir fd is appended
    to it; the caller closes it and performs every later operation relative to it.
    ``create`` makes the missing components (0o700).
    """
    chain = _chain_dirs(Path(home), Path(broker_dir))
    if chain is None:
        return f"{DIR_INSECURE}: {broker_dir} is not under {home}"
    if not _DIRFD:
        return _walk_chain_path(chain, create)
    problem, fd = _walk_chain_fd(chain, create)
    if fd is not None:
        if held is None:
            os.close(fd)
        else:
            held.append(fd)
    return problem


@contextlib.contextmanager
def _secure_broker_dir(environ: Mapping[str, str], *, create: bool = False):
    """Yield ``(problem, broker_fd)``; ``broker_fd`` is None without dir_fd support."""
    held: list[int] = []
    try:
        problem = _dir_chain_problem(hydra_home(environ), broker_dir(environ),
                                     create=create, held=held)
        yield problem, (held[0] if held else None)
    finally:
        for fd in held:
            os.close(fd)


def _ref(d: Path, name: str, bfd: int | None) -> str:
    """Entry reference: the bare name when relative to ``bfd``, else the full path."""
    return name if bfd is not None else str(d / name)


def write_endpoint(environ: Mapping[str, str], token: str, port: int,
                   instance_id: str, *, pid: int | None = None,
                   started_at: float | None = None) -> Path:
    """Write ``gw-<pid>-<instance8>.json`` (0o600, O_EXCL, fsync, rename) in a 0o700 dir.

    With dir_fd support every step is relative to the held broker-dir descriptor.
    """
    pid = os.getpid() if pid is None else pid
    d = broker_dir(environ)
    final = d / f"gw-{pid}-{instance_id[:8]}.json"
    tmp_name = f".{final.name}.{secrets.token_hex(4)}.tmp"
    doc = {"v": PROTOCOL_VERSION, "pid": pid, "host": LOOPBACK_HOST, "port": port,
           "instance_id": instance_id,
           "started_at": time.time() if started_at is None else started_at,
           "token": token}
    flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
             | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
    with _secure_broker_dir(environ, create=True) as (problem, bfd):
        if problem or (_DIRFD and bfd is None):
            raise BrokerError("broker directory is not secure")
        tmp = _ref(d, tmp_name, bfd)
        fd = os.open(tmp, flags, 0o600, dir_fd=bfd)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(json.dumps(doc, sort_keys=True).encode("utf-8"))
                fh.flush()
                os.fsync(fh.fileno())
            move = os.replace if bfd is None or os.replace in os.supports_dir_fd else os.rename
            move(tmp, _ref(d, final.name, bfd), src_dir_fd=bfd, dst_dir_fd=bfd)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp, dir_fd=bfd)
            raise
    return final


def remove_endpoint(path: Path) -> None:
    with contextlib.suppress(OSError):
        os.unlink(path)


def _read_endpoint_doc(path: Path, bfd: int | None = None
                       ) -> tuple[Endpoint | None, str | None, int]:
    """Open first, validate the OPENED descriptor, read only from it.

    Returns ``(endpoint, problem, mtime_ns)``.
    """
    flags = (os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
             | getattr(os, "O_BINARY", 0))
    # O_NONBLOCK: a FIFO must not hang the open; relative to the held dir fd if any.
    fd = _os_open(_ref(path.parent, path.name, bfd), flags, dir_fd=bfd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):  # before ANY read of the descriptor
            return None, "key_insecure", st.st_mtime_ns
        euid = os.geteuid() if hasattr(os, "geteuid") else 0
        problem = key_permission_problem(st.st_mode, st.st_uid, euid, os.name == "posix")
        if problem:
            return None, problem, st.st_mtime_ns
        raw = os.read(fd, _ENDPOINT_MAX + 1)
    finally:
        os.close(fd)
    return _parse_endpoint(raw), None, st.st_mtime_ns


def _parse_endpoint(raw: bytes) -> Endpoint | None:
    if len(raw) > _ENDPOINT_MAX:
        return None
    try:
        d = json.loads(raw.decode("utf-8"))
        if (d["v"] != PROTOCOL_VERSION or not isinstance(d["pid"], int)
                or not isinstance(d["port"], int) or not isinstance(d["host"], str)
                or not isinstance(d["instance_id"], str)
                or not isinstance(d["started_at"], (int, float))
                or not _is_hex(d["token"], TOKEN_BYTES)):
            return None
        return Endpoint(v=d["v"], pid=d["pid"], host=d["host"], port=d["port"],
                        instance_id=d["instance_id"], started_at=float(d["started_at"]),
                        token=d["token"])
    except (UnicodeDecodeError, ValueError, KeyError, TypeError):
        return None


def read_candidates(environ: Mapping[str, str]) -> list[Candidate]:
    """Endpoint candidates, newest first. Insecure files are ``problem`` candidates.

    A malformed or unreadable file is skipped (not a candidate): it carries no
    credential to misuse, and a partial write cannot occur (atomic rename).
    """
    d = broker_dir(environ)
    with _secure_broker_dir(environ) as (chain_problem, bfd):
        if chain_problem:
            # Every candidate in an insecure directory chain is untrusted.
            return [Candidate(d, 0, None, chain_problem)]
        if _DIRFD and bfd is None:
            return []  # broker dir absent
        try:
            names = [n for n in os.listdir(d if bfd is None else bfd)
                     if n.startswith("gw-") and n.endswith(".json")]
        except OSError:
            return []
        out: list[Candidate] = []
        for name in names:
            p = d / name
            try:
                if stat.S_ISLNK(os.lstat(_ref(d, name, bfd), dir_fd=bfd).st_mode):
                    out.append(Candidate(p, 0, None, "key_insecure"))  # never an endpoint
                    continue
            except OSError:
                continue
            try:
                ep, problem, mtime_ns = _read_endpoint_doc(p, bfd)
            except OSError as exc:
                if getattr(exc, "errno", None) == errno.ELOOP:  # O_NOFOLLOW on a symlink
                    out.append(Candidate(p, 0, None, "key_insecure"))
                continue
            if problem:
                out.append(Candidate(p, mtime_ns, None, problem))
                continue
            if ep is None:
                continue
            if ep.host != LOOPBACK_HOST:
                out.append(Candidate(p, mtime_ns, None, "endpoint_not_loopback"))
                continue
            out.append(Candidate(p, mtime_ns, ep, None))
    out.sort(key=lambda c: (c.mtime_ns, c.path.name), reverse=True)
    return out


# --------------------------------------------------------------------------- #
# (e) client                                                                  #
# --------------------------------------------------------------------------- #

@dataclasses.dataclass(frozen=True)
class BrokerOutcome:
    kind: str  # 'absent' | 'auth_failed' | 'indeterminate' | 'ok'
    response: Any = None
    reason: str = ""

    def __repr__(self) -> str:
        return f"BrokerOutcome(kind={self.kind!r}, reason={self.reason!r})"


async def _attempt(ep: Endpoint, req_frame_builder: Callable[[str, str], tuple[bytes, Any, str]],
                   connect_timeout: float, call_timeout: float) -> BrokerOutcome:
    """One candidate. Returns 'absent' only if nothing was written."""
    request_sent = False
    writer: asyncio.StreamWriter | None = None
    try:
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(ep.host, ep.port), connect_timeout)
            hello = await asyncio.wait_for(read_frame(reader, MAX_REQUEST_FRAME),
                                           connect_timeout)
            if (not isinstance(hello, dict) or hello.get("v") != PROTOCOL_VERSION
                    or hello.get("type") != "hello"
                    or not _is_hex(hello.get("server_nonce"), NONCE_BYTES)):
                return BrokerOutcome("absent", reason="bad_hello")
            server_nonce = hello["server_nonce"]
        except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError, BrokerError):
            return BrokerOutcome("absent", reason="no_hello")
        # Build the frame first so that nothing but the write itself can fail
        # "before" the flag.
        frame, request, client_nonce = req_frame_builder(ep.token, server_nonce)
        request_sent = True
        writer.write(frame)
        try:
            await asyncio.wait_for(writer.drain(), call_timeout)
            msg = await asyncio.wait_for(read_frame(reader, MAX_RESPONSE_FRAME),
                                         call_timeout)
            if (not isinstance(msg, dict) or msg.get("v") != PROTOCOL_VERSION
                    or msg.get("type") != "response" or "response" not in msg
                    or not _verify_server_mac(ep.token, server_nonce, client_nonce,
                                              request, msg["response"], msg.get("mac"))):
                return BrokerOutcome("indeterminate", reason="bad_response_mac")
            return BrokerOutcome("ok", response=msg["response"])
        except asyncio.TimeoutError:
            return BrokerOutcome("indeterminate", reason="call_timeout")
        except Exception as exc:
            return BrokerOutcome("indeterminate", reason=f"post_dispatch:{type(exc).__name__}")
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # Any unexpected failure: after dispatch it is indeterminate, never retried.
        if request_sent:
            return BrokerOutcome("indeterminate", reason=f"post_dispatch:{type(exc).__name__}")
        return BrokerOutcome("absent", reason=f"pre_dispatch:{type(exc).__name__}")
    finally:
        if writer is not None:
            with contextlib.suppress(Exception):
                writer.close()


async def request(op: str, payload: Any, environ: Mapping[str, str], *,
                  connect_timeout: float = 1.0, call_timeout: float) -> BrokerOutcome:
    """Send one request to the newest live broker and classify the result (D3)."""
    req = {"op": op, "payload": payload}
    try:
        canonical_json(req)
    except (TypeError, ValueError):
        raise BrokerError("request is not JSON serializable") from None
    if len(canonical_json(req).encode("utf-8")) > MAX_REQUEST_FRAME - 4096:
        raise FrameTooLarge("request exceeds size cap")

    def builder(token: str, server_nonce: str) -> tuple[bytes, Any, str]:
        client_nonce = secrets.token_hex(NONCE_BYTES)
        frame = encode_frame(
            {"v": PROTOCOL_VERSION, "type": "request", "client_nonce": client_nonce,
             "mac": mac_client(token, server_nonce, client_nonce, req), "request": req},
            MAX_REQUEST_FRAME)
        return frame, req, client_nonce

    cands = read_candidates(environ)
    if not cands:
        return BrokerOutcome("absent", reason="no_endpoint")
    for cand in cands:
        if cand.problem or cand.endpoint is None:
            return BrokerOutcome("auth_failed", reason=cand.problem or "key_insecure")
        outcome = await _attempt(cand.endpoint, builder, connect_timeout, call_timeout)
        if outcome.kind != "absent":
            return outcome  # ok, or indeterminate: the search ends here
    return BrokerOutcome("absent", reason="all_candidates_absent")


# --------------------------------------------------------------------------- #
# (f) refusals                                                                #
# --------------------------------------------------------------------------- #

def outcome_refusal(outcome: BrokerOutcome, server: str, tool: str) -> dict[str, Any]:
    """Refusal payload for a non-ok outcome (reason is a fixed code, never args)."""
    code = {"absent": CODE_UNAVAILABLE, "auth_failed": CODE_AUTH_FAILED,
            "indeterminate": CODE_INDETERMINATE}.get(outcome.kind)
    if code is None:
        raise BrokerError("no refusal for an ok outcome")
    return refusal(code, server, tool, outcome.reason or outcome.kind)
