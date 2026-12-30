# SPDX-License-Identifier: FSL-1.1-MIT
"""Secrets masking at storage boundaries, token auth, IPC TCP fallback, adapter binding."""
import asyncio
import json
import multiprocessing
import socket
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiosqlite
import numpy as np
import pytest
from starlette.requests import Request

from mnemostroma.integration import mcp_http_adapter, mcp_oauth_adapter as oauth, mcp_sse_adapter
from mnemostroma.integration.common import TOKEN, request_has_token, token_matches

# Fake secrets, built by concatenation so no literal looks like a real key.
GH = "gh" + "p_" + "a1" * 18
GH_PAT = "github" + "_pat_" + "B2c_" * 12
SK = "sk" + "-" + "C3d4" * 6
AKIA = "AKIA" + "E5F6" * 4
XOXB = "xox" + "b-1234567890-" + "AbCdEfGhIjKl"
GOOGLE = "AI" + "za" + "Sy" + "G7h8" * 8 + "Z"
STRIPE = "sk" + "_live_" + "A1b2" * 5
GLPAT = "gl" + "pat-" + "E5f6" * 6
HF = "hf" + "_" + "G7h8" * 8
GSK = "gsk" + "_" + "I9j0" * 8
TELEGRAM = "123456789:AA" + "Ab1" * 11
PK = "pk" + "-" + "D4e5" * 6
PRIVATE_KEY = "-----BEGIN PRIVATE KEY-----\nFAKEBODY123456\n-----END PRIVATE KEY-----"
BEARER_VAL = "H9i8" * 10
JWT = "eyJ" + "aB1-" * 6 + "." + "eyJ" + "cD2_" * 6 + ".SflKxwRJ" + "FakeSig1234567890"
PW = "P4ssw0rd" + "-fake-9x"
PW2 = "Hun" + "ter2-fake!"
URL_PW = "uS3r" + "P4ssw0rdFake"


def mask(text):
    from mnemostroma.core.redact import mask_secrets
    return mask_secrets(text)


# ── mask_secrets: token shapes ───────────────────────────────────────────────

SHAPES = [
    ("ghp token", f"leaked {GH} end", GH),
    ("github pat", f"leaked {GH_PAT} end", GH_PAT),
    ("openai sk", f"leaked {SK} end", SK),
    ("aws access key id", f"leaked {AKIA} end", AKIA),
    ("slack token", f"leaked {XOXB} end", XOXB),
    ("google api key", f"leaked {GOOGLE} end", GOOGLE),
    ("bearer", f"Authorization: Bearer {BEARER_VAL}", BEARER_VAL),
    ("jwt", f"leaked {JWT} end", JWT),
    ("stripe live", f"leaked {STRIPE} end", STRIPE),
    ("gitlab pat", f"leaked {GLPAT} end", GLPAT),
    ("huggingface", f"leaked {HF} end", HF),
    ("groq", f"leaked {GSK} end", GSK),
    ("telegram bot", f"leaked {TELEGRAM} end", TELEGRAM),
    ("pk dash", f"leaked {PK} end", PK),
    ("private key block", f"before {PRIVATE_KEY} after", PRIVATE_KEY),
]


@pytest.mark.parametrize("label,text,secret", SHAPES, ids=[s[0] for s in SHAPES])
def test_mask_token_shapes(label, text, secret):
    out = mask(text)
    assert secret not in out
    assert out != text


def test_mask_url_password():
    out = mask(f"connect https://alice:{URL_PW}@db.example.internal:5432/app done")
    assert URL_PW not in out
    assert "db.example.internal" in out
    assert "alice" in out


@pytest.mark.parametrize("text", [
    f"password={PW}",
    f"password: {PW} trailing",
    f'password = "{PW}"',
    f"api_key='{PW}'",
    f"api_key: {PW}",
    f"token={PW}",
    f"token = {PW}",
    f"passwd={PW}",
    f"pwd: {PW}",
    f"passphrase = {PW}",
    f"пароль={PW}",
    f"api-key={PW}",
    f"access_key={PW}",
    f"secret={PW}",
    f"secret_key={PW}",
    f"client_secret={PW}",
    f"access_token={PW}",
    f"auth_token={PW}",
    f"refresh_token={PW}",
    f"bot-token={PW}",
])
def test_mask_assignments_plain_and_quoted(text):
    assert PW not in mask(text)


