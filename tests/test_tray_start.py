# SPDX-License-Identifier: FSL-1.1-MIT
"""The daemon starts the tray without waiting for systemd."""
import asyncio
import subprocess
from types import SimpleNamespace

from mnemostroma import conductor


def test_daemon_does_not_wait_for_the_tray_to_start(monkeypatch):
    calls = []
    monkeypatch.setattr(conductor.sys, "platform", "linux")
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kwargs: calls.append(cmd))
    real_sleep = asyncio.sleep
    monkeypatch.setattr(conductor.asyncio, "sleep", lambda seconds: real_sleep(0))

    async def start():
        daemon = SimpleNamespace(_loops=[])
        conductor.Conductor._start_tray_detached(daemon)
        await asyncio.gather(*daemon._loops)

    asyncio.run(start())
    assert calls == [["systemctl", "--user", "--no-block", "start", "mnemostroma-ui"]]
