# SPDX-License-Identifier: FSL-1.1-MIT
"""Re-embedding stale vectors, embed_session_text, model stamping, visible errors (F-26)."""
import asyncio
import dataclasses
import logging
import os
import re
import signal
import sqlite3
import subprocess
import sys
import time
import zlib
from types import SimpleNamespace

import aiosqlite
import numpy as np
import pytest

from mnemostroma.config import Config
from mnemostroma.core.proc_match import runs_module
from mnemostroma.memory.session_index import (
    DEFAULT_EMBEDDING_MODEL,
    embedding_model_key,
)
from mnemostroma.models.embedding_utils import (
    MAX_CHUNKS_PER_SESSION,
    chunk_content,
    embed_session_text,
)
from mnemostroma.storage.content import compress_content
from mnemostroma.storage.schemas import ALL_INDICES
from mnemostroma.storage.sqlite import DatabaseManager, init_db, migrate

NEW = "new-model-x"
OLD = "old-model-x"
DIM = 4


class FakeEmbedder:
    def __init__(self, dim=DIM, fail_on_call=None):
        self.dim = dim
        self.tokenizer = None
        self.texts = []
        self.calls = 0
        self.fail_on_call = fail_on_call

    async def aencode(self, text):
        self.calls += 1
        self.texts.append(text)
        if self.fail_on_call is not None and self.calls == self.fail_on_call:
            raise RuntimeError("embedder boom")
        rng = np.random.default_rng(zlib.crc32(text.encode()) & 0xFFFFFFFF)
        return rng.random(self.dim).astype(np.float32)


def long_text(paras=6, words=200):
    return "\n\n".join(f"paragraph {i} " + "word " * words for i in range(paras))


def vec_bytes(value=1.0, dim=DIM):
    return np.full(dim, value, dtype=np.float16).tobytes()


async def make_dm(tmp_path, key=NEW):
    db = await init_db(tmp_path / "t.db")
    config = SimpleNamespace(
        storage=SimpleNamespace(async_flush_interval_sec=0.05, batch_flush_size=100,
                                embedding_dim=DIM),
        manifest=SimpleNamespace(active_models={
            "session_embedder": SimpleNamespace(model_key=key)}),
    )
    dm = DatabaseManager(db, config)
    dm.ctx = SimpleNamespace(metrics={}, log_writer=None)
    dm.path = tmp_path / "t.db"
    return dm


async def add_session(dm, sid, created, full, brief, emb, model):
    await dm.db.execute(
        "INSERT INTO sessions (session_id, created_at, brief, content_full, embedding,"
        " embedding_model_version) VALUES (?,?,?,?,?,?)",
        (sid, created, brief, full, emb, model))
    await dm.db.commit()


async def session_row(dm, sid):
    return (await dm.db.execute_fetchall(
        "SELECT embedding, embedding_model_version, content_full, brief FROM sessions"
        " WHERE session_id = ?", (sid,)))[0]


def models(session_embedder=None, content_embedder=None):
    return SimpleNamespace(embedder=session_embedder or FakeEmbedder(),
                           content_embedder=content_embedder or FakeEmbedder())


# ── reembed() ──────────────────────────────────────────────────────────────

@pytest.fixture
async def dm(tmp_path):
    manager = await make_dm(tmp_path)
    yield manager
    await manager.db.close()


