"""W3.3 broker protocol tests. Hermetic: loopback port 0 only, no real daemons."""
from __future__ import annotations

import ast
import asyncio
import contextlib
import json
import logging
import os
import socket
import stat
from pathlib import Path

import pytest

from hydra_core import gateway_broker as gb

NT = os.name == "nt"


def run(coro):
    return asyncio.run(coro)


TOKEN = "ab" * 32
OTHER_TOKEN = "cd" * 32


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    return {"HYDRA_HOME": str(tmp_path / "home")}


class Counter:
    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self, op: str, payload):
        self.calls += 1
        return {"ok": True, "echo": [op, payload]}


def _set_mtime(path: Path, ns: int) -> None:
    os.utime(path, ns=(ns, ns))


@contextlib.asynccontextmanager
async def raw_server(fn):
    """A scripted server: ``fn(reader, writer, server_nonce)``.

    Exceptions raised by ``fn`` are recorded and re-raised when the context exits,
    so a failing script can never masquerade as the behaviour under test.
    """
    nonce = "11" * gb.NONCE_BYTES
    writers: list = []
    tasks: list[asyncio.Task] = []
    errors: list[BaseException] = []

    async def on_conn(reader, writer):
        tasks.append(asyncio.current_task())
        writers.append(writer)
        try:
            writer.write(gb.encode_frame({"v": 1, "type": "hello", "server_nonce": nonce},
                                         gb.MAX_REQUEST_FRAME))
            await writer.drain()
            await fn(reader, writer, nonce)
        except Exception as exc:
            errors.append(exc)
        finally:
            writer.close()

    srv = await asyncio.start_server(on_conn, host="127.0.0.1", port=0)
    port = srv.sockets[0].getsockname()[1]
    try:
        yield port
    finally:
        srv.close()
        for w in writers:
            w.close()
        await srv.wait_closed()
        # Await every accepted-connection task so a late exception is recorded
        # before the error check below.
        # Scripts that deliberately never finish are cancelled after a grace period.
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=1.0)
            for t in pending:
                t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert not errors, f"scripted server failed: {errors!r}"


def _write_ep(env, port, token=TOKEN, iid="aaaaaaaa11", pid=1001):
    return gb.write_endpoint(env, token, port, iid, pid=pid)


# ---------------------------------------------------------------- happy path

def test_roundtrip_ok(env):
    async def go():
        h = Counter()
        srv = await gb.serve(h, TOKEN)
        try:
            _write_ep(env, srv.port)
            out = await gb.request("tool.call", {"a": 1}, env, call_timeout=5)
        finally:
            await srv.close()
        return h, out

    h, out = run(go())
    assert out.kind == "ok"
    assert out.response == {"ok": True, "echo": ["tool.call", {"a": 1}]}
    assert h.calls == 1


def test_client_wrong_token_rejected(env):
    async def go():
        h = Counter()
        srv = await gb.serve(h, TOKEN)
        try:
            _write_ep(env, srv.port, token=OTHER_TOKEN)
            out = await gb.request("tool.call", {"a": 1}, env, call_timeout=5)
            await asyncio.sleep(0)  # let the server task finish its connection
        finally:
            await srv.close()
        return h, out

    h, out = run(go())
    assert h.calls == 0, "server executed a request with a bad client MAC"
    assert out.kind == "indeterminate"
    assert out.reason.startswith("post_dispatch:"), out.reason


# ------------------------------------------------- indeterminate (post-write)

def test_bad_response_mac_is_indeterminate(env):
    reached: dict = {}

    async def fn(reader, writer, nonce):
        await gb.read_frame(reader, gb.MAX_REQUEST_FRAME)
        reached["sent_bad_mac"] = True
        writer.write(gb.encode_frame({"v": 1, "type": "response", "mac": "00" * 32,
                                      "response": {"ok": True}}, gb.MAX_RESPONSE_FRAME))
        await writer.drain()

    async def go():
        async with raw_server(fn) as port:
            _write_ep(env, port)
            return await gb.request("x", {}, env, call_timeout=5)

    out = run(go())
    assert reached.get("sent_bad_mac"), "scripted server never sent the bad-MAC response"
    assert (out.kind, out.reason) == ("indeterminate", "bad_response_mac")


