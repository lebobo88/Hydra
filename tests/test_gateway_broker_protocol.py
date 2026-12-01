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
from hydra_core import telemetry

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
    """A scripted server: ``fn(reader, writer, server_nonce)``."""
    nonce = "11" * gb.NONCE_BYTES
    writers: list = []

    async def on_conn(reader, writer):
        writers.append(writer)
        try:
            writer.write(gb.encode_frame({"v": 1, "type": "hello", "server_nonce": nonce},
                                         gb.MAX_REQUEST_FRAME))
            await writer.drain()
            await fn(reader, writer, nonce)
        except Exception:
            pass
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


# ------------------------------------------------- indeterminate (post-write)

def test_bad_response_mac_is_indeterminate(env):
    async def fn(reader, writer, nonce):
        await gb.read_frame(reader, gb.MAX_REQUEST_FRAME)
        writer.write(gb.encode_frame({"v": 1, "type": "response", "mac": "00" * 32,
                                      "response": {"ok": True}}, gb.MAX_RESPONSE_FRAME))
        await writer.drain()

    async def go():
        async with raw_server(fn) as port:
            _write_ep(env, port)
            return await gb.request("x", {}, env, call_timeout=5)

    assert run(go()).kind == "indeterminate"


def test_missing_response_mac_is_indeterminate(env):
    async def fn(reader, writer, nonce):
        await gb.read_frame(reader, gb.MAX_REQUEST_FRAME)
        writer.write(gb.encode_frame({"v": 1, "type": "response", "response": {"ok": True}},
                                     gb.MAX_RESPONSE_FRAME))
        await writer.drain()

    async def go():
        async with raw_server(fn) as port:
            _write_ep(env, port)
            return await gb.request("x", {}, env, call_timeout=5)

    assert run(go()).kind == "indeterminate"


def test_dropped_after_request_is_indeterminate(env):
    async def fn(reader, writer, nonce):
        await gb.read_frame(reader, gb.MAX_REQUEST_FRAME)  # then close, no response

    async def go():
        async with raw_server(fn) as port:
            _write_ep(env, port)
            return await gb.request("x", {}, env, call_timeout=5)

    assert run(go()).kind == "indeterminate"


def test_response_timeout_is_indeterminate(env):
    async def fn(reader, writer, nonce):
        await gb.read_frame(reader, gb.MAX_REQUEST_FRAME)
        await asyncio.Event().wait()  # never answers

    async def go():
        async with raw_server(fn) as port:
            _write_ep(env, port)
            return await gb.request("x", {}, env, call_timeout=0.2)

    assert run(go()).kind == "indeterminate"


def test_indeterminate_stops_candidate_search(env):
    async def drop(reader, writer, nonce):
        await gb.read_frame(reader, gb.MAX_REQUEST_FRAME)

    async def go():
        healthy = Counter()
        srv = await gb.serve(healthy, TOKEN)
        try:
            old = _write_ep(env, srv.port, iid="oldoldol11", pid=1)
            async with raw_server(drop) as bad_port:
                new = _write_ep(env, bad_port, iid="newnewne22", pid=2)
                _set_mtime(old, 1_000_000_000_000_000_000)
                _set_mtime(new, 2_000_000_000_000_000_000)
                out = await gb.request("x", {}, env, call_timeout=5)
        finally:
            await srv.close()
        return healthy, out

    healthy, out = run(go())
    assert out.kind == "indeterminate"
    assert healthy.calls == 0, "second candidate must never be contacted"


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

def test_token_never_leaks(env, caplog, monkeypatch):
    emitted: list = []
    monkeypatch.setattr(telemetry, "emit", lambda *a, **k: emitted.append((a, k)))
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
    blob = "\n".join(texts) + caplog.text + json.dumps(emitted, default=str)
    for t in (TOKEN, OTHER_TOKEN):
        assert t not in blob
    assert any("redacted" in t for t in texts)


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
