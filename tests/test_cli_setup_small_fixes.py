"""Behavioural tests for the C-16/C-19/C-21/T-21 small-fix batch."""
from __future__ import annotations

import asyncio
import json
import os
import socket
import stat
import subprocess
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest


def test_watch_runs_coroutine_inside_curses_wrapper(monkeypatch):
    from mnemostroma.tools import watch

    state = {"active": False}
    seen = {}

    async def fake_curses(stdscr, db_path, interval, window_sec):
        seen["stdscr"] = stdscr
        seen["inside_wrapper"] = state["active"]

    def fake_wrapper(fn, *args):
        state["active"] = True
        try:
            return fn("SCR", *args)
        finally:
            state["active"] = False

    monkeypatch.setattr(watch, "run_watch_curses", fake_curses)
    monkeypatch.setattr(watch.curses, "wrapper", fake_wrapper)
    watch.run_watch(Path("logs.db"))
    assert seen == {"stdscr": "SCR", "inside_wrapper": True}


def _run_wrapper_with_spacy_ca(tmp_path, kind):
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    try:
        ca = tmp_path / "dir with space" / "ca.pem"
        ca.parent.mkdir(parents=True)
        ca.write_text("x")
        fakebin = tmp_path / "bin"
        fakebin.mkdir()
        binary = "opencode" if kind == "opencode" else "claude"
        fake = fakebin / binary
        fake.write_text('#!/bin/bash\nprintf "%s" "$NODE_EXTRA_CA_CERTS"\n')
        fake.chmod(0o755)
        wrapper = tmp_path / f"wrap-{kind}"
        if kind == "opencode":
            from mnemostroma.setup.opencode_wrapper import write_opencode_wrapper

            write_opencode_wrapper(wrapper, ca, port)
        else:
            from mnemostroma.setup.claude_wrapper import write_claude_wrapper

            write_claude_wrapper(wrapper, ca, port)
        env = {**os.environ, "PATH": f"{fakebin}:{os.environ['PATH']}"}
        res = subprocess.run(
            ["bash", str(wrapper)], capture_output=True, text=True, env=env, timeout=5
        )
        assert res.returncode == 0, res.stderr
        assert res.stdout.strip() == str(ca)
    finally:
        srv.close()


def test_opencode_wrapper_quotes_ca_path_with_space(tmp_path):
    _run_wrapper_with_spacy_ca(tmp_path, "opencode")


def test_claude_wrapper_quotes_ca_path_with_space(tmp_path):
    _run_wrapper_with_spacy_ca(tmp_path, "claude")


def test_install_models_checks_every_file(tmp_path, monkeypatch):
    from mnemostroma.cli import commands

    manifest = tmp_path / "models_manifest.json"
    bundle_dir = tmp_path / "models" / "b"
    bundle_dir.mkdir(parents=True)
    (bundle_dir / "f1").write_bytes(b"1")  # f2 missing: bundle is NOT installed
    manifest.write_text(json.dumps({
        "download_bundles": {
            "b": {"hf_repo": "r", "local_dir": "models/b", "files": ["f1", "f2"], "size_mb": 1}
        }
    }))
    calls = []

    def fake_download(repo_id, subfolder, filename, local_dir):
        calls.append(filename)
        (Path(local_dir) / filename).write_bytes(b"x")

    fake_hub = types.ModuleType("huggingface_hub")
    fake_hub.hf_hub_download = fake_download
    monkeypatch.setitem(sys.modules, "huggingface_hub", fake_hub)
    monkeypatch.setenv("HF_TOKEN", "x")

    commands._install_models(manifest, force=False)
    assert calls == ["f2"]
    assert (bundle_dir / "f2").exists()


def test_mitm_leaf_filename_cannot_escape_certs_dir(tmp_path):
    from mnemostroma.setup.mitm_ca import generate_mitm_ca, get_or_create_leaf_cert

    ca_cert, ca_key = generate_mitm_ca(tmp_path)
    cert_path, key_path = get_or_create_leaf_cert("../../evil.example", ca_cert, ca_key, tmp_path)
    certs_dir = (tmp_path / "mitm_certs").resolve()
    assert cert_path.resolve().parent == certs_dir
    assert key_path.resolve().parent == certs_dir
    assert "/" not in cert_path.name


