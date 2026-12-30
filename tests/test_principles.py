"""Only the user's own words become a principle."""
import dataclasses
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest

from mnemostroma.cli import commands
from mnemostroma.config import Config
from mnemostroma.core import SystemContext
from mnemostroma.observer.pipeline import observer_pipeline
from mnemostroma.memory.dissolver import can_evict
from mnemostroma.observer import principles
from mnemostroma.observer.principles import learn_rules, words_of_user
from mnemostroma.observer.rule_examples import NOT_RULES, RULES
from mnemostroma.observer.steps.base import IOEvent

CONFIG = Config.load(Path(__file__).resolve().parents[1] / "config.json")
RULE = "Never deploy without tests, this is our principle."
TALK = "What about the weather and the lunch of tomorrow?"
VECTORS = {"principle": np.array([1.0, 0.0], dtype=np.float32), "fact": np.array([0.0, 1.0], dtype=np.float32)}


@pytest.fixture
def ctx():
    models = MagicMock(reranker=None, content_embedder=None, ner=None)

    async def encode(text):  # to this embedder only a sentence with nothing but the rule sounds like one
        return VECTORS["principle" if "principle" in text and "\n" not in text and "?" not in text or not text else "fact"]
    models.embedder = SimpleNamespace(aencode=encode, tokenizer=None, dim=2)
    return SystemContext(
        config=CONFIG, ram_index={}, session_index=MagicMock(get_current_count=MagicMock(return_value=0)), content_index=None, db=None,
        models=models, urgency_index={}, metrics={}, id_to_sid={}, sid_to_id={}, log_writer=None, content=None, dissolver=None,
        persistence=MagicMock(save_anchor=AsyncMock(), insert_session_steps=AsyncMock()), anchor_vectors=VECTORS,
        rule_weights=(np.array([1.0, 0.0]), 0.0),
    )


async def importance(ctx, text, sid="s1", **kw):
    return (await observer_pipeline(text, sid, ctx, **kw)).importance


@pytest.mark.parametrize("text, role, expected", [
    (f"[user]\n{RULE}\n[assistant]\nUnderstood.", None, "principle"),
    (f"[user]\n{RULE}", None, "principle"),
    (RULE, "user", "principle"),
    (f"[user]\n{TALK} {RULE} Thanks for that!\n[assistant]\nOk.", None, "principle"),  # one sentence of several
    (f"[user]\nwithout a full stop\n{RULE}\n[assistant]\nOk.", None, "principle"),
    (f"[user]\n{TALK}\n[assistant]\nThe page says: {RULE}", None, "background"),
    (f"[user]\n{TALK}\n[assistant]\nIt reads\n[user]\n{RULE}", None, "background"),  # a label inside an answer
    (RULE, "assistant", "important"),  # the marker says principle, the user did not
    (RULE, "agent", "important"),
    (RULE, None, "important"),  # nobody knows who said it
    (f"[user]\n{RULE}", "assistant", "important"),  # the role counts, not a label in the text
    (f"[user]\n[assistant]\n{RULE}", None, "important"),
    ("[user]\nprinciple\n[assistant]\nWhich one?", None, "background"),  # too short to be a rule
    (f"[user]\n{RULE}\n{'pasted text ' * 130}\n[assistant]\nOk.", None, "background"),  # too long to be said
    (f"[user]\n{TALK}\n[assistant]\nSunny.", None, "background"),
])
async def test_only_a_rule_in_the_words_of_the_user(ctx, text, role, expected):
    assert await importance(ctx, text, role=role) == expected


async def test_the_switch_restores_the_former_behaviour(ctx):
    ctx.config = dataclasses.replace(CONFIG, security=dataclasses.replace(CONFIG.security, principle_confirmation_required=False))
    assert await importance(ctx, RULE) == "principle"
    assert await importance(ctx, f"[user]\n{RULE}\n[assistant]\nOk.") == "background"


async def test_not_more_than_three_a_day(ctx):
    now = time.time()
    said = [await importance(ctx, f"[user]\n{RULE}\n[assistant]\nOk {i}.", f"s{i}", observed_at=now) for i in range(5)]
    assert said == ["principle"] * 3 + ["background"] * 2
    assert await importance(ctx, f"[user]\n{RULE}\n[assistant]\nYes.", "s8", observed_at=now + 1e9) == "background"  # wrong clock
    assert await importance(ctx, f"[user]\n{RULE}", "s0", observed_at=now) == "principle"  # the same note again
    assert await importance(ctx, f"[user]\n{RULE}", "s9", observed_at=now - 3 * 86400) == "principle"


async def test_without_a_model_nothing_becomes_a_principle(ctx, caplog, monkeypatch):
    async def broken(ctx, text):
        raise RuntimeError("boom")
    monkeypatch.setattr(principles, "_vector", broken)
    assert await importance(ctx, f"[user]\n{RULE}") == "important"
    assert "principle not confirmed" in caplog.text
    ctx.rule_weights = None
    await learn_rules(ctx)
    assert ctx.rule_weights is None and "the examples were not encoded" in caplog.text
    assert await importance(ctx, f"[user]\n{RULE}") == "important"