def test_mask_assignment_json_stays_valid():
    raw = json.dumps({"password": PW, "api_key": PW2, "note": "keep me"})
    out = mask(raw)
    parsed = json.loads(out)
    assert PW not in out and PW2 not in out
    assert parsed["note"] == "keep me"


def test_mask_assignment_inside_json_string_stays_valid():
    raw = json.dumps({"text": f'cred password="{PW}" end', "n": 3})
    out = mask(raw)
    parsed = json.loads(out)
    assert PW not in out
    assert parsed["n"] == 3


def test_mask_json_escaped_assignment():
    raw = '{"password":\\"' + PW + '\\"}'
    assert PW not in mask(raw)


@pytest.mark.parametrize("text", [
    "commit " + "a1b2c3d4e5f6a7b8" * 2 + "c9d0e1f2a3b4c5d6",
    "id 123e4567-e89b-12d3-a456-426614174000 here",
    "port 8761 and 443 open",
    "max_tokens = 4096",
    "token budget: 128000 tokens",
    "the password policy is strict",
    "see /home/user/project/src/main.py now",
    "img data:image/png;base64,iVBORw0KGgo=",
    "the bearer of news arrived",
    "token",
    "password",
    "token = abcdefghijklmnop",
    "api_key = abcdefghijklmnop",
    "Bearer abcdefghijklmnop",
])
def test_mask_leaves_ordinary_text_unchanged(text):
    assert mask(text) == text


def test_mask_is_idempotent():
    raw = f"password={PW} {GH} https://u:{URL_PW}@h/x Bearer {BEARER_VAL}"
    once = mask(raw)
    assert mask(once) == once


def _mask_only(text):
    mask(text)


