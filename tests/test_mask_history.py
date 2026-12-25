# SPDX-License-Identifier: FSL-1.1-MIT
"""mask_history masks stored credentials (core/redact.py shapes), atomically and backed up."""
import json
import sqlite3
from types import SimpleNamespace

import pytest

from mnemostroma.storage.content import compress_content, decompress_content
from mnemostroma.storage.sqlite import DatabaseManager, init_db
from mnemostroma.tools import mask_history as mh

SECRET = "sk-FAKESECRETKEY1234567890ABCDEF"
LABELLED = "password=FakePassw0rd99"
MASK = "[secret]"
EMB = b"\x00\x01\xfe\xffsession-embedding"
ANCHOR_EMB = b"anchor-blob-bytes"
CV_EMB = b"content-version-blob"


async def make_env(tmp_path, name="home", with_logs=True, damaged=False):
    home = tmp_path / name
    data = home / ".mnemostroma"
    data.mkdir(parents=True)
    main_db = data / "mnemostroma.db"
    db = await init_db(main_db)
    storage = SimpleNamespace(async_flush_interval_sec=0.05, batch_flush_size=100)
    dm = DatabaseManager(db, SimpleNamespace(storage=storage))
    dm.ctx = SimpleNamespace(metrics={}, log_writer=None)
    dm.path = main_db
    ex = dm.db.execute
    await ex(
        "INSERT INTO sessions (session_id, brief, content_full, embedding,"
        " embedding_model_version, tags, created_at) VALUES (?,?,?,?,?,?,?)",
        ("s1", f"zebrafish {SECRET} note", f"body ordinary {LABELLED} end",
         EMB, "m1", '["t"]', 1))
    await ex(
        "INSERT INTO sessions (session_id, brief, content_full, embedding, created_at)"
        " VALUES (?,?,?,?,?)",
        ("s2", "plain second", None, None, 2))
    await ex(
        "INSERT INTO anchors (anchor_id, session_id, anchor_type, brief, key_facts, flags,"
        " created_at, updated_at, embedding) VALUES (?,?,?,?,?, ?,?,?,?)",
        ("a1", "s1", "decision", f"anchor {SECRET}",
         json.dumps({"k": SECRET}), "{}", 1, 1, ANCHOR_EMB))
    await ex(
        "INSERT INTO precision_log (precision_id, session_id, type, value, created_at)"
        " VALUES (?,?,?,?,?)",
        ("p1", "s1", "quote", f"verbatim {SECRET}", 1))
    await ex(
        "INSERT INTO raw_observations (session_id, role, text) VALUES (?,?,?)",
        ("s1", "user", f"raw {LABELLED}"))
    await ex(
        "INSERT INTO content_blocks (content_id, session_id, content_type, status)"
        " VALUES (?,?,?,?)",
        ("c1", "s1", "text", "active"))
    cv = ("INSERT INTO content_versions (content_id, version, content_hash, content_raw,"
          " content_diff, content_tags, tags_verified, why_changed, status, embedding,"
          " embedding_model_version, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)")
    await ex(cv, ("c1", 1, "h1", compress_content(f"compressed {SECRET} tail"),
                  f"diff {SECRET}", "[]", 0, f"why {SECRET}", "active", CV_EMB, "m1", 1))
    await ex(cv, ("c1", 2, "h2", compress_content("clean compressed ordinary"),
                  "", "[]", 0, None, "active", CV_EMB, "m1", 2))
    if damaged:
        await ex(cv, ("c1", 3, "h3", b"\x28\xb5\x2f\xfdgarbage-not-lz4",
                      "", "[]", 0, None, "active", CV_EMB, "m1", 3))
    await db.commit()
    await db.close()

    logs_db = data / "logs.db"
    if with_logs:
        conn = sqlite3.connect(logs_db)
        conn.execute(
            "CREATE TABLE onnx_logs (id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL,"
            " component TEXT NOT NULL, event TEXT NOT NULL, data TEXT NOT NULL,"
            " latency_ms REAL DEFAULT 0.0, session_id TEXT, level TEXT DEFAULT 'INFO')")
        conn.execute(
            "INSERT INTO onnx_logs (ts, component, event, data, session_id) VALUES (?,?,?,?,?)",
            (1, "observer.x", "classify",
             json.dumps({"ordinary": "keepme", "api_key": SECRET}), "s1"))
        conn.execute(
            "INSERT INTO onnx_logs (ts, component, event, data, session_id) VALUES (?,?,?,?,?)",
            (2, "observer.y", "encode", '{"plain": 1}', None))
        conn.commit()
        conn.close()
    return SimpleNamespace(home=home, data=data, main=main_db, logs=logs_db)