def test_missing_response_mac_is_indeterminate(env):
    reached: dict = {}

    async def fn(reader, writer, nonce):
        await gb.read_frame(reader, gb.MAX_REQUEST_FRAME)
        reached["sent_no_mac"] = True
        writer.write(gb.encode_frame({"v": 1, "type": "response", "response": {"ok": True}},
                                     gb.MAX_RESPONSE_FRAME))
        await writer.drain()

    async def go():
        async with raw_server(fn) as port:
            _write_ep(env, port)
            return await gb.request("x", {}, env, call_timeout=5)

    out = run(go())
    assert reached.get("sent_no_mac"), "scripted server never sent the MAC-less response"
    assert (out.kind, out.reason) == ("indeterminate", "bad_response_mac")


def test_dropped_after_request_is_indeterminate(env):
    async def fn(reader, writer, nonce):
        await gb.read_frame(reader, gb.MAX_REQUEST_FRAME)  # then close, no response

    async def go():
        async with raw_server(fn) as port:
            _write_ep(env, port)
            return await gb.request("x", {}, env, call_timeout=5)

    assert run(go()).kind == "indeterminate"


def test_response_timeout_is_indeterminate(env):
    reached: dict = {}

    async def fn(reader, writer, nonce):
        await gb.read_frame(reader, gb.MAX_REQUEST_FRAME)
        reached["sleeping"] = True
        await asyncio.Event().wait()  # never answers
        reached["answered"] = True

    async def go():
        async with raw_server(fn) as port:
            _write_ep(env, port)
            return await gb.request("x", {}, env, call_timeout=0.2)

    out = run(go())
    assert reached.get("sleeping"), "scripted server never reached its sleeping state"
    assert "answered" not in reached
    assert (out.kind, out.reason) == ("indeterminate", "call_timeout")


def test_indeterminate_stops_candidate_search(env):
    async def drop(reader, writer, nonce):
        await gb.read_frame(reader, gb.MAX_REQUEST_FRAME)

    async def go():
        healthy = Counter()
        accepts = [0]

        async def counting_conn(reader, writer):
            accepts[0] += 1
            await gb._handle_connection(healthy, TOKEN, 5.0, reader, writer)

        srv = await asyncio.start_server(counting_conn, host="127.0.0.1", port=0)
        port = srv.sockets[0].getsockname()[1]
        try:
            old = _write_ep(env, port, iid="oldoldol11", pid=1)
            async with raw_server(drop) as bad_port:
                new = _write_ep(env, bad_port, iid="newnewne22", pid=2)
                _set_mtime(old, 1_000_000_000_000_000_000)
                _set_mtime(new, 2_000_000_000_000_000_000)
                out = await gb.request("x", {}, env, call_timeout=5)
        finally:
            srv.close()
            await srv.wait_closed()
        return healthy, accepts[0], out

    healthy, accepted, out = run(go())
    assert out.kind == "indeterminate"
    assert accepted == 0, (
        f"second candidate was contacted: {accepted} accepted connection(s)")
    assert healthy.calls == 0


def test_tampered_request_digest_rejected(env):
    async def go():
        h = Counter()
        srv = await gb.serve(h, TOKEN)
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", srv.port)
            hello = await gb.read_frame(reader, gb.MAX_REQUEST_FRAME)
            cn = "22" * gb.NONCE_BYTES
            signed = {"op": "x", "payload": {"amount": 1}}
            mac = gb.mac_client(TOKEN, hello["server_nonce"], cn, signed)
            sent = {"op": "x", "payload": {"amount": 1_000_000}}  # tampered
            writer.write(gb.encode_frame(
                {"v": 1, "type": "request", "client_nonce": cn, "mac": mac,
                 "request": sent}, gb.MAX_REQUEST_FRAME))
            await writer.drain()
            rest = await reader.read()  # server closes without a response
            writer.close()
        finally:
            await srv.close()
        return h, rest

    h, rest = run(go())
    assert h.calls == 0
    assert rest == b""