def test_mitm_private_keys_created_0600_under_permissive_umask(tmp_path):
    from mnemostroma.setup.mitm_ca import generate_mitm_ca, get_or_create_leaf_cert

    old = os.umask(0o000)
    try:
        ca_cert, ca_key = generate_mitm_ca(tmp_path / "a")
        _, leaf_key = get_or_create_leaf_cert("example.com", ca_cert, ca_key, tmp_path / "a")
    finally:
        os.umask(old)
    assert stat.S_IMODE(ca_key.stat().st_mode) == 0o600
    assert stat.S_IMODE(leaf_key.stat().st_mode) == 0o600


def test_mitm_expired_cached_leaf_is_regenerated(tmp_path):
    import datetime

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    from mnemostroma.setup.mitm_ca import generate_mitm_ca, get_or_create_leaf_cert

    ca_cert_path, ca_key_path = generate_mitm_ca(tmp_path)
    cert_path, key_path = get_or_create_leaf_cert("example.com", ca_cert_path, ca_key_path, tmp_path)
    old_bytes = cert_path.read_bytes()

    ca_cert = x509.load_pem_x509_certificate(ca_cert_path.read_bytes())
    ca_key = serialization.load_pem_private_key(ca_key_path.read_bytes(), password=None)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.datetime.utcnow()
    expired = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "example.com")]))
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=2))
        .not_valid_after(now - datetime.timedelta(days=1))
        .sign(ca_key, hashes.SHA256())
    )
    cert_path.write_bytes(expired.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    ))

    get_or_create_leaf_cert("example.com", ca_cert_path, ca_key_path, tmp_path)
    assert cert_path.read_bytes() != old_bytes
    fresh = x509.load_pem_x509_certificate(cert_path.read_bytes())
    assert fresh.not_valid_after > datetime.datetime.utcnow()


def test_mitm_leaf_from_other_ca_is_regenerated(tmp_path):
    from cryptography import x509

    from mnemostroma.setup.mitm_ca import generate_mitm_ca, get_or_create_leaf_cert

    ca_cert, ca_key = generate_mitm_ca(tmp_path)
    cert_path, _ = get_or_create_leaf_cert("example.com", ca_cert, ca_key, tmp_path)
    old_leaf = cert_path.read_bytes()  # CA names are identical; keys differ
    ca_cert.unlink(); ca_key.unlink()
    ca2_cert, ca2_key = generate_mitm_ca(tmp_path)

    get_or_create_leaf_cert("example.com", ca2_cert, ca2_key, tmp_path)
    assert cert_path.read_bytes() != old_leaf
    leaf = x509.load_pem_x509_certificate(cert_path.read_bytes())
    ca2 = x509.load_pem_x509_certificate(ca2_cert.read_bytes())
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric import padding

    try:
        ca2.public_key().verify(
            leaf.signature, leaf.tbs_certificate_bytes,
            padding.PKCS1v15(), leaf.signature_hash_algorithm,
        )
    except InvalidSignature:
        pytest.fail("leaf is not signed by the current CA")


def test_inject_refuses_json_and_keeps_file(tmp_path):
    from mnemostroma.setup.inject import inject

    target = tmp_path / "config.json"
    target.write_text('{"a": 1}\n')
    with pytest.raises(ValueError, match="JSON"):
        inject(target)
    assert target.read_text() == '{"a": 1}\n'


def test_inject_keeps_first_backup(tmp_path):
    from mnemostroma.setup.inject import inject, undo

    target = tmp_path / "agent.md"
    target.write_text("v1\n")
    first = inject(target)
    assert first.backup.read_text() == "v1\n"
    undo(target)
    target.write_text("v2\n")
    second = inject(target)
    assert first.backup.read_text() == "v1\n"  # first backup untouched
    assert second.backup != first.backup
    assert second.backup.read_text() == "v2\n"