def run_main(monkeypatch, env, *args, running=False):
    monkeypatch.setenv("HOME", str(env.home))
    monkeypatch.setattr("mnemostroma.cli.commands.get_daemon_status",
                        lambda *a, **k: {"status": "running" if running else "stopped"})
    return mh.main(list(args))


def q(path, sql, args=()):
    conn = sqlite3.connect(path)
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


def one(path, sql, args=()):
    return q(path, sql, args)[0][0]


def counts(path):
    tables = ("sessions", "anchors", "precision_log", "raw_observations",
              "content_blocks", "content_versions")
    return {t: one(path, f"SELECT count(*) FROM {t}") for t in tables}


def file_bytes(env):
    out = {}
    for p in (env.main, env.logs):
        if p.exists():
            out[p.name] = p.read_bytes()
        wal = p.with_name(p.name + "-wal")
        if wal.exists() and wal.stat().st_size:
            out[wal.name] = wal.read_bytes()
    return out


async def test_real_run_masks_all_text_preserves_rest_and_counts(tmp_path, monkeypatch, capsys):
    env = await make_env(tmp_path)
    before_counts = counts(env.main)

    assert run_main(monkeypatch, env) == 0
    out = capsys.readouterr().out
    assert SECRET not in out and "FakePassw0rd99" not in out

    row = q(env.main, "SELECT brief, content_full, embedding, session_id FROM sessions"
                      " WHERE session_id='s1'")[0]
    assert row == (f"zebrafish {MASK} note", f"body ordinary password={MASK} end", EMB, "s1")
    assert q(env.main, "SELECT brief, content_full FROM sessions WHERE session_id='s2'") == [
        ("plain second", None)]
    arow = q(env.main, "SELECT brief, key_facts, flags, embedding, session_id FROM anchors"
                       " WHERE anchor_id='a1'")[0]
    assert arow[0] == f"anchor {MASK}" and json.loads(arow[1]) == {"k": MASK}
    assert arow[2:] == ("{}", ANCHOR_EMB, "s1")
    assert one(env.main, "SELECT value FROM precision_log WHERE precision_id='p1'") == \
        f"verbatim {MASK}"
    assert one(env.main, "SELECT text FROM raw_observations WHERE session_id='s1'") == \
        f"raw password={MASK}"
    v1 = q(env.main, "SELECT content_raw, content_diff, why_changed, embedding"
                     " FROM content_versions WHERE content_id='c1' AND version=1")[0]
    assert decompress_content(v1[0]) == f"compressed {MASK} tail"
    assert v1[1] == f"diff {MASK}" and v1[2] == f"why {MASK}" and v1[3] == CV_EMB
    assert decompress_content(one(env.main, "SELECT content_raw FROM content_versions"
                                            " WHERE content_id='c1' AND version=2")) == \
        "clean compressed ordinary"
    assert counts(env.main) == before_counts


async def test_json_log_data_masked_and_still_valid(tmp_path, monkeypatch):
    env = await make_env(tmp_path)
    assert run_main(monkeypatch, env) == 0
    rows = q(env.logs, "SELECT data, session_id FROM onnx_logs ORDER BY id")
    assert json.loads(rows[0][0]) == {"ordinary": "keepme", "api_key": MASK}
    assert rows[0][1] == "s1"
    assert rows[1] == ('{"plain": 1}', None)


async def test_dry_run_changes_no_byte_creates_no_backup_works_while_running(
        tmp_path, monkeypatch, capsys):
    env = await make_env(tmp_path)
    before = file_bytes(env)

    assert run_main(monkeypatch, env, "--dry-run", running=True) == 0
    out = capsys.readouterr().out
    assert "to mask" in out and SECRET not in out and "FakePassw0rd99" not in out
    assert file_bytes(env) == before
    assert not (env.data / "backups").exists() or list((env.data / "backups").glob("*.db")) == []
    assert SECRET in one(env.main, "SELECT brief FROM sessions WHERE session_id='s1'")


