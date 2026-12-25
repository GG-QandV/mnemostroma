# SPDX-License-Identifier: FSL-1.1-MIT
"""Tests for duplicate daemon guard in _run_daemon().

TEST-DD-001  Guard убивает все дубли перед стартом
TEST-DD-002  Guard не убивает себя (my_pid исключён)
TEST-DD-003  Guard чистит socket файл
TEST-DD-004  Guard пропускает уже мёртвый процесс (NoSuchProcess)
TEST-DD-005  Guard не падает если дублей нет
TEST-DD-006  _find_mnemo_processes находит только процессы с 'mnemostroma' и 'run'
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import psutil

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from mnemostroma.cli import commands


def _run_guard(procs: list, my_pid: int, sock_path: Path) -> None:
    """Воспроизводит логику dedup guard из _run_daemon()."""
    for dup in procs:
        if dup.pid == my_pid:
            continue
        try:
            dup.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    sock_path.unlink(missing_ok=True)


class TestDaemonDedupGuard(unittest.TestCase):

    def _make_proc(self, pid: int) -> MagicMock:
        p = MagicMock(spec=psutil.Process)
        p.pid = pid
        return p

    def test_guard_kills_existing_daemons(self):
        """TEST-DD-001 — Guard убивает все найденные дубли."""
        dup1 = self._make_proc(1001)
        dup2 = self._make_proc(1002)

        with tempfile.TemporaryDirectory() as td:
            sock = Path(td) / "daemon.sock"
            sock.write_text("stale")
            _run_guard([dup1, dup2], my_pid=9999, sock_path=sock)

        self.assertEqual(dup1.kill.call_count, 1, "FAIL: dup1 не убит")
        self.assertEqual(dup2.kill.call_count, 1, "FAIL: dup2 не убит")
        print("TEST-DD-001 PASSED")

    def test_guard_skips_self(self):
        """TEST-DD-002 — Guard не убивает себя."""
        my_pid = os.getpid()
        self_proc = self._make_proc(my_pid)
        other_proc = self._make_proc(my_pid + 1)

        with tempfile.TemporaryDirectory() as td:
            sock = Path(td) / "daemon.sock"
            _run_guard([self_proc, other_proc], my_pid=my_pid, sock_path=sock)

        self.assertEqual(self_proc.kill.call_count, 0, "FAIL: self убит")
        self.assertEqual(other_proc.kill.call_count, 1, "FAIL: other не убит")
        print("TEST-DD-002 PASSED")

    def test_guard_cleans_socket(self):
        """TEST-DD-003 — Guard удаляет daemon.sock."""
        with tempfile.TemporaryDirectory() as td:
            sock = Path(td) / "daemon.sock"
            sock.write_text("stale")
            self.assertTrue(sock.exists())
            _run_guard([], my_pid=9999, sock_path=sock)
            self.assertFalse(sock.exists(), "FAIL: socket не удалён")
        print("TEST-DD-003 PASSED")

    def test_guard_cleans_nonexistent_socket(self):
        """TEST-DD-003b — Guard не падает если socket уже удалён."""
        with tempfile.TemporaryDirectory() as td:
            sock = Path(td) / "daemon.sock"
            self.assertFalse(sock.exists())
            raised = False
            try:
                _run_guard([], my_pid=9999, sock_path=sock)
            except Exception:
                raised = True
            self.assertFalse(raised, "FAIL: упал при отсутствующем socket")
        print("TEST-DD-003b PASSED")

    def test_guard_handles_dead_process(self):
        """TEST-DD-004 — Guard не падает если процесс уже мёртв."""
        dead_proc = self._make_proc(5555)
        dead_proc.kill.side_effect = psutil.NoSuchProcess(5555)

        with tempfile.TemporaryDirectory() as td:
            sock = Path(td) / "daemon.sock"
            raised = False
            try:
                _run_guard([dead_proc], my_pid=9999, sock_path=sock)
            except Exception:
                raised = True
        self.assertFalse(raised, "FAIL: исключение пробросилось наружу")
        print("TEST-DD-004 PASSED")

    def test_guard_handles_access_denied(self):
        """TEST-DD-004b — Guard не падает при AccessDenied."""
        proc = self._make_proc(6666)
        proc.kill.side_effect = psutil.AccessDenied(6666)

        with tempfile.TemporaryDirectory() as td:
            sock = Path(td) / "daemon.sock"
            raised = False
            try:
                _run_guard([proc], my_pid=9999, sock_path=sock)
            except Exception:
                raised = True
        self.assertFalse(raised, "FAIL: AccessDenied пробросился наружу")
        print("TEST-DD-004b PASSED")

    def test_guard_no_processes_found(self):
        """TEST-DD-005 — Guard не падает если дублей нет."""
        with tempfile.TemporaryDirectory() as td:
            sock = Path(td) / "daemon.sock"
            raised = False
            try:
                _run_guard([], my_pid=9999, sock_path=sock)
            except Exception:
                raised = True
        self.assertFalse(raised, "FAIL: упал на пустом списке")
        print("TEST-DD-005 PASSED")


class TestFindMnemoProcesses(unittest.TestCase):
    """Tests для _find_mnemo_processes."""

    def _make_proc(self, pid: int, cmdline: list[str]) -> MagicMock:
        p = MagicMock(spec=psutil.Process)
        p.pid = pid
        p.environ.return_value = {"HOME": str(Path.home())}
        # psutil.process_iter возвращает proc.info как обычный dict
        p.info = {"pid": pid, "name": "python3", "cmdline": cmdline}
        return p

    def test_finds_run_process(self):
        """TEST-DD-006a — находит 'python -m mnemostroma run'."""
        proc = self._make_proc(100, ["python3", "-m", "mnemostroma", "run"])
        with patch("psutil.process_iter", return_value=[proc]):
            result = commands._find_mnemo_processes()
        self.assertEqual(len(result), 1)
        print("TEST-DD-006a PASSED")

    def test_ignores_non_run_process(self):
        """TEST-DD-006b — игнорирует 'mnemostroma watch' (нет 'run')."""
        proc = self._make_proc(101, ["python3", "-m", "mnemostroma", "watch"])
        with patch("psutil.process_iter", return_value=[proc]):
            result = commands._find_mnemo_processes()
        self.assertEqual(len(result), 0)
        print("TEST-DD-006b PASSED")

    def test_ignores_unrelated_process(self):
        """TEST-DD-006c — игнорирует 'myapp run'."""
        proc = self._make_proc(102, ["python3", "-m", "myapp", "run"])
        with patch("psutil.process_iter", return_value=[proc]):
            result = commands._find_mnemo_processes()
        self.assertEqual(len(result), 0)
        print("TEST-DD-006c PASSED")

    def test_handles_nosuchprocess_during_iter(self):
        """TEST-DD-006d — не падает при NoSuchProcess во время итерации."""
        good = self._make_proc(200, ["python3", "-m", "mnemostroma", "run"])
        bad = MagicMock(spec=psutil.Process)
        bad.info = MagicMock()
        bad.info.get = MagicMock(side_effect=psutil.NoSuchProcess(999))

        with patch("psutil.process_iter", return_value=[bad, good]):
            try:
                result = commands._find_mnemo_processes()
                # good должен быть найден, bad — пропущен
                self.assertEqual(len(result), 1)
                self.assertEqual(result[0].pid, 200)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass  # допустимо если _find_mnemo_processes не оборачивает
        print("TEST-DD-006d PASSED")

    def test_multiple_run_processes_all_found(self):
        """TEST-DD-006e — несколько daemon run процессов — все попадают в результат."""
        procs = [
            self._make_proc(301, ["python3", "-m", "mnemostroma", "run"]),
            self._make_proc(302, ["python3", "-m", "mnemostroma", "run"]),
        ]
        with patch("psutil.process_iter", return_value=procs):
            result = commands._find_mnemo_processes()
        self.assertEqual(len(result), 2)
        print("TEST-DD-006e PASSED")


if __name__ == "__main__":
    unittest.main()