def test_service_install_keeps_bak_when_unit_differs(tmp_path, monkeypatch):
    from mnemostroma.cli import commands

    home = tmp_path / "home"
    unit_dir = home / ".config" / "systemd" / "user"
    unit_dir.mkdir(parents=True)
    dest = unit_dir / "mnemostroma-daemon.service"
    dest.write_text("OLD-CONTENT\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr("shutil.which", lambda name: "/bin/systemctl" if name == "systemctl" else None)
    monkeypatch.setattr(commands.subprocess, "run", lambda *a, **k: types.SimpleNamespace(returncode=0, stderr=""))

    commands._cmd_service_linux()
    assert dest.read_text() != "OLD-CONTENT\n"
    assert (unit_dir / "mnemostroma-daemon.service.bak").read_text() == "OLD-CONTENT\n"


def test_dead_cli_helpers_removed():
    from mnemostroma.cli import commands

    for name in ("_backup_db", "_detect_install_mode", "_patch_systemd_units", "_open_watch_terminal"):
        assert not hasattr(commands, name)


def test_tray_watch_uses_resolved_executable(monkeypatch):
    from mnemostroma.integration.tunnel import resolve as resolve_mod
    from mnemostroma.tools import tray

    monkeypatch.setattr(
        resolve_mod, "resolve_mnemostroma_executable",
        lambda: ["/fake/my python", "-m", "mnemostroma"],
    )
    captured = {}
    monkeypatch.setattr(tray.subprocess, "Popen", lambda cmd: captured.setdefault("cmd", cmd))
    app = object.__new__(tray.DaemonTrayApp)
    app._open_watch()
    joined = " ".join(captured["cmd"])
    assert "/fake/my python" in joined or "'/fake/my python'" in joined
    assert "-m mnemostroma watch" in joined
    assert captured["cmd"][-1].startswith("'/fake/my python'")


@pytest.mark.asyncio
async def test_drain_connect_headers_times_out():
    from mnemostroma.proxy.tunnel import _drain_connect_headers

    reader = MagicMock()

    async def hanging():
        await asyncio.sleep(10)

    reader.readline = hanging
    with pytest.raises((asyncio.TimeoutError, TimeoutError)):
        await _drain_connect_headers(reader, timeout=0.05)


@pytest.mark.asyncio
async def test_intercept_counts_against_max_concurrent_tunnels():
    from mnemostroma.proxy.models import (
        ClientProfile,
        MitmProxyConfig,
        ProxyCaptureMode,
    )
    from mnemostroma.proxy.tunnel import handle_connect

    reader = AsyncMock(spec=asyncio.StreamReader)
    writer = MagicMock(spec=asyncio.StreamWriter)
    writer.write = MagicMock()
    writer.drain = AsyncMock()
    writer.close = MagicMock()
    writer.wait_closed = AsyncMock()
    client = ClientProfile(
        client_id="c", match_hosts=("api.example.com",),
        capture_mode=ProxyCaptureMode.INTERCEPT, inject_hook="x.y.z", enabled=True,
    )
    cfg = MitmProxyConfig(host="127.0.0.1", port=8764, clients=(client,), max_concurrent_tunnels=0)
    with __import__("unittest.mock", fromlist=["patch"]).patch(
        "mnemostroma.proxy.tunnel.mitm_intercept", new=AsyncMock()
    ) as mitm:
        await handle_connect(reader, writer, "api.example.com", 443, cfg)
    mitm.assert_not_awaited()
    assert b"503" in b"".join(c.args[0] for c in writer.write.call_args_list)


@pytest.mark.asyncio
async def test_tls_failure_closes_upgraded_transport_from_protocol(monkeypatch):
    import ssl as ssl_mod

    from mnemostroma.integration import mnemo_mitm_proxy as proxy

    app_transport = MagicMock()
    raw_socket = object()
    raw_transport = MagicMock()
    raw_transport.get_extra_info.return_value = raw_socket

    writer = MagicMock(spec=asyncio.StreamWriter)
    writer.transport = raw_transport
    writer.write = MagicMock()
    writer.drain = AsyncMock()
    writer.close = MagicMock()
    writer.wait_closed = AsyncMock()

    reader = asyncio.StreamReader()
    reader.feed_data(b"Host: example.com\r\n\r\n")

    async def fake_start_tls(transport, protocol, ctx, server_side=False):
        protocol._transport = app_transport
        raise ssl_mod.SSLError("boom")

    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "start_tls", fake_start_tls)
    monkeypatch.setattr(
        proxy, "_build_server_ctx_for_host", AsyncMock(return_value=object())
    )
    await proxy.handle_connect_mitm(reader, writer, "example.com", 443)
    app_transport.close.assert_called()
    raw_transport.close.assert_called()


def test_connect_rejects_path_like_host():
    from mnemostroma.integration.mnemo_mitm_proxy import _parse_connect

    assert _parse_connect(b"CONNECT ../../evil:443 HTTP/1.1\r\n") is None
    assert _parse_connect(b"CONNECT api.example.com:443 HTTP/1.1\r\n") == ("api.example.com", 443)