# ------------------------------------------------------------ server hardening

@pytest.mark.parametrize("host", ["0.0.0.0", "localhost"])
def test_bind_non_loopback_refused(host):
    with pytest.raises(gb.BrokerError):
        run(gb.serve(Counter(), TOKEN, host=host))


def test_non_loopback_peer_dropped():
    class FakeWriter:
        def __init__(self) -> None:
            self.written: list[bytes] = []
            self.closed = False

        def get_extra_info(self, name):
            return ("10.1.2.3", 5555) if name == "peername" else None

        def write(self, data):
            self.written.append(data)

        def close(self):
            self.closed = True

    h = Counter()
    w = FakeWriter()
    run(gb._handle_connection(h, TOKEN, 1.0, None, w))  # reader is never touched
    assert h.calls == 0
    assert w.written == []
    assert w.closed


def test_oversize_request_frame_rejected(env):
    async def go():
        h = Counter()
        srv = await gb.serve(h, TOKEN)
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", srv.port)
            await gb.read_frame(reader, gb.MAX_REQUEST_FRAME)
            writer.write((gb.MAX_REQUEST_FRAME + 1).to_bytes(4, "big"))
            await writer.drain()
            rest = await reader.read()
            writer.close()
            _write_ep(env, srv.port)
            with pytest.raises(gb.FrameTooLarge):
                await gb.request("x", {"blob": "a" * (gb.MAX_REQUEST_FRAME + 10)}, env,
                                 call_timeout=5)
        finally:
            await srv.close()
        return h, rest

    h, rest = run(go())
    assert h.calls == 0
    assert rest == b""
    assert gb.MAX_REQUEST_FRAME == 4 * 1024 * 1024
    assert gb.MAX_RESPONSE_FRAME == 32 * 1024 * 1024


def test_server_handshake_timeout_closes_idle_connection():
    async def go():
        h = Counter()
        srv = await gb.serve(h, TOKEN, handshake_timeout=0.2)
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", srv.port)
            await gb.read_frame(reader, gb.MAX_REQUEST_FRAME)
            rest = await asyncio.wait_for(reader.read(), 5)  # EOF once server times out
            writer.close()
        finally:
            await srv.close()
        return h, rest

    h, rest = run(go())
    assert rest == b"" and h.calls == 0


# ------------------------------------------------------------- absent classes

def test_handshake_timeout_is_absent(env):
    async def fn(reader, writer, nonce):
        await asyncio.Event().wait()

    async def silent(reader, writer):
        await asyncio.Event().wait()

    async def go():
        srv = await asyncio.start_server(silent, host="127.0.0.1", port=0)
        port = srv.sockets[0].getsockname()[1]
        try:
            _write_ep(env, port)
            return await gb.request("x", {}, env, connect_timeout=0.2, call_timeout=5)
        finally:
            srv.close()
            for t in asyncio.all_tasks():
                if t is not asyncio.current_task():
                    t.cancel()

    assert run(go()).kind == "absent"


def test_refused_port_is_absent(env):
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    _write_ep(env, port)
    out = run(gb.request("x", {}, env, connect_timeout=1.0, call_timeout=5))
    assert out.kind == "absent"


def test_garbage_hello_is_absent(env):
    async def go():
        async def on_conn(reader, writer):
            writer.write(gb.encode_frame({"hello": "nope"}, 1024))
            await writer.drain()
            writer.close()

        srv = await asyncio.start_server(on_conn, host="127.0.0.1", port=0)
        port = srv.sockets[0].getsockname()[1]
        try:
            _write_ep(env, port)
            return await gb.request("x", {}, env, call_timeout=5)
        finally:
            srv.close()
            await srv.wait_closed()

    assert run(go()).kind == "absent"


