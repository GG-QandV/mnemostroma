"""What the daemon tells the tray about itself."""
import logging
from unittest.mock import MagicMock

import pytest

from mnemostroma.conductor import Conductor
from mnemostroma.core import recent_problems as module
from mnemostroma.core.recent_problems import RecentProblems


def test_counts_only_recent_records(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    problems = RecentProblems()
    log = logging.Logger("x")
    log.addHandler(problems)
    log.error("old")
    clock[0] += 61
    log.info("not a problem")
    log.warning("w")
    log.critical("c")
    assert problems.count() == (1, 1)


def test_install_listens_to_child_loggers_once():
    module.install()
    module.install()
    before = module.recent_problems.count()
    logging.getLogger("mnemostroma.some.part").warning("w")
    after = module.recent_problems.count()
    assert (after[0] - before[0], after[1] - before[1]) == (0, 1)


@pytest.fixture
def conductor():
    c = Conductor()
    c.ctx = MagicMock()
    return c


async def test_probes_are_not_activity(conductor, monkeypatch):
    async def active(ctx):
        return []
    monkeypatch.setattr("mnemostroma.tools.read.ctx_active", active)
    await conductor.dispatch("ctx_active", {})
    assert (await conductor.dispatch("daemon_status", {}))["idle_sec"] is None
    await conductor.dispatch("ctx_help", {})
    first = (await conductor.dispatch("daemon_status", {}))["idle_sec"]
    assert 0 <= first < 5