async def test_reembed_replaces_stale_vectors_from_full_else_brief(dm):
    from mnemostroma.tools.reembed import reembed

    fresh_emb = vec_bytes(3.0)
    await add_session(dm, "null", 500, "full null text", "brief null", None, OLD)
    await add_session(dm, "wrongsize", 400, "full wrong size", "brief wrong",
                      np.ones(2, dtype=np.float16).tobytes(), NEW)
    await add_session(dm, "othermodel", 300, None, "brief only text", vec_bytes(2.0), OLD)
    await add_session(dm, "fresh", 200, "fresh full text", "fresh brief", fresh_emb, NEW)
    await add_session(dm, "notext", 100, None, "", None, OLD)
    await dm.save_chunk_vectors("null", [np.full(DIM, 9.0, dtype=np.float32)], DIM, OLD)
    await dm._register_embedding_model(OLD)
    assert await dm.check_embedding_model(NEW) is True

    fake = FakeEmbedder()
    done = await reembed(dm, models(session_embedder=fake))

    assert done["without_text"] == 1
    assert done["sessions"] == 3
    for sid in ("null", "wrongsize", "othermodel"):
        emb, model, _, _ = await session_row(dm, sid)
        assert len(emb) == DIM * 2 and model == NEW
    emb, model, _, _ = await session_row(dm, "fresh")
    assert emb == fresh_emb and model == NEW
    assert "fresh full text" not in fake.texts and "fresh brief" not in fake.texts
    assert "full null text" in fake.texts and "brief null" not in fake.texts
    assert "brief only text" in fake.texts
    emb, model, _, _ = await session_row(dm, "notext")
    assert emb is None and model == OLD
    assert [r for r in await dm.get_all_chunk_vectors(DIM) if r[0] == "null"] == []
    current = await dm.db.execute_fetchall(
        "SELECT model_key FROM embedding_model_registry WHERE is_current = 1")
    assert [r[0] for r in current] == [NEW]
    assert await dm.check_embedding_model(NEW) is False


async def test_reembed_long_text_writes_chunk_vectors_replacing_old(dm):
    from mnemostroma.tools.reembed import reembed

    await add_session(dm, "long", 100, long_text(6), "long brief", None, OLD)
    await dm.save_chunk_vectors(
        "long", [np.full(DIM, 9.0, dtype=np.float32)] * 5, DIM, OLD)

    await reembed(dm, models())

    rows = [r for r in await dm.get_all_chunk_vectors(DIM) if r[0] == "long"]
    assert len(rows) > 1
    assert all(not np.allclose(vec, 9.0) for _, _, vec in rows)
    versions = await dm.db.execute_fetchall(
        "SELECT DISTINCT model_version FROM session_chunk_vectors WHERE session_id = 'long'")
    assert [r[0] for r in versions] == [NEW]


async def test_parts_for_long_notes_that_have_none(dm):
    from mnemostroma.tools.reembed import add_parts, reembed

    await add_session(dm, "long", 100, "[user]\n" + long_text(6), "b", vec_bytes(), NEW)
    await add_session(dm, "short", 100, "short note", "b", vec_bytes(), NEW)
    await add_session(dm, "one_part", 100, "word " * 250, "b", vec_bytes(), NEW)  # long enough to look, not to split
    await add_session(dm, "done", 100, long_text(6), "b", vec_bytes(), NEW)
    await dm.save_chunk_vectors("done", [np.full(DIM, 9.0, dtype=np.float32)] * 2, DIM, NEW)
    assert (await reembed(dm, models(), dry_run=True))["sessions"] == 0  # not stale: the other mode passes them by

    assert (await add_parts(dm, models(), dry_run=True))["sessions"] == 1
    assert {r[0] for r in await dm.get_all_chunk_vectors(DIM)} == {"done"}
    embedder = FakeEmbedder()
    assert (await add_parts(dm, models(embedder)))["sessions"] == 1
    assert not any("[user]" in text for text in embedder.texts)
    parts = await dm.get_all_chunk_vectors(DIM)
    assert sum(r[0] == "long" for r in parts) > 1
    assert sum(r[0] == "done" for r in parts) == 2
    assert {r[0] for r in parts} == {"long", "done"}
    assert (await session_row(dm, "long"))[0] != vec_bytes()  # the mean of the parts, as for a new note
    assert (await session_row(dm, "short"))[0] == vec_bytes()
    assert (await add_parts(dm, models(), dry_run=True))["sessions"] == 0  # a second run finds nothing