def test_missing_endpoint_file_is_absent(env):
    out = run(gb.request("x", {}, env, call_timeout=5))
    assert out.kind == "absent"


# --------------------------------------------------------- endpoint files

@pytest.mark.skipif(NT, reason="POSIX permission bits")
def test_insecure_endpoint_file_is_auth_failed(env):
    p = _write_ep(env, 9)
    os.chmod(p, 0o644)
    out = run(gb.request("x", {}, env, call_timeout=5))
    assert out.kind == "auth_failed"


def test_insecure_endpoint_symlink_is_auth_failed(env, tmp_path):
    real = _write_ep(env, 9, iid="realreal11", pid=5)
    link = real.parent / "gw-6-linklink.json"
    try:
        os.symlink(real, link)
    except (OSError, NotImplementedError, AttributeError):
        pytest.skip("symlinks unavailable")
    real.unlink()  # leave only the symlink candidate
    out = run(gb.request("x", {}, env, call_timeout=5))
    assert out.kind == "auth_failed"


def test_swapped_non_regular_file_caught_by_fstat(env, monkeypatch):
    """The opened descriptor is validated, not the pathname (all platforms)."""
    p = _write_ep(env, 9)

    def swapped_open(path, flags, *a, **kw):
        r, w = os.pipe()  # not a regular file, and already at EOF
        os.close(w)
        return r

    monkeypatch.setattr(gb, "_os_open", swapped_open)
    cands = gb.read_candidates(env)
    assert [c.problem for c in cands] == ["key_insecure"], (
        "opened descriptor was not fstat-validated (non-regular file accepted)")
    assert cands[0].path == p
    assert run(gb.request("x", {}, env, call_timeout=5)).kind == "auth_failed"


@pytest.mark.skipif(NT, reason="POSIX permission bits")
def test_swapped_insecure_file_after_check_caught_by_fstat(env, monkeypatch):
    """A file swapped in after any path check is rejected by the fd's own fstat."""
    p = _write_ep(env, 9, iid="goodgood11", pid=1)
    evil = p.parent / "evil.dat"
    evil.write_bytes(p.read_bytes())
    os.chmod(evil, 0o644)  # group/other readable
    real_open = os.open

    def swapped_open(path, flags, *a, **kw):
        return real_open(str(evil), flags, *a)  # absolute: dir_fd ignored

    monkeypatch.setattr(gb, "_os_open", swapped_open)
    cands = gb.read_candidates(env)
    assert [c.problem for c in cands] == ["key_insecure"], (
        "swapped insecure file was not caught by fstat validation of the opened fd")
    assert run(gb.request("x", {}, env, call_timeout=5)).kind == "auth_failed"


def test_symlinked_broker_dir_is_auth_failed(env, tmp_path):
    real_env = {"HYDRA_HOME": str(tmp_path / "realhome")}
    _write_ep(real_env, 9)
    home = Path(env["HYDRA_HOME"])
    home.mkdir(parents=True)
    try:
        os.symlink(gb.broker_dir(real_env), home / "broker", target_is_directory=True)
    except (OSError, NotImplementedError, AttributeError):
        pytest.skip("symlinks unavailable")
    out = run(gb.request("x", {}, env, call_timeout=5))
    assert out.kind == "auth_failed"
    assert out.reason.startswith(gb.DIR_INSECURE) and "broker" in out.reason
    with pytest.raises(gb.BrokerError):
        gb.write_endpoint(env, TOKEN, 9, "aaaaaaaa11", pid=2)


@pytest.mark.skipif(NT, reason="POSIX permission bits")
@pytest.mark.parametrize("mode", [0o770, 0o707, 0o722])
def test_group_or_world_writable_broker_dir_refused(env, mode):
    p = _write_ep(env, 9)
    os.chmod(p.parent, mode)
    out = run(gb.request("x", {}, env, call_timeout=5))
    assert out.kind == "auth_failed" and out.reason.startswith(gb.DIR_INSECURE)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="os.mkfifo unavailable")