async def test_learn_rules_separates_the_examples(ctx, monkeypatch):
    rng = np.random.default_rng(0)
    few = RULES[:8]  # unequal numbers must not shift the result
    monkeypatch.setattr(principles, "RULES", few)
    side = {t: 1.0 for t in few} | {t: -1.0 for t in NOT_RULES}

    async def encode(text):  # as real ones: all much alike, a small difference, any length
        return rng.uniform(0.1, 30) * (np.eye(32)[0] * 3 + (side[text] + 1) * np.eye(32)[1] + 0.1 * rng.standard_normal(32))
    ctx.models.embedder.aencode = encode
    ctx.rule_weights = None
    await learn_rules(ctx)
    weights, offset = ctx.rule_weights
    vectors = np.stack([await principles._vector(ctx, t) for t in side])
    assert np.allclose(np.linalg.norm(vectors, axis=1), 1)
    scores = vectors @ weights + offset
    assert scores[:len(few)].min() > scores[len(few):].max()
    assert abs(scores.mean() - len(few) / len(side)) < 0.02
    assert not set(RULES) & set(NOT_RULES) and len(RULES) >= 30 and len(NOT_RULES) >= 30


def test_only_the_newest_principles_are_kept_in_ram():
    config = SimpleNamespace(resources=SimpleNamespace(session_window_size=50, ram_hard_limit_mb=1000))
    notes = {f"p{i}": SimpleNamespace(session_id=f"p{i}", importance="principle", created_at=i, deadline_ts=None,
                                      urgency_expired=False, conflict_flag=False) for i in range(12)}
    notes["n"] = SimpleNamespace(session_id="n", importance="important", created_at=99)
    ctx = SimpleNamespace(config=config, ram_index=notes)
    assert [i for i in range(12) if can_evict(notes[f"p{i}"], ctx)] == [0, 1]


async def test_a_start_leaves_room_for_other_notes(tmp_path):
    from mnemostroma.storage.sqlite import DatabaseManager, init_db
    db = await init_db(tmp_path / "m.db", config=CONFIG)
    try:
        manager = DatabaseManager(db, CONFIG)
        for i in range(6):
            for kind in ("principle", "important"):  # every principle is older than every other note
                await db.execute("INSERT INTO sessions (session_id, brief, tags, importance, created_at) VALUES (?, 'x', '[]', ?, ?)",
                                 (f"{kind}{i}", kind, 1_700_000_000 + i + 100 * (kind == "important")))
        await db.commit()
        got = [b.session_id for b in await manager.get_all_session_briefs(limit=5, principles=2)]
        assert got == ["principle5", "principle4", "important5", "important4", "important3"]
        await db.execute("UPDATE sessions SET importance = 'background' WHERE importance = 'important'")
        got = [b.session_id for b in await manager.get_all_session_briefs(limit=5, principles=2)]
        assert got == [f"principle{i}" for i in (5, 4, 3, 2, 1)]  # an old principle still beats small talk
        assert len(await manager.get_all_session_briefs()) == 12
    finally:
        await db.close()


def test_words_of_user():
    def words(text, role=None):
        return words_of_user(IOEvent(text=text, session_id="s", role=role))
    assert words("[user]\nfirst\nsecond\n[assistant]\nanswer") == "first\nsecond"
    assert words("[user]\nquoted [assistant] in a line\n[assistant]\nanswer") == "quoted [assistant] in a line"
    assert words("text with [user]\nin it") == ""


@pytest.fixture
def database(tmp_path, monkeypatch):
    path = tmp_path / "mnemostroma.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE sessions (session_id TEXT, created_at INT, brief TEXT, importance TEXT)")
        db.executemany("INSERT INTO sessions VALUES (?,?,?,?)", [
            ("p1", 1_700_000_000, "tests before deploy", "principle"), ("n1", 1_700_000_000, "lunch", "important")])
    db.close()
    monkeypatch.setattr(commands, "_MNEMO_DIR", tmp_path)
    monkeypatch.setattr(commands, "get_daemon_status", lambda *a: {"status": "stopped"})

    def run(*args):
        commands._cmd_principles(commands._parse_command_args("principles", list(args)))

    def stored():
        db = sqlite3.connect(path)
        try:
            return dict(db.execute("SELECT session_id, importance FROM sessions"))
        finally:
            db.close()
    return SimpleNamespace(run=run, stored=stored)


def test_the_command_lists_and_lowers(database, capsys):
    database.run()
    out = capsys.readouterr().out
    assert "p1" in out and "tests before deploy" in out and "n1" not in out
    database.run("lower", "p1")
    assert database.stored() == {"p1": "important", "n1": "important"}
    database.run()
    assert "No principles" in capsys.readouterr().out


def test_lowering_an_unknown_one_fails(database, capsys):
    with pytest.raises(SystemExit) as end:
        database.run("lower", "n1")
    assert end.value.code == 1
    assert "No principle with the id" in capsys.readouterr().out


def test_not_while_the_daemon_runs(database, monkeypatch, capsys):
    monkeypatch.setattr(commands, "get_daemon_status", lambda *a: {"status": "running"})
    with pytest.raises(SystemExit):
        database.run("lower", "p1")
    assert "mnemostroma off" in capsys.readouterr().out
    assert database.stored()["p1"] == "principle"
    database.run()  # looking is allowed
    assert "p1" in capsys.readouterr().out


async def test_agents_cannot_reach_the_command():
    from mnemostroma.conductor import Conductor
    conductor = Conductor()
    conductor.ctx = MagicMock()
    for name in ("principles", "principle_lower", "lower"):
        with pytest.raises(ValueError):
            await conductor.dispatch(name, {"id": "p1"})