async def test_real_run_refused_while_daemon_runs(tmp_path, monkeypatch, capsys):
    env = await make_env(tmp_path)
    before = file_bytes(env)

    assert run_main(monkeypatch, env, running=True) == 1
    assert SECRET not in capsys.readouterr().out
    assert file_bytes(env) == before
    assert not (env.data / "backups").exists() or list((env.data / "backups").glob("*.db")) == []
    assert SECRET in one(env.main, "SELECT brief FROM sessions WHERE session_id='s1'")


async def test_backups_first_verified_and_still_hold_old_text(tmp_path, monkeypatch):
    env = await make_env(tmp_path)
    assert run_main(monkeypatch, env) == 0

    for stem, check in (
            ("mnemostroma", "SELECT brief FROM sessions WHERE session_id='s1'"),
            ("logs", "SELECT data FROM onnx_logs WHERE id=1")):
        backups = list((env.data / "backups").glob(f"pre-mask-{stem}-*.db"))
        assert len(backups) == 1
        conn = sqlite3.connect(backups[0])
        try:
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert SECRET in conn.execute(check).fetchone()[0]
        finally:
            conn.close()
    assert SECRET not in one(env.main, "SELECT brief FROM sessions WHERE session_id='s1'")


async def test_backup_failure_stops_without_changes(tmp_path, monkeypatch):
    env = await make_env(tmp_path)
    before = file_bytes(env)
    real_backup, calls = mh.backup_database, []

    def flaky(path, label):
        calls.append(path.name)
        if len(calls) == 2:
            raise RuntimeError("backup boom")
        return real_backup(path, label)

    monkeypatch.setattr(mh, "backup_database", flaky)
    with pytest.raises(RuntimeError, match="backup boom"):
        run_main(monkeypatch, env)
    assert calls == ["mnemostroma.db", "logs.db"]
    assert file_bytes(env) == before
    assert SECRET in one(env.main, "SELECT brief FROM sessions WHERE session_id='s1'")


def word_hits(path, prefix):
    conn = sqlite3.connect(path)
    try:
        return [r[0] for r in conn.execute(
            "SELECT session_id FROM session_words WHERE session_words MATCH ?",
            (f'"{prefix}"*',))]
    finally:
        conn.close()


async def test_word_index_forgets_secret_keeps_other_words(tmp_path, monkeypatch):
    env = await make_env(tmp_path)
    assert word_hits(env.main, "fakesecretkey") == ["s1"]
    assert word_hits(env.main, "zebrafish") == ["s1"]

    assert run_main(monkeypatch, env) == 0
    assert word_hits(env.main, "fakesecretkey") == []
    assert word_hits(env.main, "zebrafish") == ["s1"]
    assert word_hits(env.main, "ordinary") == ["s1"]


async def test_raw_bytes_of_main_db_no_longer_contain_secret(tmp_path, monkeypatch):
    env = await make_env(tmp_path)
    assert SECRET.encode() in env.main.read_bytes()

    assert run_main(monkeypatch, env) == 0
    for name, data in file_bytes(env).items():
        if name.startswith("mnemostroma.db"):
            assert SECRET.encode() not in data
            assert b"FAKESECRET" not in data and b"fakesecret" not in data.lower()
            assert b"FakePassw0rd99" not in data


async def test_shrunk_secret_value_not_left_in_freed_space(tmp_path):
    env = await make_env(tmp_path)
    tail = "LEAKTAILZZ99"
    long_value = "A" * 20000 + tail
    conn = sqlite3.connect(env.main)
    conn.execute(
        "INSERT INTO precision_log (precision_id, session_id, type, value) VALUES (?,?,?,?)",
        ("pbig", "s1", "quote", f"password={long_value}"))
    conn.commit()
    conn.close()
    assert tail.encode() in b"".join(file_bytes(env).values())

    mh.mask_database(env.main, dry_run=False)
    assert tail.encode() not in b"".join(file_bytes(env).values())
    assert one(env.main, "SELECT value FROM precision_log WHERE precision_id='pbig'") == \
        f"password={MASK}"