def test_fifo_endpoint_does_not_block(env):
    import threading

    p = _write_ep(env, 9)
    fifo = p.parent / "gw-9-fifofifo.json"
    os.mkfifo(fifo)  # no writer: a blocking open would hang forever
    result: dict = {}

    def worker():
        result["cands"] = gb.read_candidates(env)
        result["out"] = run(gb.request("x", {}, env, call_timeout=1))

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    t.join(3)
    assert not t.is_alive(), "endpoint discovery blocked on a FIFO"
    fifo_cands = [c for c in result["cands"] if c.path == fifo]
    assert all(c.problem and c.endpoint is None for c in fifo_cands)
    assert result["out"].kind != "ok"


def _make_dir_link(link: Path, target: Path) -> None:
    try:
        os.symlink(target, link, target_is_directory=True)
        return
    except (OSError, NotImplementedError, AttributeError):
        pass
    if NT:
        try:
            import _winapi
            _winapi.CreateJunction(str(target), str(link))
            return
        except (ImportError, AttributeError, OSError):
            pass
    pytest.skip("neither symlinks nor junctions are available")


def test_symlinked_intermediate_dir_is_auth_failed(env, tmp_path, monkeypatch):
    # A perfectly good endpoint behind the link, written WITHOUT write_endpoint so
    # the setup does not depend on the code under test (_dir_chain_problem).
    real_broker = tmp_path / "real" / "broker"
    real_broker.mkdir(parents=True, mode=0o700)
    good = real_broker / "gw-1001-aaaaaaaa.json"
    good.write_text(json.dumps({
        "v": gb.PROTOCOL_VERSION, "pid": 1001, "host": gb.LOOPBACK_HOST, "port": 9,
        "instance_id": "aaaaaaaa11", "started_at": 1.0, "token": TOKEN}))
    os.chmod(good, 0o600)
    home = Path(env["HYDRA_HOME"])
    home.mkdir(parents=True)
    mid = home / "mid"
    _make_dir_link(mid, tmp_path / "real")
    deep = mid / "broker"
    monkeypatch.setattr(gb, "broker_dir", lambda environ: deep)
    before = sorted(os.listdir(deep))

    reason = gb._dir_chain_problem(home, deep)
    assert reason and str(mid) in reason, "insecure directory chain accepted"
    cands = gb.read_candidates(env)
    assert [c.problem for c in cands] == [reason], "insecure directory chain accepted"
    out = run(gb.request("x", {}, env, call_timeout=5))
    assert out.kind == "auth_failed", "insecure directory chain accepted"
    assert str(mid) in out.reason
    with pytest.raises(gb.BrokerError):
        gb.write_endpoint(env, TOKEN, 9, "aaaaaaaa11", pid=2)
    assert sorted(os.listdir(deep)) == before, "insecure directory chain accepted"


@pytest.mark.skipif(NT, reason="POSIX permission bits")
def test_group_writable_parent_is_auth_failed(env, monkeypatch):
    home = Path(env["HYDRA_HOME"])
    mid = home / "mid"
    deep = mid / "broker"
    deep.mkdir(parents=True)
    os.chmod(home, 0o700)
    os.chmod(deep, 0o700)
    os.chmod(mid, 0o770)  # group-writable, no sticky bit
    monkeypatch.setattr(gb, "broker_dir", lambda environ: deep)
    reason = gb._dir_chain_problem(home, deep)
    assert reason and str(mid) in reason, "insecure directory chain accepted"
    out = run(gb.request("x", {}, env, call_timeout=5))
    assert out.kind == "auth_failed", "insecure directory chain accepted"
    assert str(mid) in out.reason
    with pytest.raises(gb.BrokerError):
        gb.write_endpoint(env, TOKEN, 9, "aaaaaaaa11", pid=2)