@pytest.mark.parametrize("flags, expected", [([], (False, False)), (["--parts"], (False, True)), (["--parts", "--dry-run"], (True, True))])
def test_the_flags_choose_the_work(tmp_path, monkeypatch, flags, expected):
    import mnemostroma.cli.commands as commands
    import mnemostroma.tools.reembed as tool

    (tmp_path / ".mnemostroma").mkdir()
    sqlite3.connect(tmp_path / ".mnemostroma" / "mnemostroma.db").close()
    monkeypatch.setattr(tool.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(commands, "get_daemon_status", lambda: {"status": "stopped"})
    done = {"sessions": 0, "content": 0, "without_text": 0}
    chosen = []

    async def work(name, dry_run):
        chosen.append((dry_run, name == "parts"))
        return done
    monkeypatch.setattr(tool, "add_parts", lambda dm, models, dry_run: work("parts", dry_run))
    monkeypatch.setattr(tool, "reembed", lambda dm, models, dry_run: work("all", dry_run))
    monkeypatch.setattr(tool.Config, "load", lambda path: None)
    monkeypatch.setattr(tool, "ModelRegistry", lambda **k: None)
    monkeypatch.setattr(tool, "DatabaseManager", lambda *a: None)

    async def no_db(*a, **k):
        return SimpleNamespace(close=lambda: asyncio.sleep(0))
    monkeypatch.setattr(tool, "init_db", no_db)
    assert tool.main(flags) == 0
    assert chosen == [expected]


async def test_reembed_content_versions_from_content_raw(dm):
    from mnemostroma.tools.reembed import reembed

    await dm.db.execute(
        "INSERT INTO content_blocks (content_id, session_id, content_type, status)"
        " VALUES ('c1','s','text','active'), ('c2','s','text','active')")
    await dm.db.execute(
        "INSERT INTO content_versions (content_id, version, content_hash, content_raw,"
        " embedding, embedding_model_version) VALUES ('c1',1,'h',?,?,?)",
        (compress_content("content raw stale text"), vec_bytes(2.0), OLD))
    await dm.db.execute(
        "INSERT INTO content_versions (content_id, version, content_hash, content_raw,"
        " embedding, embedding_model_version) VALUES ('c2',1,'h',?,?,?)",
        (compress_content("content raw fresh text"), vec_bytes(3.0), NEW))
    await dm.db.commit()
    content_fake = FakeEmbedder()

    done = await reembed(dm, models(content_embedder=content_fake))

    assert done["content"] == 1
    row = (await dm.db.execute_fetchall(
        "SELECT length(embedding), embedding_model_version FROM content_versions"
        " WHERE content_id = 'c1'"))[0]
    assert row == (DIM * 2, NEW)
    assert "content raw stale text" in content_fake.texts
    assert "content raw fresh text" not in content_fake.texts


async def test_reembed_dry_run_writes_nothing(dm):
    from mnemostroma.tools.reembed import reembed

    await add_session(dm, "s1", 100, "some text", "brief", None, OLD)
    await dm._register_embedding_model(OLD)
    fake = FakeEmbedder()

    done = await reembed(dm, models(session_embedder=fake), dry_run=True)

    assert done["sessions"] == 1
    assert fake.texts == []
    emb, model, _, _ = await session_row(dm, "s1")
    assert emb is None and model == OLD
    assert await dm.check_embedding_model(NEW) is True


async def test_reembed_interrupted_keeps_finished_and_second_run_completes(dm):
    from mnemostroma.tools.reembed import reembed

    for sid, created in (("a", 300), ("b", 200), ("c", 100)):
        await add_session(dm, sid, created, f"text {sid}", f"brief {sid}", None, OLD)
    await dm._register_embedding_model(OLD)

    with pytest.raises(RuntimeError, match="embedder boom"):
        await reembed(dm, models(session_embedder=FakeEmbedder(fail_on_call=2)))

    emb, model, _, _ = await session_row(dm, "a")
    assert emb is not None and model == NEW
    for sid in ("b", "c"):
        emb, model, _, _ = await session_row(dm, sid)
        assert emb is None and model == OLD
    current = await dm.db.execute_fetchall(
        "SELECT model_key FROM embedding_model_registry WHERE is_current = 1")
    assert [r[0] for r in current] == [OLD]

    done = await reembed(dm, models())
    assert done["sessions"] == 2
    for sid in ("a", "b", "c"):
        assert (await session_row(dm, sid))[1] == NEW
    assert await dm.check_embedding_model(NEW) is False


# ── reembed.main() ─────────────────────────────────────────────────────────

def _home_db(tmp_path):
    home = tmp_path / "home"
    mnemo = home / ".mnemostroma"
    mnemo.mkdir(parents=True)
    with sqlite3.connect(mnemo / "mnemostroma.db") as conn:
        conn.execute("CREATE TABLE sessions (session_id TEXT)")
        conn.execute("INSERT INTO sessions VALUES ('s1')")
        conn.commit()
    return home, mnemo


def test_reembed_main_no_database_returns_1(tmp_path, monkeypatch):
    from mnemostroma.tools import reembed as reembed_mod

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert reembed_mod.main([]) == 1


def test_reembed_main_refuses_while_daemon_runs(tmp_path, monkeypatch):
    from mnemostroma.tools import reembed as reembed_mod

    home, mnemo = _home_db(tmp_path)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr("mnemostroma.cli.commands.get_daemon_status",
                        lambda *a, **k: {"status": "running"})
    assert reembed_mod.main([]) == 1
    backups = mnemo / "backups"
    assert not backups.exists() or list(backups.glob("*.db")) == []


def test_reembed_main_makes_verified_backup_and_returns_0(tmp_path, monkeypatch):
    from mnemostroma.tools import reembed as reembed_mod

    home, mnemo = _home_db(tmp_path)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr("mnemostroma.cli.commands.get_daemon_status",
                        lambda *a, **k: {"status": "stopped"})

    async def fake_run(data_dir, dry_run, parts=False):
        return {"sessions": 0, "content": 0, "without_text": 0}

    monkeypatch.setattr(reembed_mod, "_run", fake_run)
    assert reembed_mod.main([]) == 0
    backups = list((mnemo / "backups").glob("pre-reembed-*.db"))
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT session_id FROM sessions").fetchall() == [("s1",)]


# ── embed_session_text / EmbedStep ─────────────────────────────────────────

async def test_embed_session_text_single_chunk_has_no_chunk_vectors():
    fake = FakeEmbedder()
    vec, chunks, dropped = await embed_session_text(fake, "short text")
    assert chunks == [] and dropped == 0
    assert np.allclose(vec, await fake.aencode("short text"))


async def test_embed_session_text_several_chunks_normalised_mean():
    fake = FakeEmbedder()
    text = long_text(4)
    expected_chunks = chunk_content(text, "text", tokenizer=None)
    assert len(expected_chunks) > 1
    vec, chunks, dropped = await embed_session_text(fake, text)
    assert dropped == 0 and len(chunks) == len(expected_chunks)
    expected = np.mean([await fake.aencode(c) for c in expected_chunks], axis=0)
    expected = expected / np.linalg.norm(expected)
    assert np.allclose(vec, expected)
    assert abs(np.linalg.norm(vec) - 1.0) < 1e-6


async def test_embed_session_text_reports_dropped_beyond_cap():
    fake = FakeEmbedder()
    text = long_text(100)
    total = len(chunk_content(text, "text", tokenizer=None))
    assert total > MAX_CHUNKS_PER_SESSION
    _, chunks, dropped = await embed_session_text(fake, text)
    assert len(chunks) == MAX_CHUNKS_PER_SESSION
    assert dropped == total - MAX_CHUNKS_PER_SESSION


async def test_ordinary_long_exchange_is_indexed_to_the_end():
    """Exchanges of 28-30 thousand Cyrillic characters make 35-38 parts."""
    text = long_text(40)
    total = len(chunk_content(text, "text", tokenizer=None))
    assert total >= 38
    _, chunks, dropped = await embed_session_text(FakeEmbedder(), text)
    assert (len(chunks), dropped) == (total, 0)


class _StepCtx:
    def __init__(self, embedder):
        self.models = SimpleNamespace(embedder=embedder)
        self.metrics = {}


async def test_embed_step_cap_metrics_and_chunk_metadata():
    from mnemostroma.observer.steps.base import IOEvent, PipelineContext
    from mnemostroma.observer.steps.embed_step import EmbedStep

    ctx = _StepCtx(FakeEmbedder())
    event = IOEvent(text=long_text(100), session_id="s", role="user")
    pctx = await EmbedStep().run(PipelineContext(event=event, ctx=ctx))
    assert len(pctx.metadata["chunk_vectors_f32"]) == MAX_CHUNKS_PER_SESSION
    assert ctx.metrics["chunk_cap_hits"] == 1
    assert len(pctx.embedding) == DIM * 2

    ctx2 = _StepCtx(FakeEmbedder())
    event2 = IOEvent(text="short note", session_id="s", role="user")
    pctx2 = await EmbedStep().run(PipelineContext(event=event2, ctx=ctx2))
    assert "chunk_vectors_f32" not in pctx2.metadata
    assert pctx2.embedding is not None


# ── embedding_model_key + PersistStep ──────────────────────────────────────

@pytest.mark.parametrize("config,expected", [
    (SimpleNamespace(manifest=SimpleNamespace(active_models={
        "session_embedder": SimpleNamespace(model_key="granite-x")})), "granite-x"),
    (SimpleNamespace(), DEFAULT_EMBEDDING_MODEL),
    (None, DEFAULT_EMBEDDING_MODEL),
    (SimpleNamespace(manifest=SimpleNamespace(active_models={})), DEFAULT_EMBEDDING_MODEL),
    (SimpleNamespace(manifest=SimpleNamespace(active_models={
        "session_embedder": SimpleNamespace(model_key=None)})), DEFAULT_EMBEDDING_MODEL),
    (SimpleNamespace(manifest=SimpleNamespace(active_models="nope")), DEFAULT_EMBEDDING_MODEL),
])
def test_embedding_model_key_value_and_default(config, expected):
    assert embedding_model_key(config) == expected


@pytest.fixture
async def persist_env(tmp_path, monkeypatch):
    from mnemostroma.core import SystemContext
    from mnemostroma.storage.persistence import PersistenceLayer

    config = Config.load("config.json")
    object.__setattr__(config, "manifest", SimpleNamespace(active_models={
        "session_embedder": SimpleNamespace(model_key="granite-x")}))
    object.__setattr__(config, "experience",
                       dataclasses.replace(config.experience, process_vec_enabled=False))
    object.__setattr__(config, "precision_guard",
                       dataclasses.replace(config.precision_guard, enabled=False))
    db = await init_db(tmp_path / "t.db", config=config)
    dm = DatabaseManager(db, config)
    layer = PersistenceLayer(dm)
    ctx = SystemContext(config=config, db=db, persistence=layer,
                        models=SimpleNamespace(embedder=None))
    dm.ctx = ctx
    dm.path = tmp_path / "t.db"

    import mnemostroma.observer.steps.persist_step as mod
    monkeypatch.setattr(mod, "compress_text", lambda text, ents: ("brief text", ["tagx"]))

    async def tuner(sb, _ctx):
        return sb

    monkeypatch.setattr(mod, "tuner_check", tuner)
    yield SimpleNamespace(config=config, db=db, dm=dm, layer=layer, ctx=ctx)
    await db.close()


async def run_persist(env, sid, ts=2000, **metadata):
    from mnemostroma.observer.steps.base import IOEvent, PipelineContext
    from mnemostroma.observer.steps.persist_step import PersistStep

    pctx = PipelineContext(event=IOEvent(text=f"hello from {sid}", session_id=sid), ctx=env.ctx)
    pctx.importance = "important"
    pctx.mark_result = None
    pctx.metadata["created_at"] = ts
    pctx.metadata.update(metadata)
    return await PersistStep().run(pctx)


async def test_persist_step_stamps_embedding_model_key(persist_env):
    pctx = await run_persist(persist_env, "s1")
    assert pctx.sb.embedding_model_version == "granite-x"
    await persist_env.dm.flush()
    got = await persist_env.dm.get_session_by_id("s1")
    assert got.embedding_model_version == "granite-x"


async def test_persist_step_short_after_long_deletes_chunk_vectors_on_disk(persist_env):
    from mnemostroma.memory.session_index import SessionBrief

    prev = SessionBrief(session_id="s1", brief="old long", tags=["t"],
                        importance="important", score=0.0, resolution=1.0,
                        created_at=1000,
                        chunk_vectors=[np.full(DIM, 1.0, dtype=np.float32)] * 3)
    persist_env.ctx.ram_index["s1"] = prev
    await persist_env.dm.save_chunk_vectors("s1", prev.chunk_vectors, DIM)
    assert len(await persist_env.dm.get_all_chunk_vectors(DIM)) == 3

    await run_persist(persist_env, "s1")

    assert await persist_env.dm.get_all_chunk_vectors(DIM) == []


# ── storage migrate / init_db on old schema ────────────────────────────────

async def test_migrate_existing_column_is_silent(caplog):
    db = await aiosqlite.connect(":memory:")
    await db.execute("CREATE TABLE t (x INTEGER)")
    await db.commit()
    try:
        with caplog.at_level(logging.ERROR, logger="mnemostroma.storage"):
            await migrate(db, "ALTER TABLE t ADD COLUMN x INTEGER")
        assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []
    finally:
        await db.close()


async def test_migrate_other_error_logged_and_not_raised(caplog):
    db = await aiosqlite.connect(":memory:")
    try:
        with caplog.at_level(logging.ERROR, logger="mnemostroma.storage"):
            await migrate(db, "ALTER TABLE missing_table ADD COLUMN y INTEGER")
        assert any("Schema migration failed" in r.message for r in caplog.records)
    finally:
        await db.close()


async def test_init_db_on_old_schema_adds_all_session_columns(tmp_path):
    path = tmp_path / "old.db"
    async with aiosqlite.connect(path) as db:
        await db.execute(
            "CREATE TABLE sessions (session_id TEXT PRIMARY KEY, brief TEXT,"
            " created_at INTEGER, embedding BLOB, embedding_model_version TEXT,"
            " content_full TEXT)")
        await db.execute(
            "INSERT INTO sessions (session_id, brief, created_at) VALUES ('s1','b',1)")
        await db.commit()
    db = await init_db(path)
    try:
        cols = {r[1] for r in await db.execute_fetchall("PRAGMA table_info(sessions)")}
        assert {"resolution", "intensity", "session_type", "event_role",
                "project_id"} <= cols
        rows = await db.execute_fetchall("SELECT session_id FROM sessions")
        assert rows == [("s1",)]
    finally:
        await db.close()


async def test_init_db_creates_every_index(tmp_path):
    db = await init_db(tmp_path / "new.db")
    try:
        names = {r[0] for r in await db.execute_fetchall(
            "SELECT name FROM sqlite_master WHERE type = 'index'")}
        wanted = {re.search(r"EXISTS (\w+)", sql).group(1) for sql in ALL_INDICES}
        assert wanted <= names
    finally:
        await db.close()


# ── runs_module + watchdog stale adapters ──────────────────────────────────

MOD = "mnemostroma.integration.mcp_stdio_adapter"

@pytest.mark.parametrize("argv", [
    ["python3", "-m", MOD],
    ["/usr/bin/python3.12", "-m", MOD],
    ["python", "-u", "-m", MOD, "extra"],
    ["python3", "/srv/app/src/mnemostroma/integration/mcp_stdio_adapter.py"],
    ["python3", "-u", "/srv/app/src/mnemostroma/integration/mcp_stdio_adapter.py", "x"],
])
def test_runs_module_matches(argv):
    assert runs_module(argv, MOD) is True


@pytest.mark.parametrize("argv", [
    [],
    None,
    ["python3"],
    ["vim", "/srv/mnemostroma/integration/mcp_stdio_adapter.py"],
    ["grep", "-r", "mcp_stdio_adapter", "."],
    ["codex", "please inspect mnemostroma.integration.mcp_stdio_adapter"],
    ["/bin/bash", "-c", "python3 -m mnemostroma.integration.mcp_stdio_adapter"],
    ["python3", "-m", "mnemostroma.integration.mcp_stdio_adapter_extra"],
    ["python3", "/srv/mnemostroma/integration/mcp_stdio_adapter_extra.py"],
    ["python3", "/srv/other/mcp_stdio_adapter.py"],
    ["python3", "/srv/mnemostroma/integration/sub/mcp_stdio_adapter.py"],
    ["python3", "-m", "mnemostroma.integration.other"],
    ["python3", "-c", "import mnemostroma.integration.mcp_stdio_adapter"],
    ["python3", MOD],
])
def test_runs_module_rejects_bystanders(argv):
    assert runs_module(argv, MOD) is False


def _spawn_stopped_adapter(tmp_path):
    pkg = tmp_path / "src" / "mnemostroma" / "integration"
    pkg.mkdir(parents=True)
    script = pkg / "mcp_stdio_adapter.py"
    script.write_text("import time\ntime.sleep(30)\n")
    return subprocess.Popen([sys.executable, str(script)])


def _cleanup(proc):
    if proc.poll() is None:
        try:
            os.kill(proc.pid, signal.SIGCONT)
        except OSError:
            pass
        proc.kill()
        proc.wait(timeout=2)


def test_watchdog_kills_only_stopped_real_adapter_after_threshold(tmp_path):
    from mnemostroma import watchdog

    adapter = _spawn_stopped_adapter(tmp_path)
    bystander = subprocess.Popen([
        sys.executable, "-c",
        "import time; time.sleep(30)  # mentions mcp_stdio_adapter",
        "mcp_stdio_adapter"])
    saved_seen = dict(watchdog._stopped_adapters_seen_at)
    watchdog._stopped_adapters_seen_at.clear()
    try:
        os.kill(adapter.pid, signal.SIGSTOP)
        os.kill(bystander.pid, signal.SIGSTOP)
        time.sleep(0.05)
        watchdog._check_stale_adapters(60)
        assert adapter.poll() is None
        for pid in list(watchdog._stopped_adapters_seen_at):
            watchdog._stopped_adapters_seen_at[pid] = time.monotonic() - 61
        watchdog._check_stale_adapters(60)
        adapter.wait(timeout=2)
        assert adapter.returncode is not None
        assert bystander.poll() is None
    finally:
        watchdog._stopped_adapters_seen_at.clear()
        watchdog._stopped_adapters_seen_at.update(saved_seen)
        _cleanup(adapter)
        _cleanup(bystander)


# ── F-26: visible failures ─────────────────────────────────────────────────

class _FakeResp:
    def __init__(self, payload, content=b'{"unexpected": 1}', status=200):
        self._payload = payload
        self.content = content
        self.status_code = status
        self.headers = {"content-type": "application/json", "x-test": "y"}

    def json(self):
        return self._payload


async def test_http_proxy_unexpected_reply_format_warns_and_returns_unchanged(caplog):
    from mnemostroma.integration.http_proxy import _handle_simple

    class Client:
        async def post(self, path, json=None, headers=None):
            return _FakeResp({"unexpected": 1}, content=b'{"unexpected": 1}')

    with caplog.at_level(logging.WARNING, logger="mnemostroma.http_proxy"):
        resp = await _handle_simple(Client(), "/p", {}, {}, "sid", {}, "gemini")
    assert resp.status_code == 200
    assert resp.body == b'{"unexpected": 1}'
    assert any("Reply not remembered: unexpected gemini format" in r.message
               for r in caplog.records)


async def test_heartbeat_write_failure_is_logged(monkeypatch, caplog):
    from mnemostroma import conductor

    def failing_write(path, text):
        raise OSError("disk gone")

    monkeypatch.setattr(conductor, "_atomic_write_text", failing_write)
    monkeypatch.setattr(conductor, "_HEARTBEAT_INTERVAL", 0.01)
    obj = conductor.Conductor.__new__(conductor.Conductor)
    obj._stopping = False
    with caplog.at_level(logging.WARNING, logger="mnemostroma.conductor"):
        obj._start_heartbeat_thread()
        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline and not any(
                "Heartbeat not written" in r.message for r in caplog.records):
            await asyncio.sleep(0.01)
        obj._stopping = True
    assert any("Heartbeat not written" in r.message for r in caplog.records)


async def test_daemon_ready_write_failure_is_logged(monkeypatch, tmp_path, caplog):
    from mnemostroma import ipc_server

    monkeypatch.setattr(ipc_server, "SOCKET_PATH", tmp_path / "daemon.sock")
    monkeypatch.setattr(ipc_server, "_READY_FILE", tmp_path / "missing-dir" / "daemon.ready")
    server = ipc_server.IPCServer(conductor=None)
    with caplog.at_level(logging.WARNING, logger="mnemostroma.ipc"):
        task = asyncio.create_task(server.serve())
        try:
            deadline = time.monotonic() + 0.5
            while time.monotonic() < deadline and not any(
                    "daemon.ready not written" in r.message for r in caplog.records):
                await asyncio.sleep(0.01)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    assert any("daemon.ready not written" in r.message for r in caplog.records)


async def test_db_size_snapshot_failure_is_logged(monkeypatch, caplog):
    from mnemostroma.memory.consolidation import ConsolidationWorker

    calls = []

    async def snapshot(_a, _b):
        raise RuntimeError("stat boom")

    ctx = SimpleNamespace(
        config=SimpleNamespace(dissolver=SimpleNamespace(
            consolidation_interval_sec=0)),
        log_writer=SimpleNamespace(snapshot_db_sizes=snapshot))

    async def fake_consolidate(self):
        calls.append(1)

    monkeypatch.setattr(ConsolidationWorker, "consolidate", fake_consolidate)
    worker = ConsolidationWorker(ctx)
    worker._running = True
    worker._snapshot_tick = 11
    with caplog.at_level(logging.WARNING, logger="mnemostroma.consolidation"):
        task = asyncio.create_task(worker._run())
        try:
            deadline = time.monotonic() + 0.5
            while time.monotonic() < deadline and not any(
                    "DB size snapshot failed" in r.message for r in caplog.records):
                await asyncio.sleep(0.01)
        finally:
            worker._running = False
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    assert any("DB size snapshot failed" in r.message for r in caplog.records)
    assert calls


async def test_duplicate_column_outbox_migrations_stay_silent(tmp_path, caplog):
    from mnemostroma.gateway.outbox import ensure_gateway_schema
    from mnemostroma.storage.persistence import PersistenceLayer

    db = await init_db(tmp_path / "t.db")
    manager = DatabaseManager(
        db, SimpleNamespace(storage=SimpleNamespace(
            async_flush_interval_sec=0.05, batch_flush_size=100)))
    try:
        with caplog.at_level(logging.ERROR):
            await PersistenceLayer(manager)._ensure_outbox()
            await ensure_gateway_schema(db)
        messages = [r.message for r in caplog.records if r.levelno >= logging.ERROR]
        assert not any("Outbox migration failed" in m for m in messages)
        assert not any("Gateway audit migration failed" in m for m in messages)
    finally:
        await db.close()