async def test_second_run_changes_nothing(tmp_path, monkeypatch, capsys):
    env = await make_env(tmp_path)
    assert run_main(monkeypatch, env) == 0
    capsys.readouterr()
    snapshot = {t: q(env.main, f"SELECT * FROM {t}") for t in
                ("sessions", "anchors", "precision_log", "raw_observations", "content_versions")}

    assert run_main(monkeypatch, env) == 0
    assert "0 masked" in capsys.readouterr().out
    assert {t: q(env.main, f"SELECT * FROM {t}") for t in snapshot} == snapshot
    assert mh.mask_database(env.main, dry_run=False) == {}


async def test_damaged_compressed_block_reported_and_skipped(tmp_path, monkeypatch, capsys):
    env = await make_env(tmp_path, damaged=True)
    damaged_before = one(env.main, "SELECT content_raw FROM content_versions"
                                  " WHERE content_id='c1' AND version=3")

    assert run_main(monkeypatch, env) == 0
    out = capsys.readouterr().out
    assert "content_versions.content_raw" in out and "is unreadable" in out
    assert SECRET not in out
    assert one(env.main, "SELECT content_raw FROM content_versions"
                         " WHERE content_id='c1' AND version=3") == damaged_before
    assert decompress_content(one(env.main, "SELECT content_raw FROM content_versions"
                                            " WHERE content_id='c1' AND version=1")) == \
        f"compressed {MASK} tail"


async def test_exception_in_middle_leaves_database_unchanged(tmp_path):
    env = await make_env(tmp_path)
    conn = sqlite3.connect(env.main)
    conn.execute("CREATE TRIGGER fail_anchor BEFORE UPDATE ON anchors"
                 " BEGIN SELECT RAISE(ABORT, 'boom'); END")
    conn.commit()
    conn.close()

    with pytest.raises(sqlite3.Error):
        mh.mask_database(env.main, dry_run=False)
    assert SECRET in one(env.main, "SELECT brief FROM sessions WHERE session_id='s1'")
    assert SECRET in one(env.main, "SELECT brief FROM anchors WHERE anchor_id='a1'")


async def test_ids_are_not_masked(tmp_path):
    env = await make_env(tmp_path)
    conn = sqlite3.connect(env.main)
    conn.execute(
        "INSERT INTO sessions (session_id, brief, content_full, created_at) VALUES (?,?,?,?)",
        (SECRET, f"x {SECRET}", None, 9))
    conn.execute(
        "INSERT INTO anchors (anchor_id, session_id, anchor_type, brief, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?)",
        ("a9", SECRET, "decision", f"anchor {SECRET}", 9, 9))
    conn.execute(
        "INSERT INTO precision_log (precision_id, session_id, type, value) VALUES (?,?,?,?)",
        ("p9", SECRET, "quote", f"v {SECRET}"))
    conn.commit()
    conn.close()

    mh.mask_database(env.main, dry_run=False)
    assert q(env.main, "SELECT brief FROM sessions WHERE session_id=?", (SECRET,)) == [
        (f"x {MASK}",)]
    assert q(env.main, "SELECT session_id, brief FROM anchors WHERE anchor_id='a9'") == [
        (SECRET, f"anchor {MASK}")]
    assert q(env.main, "SELECT session_id, value FROM precision_log WHERE precision_id='p9'") == [
        (SECRET, f"v {MASK}")]


async def test_missing_logs_db_is_fine_and_output_has_no_secret(tmp_path, monkeypatch, capsys):
    env = await make_env(tmp_path, with_logs=False)
    assert run_main(monkeypatch, env) == 0
    out = capsys.readouterr().out
    assert SECRET not in out and "FakePassw0rd99" not in out
    assert not env.logs.exists()
    assert SECRET not in one(env.main, "SELECT brief FROM sessions WHERE session_id='s1'")


@pytest.mark.parametrize("name", ["home with spaces", "home?question", "home#hash"])
async def test_paths_with_spaces_and_uri_chars_in_home(tmp_path, monkeypatch, name):
    env = await make_env(tmp_path, name=name)
    assert run_main(monkeypatch, env) == 0
    assert one(env.main, "SELECT brief FROM sessions WHERE session_id='s1'") == \
        f"zebrafish {MASK} note"