@pytest.mark.parametrize("chunk", ["a", "a-", "token ", "password:", "eyJ", "://"])
def test_mask_linear_time_on_hostile_input(chunk):
    text = (chunk * (400_000 // len(chunk) + 1))[:400_000]
    if "fork" not in multiprocessing.get_all_start_methods():
        start = time.perf_counter()
        mask(text)
        assert time.perf_counter() - start < 2.0
        return
    proc = multiprocessing.get_context("fork").Process(
        target=_mask_only, args=(text,), daemon=True)
    start = time.perf_counter()
    proc.start()
    proc.join(2.0)
    elapsed = time.perf_counter() - start
    if proc.is_alive():
        proc.terminate()
        proc.join(1)
        pytest.fail(f"mask_secrets not linear: chunk={chunk!r} still running after 2s")
    assert elapsed < 2.0
    assert proc.exitcode == 0


# ── masking where text is stored ─────────────────────────────────────────────

@pytest.fixture
async def dm(tmp_path):
    from mnemostroma.storage.sqlite import DatabaseManager, init_db
    db = await init_db(tmp_path / "t.db")
    storage = SimpleNamespace(async_flush_interval_sec=0.05, batch_flush_size=100)
    manager = DatabaseManager(db, SimpleNamespace(storage=storage))
    manager.ctx = SimpleNamespace(metrics={}, log_writer=None)
    manager.path = tmp_path / "t.db"
    yield manager
    if manager._worker_task:
        manager._worker_task.cancel()
    await db.close()


async def test_outbox_put_masks_text(dm):
    from mnemostroma.storage.persistence import PersistenceLayer
    layer = PersistenceLayer(dm)
    await layer._ensure_outbox()
    await layer.outbox_put("s1", f"hello password={PW} world")
    rows = await dm.db.execute_fetchall("SELECT text FROM observe_outbox")
    assert PW not in rows[0][0]
    assert "hello" in rows[0][0] and "world" in rows[0][0]


async def test_observe_raw_dispatch_masks_text():
    from mnemostroma.conductor import Conductor
    queued = []
    conductor = Conductor.__new__(Conductor)
    conductor.ctx = SimpleNamespace()
    conductor.db_manager = SimpleNamespace(queue_write=queued.append)
    await conductor.dispatch("observe_raw", {"session_id": "s", "role": "user",
                                              "text": f"note {GH} done"})
    assert GH not in queued[0].text
    assert "note" in queued[0].text


async def test_logwriter_masks_data(tmp_path):
    from mnemostroma.storage.log_writer import LogWriter
    writer = LogWriter(str(tmp_path / "logs.db"))
    await writer.start()
    try:
        writer.log_nowait("comp", "evt", {"password": PW, "note": "ok"}, session_id="s1")
        row = None
        for _ in range(40):
            await asyncio.sleep(0.025)
            async with aiosqlite.connect(str(tmp_path / "logs.db")) as db:
                rows = await db.execute_fetchall("SELECT data FROM onnx_logs")
            if rows:
                row = rows[0][0]
                break
        assert row is not None
        assert PW not in row
        assert json.loads(row)["note"] == "ok"
    finally:
        await writer.stop()


async def test_gateway_bridge_masks_user_and_assistant():
    from mnemostroma.gateway.models import GatewayRequest, MemoryPolicy, UpstreamTarget
    from mnemostroma.gateway.observer_bridge import ObserverBridge
    request = GatewayRequest(
        request_id="r1", conversation_id="c1", client_id="opencode",
        protocol="openai", provider_id="deepseek", model="m",
        system_parts=(), messages=(), stream=False, tools=(),
        upstream=UpstreamTarget(provider_id="deepseek", protocol="openai",
                                base_url="https://api.example/v1", credential_ref="X",
                                allowed_hosts=()),
        memory_policy=MemoryPolicy(),
    )
    outbox = MagicMock()
    bridge = ObserverBridge(outbox)
    await bridge.record_user_received(request, f"mine {GH}")
    await bridge.record_assistant_finalized(request, f"reply password={PW}", status="complete")
    events = [c[0][0] for c in outbox.enqueue.call_args_list]
    assert GH not in events[0].text and "mine" in events[0].text
    assert PW not in events[1].text and "reply" in events[1].text


def _bridge_ctx(tmp_path):
    from test_tools_admin import _MockCtx
    ctx = _MockCtx()
    ctx.db_path = str(tmp_path / "mnemostroma.db")
    ctx.config.resources.session_window_size = 50
    ctx.index_lock = asyncio.Lock()
    ctx.models = None
    ctx.session_index = None
    ctx.persistence = None
    ctx.anchor_index = {}
    ctx.session_repo = None
    return ctx


async def test_ctx_bridge_jsonl_masks_secrets(tmp_path):
    from mnemostroma.tools.admin import ctx_bridge
    ctx = _bridge_ctx(tmp_path)
    await ctx_bridge(ctx, accomplished=[f"did password={PW}"], decisions=["d1"],
                     next_step=f"continue {GH}")
    raw = (tmp_path / "bridges.jsonl").read_text(encoding="utf-8")
    assert PW not in raw and GH not in raw
    line = json.loads(raw.splitlines()[0])
    assert line["decisions"] == ["d1"] and line["source"] == "ctx_bridge"


async def test_ctx_bridge_session_masks_secrets(tmp_path):
    from mnemostroma.tools.admin import ctx_bridge
    ctx = _bridge_ctx(tmp_path)
    embedded = []

    async def aencode(text):
        embedded.append(text)
        return np.ones(8, dtype=np.float16)

    ctx.models = SimpleNamespace(embedder=SimpleNamespace(aencode=aencode))
    ctx.session_index = MagicMock()
    ctx.persistence = MagicMock()
    result = await ctx_bridge(ctx, accomplished=["did"], decisions=[],
                              next_step=f"password={PW} continue")
    sb = ctx.ram_index[result["handoff_session_id"]]
    assert PW not in embedded[0]
    assert PW not in sb.content_full
    assert PW not in sb.brief


async def test_observer_pipeline_masks_every_stored_surface(dm):
    from mnemostroma.config import Config
    from mnemostroma.core import SystemContext
    from mnemostroma.observer.pipeline import observer_pipeline
    from mnemostroma.storage.persistence import PersistenceLayer

    np.random.seed(42)
    models = MagicMock()
    models.embedder.encode = lambda text: np.random.rand(384).astype(np.float16)
    models.embedder.aencode = AsyncMock(return_value=np.ones(384, dtype=np.float16))
    models.reranker = None
    models.content_embedder = None
    models.ner = None
    root = Path(__file__).resolve().parent.parent
    ctx = SystemContext(
        config=Config.load(root / "config.json"),
        ram_index={}, session_index=MagicMock(get_current_count=MagicMock(return_value=0)),
        content_index=None, db=dm.db, models=models, urgency_index={},
        metrics={}, id_to_sid={}, sid_to_id={}, log_writer=None, content=None, dissolver=None,
    )
    ctx.persistence = PersistenceLayer(dm)
    dm.ctx = ctx

    text = (f"Important decision: PostgreSQL is chosen as the database. "
            f"password={PW} and endpoint https://alice:{URL_PW}@db.example.internal/db "
            f"must never be shared, remember this principle")
    sb = await observer_pipeline(text=text, session_id="s_secret", ctx=ctx)
    assert sb is not None
    assert PW not in sb.content_full and URL_PW not in sb.content_full
    assert PW not in sb.brief
    anchor = ctx.anchor_index.get("s_secret")
    assert anchor is not None
    assert PW not in json.dumps(anchor.key_facts) and PW not in anchor.brief
    precision_values = [p["value"] for p in getattr(sb, "precision_items", [])]
    assert all(PW not in v and URL_PW not in v for v in precision_values)

    await dm._flush_batch([sb])
    await dm.save_anchor(anchor)
    await dm.db.commit()
    session_row = (await dm.db.execute_fetchall(
        "SELECT brief, content_full FROM sessions WHERE session_id='s_secret'"))[0]
    assert PW not in session_row[0] and URL_PW not in (session_row[1] or "")
    anchor_row = (await dm.db.execute_fetchall(
        "SELECT brief, key_facts FROM anchors WHERE anchor_id='s_secret'"))[0]
    assert PW not in anchor_row[0] and PW not in anchor_row[1]
    log_rows = await dm.db.execute_fetchall("SELECT value FROM precision_log")
    assert all(PW not in r[0] and URL_PW not in r[0] for r in log_rows)


# ── token_matches / request_has_token ────────────────────────────────────────

FAKE_TOKEN = "tok" + "-fake-" + "Z9" * 8


def make_req(headers=None, query=None):
    from urllib.parse import urlencode
    scope = {
        "type": "http", "method": "GET", "path": "/",
        "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
        "query_string": urlencode(query or {}).encode(),
        "client": ("127.0.0.1", 12345),
    }
    return Request(scope)


def test_token_matches():
    assert token_matches(FAKE_TOKEN, FAKE_TOKEN) is True
    assert token_matches("wrong", FAKE_TOKEN) is False
    assert token_matches("", FAKE_TOKEN) is False
    assert token_matches(FAKE_TOKEN, "") is False
    assert token_matches("", "") is False
    assert token_matches(None, FAKE_TOKEN) is False
    assert token_matches(FAKE_TOKEN, None) is False
    assert token_matches(None, None) is False


def test_token_matches_non_ascii_does_not_raise():
    assert token_matches("tökén-fake", FAKE_TOKEN) is False
    assert token_matches(FAKE_TOKEN, "tökén-fake") is False


def test_request_has_token_non_ascii_does_not_raise():
    req = make_req({"Authorization": "Bearer tökén-fake"}, {"token": "tökén-fake"})
    assert request_has_token(req, FAKE_TOKEN, "token") is False


@pytest.mark.parametrize("headers,query,params,expected", [
    ({"Authorization": f"Bearer {FAKE_TOKEN}"}, None, ("token",), True),
    ({"Authorization": f"bearer {FAKE_TOKEN}"}, None, ("token",), True),
    ({"Authorization": f"BEARER {FAKE_TOKEN}"}, None, ("token",), True),
    ({"Authorization": f"Basic {FAKE_TOKEN}"}, None, ("token",), False),
    ({"api-key": FAKE_TOKEN}, None, ("token",), True),
    ({"host": "127.0.0.1"}, {"token": FAKE_TOKEN}, ("token",), True),
    (None, {"api_key": FAKE_TOKEN}, ("token",), False),
    ({"host": "127.0.0.1"}, {"api_key": FAKE_TOKEN}, ("token", "api_key"), True),
    (None, {"token": FAKE_TOKEN}, ("token",), False),  # raw token in URL needs a direct local host
    (None, {"other": FAKE_TOKEN}, ("token", "api_key"), False),
    ({"Authorization": "Bearer wrong"}, {"token": "wrong"}, ("token",), False),
    (None, None, ("token",), False),
])
def test_request_has_token(headers, query, params, expected):
    assert request_has_token(make_req(headers, query), FAKE_TOKEN, *params) is expected


def test_request_has_token_empty_expected_never_matches():
    assert request_has_token(make_req({"Authorization": "Bearer "}), "", "token") is False
    assert request_has_token(make_req(query={"token": ""}), "", "token") is False
    assert request_has_token(make_req(), "", "token") is False


@pytest.mark.parametrize("module", [mcp_http_adapter, mcp_sse_adapter])
@pytest.mark.parametrize("headers,query,expected", [
    ({"Authorization": f"Bearer {TOKEN}"}, None, True),
    ({"Authorization": f"bearer {TOKEN}"}, None, True),
    ({"api-key": TOKEN}, None, True),
    ({"host": "127.0.0.1"}, {"token": TOKEN}, True),
    (None, {"api_key": TOKEN}, False),
    ({"Authorization": "Bearer wrong"}, None, False),
    (None, {"token": "wrong"}, False),
    (None, None, False),
])
def test_adapter_check_auth(module, headers, query, expected):
    assert module._check_auth(make_req(headers, query)) is expected


@pytest.fixture
def tunnel_token(monkeypatch):
    monkeypatch.setattr(oauth, "get_or_create_tunnel_token", lambda: FAKE_TOKEN)
    return FAKE_TOKEN


@pytest.mark.parametrize("mode", [oauth.AuthMode.BEARER, oauth.AuthMode.API_KEY])
@pytest.mark.parametrize("headers,query,expected", [
    ({"Authorization": f"Bearer {FAKE_TOKEN}"}, None, "bearer"),
    ({"Authorization": f"bearer {FAKE_TOKEN}"}, None, "bearer"),
    ({"api-key": FAKE_TOKEN}, None, "both"),
    ({"host": "127.0.0.1"}, {"token": FAKE_TOKEN}, "bearer"),
    ({"host": "127.0.0.1"}, {"api_key": FAKE_TOKEN}, "both"),
    ({"Authorization": "Bearer wrong"}, None, "never"),
    (None, {"api_key": "wrong"}, "never"),
    (None, None, "never"),
])
def test_auth_selector_modes(tunnel_token, mode, headers, query, expected):
    selector = oauth.AuthSelector([mode])
    ok = (mode is oauth.AuthMode.BEARER and expected in ("bearer", "both")) or \
        (mode is oauth.AuthMode.API_KEY and expected == "both")
    assert selector.check(make_req(headers, query), {}) is ok


# ── IPC server TCP fallback ──────────────────────────────────────────────────

def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FakeConductor:
    def __init__(self):
        self.calls = []

    async def dispatch(self, tool, args):
        self.calls.append(tool)
        if tool == "ctx_active":
            return {"sessions": []}
        if tool == "daemon_status":
            return {"session_count": 0}
        raise ValueError(f"unknown tool {tool!r}")


async def wait_connectable(port):
    for _ in range(50):
        try:
            _, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.close()
            return
        except OSError:
            await asyncio.sleep(0.02)
    raise AssertionError("TCP port never came up")


async def start_ipc(monkeypatch, tmp_path, tcp_port=None):
    from mnemostroma import ipc_server
    conductor = FakeConductor()
    server = ipc_server.IPCServer(conductor)
    if tcp_port is not None:
        monkeypatch.setattr(ipc_server, "TCP_PORT", tcp_port)
        monkeypatch.setattr(asyncio, "start_unix_server",
                            AsyncMock(side_effect=OSError("no unix socket")))
    else:
        monkeypatch.setattr(ipc_server, "SOCKET_PATH", tmp_path / "daemon.sock")
    task = asyncio.create_task(server.serve())
    if tcp_port is not None:
        await wait_connectable(tcp_port)
    else:
        for _ in range(50):
            if (tmp_path / "daemon.sock").exists():
                break
            await asyncio.sleep(0.02)
    return server, conductor, task


async def stop_task(task):
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


async def tcp_call(port, obj):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write((json.dumps(obj) + "\n").encode())
    await writer.drain()
    line = await asyncio.wait_for(reader.readline(), 2)
    writer.close()
    return json.loads(line.decode())


async def test_ipc_tcp_fallback_requires_auth(monkeypatch, tmp_path):
    port = free_port()
    _, conductor, task = await start_ipc(monkeypatch, tmp_path, tcp_port=port)
    try:
        reply = await tcp_call(port, {"id": 1, "tool": "ctx_active", "args": {}})
        assert reply == {"id": None, "error": "unauthorized"}
        reply = await tcp_call(port, {"id": 2, "tool": "ctx_active", "args": {}, "auth": "wrong"})
        assert reply["error"] == "unauthorized"
        assert conductor.calls == []
        reply = await tcp_call(port, {"id": 3, "tool": "ctx_active", "args": {}, "auth": TOKEN})
        assert reply["result"] == {"sessions": []}
        assert conductor.calls == ["ctx_active"]
    finally:
        await stop_task(task)


async def test_ipc_unix_socket_needs_no_auth(monkeypatch, tmp_path):
    _, conductor, task = await start_ipc(monkeypatch, tmp_path)
    try:
        reader, writer = await asyncio.open_unix_connection(str(tmp_path / "daemon.sock"))
        writer.write(b'{"id": 1, "tool": "ctx_active", "args": {}}\n')
        await writer.drain()
        reply = json.loads((await asyncio.wait_for(reader.readline(), 2)).decode())
        writer.close()
        assert reply["result"] == {"sessions": []}
        assert conductor.calls == ["ctx_active"]
    finally:
        await stop_task(task)


async def test_safe_ipc_call_end_to_end_over_tcp_fallback(monkeypatch, tmp_path):
    from mnemostroma.integration import common
    port = free_port()
    _, conductor, task = await start_ipc(monkeypatch, tmp_path, tcp_port=port)
    try:
        sock = tmp_path / "daemon.sock"
        sock.touch()  # stale socket file: connect fails, client falls back to TCP
        monkeypatch.setattr(common, "_SOCKET_PATH", sock)
        monkeypatch.setattr(common, "_IPC_TCP_PORT", port)
        result = await common.safe_ipc_call("ctx_active", {})
        assert result == {"sessions": []}
        assert conductor.calls == ["ctx_active"]
    finally:
        await stop_task(task)


async def _capturing_server(monkeypatch, tmp_path, tcp):
    from mnemostroma.integration import common
    captured = []

    async def handle(reader, writer):
        line = await reader.readline()
        msg = json.loads(line.decode())
        captured.append(msg)
        writer.write((json.dumps({"id": msg.get("id"), "result": {"pong": 1}}) + "\n").encode())
        await writer.drain()
        writer.close()

    if tcp:
        port = free_port()
        server = await asyncio.start_server(handle, "127.0.0.1", port)
        sock = tmp_path / "daemon.sock"
        sock.touch()
        monkeypatch.setattr(common, "_SOCKET_PATH", sock)
        monkeypatch.setattr(common, "_IPC_TCP_PORT", port)
    else:
        sock = tmp_path / "daemon.sock"
        server = await asyncio.start_unix_server(handle, path=str(sock))
        monkeypatch.setattr(common, "_SOCKET_PATH", sock)
    return server, captured


async def test_safe_ipc_call_sends_auth_only_over_tcp(monkeypatch, tmp_path):
    from mnemostroma.integration import common
    server, captured = await _capturing_server(monkeypatch, tmp_path, tcp=False)
    try:
        assert await common.safe_ipc_call("ctx_active", {}) == {"pong": 1}
        assert "auth" not in captured[0]
    finally:
        server.close()
        await server.wait_closed()

    server, captured = await _capturing_server(monkeypatch, tmp_path, tcp=True)
    try:
        assert await common.safe_ipc_call("ctx_active", {}) == {"pong": 1}
        assert captured[0]["auth"] == common.TOKEN
    finally:
        server.close()
        await server.wait_closed()


async def test_probe_daemon_status(monkeypatch, tmp_path):
    from mnemostroma.integration import common
    _, _, task = await start_ipc(monkeypatch, tmp_path)
    try:
        monkeypatch.setattr(common, "_SOCKET_PATH", tmp_path / "daemon.sock")
        assert await oauth._probe_daemon_status() == "ok"
    finally:
        await stop_task(task)
    monkeypatch.setattr(common, "_SOCKET_PATH", tmp_path / "missing.sock")
    assert await oauth._probe_daemon_status() == "unreachable"


# ── standalone adapter binding ───────────────────────────────────────────────

class FakeConfig:
    instances = []

    def __init__(self, app=None, **kwargs):
        self.host = kwargs.get("host")
        self.port = kwargs.get("port")
        FakeConfig.instances.append(self)


class FakeServer:
    def __init__(self, config):
        self.config = config

    async def serve(self):
        return None


@pytest.mark.parametrize("module", [mcp_http_adapter, mcp_sse_adapter])
async def test_standalone_run_binds_host(monkeypatch, module):
    FakeConfig.instances.clear()
    monkeypatch.setattr(module.uvicorn, "Config", FakeConfig)
    monkeypatch.setattr(module.uvicorn, "Server", FakeServer)
    monkeypatch.setattr(module, "quiet_uvicorn_shutdown", lambda: None)
    monkeypatch.setattr(module, "is_port_in_use", lambda *a, **k: True)

    await module.run()
    assert FakeConfig.instances[0].host == "127.0.0.1"

    FakeConfig.instances.clear()
    await module.run(host="0.0.0.0")
    assert FakeConfig.instances[0].host == "0.0.0.0"
