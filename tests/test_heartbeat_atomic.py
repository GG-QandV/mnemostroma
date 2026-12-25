"""F3.2: атомарная запись heartbeat — читатель никогда не видит рваное.

Контекст: прямой write_text = truncate+write; watchdog мог поймать пустой
файл и засчитать ложный stale → SIGKILL живого демона.
"""

import threading

import pytest

from mnemostroma.conductor import _atomic_write_text


def test_write_exact_and_no_tmp_left(tmp_path):
    p = tmp_path / "daemon.heartbeat"
    _atomic_write_text(p, "12345")
    assert p.read_text(encoding="utf-8") == "12345"
    assert list(tmp_path.glob("*.tmp")) == []


def test_no_torn_reads_under_concurrent_writes(tmp_path):
    p = tmp_path / "daemon.heartbeat"
    p.write_text("0", encoding="utf-8")
    stop = threading.Event()

    def writer():
        i = 0
        while not stop.is_set():
            i += 1
            _atomic_write_text(p, str(i))

    t = threading.Thread(target=writer)
    t.start()
    try:
        bad = 0
        for _ in range(500):
            raw = p.read_text(encoding="utf-8")
            try:
                int(raw.strip())
            except ValueError:
                bad += 1
    finally:
        stop.set()
        t.join()
    assert bad == 0
    assert list(tmp_path.glob("*.tmp")) == []
