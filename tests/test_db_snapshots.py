# SPDX-License-Identifier: FSL-1.1-MIT
"""Hourly database sizes are written where the growth forecast reads them."""
import aiosqlite

from mnemostroma.memory import growth_forecast
from mnemostroma.storage.log_writer import LogWriter


async def test_database_sizes_are_recorded_for_the_growth_forecast(tmp_path):
    writer = LogWriter(tmp_path / "logs.db")
    await writer.start()
    await writer.snapshot_db_sizes(100.0, 5.0)
    await writer.stop()
    async with aiosqlite.connect(tmp_path / "logs.db") as db:
        rows = await (await db.execute("SELECT db_size_mb, logs_size_mb FROM db_snapshots")).fetchall()
    assert rows == [(100.0, 5.0)]
    forecast = next(c for c in vars(growth_forecast).values() if hasattr(c, "load_history"))
    assert [size for _, size in await forecast.load_history(tmp_path / "logs.db")] == [105.0]