def test_scripted_server_surfaces_late_errors(env):
    async def fn(reader, writer, nonce):
        await gb.read_frame(reader, gb.MAX_REQUEST_FRAME)
        await asyncio.sleep(0.2)  # the client has long since returned
        raise RuntimeError("late scripted failure")

    async def go():
        async with raw_server(fn) as port:
            _write_ep(env, port)
            return await gb.request("x", {}, env, call_timeout=0.05)

    with pytest.raises(AssertionError, match="scripted server failed"):
        run(go())


def test_candidates_newest_first(env):
    a = _write_ep(env, 1, iid="aaaaaaaa11", pid=1)
    b = _write_ep(env, 2, iid="bbbbbbbb22", pid=2)
    c = _write_ep(env, 3, iid="cccccccc33", pid=3)
    _set_mtime(a, 1_000_000_000_000_000_000)
    _set_mtime(b, 3_000_000_000_000_000_000)
    _set_mtime(c, 2_000_000_000_000_000_000)
    assert [x.endpoint.port for x in gb.read_candidates(env)] == [2, 3, 1]


def test_endpoint_file_schema_and_permissions(env):
    p = _write_ep(env, 4242, iid="deadbeef99", pid=77)
    doc = json.loads(p.read_text())
    assert set(doc) == {"v", "pid", "host", "port", "instance_id", "started_at", "token"}
    assert p.name == "gw-77-deadbeef.json"
    assert doc["host"] == "127.0.0.1" and doc["port"] == 4242
    if not NT:
        assert stat.S_IMODE(p.stat().st_mode) == 0o600
        assert stat.S_IMODE(p.parent.stat().st_mode) == 0o700
    assert not [n for n in os.listdir(p.parent) if n.endswith(".tmp")]


def test_refusal_codes():
    for kind, code in (("absent", "gateway.broker_unavailable"),
                       ("auth_failed", "gateway.broker_auth_failed"),
                       ("indeterminate", "gateway.broker_indeterminate")):
        r = gb.outcome_refusal(gb.BrokerOutcome(kind, reason="r"), "srv", "tool")
        assert r["ok"] is False and r["error"]["code"] == code
    with pytest.raises(gb.BrokerError):
        gb.outcome_refusal(gb.BrokerOutcome("ok"), "s", "t")


# ----------------------------------------------------------- hygiene

def test_token_never_leaks(env, caplog):
    # gateway_broker emits no telemetry, so there is nothing to capture there;
    # this test covers repr/str, exception text and log records only.
    caplog.set_level(logging.DEBUG)
    texts: list[str] = []

    async def go():
        h = Counter()
        srv = await gb.serve(h, TOKEN)
        try:
            p = _write_ep(env, srv.port)
            texts.append(repr(gb.read_candidates(env)[0].endpoint))
            texts.append(str(gb.read_candidates(env)[0].endpoint))
            texts.append(repr(gb.read_candidates(env)))
            texts.append(repr(await gb.request("x", {"a": 1}, env, call_timeout=5)))
            p.unlink()
            _write_ep(env, srv.port, token=OTHER_TOKEN)
            texts.append(repr(await gb.request("x", {}, env, call_timeout=5)))
        finally:
            await srv.close()
        for call in (lambda: gb.serve(h, TOKEN, host="0.0.0.0"),
                     lambda: gb.serve(h, "nothex"),
                     lambda: gb.request("x", {"b": "a" * (gb.MAX_REQUEST_FRAME + 1)}, env,
                                        call_timeout=1),
                     lambda: gb.request("x", {"b": object()}, env, call_timeout=1)):
            try:
                await call()
            except Exception as exc:
                texts.append(str(exc))
                texts.append(repr(exc))

    run(go())
    blob = "\n".join(texts) + caplog.text
    for t in (TOKEN, OTHER_TOKEN):
        assert t not in blob
    assert any("redacted" in t for t in texts)
    _assert_no_telemetry()


def _assert_no_telemetry() -> None:
    """The module emits no telemetry: AST proof, not an assertion over an empty capture."""
    tree = ast.parse(Path(gb.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert not [a for a in node.names if "telemetry" in a.name], "telemetry import"
        elif isinstance(node, ast.ImportFrom):
            assert "telemetry" not in (node.module or ""), "telemetry import"
            assert not [a for a in node.names if a.name in ("telemetry", "emit")], \
                "telemetry import"
        elif isinstance(node, ast.Call):
            f = node.func
            name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
            assert name != "emit", "telemetry emit call"


def test_no_sdk_imports():
    tree = ast.parse(Path(gb.__file__).read_text(encoding="utf-8"))
    banned = {"mcp", "anyio", "anthropic", "openai"}
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module.split(".")[0])
    assert not (found & banned)


# ------------------------------------------------- check-to-open race (POSIX)

DIRFD = pytest.mark.skipif(not gb._DIRFD, reason="needs dir_fd + O_NOFOLLOW/O_DIRECTORY")
FORGED_TOKEN = "ee" * 32


def _swap_broker_dir_after_check(monkeypatch, env, attacker: Path) -> None:
    """After the chain is validated and the broker fd is held, replace the broker
    dir with a symlink to ``attacker`` (the classic check-to-open swap)."""
    real = gb._dir_chain_problem
    bdir = gb.broker_dir(env)
    done: list[bool] = []

    def swapping(*a, **kw):
        result = real(*a, **kw)
        if not done:
            done.append(True)
            if bdir.exists():
                os.rename(bdir, bdir.with_name("broker.orig"))
            os.symlink(attacker, bdir, target_is_directory=True)
        return result

    monkeypatch.setattr(gb, "_dir_chain_problem", swapping)


def _forged_attacker_dir(tmp_path: Path, port: int) -> Path:
    attacker = tmp_path / "attacker"
    attacker.mkdir(mode=0o700)
    forged = attacker / "gw-666-forgedfo.json"
    forged.write_text(json.dumps({
        "v": gb.PROTOCOL_VERSION, "pid": 666, "host": gb.LOOPBACK_HOST, "port": port,
        "instance_id": "forgedforged", "started_at": 1.0, "token": FORGED_TOKEN}))
    os.chmod(forged, 0o600)
    return attacker


@DIRFD
def test_dir_swapped_to_symlink_after_check_is_refused(env, tmp_path, monkeypatch):
    async def go():
        h = Counter()
        srv = await gb.serve(h, FORGED_TOKEN)  # the attacker's listening broker
        try:
            attacker = _forged_attacker_dir(tmp_path, srv.port)
            _write_ep(env, 9)  # the genuine, secure broker dir
            _swap_broker_dir_after_check(monkeypatch, env, attacker)
            cands = gb.read_candidates(env)
            monkeypatch.undo()
            out = await gb.request("x", {}, env, call_timeout=5)
        finally:
            await srv.close()
        return h, cands, out

    h, cands, out = run(go())
    assert all(c.endpoint is None or c.endpoint.instance_id != "forgedforged"
               for c in cands), "symlink swap after check was followed"
    assert h.calls == 0, "symlink swap after check was followed"
    assert out.kind != "ok", "symlink swap after check was followed"


@DIRFD
def test_dir_swapped_to_symlink_after_check_not_written_into(env, tmp_path, monkeypatch):
    attacker = tmp_path / "attacker"
    attacker.mkdir(mode=0o700)
    _write_ep(env, 9)  # broker dir exists, so the swap target is a real directory
    _swap_broker_dir_after_check(monkeypatch, env, attacker)
    gb.write_endpoint(env, TOKEN, 9, "bbbbbbbb22", pid=7)
    monkeypatch.undo()
    assert os.listdir(attacker) == [], "symlink swap after check was followed"
    assert (gb.broker_dir(env).with_name("broker.orig") / "gw-7-bbbbbbbb.json").exists()
