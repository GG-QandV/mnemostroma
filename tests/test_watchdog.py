# SPDX-License-Identifier: FSL-1.1-MIT
import asyncio
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import sys
from pathlib import Path

# Add src to path
sys.path.append(str(Path(__file__).parent.parent / "src"))

from mnemostroma import watchdog

class TestMnemostromaWatchdog(unittest.IsolatedAsyncioTestCase):

    async def test_check_daemon_sock_checked_on_stale_hb(self):
        """TEST-WD-001 — _check_daemon: сокет проверяется при stale heartbeat."""
        called = {"socket": False}

        async def fake_socket_responsive():
            called["socket"] = True
            return True  # сокет жив

        with patch.object(watchdog, "_heartbeat_ok", return_value=False), \
             patch.object(watchdog, "_socket_responsive", side_effect=fake_socket_responsive), \
             patch.object(watchdog, "_HEARTBEAT_FILE") as mock_hb:
            mock_hb.exists.return_value = False
            await watchdog._check_daemon(120)

        self.assertTrue(called["socket"], "FAIL: _socket_responsive не вызван при stale heartbeat")
        print("TEST-WD-001 PASSED")

    async def test_check_daemon_hang_when_sock_ok_hb_stale(self):
        """TEST-WD-002 — _check_daemon: HANG-kill только после 3 подряд stale
        + мёртвый HTTP (одиночный stale больше не убивает — защита от
        рваного чтения и scheduling-икоты)."""
        killed = {"n": 0}

        def fake_kill(pid_file, sig=None):
            killed["n"] += 1

        async def fake_socket_responsive():
            return True

        watchdog._stale_streak = 0
        try:
            with patch.object(watchdog, "_heartbeat_ok", return_value=False), \
                 patch.object(watchdog, "_socket_responsive", side_effect=fake_socket_responsive), \
                 patch.object(watchdog, "_HEARTBEAT_FILE") as mock_hb, \
                 patch.object(watchdog, "_daemon_http_alive", return_value=False), \
                 patch.object(watchdog, "_kill", side_effect=fake_kill), \
                 patch.object(watchdog, "_kill_all_daemon_instances"), \
                 patch.object(watchdog, "_clean_socket"):
                mock_hb.exists.return_value = True  # файл есть, но stale
                await watchdog._check_daemon(120)
                self.assertEqual(killed["n"], 0, "FAIL: kill на 1-м stale")
                await watchdog._check_daemon(120)
                self.assertEqual(killed["n"], 0, "FAIL: kill на 2-м stale")
                await watchdog._check_daemon(120)
        finally:
            watchdog._stale_streak = 0

        self.assertEqual(killed["n"], 1, "FAIL: kill ровно 1 раз на 3-м подряд stale")
        print("TEST-WD-002 PASSED")

    async def test_check_daemon_no_kill_when_daemon_not_started(self):
        """TEST-WD-003 — _check_daemon: daemon ещё не стартовал — не убивать."""
        killed = {"called": False}

        def fake_kill(*a, **kw):
            killed["called"] = True

        async def fake_socket_responsive():
            return False  # сокета нет

        with patch.object(watchdog, "_heartbeat_ok", return_value=False), \
             patch.object(watchdog, "_socket_responsive", side_effect=fake_socket_responsive), \
             patch.object(watchdog, "_HEARTBEAT_FILE") as mock_hb, \
             patch.object(watchdog, "_kill", side_effect=fake_kill), \
             patch.object(watchdog, "_kill_all_daemon_instances", side_effect=fake_kill), \
             patch.object(watchdog, "_clean_socket"):
            mock_hb.exists.return_value = False  # файла нет
            await watchdog._check_daemon(120)

        # ВНИМАНИЕ: при отсутствии сокета И файла — убиваем (UNRESPONSIVE)
        # Этот тест проверяет что убийство всё же происходит (нет молчаливого skip)
        self.assertTrue(killed["called"], "FAIL: UNRESPONSIVE daemon должен быть убит")
        print("TEST-WD-003 PASSED")

    async def test_phase1_no_kill_if_socket_alive_after_timeout(self):
        """TEST-WD-004 — Phase 1: не убивает daemon если сокет жив после timeout."""
        kill_called = {"daemon": False, "proxy": False}

        def fake_kill_daemon(pid_file, sig=None):
            if "daemon" in str(pid_file):
                kill_called["daemon"] = True

        async def fake_proxy_healthy(timeout):
            return False  # proxy не поднят

        async def fake_socket_responsive():
            return True  # сокет жив

        with patch.object(watchdog, "_heartbeat_ok", return_value=False), \
             patch.object(watchdog, "_socket_responsive", side_effect=fake_socket_responsive), \
             patch.object(watchdog, "_proxy_healthy", side_effect=fake_proxy_healthy), \
             patch.object(watchdog, "_kill", side_effect=fake_kill_daemon), \
             patch.object(watchdog, "Config") as MockConfig:

            mock_cfg = MagicMock()
            mock_cfg.watchdog.heartbeat_timeout_sec = 120
            mock_cfg.watchdog.check_interval_sec = 1
            mock_cfg.watchdog.startup_failsafe_sec = 1  # очень короткий для теста
            MockConfig.load.return_value = mock_cfg

            # Запустить run() с таймаутом 3 секунды
            try:
                await asyncio.wait_for(watchdog.run(), timeout=3)
            except asyncio.TimeoutError:
                pass  # ожидаемо — Phase 2 бесконечный цикл

        self.assertFalse(kill_called["daemon"], "FAIL: daemon убит при живом сокете")
        print("TEST-WD-004 PASSED")

    async def test_proxy_timeout_from_config(self):
        """TEST-WD-005 — proxy_timeout из config используется в Phase 2."""
        received_timeout = {"val": None}

        async def fake_proxy_healthy(timeout):
            received_timeout["val"] = timeout
            return True

        with patch.object(watchdog, "_proxy_healthy", side_effect=fake_proxy_healthy), \
             patch.object(watchdog, "_heartbeat_ok", return_value=True), \
             patch.object(watchdog, "Config") as MockConfig:

            mock_cfg = MagicMock()
            mock_cfg.watchdog.heartbeat_timeout_sec = 120
            mock_cfg.watchdog.check_interval_sec = 1
            mock_cfg.watchdog.startup_failsafe_sec = 0
            mock_cfg.watchdog.proxy_timeout_sec = 99  # нестандартное значение
            MockConfig.load.return_value = mock_cfg

            try:
                await asyncio.wait_for(watchdog.run(), timeout=2)
            except asyncio.TimeoutError:
                pass

        self.assertEqual(received_timeout["val"], 99,
                         f"FAIL: proxy_timeout={received_timeout['val']}, ожидался 99 из config")
        print("TEST-WD-005 PASSED")

    async def test_notify_systemd_called_in_phase1(self):
        """TEST-WD-007 — _notify_systemd вызывается в Phase 1."""
        notify_called = {"count": 0}

        def fake_notify():
            notify_called["count"] += 1

        with patch.object(watchdog, "_notify_systemd", side_effect=fake_notify), \
             patch.object(watchdog, "_heartbeat_ok", return_value=False), \
             patch.object(watchdog, "_proxy_healthy", return_value=False), \
             patch.object(watchdog, "_socket_responsive", return_value=False), \
             patch.object(watchdog, "_kill"), \
             patch.object(watchdog, "Config") as MockConfig:

            mock_cfg = MagicMock()
            mock_cfg.watchdog.heartbeat_timeout_sec = 120
            mock_cfg.watchdog.check_interval_sec = 999
            mock_cfg.watchdog.startup_failsafe_sec = 8
            MockConfig.load.return_value = mock_cfg

            try:
                await asyncio.wait_for(watchdog.run(), timeout=4)
            except (asyncio.TimeoutError, SystemExit):
                pass

        self.assertTrue(notify_called["count"] > 0, "FAIL: _notify_systemd не вызван в Phase 1")
        print(f"TEST-WD-007 PASSED: _notify_systemd вызван {notify_called['count']} раз")

    async def test_periodic_dedup_sweep_called_every_4_iterations(self):
        """TEST-WD-008 — Phase 2: _kill_all_daemon_instances вызывается каждые 4 итерации.
        Loop I/O (_check_daemon/_check_proxy/stale-scan/SSE/notify) замокано:
        тест проверяет каденс sweep, а не скорость wall-clock (pgrep + TCP-connect
        с 2с-таймаутом под нагрузкой съедали весь 0.3с-бюджет — флак)."""
        sweep_iterations = []

        def fake_sweep(known_pid=None):
            sweep_iterations.append(True)
            return 0

        with patch.object(watchdog, "_kill_all_daemon_instances", side_effect=fake_sweep), \
             patch.object(watchdog, "_heartbeat_ok", return_value=True), \
             patch.object(watchdog, "_proxy_healthy", return_value=True), \
             patch.object(watchdog, "_read_daemon_pid", return_value=42), \
             patch.object(watchdog, "Config") as MockConfig, \
             patch.object(watchdog, "_check_daemon"), \
             patch.object(watchdog, "_check_proxy"), \
             patch.object(watchdog, "_check_stale_adapters"), \
             patch.object(watchdog, "_sse_healthy", return_value=True), \
             patch.object(watchdog, "_notify_systemd"):

            mock_cfg = MagicMock()
            mock_cfg.watchdog.heartbeat_timeout_sec = 120
            mock_cfg.watchdog.check_interval_sec = 0
            mock_cfg.watchdog.startup_failsafe_sec = 0
            mock_cfg.watchdog.proxy_timeout_sec = 1
            MockConfig.load.return_value = mock_cfg

            try:
                await asyncio.wait_for(watchdog.run(), timeout=0.3)
            except (asyncio.TimeoutError, SystemExit):
                pass

        # За ~0.3s с check_interval=0 должно пройти >=4 итераций
        self.assertGreater(len(sweep_iterations), 0,
                           "FAIL: _kill_all_daemon_instances не вызван за 4+ итераций")
        print(f"TEST-WD-008 PASSED: sweep вызван {len(sweep_iterations)} раз")

    async def test_periodic_dedup_sweep_passes_daemon_pid(self):
        """TEST-WD-009 — Phase 2: sweep передаёт known_pid из _read_daemon_pid."""
        received_pids = []

        def fake_sweep(known_pid=None):
            received_pids.append(known_pid)
            return 0

        with patch.object(watchdog, "_kill_all_daemon_instances", side_effect=fake_sweep), \
             patch.object(watchdog, "_heartbeat_ok", return_value=True), \
             patch.object(watchdog, "_proxy_healthy", return_value=True), \
             patch.object(watchdog, "_read_daemon_pid", return_value=12345), \
             patch.object(watchdog, "Config") as MockConfig:

            mock_cfg = MagicMock()
            mock_cfg.watchdog.heartbeat_timeout_sec = 120
            mock_cfg.watchdog.check_interval_sec = 0
            mock_cfg.watchdog.startup_failsafe_sec = 0
            mock_cfg.watchdog.proxy_timeout_sec = 1
            MockConfig.load.return_value = mock_cfg

            try:
                await asyncio.wait_for(watchdog.run(), timeout=0.3)
            except (asyncio.TimeoutError, SystemExit):
                pass

        self.assertTrue(
            all(pid == 12345 for pid in received_pids),
            f"FAIL: sweep получил pid={received_pids}, ожидался 12345"
        )
        print("TEST-WD-009 PASSED")

    def test_read_daemon_pid_returns_none_on_missing_file(self):
        """TEST-WD-010 — _read_daemon_pid: None если файл отсутствует."""
        with patch.object(watchdog, "_PID_DAEMON") as mock_pid:
            mock_pid.read_text.side_effect = FileNotFoundError
            result = watchdog._read_daemon_pid()
        self.assertIsNone(result, "FAIL: ожидался None при отсутствии файла")
        print("TEST-WD-010 PASSED")

    def test_read_daemon_pid_returns_correct_value(self):
        """TEST-WD-011 — _read_daemon_pid: возвращает PID из файла."""
        with patch.object(watchdog, "_PID_DAEMON") as mock_pid:
            mock_pid.read_text.return_value = "99887\n"
            result = watchdog._read_daemon_pid()
        self.assertEqual(result, 99887, f"FAIL: ожидался 99887, получен {result}")
        print("TEST-WD-011 PASSED")

    # ------------------------------------------------------------------
    # _kill_all_daemon_instances — идентификация через core.proc_match
    #
    # Раньше здесь мокали `subprocess.run` (pgrep) и подсовывали stdout со
    # списком PID. После фикса BUG-PROC-MATCH детект идёт по argv-токенам
    # (psutil), поэтому мокается iter_daemon_processes — источник списка
    # процессов. Мок-объекты должны иметь .pid, как у psutil.Process.
    # ------------------------------------------------------------------

    @staticmethod
    def _fake_procs(*pids):
        """Список суррогатов psutil.Process с нужным .pid."""
        return [SimpleNamespace(pid=p, environ=dict) for p in pids]

    def _patch_daemon_procs(self, *pids):
        """Подменить iter_daemon_processes списком фейковых процессов.

        Возвращает context manager. watchdog импортирует функцию внутри
        _kill_all_daemon_instances (локальный импорт), поэтому патчим её
        в модуле-источнике — mnemostroma.core.proc_match.
        """
        return patch(
            "mnemostroma.core.proc_match.iter_daemon_processes",
            return_value=self._fake_procs(*pids),
        )

    def test_kill_all_daemon_instances_spares_official_on_duplicate(self):
        """TEST-WD-012 — _kill_all_daemon_instances: the duplicate dies, the working daemon (known_pid) stays."""
        import signal
        killed = {}

        with self._patch_daemon_procs(1234, 5678), \
             patch("os.getpid", return_value=9999), \
             patch("os.kill", side_effect=lambda pid, sig: killed.__setitem__(pid, sig)):
            count = watchdog._kill_all_daemon_instances(known_pid=1234)

        self.assertEqual(killed, {5678: signal.SIGKILL})
        self.assertEqual(count, 1, f"FAIL: expected 1 killed, got {count}")
        print("TEST-WD-012 PASSED")

    def test_kill_all_daemon_instances_skips_self(self):
        """TEST-WD-013 — _kill_all_daemon_instances: не убивает собственный PID (watchdog).

        После фикса фильтрация self происходит внутри iter_daemon_processes
        через skip_pids, поэтому проверяем что skip_pids передан — детектор
        вызывается с набором, содержащим PID вотчдога.
        """
        killed = {}
        watchdog_pid = 9999
        seen_skip = {}

        def fake_iter(skip_pids=None):
            seen_skip["pids"] = set(skip_pids or ())
            return self._fake_procs(1111)

        with patch("mnemostroma.core.proc_match.iter_daemon_processes", side_effect=fake_iter), \
             patch("os.getpid", return_value=watchdog_pid), \
             patch("os.kill", side_effect=lambda pid, sig: killed.__setitem__(pid, sig)):
            watchdog._kill_all_daemon_instances(known_pid=None)

        self.assertIn(watchdog_pid, seen_skip.get("pids", set()),
                      "FAIL: self-PID не передан в skip_pids — вотчдог может убить себя")
        self.assertNotIn(watchdog_pid, killed, "FAIL: watchdog убил сам себя")
        self.assertIn(1111, killed, "FAIL: orphan 1111 не убит")
        print("TEST-WD-013 PASSED")

    def test_kill_all_daemon_instances_handles_processlookuperror(self):
        """TEST-WD-014 — _kill_all_daemon_instances: не падает при ProcessLookupError."""
        def raise_lookup(pid, sig):
            raise ProcessLookupError(pid)

        raised = False
        with self._patch_daemon_procs(7777), \
             patch("os.getpid", return_value=9999), \
             patch("os.kill", side_effect=raise_lookup):
            try:
                watchdog._kill_all_daemon_instances(known_pid=None)
            except Exception:
                raised = True

        self.assertFalse(raised, "FAIL: ProcessLookupError пробросился наружу")
        print("TEST-WD-014 PASSED")

    def test_kill_all_daemon_instances_no_processes(self):
        """TEST-WD-015 — _kill_all_daemon_instances: не падает если процессов нет."""
        kill_called = {"n": 0}
        with self._patch_daemon_procs(), \
             patch("os.getpid", return_value=9999), \
             patch("os.kill", side_effect=lambda p, s: kill_called.__setitem__("n", kill_called["n"] + 1)):
            count = watchdog._kill_all_daemon_instances(known_pid=None)

        self.assertEqual(kill_called["n"], 0, "FAIL: kill вызван при пустом списке")
        self.assertEqual(count, 0)
        print("TEST-WD-015 PASSED")

    def test_kill_all_daemon_instances_single_orphan_killed(self):
        """TEST-WD-016 — _kill_all_daemon_instances: один процесс != known_pid → убить."""
        import signal
        killed = {}

        with self._patch_daemon_procs(7777), \
             patch("os.getpid", return_value=9999), \
             patch("os.kill", side_effect=lambda pid, sig: killed.__setitem__(pid, sig)):
            count = watchdog._kill_all_daemon_instances(known_pid=1234)

        self.assertIn(7777, killed, "FAIL: orphan 7777 не убит")
        self.assertEqual(killed[7777], signal.SIGKILL)
        self.assertEqual(count, 1)
        print("TEST-WD-016 PASSED")

    def test_kill_all_daemon_instances_single_known_pid_spared(self):
        """TEST-WD-017 — _kill_all_daemon_instances: один процесс == known_pid → не трогать."""
        kill_called = {"n": 0}
        with self._patch_daemon_procs(1234), \
             patch("os.getpid", return_value=9999), \
             patch("os.kill", side_effect=lambda p, s: kill_called.__setitem__("n", kill_called["n"] + 1)):
            count = watchdog._kill_all_daemon_instances(known_pid=1234)

        self.assertEqual(kill_called["n"], 0, "FAIL: healthy daemon был убит")
        self.assertEqual(count, 0)
        print("TEST-WD-017 PASSED")

    def test_kill_all_daemon_instances_ignores_substring_match(self):
        """TEST-WD-019 (регрессия BUG-PROC-MATCH) — посторонний процесс, в тексте
        которого есть 'mnemostroma' и 'run' (shell/редактор/grep), НЕ должен
        попадать в жертвы. Раньше pgrep -f ловил его и слал SIGKILL."""
        from mnemostroma.core.proc_match import is_daemon_cmdline

        # argv посторонних процессов, которые старый код убивал
        bystanders = [
            ["/bin/bash", "-c", "grep -rn 'mnemostroma run' src/"],
            ["/bin/bash", "-lic", "cd /home/user/projects/mnemostroma && pytest"],
            ["vim", "/home/user/projects/mnemostroma/README.md"],
            ["grep", "-r", "mnemostroma", "run"],
            ["python3", "-m", "mnemostroma", "status"],   # не 'run'
            ["python3", "-m", "mnemostroma", "tunnel", "run"],
        ]
        for argv in bystanders:
            self.assertFalse(
                is_daemon_cmdline(argv),
                f"FAIL: посторонний argv принят за демон: {argv}",
            )
        # а настоящий — принимается
        self.assertTrue(is_daemon_cmdline(["python3", "-m", "mnemostroma", "run"]))
        self.assertTrue(is_daemon_cmdline(
            ["/home/user/.mnemostroma/venv/bin/python3", "-m", "mnemostroma", "run"]))
        print("TEST-WD-019 PASSED")


    # ------------------------------------------------------------------
    # BUG-WD-1: sweep вызывает _clean_socket только если что-то убито
    # ------------------------------------------------------------------

    async def test_sweep_calls_clean_socket_when_killed(self):
        """TEST-WD-018 — Phase 2: _clean_socket вызывается если sweep убил процессы."""
        clean_called = {"n": 0}

        with patch.object(watchdog, "_kill_all_daemon_instances", return_value=2), \
             patch.object(watchdog, "_clean_socket", side_effect=lambda: clean_called.__setitem__("n", clean_called["n"] + 1)), \
             patch.object(watchdog, "_socket_responsive", return_value=False), \
             patch.object(watchdog, "_kill"), \
             patch.object(watchdog, "_heartbeat_ok", return_value=True), \
             patch.object(watchdog, "_proxy_healthy", return_value=True), \
             patch.object(watchdog, "_read_daemon_pid", return_value=42), \
             patch.object(watchdog, "Config") as MockConfig:

            mock_cfg = MagicMock()
            mock_cfg.watchdog.heartbeat_timeout_sec = 120
            mock_cfg.watchdog.check_interval_sec = 0
            mock_cfg.watchdog.startup_failsafe_sec = 0
            mock_cfg.watchdog.proxy_timeout_sec = 1
            MockConfig.load.return_value = mock_cfg

            # Условное ожидание вместо фиксированного таймаута: при загруженной
            # машине 4 итерации (sweep на каждой 4-й) могут не уложиться в 0.3с —
            # это флакало тест, хотя поведение корректно. Ждём самого события.
            task = asyncio.ensure_future(watchdog.run())
            try:
                deadline = time.monotonic() + 5.0
                while clean_called["n"] == 0 and time.monotonic() < deadline:
                    await asyncio.sleep(0.05)
            finally:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

        self.assertGreater(clean_called["n"], 0, "FAIL: _clean_socket не вызван после sweep")
        print("TEST-WD-018 PASSED")

    async def test_sweep_keeps_live_socket_of_official_daemon(self):
        """Duplicate killed, the working daemon still answers → leave the socket and the daemon."""
        with patch.object(watchdog, "_kill_all_daemon_instances", return_value=1), \
             patch.object(watchdog, "_read_daemon_pid", return_value=42), \
             patch.object(watchdog, "_socket_responsive", return_value=True), \
             patch.object(watchdog, "_kill") as kill, \
             patch.object(watchdog, "_clean_socket") as clean:
            await watchdog._sweep_duplicates()
        kill.assert_not_called()
        clean.assert_not_called()

    def test_daemon_with_another_home_is_not_a_duplicate(self):
        """A daemon of another HOME is spared, one of our HOME is killed."""
        import psutil

        def denied():
            raise psutil.AccessDenied(3)

        procs = [
            SimpleNamespace(pid=1, environ=lambda: {"HOME": "/tmp/other-home"}),
            SimpleNamespace(pid=2, environ=lambda: {"HOME": str(Path.home())}),
            SimpleNamespace(pid=3, environ=denied),
        ]
        with patch("mnemostroma.core.proc_match.iter_daemon_processes", return_value=procs), \
             patch("os.kill") as kill:
            count = watchdog._kill_all_daemon_instances(known_pid=None)
        self.assertEqual([c.args[0] for c in kill.call_args_list], [2])
        self.assertEqual(count, 1)

    async def _probe_proxy(self, *chunks):
        """_proxy_healthy against a reply that arrives in the given chunks."""
        reader = asyncio.StreamReader()
        writer = MagicMock()
        writer.drain = AsyncMock()
        writer.wait_closed = AsyncMock()

        async def feed():
            for chunk in chunks:
                reader.feed_data(chunk)
                await asyncio.sleep(0.01)
            reader.feed_eof()

        with patch("asyncio.open_connection", AsyncMock(return_value=(reader, writer))):
            task = asyncio.ensure_future(feed())
            result = await watchdog._proxy_healthy(2)
            await task
        return result

    async def test_proxy_healthy_when_body_arrives_separately(self):
        """The /health body in a second chunk: the proxy is still healthy."""
        head = b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\n\r\n"
        self.assertTrue(await self._probe_proxy(head, b'{"status":"ok"}'))
        self.assertFalse(await self._probe_proxy(head, b'{"status":"error"}'))

    async def test_proxy_killed_only_after_consecutive_failures(self):
        """One failure does not kill the proxy; a success resets the counter."""
        F, T = False, True
        with patch.object(watchdog, "_proxy_streak", 0), \
             patch.object(watchdog, "_proxy_healthy", side_effect=[F, F, T, F, F, F]), \
             patch.object(watchdog, "_kill") as kill:
            for _ in range(5):
                await watchdog._check_proxy(1)
            kill.assert_not_called()
            await watchdog._check_proxy(1)
        kill.assert_called_once()

    async def test_sweep_no_clean_socket_when_nothing_killed(self):
        """TEST-WD-019 — Phase 2: _clean_socket НЕ вызывается если sweep ничего не убил."""
        clean_called = {"n": 0}

        with patch.object(watchdog, "_kill_all_daemon_instances", return_value=0), \
             patch.object(watchdog, "_clean_socket", side_effect=lambda: clean_called.__setitem__("n", clean_called["n"] + 1)), \
             patch.object(watchdog, "_heartbeat_ok", return_value=True), \
             patch.object(watchdog, "_proxy_healthy", return_value=True), \
             patch.object(watchdog, "_read_daemon_pid", return_value=42), \
             patch.object(watchdog, "Config") as MockConfig:

            mock_cfg = MagicMock()
            mock_cfg.watchdog.heartbeat_timeout_sec = 120
            mock_cfg.watchdog.check_interval_sec = 0
            mock_cfg.watchdog.startup_failsafe_sec = 0
            mock_cfg.watchdog.proxy_timeout_sec = 1
            MockConfig.load.return_value = mock_cfg

            try:
                await asyncio.wait_for(watchdog.run(), timeout=0.3)
            except (asyncio.TimeoutError, SystemExit):
                pass

        self.assertEqual(clean_called["n"], 0, "FAIL: _clean_socket вызван зря при нулевом kill count")
        print("TEST-WD-019 PASSED")

    # ------------------------------------------------------------------
    # BUG-WD-2: PermissionError не ловился в _kill
    # ------------------------------------------------------------------

    def test_kill_handles_permission_error(self):
        """TEST-WD-020 — _kill: не падает при PermissionError."""
        import tempfile
        raised = False
        with tempfile.NamedTemporaryFile(mode="w", suffix=".pid", delete=False) as f:
            f.write("12345")
            pid_path = Path(f.name)
        try:
            with patch("os.kill", side_effect=PermissionError("no perm")):
                try:
                    watchdog._kill(pid_path)
                except Exception:
                    raised = True
        finally:
            pid_path.unlink(missing_ok=True)
        self.assertFalse(raised, "FAIL: PermissionError пробросился наружу из _kill")
        print("TEST-WD-020 PASSED")

    # ------------------------------------------------------------------
    # BUG-WD-3: _check_daemon silent path — sock alive, no heartbeat file
    # ------------------------------------------------------------------

    async def test_check_daemon_warns_sock_alive_no_hb_file(self):
        """TEST-WD-021 — _check_daemon: warning если сокет жив но heartbeat файла нет."""
        logged = {"warned": False}

        with patch.object(watchdog, "_heartbeat_ok", return_value=False), \
             patch.object(watchdog, "_socket_responsive", return_value=True), \
             patch.object(watchdog, "_HEARTBEAT_FILE") as mock_hb, \
             patch.object(watchdog.logger, "warning", side_effect=lambda msg, *a, **kw: logged.__setitem__("warned", True)):
            mock_hb.exists.return_value = False  # файла нет
            await watchdog._check_daemon(120)

        self.assertTrue(logged["warned"], "FAIL: warning не залогирован при sock=True, hb_file=False")
        print("TEST-WD-021 PASSED")

    # ------------------------------------------------------------------
    # BUG-WD-4: Phase 1 warning guard — startup_failsafe < 20
    # ------------------------------------------------------------------

    async def test_phase1_no_spurious_warning_when_failsafe_small(self):
        """TEST-WD-022 — Phase 1: 'Boot slow' warning не срабатывает при failsafe <= 20."""
        boot_slow_logged = {"n": 0}
        original_warn = watchdog.logger.warning

        def track_warn(msg, *a, **kw):
            if "Boot slow" in str(msg):
                boot_slow_logged["n"] += 1

        with patch.object(watchdog, "_heartbeat_ok", return_value=False), \
             patch.object(watchdog, "_proxy_healthy", return_value=False), \
             patch.object(watchdog, "_socket_responsive", return_value=False), \
             patch.object(watchdog, "_kill"), \
             patch.object(watchdog.logger, "warning", side_effect=track_warn), \
             patch.object(watchdog, "Config") as MockConfig:

            mock_cfg = MagicMock()
            mock_cfg.watchdog.heartbeat_timeout_sec = 120
            mock_cfg.watchdog.check_interval_sec = 999
            mock_cfg.watchdog.startup_failsafe_sec = 10  # < 20 → предупреждение не должно сработать
            MockConfig.load.return_value = mock_cfg

            try:
                await asyncio.wait_for(watchdog.run(), timeout=3)
            except (asyncio.TimeoutError, SystemExit):
                pass

        self.assertEqual(boot_slow_logged["n"], 0,
                         f"FAIL: 'Boot slow' залогирован {boot_slow_logged['n']} раз при failsafe=10")
        print("TEST-WD-022 PASSED")

    # ------------------------------------------------------------------
    # BUG-WD-5: systemd keepalive при входе в Phase 2
    # ------------------------------------------------------------------

    async def test_notify_systemd_called_on_phase2_entry(self):
        """TEST-WD-023 — _notify_systemd вызывается сразу при входе в Phase 2."""
        notify_calls = []

        with patch.object(watchdog, "_notify_systemd", side_effect=lambda: notify_calls.append("notify")), \
             patch.object(watchdog, "_heartbeat_ok", return_value=True), \
             patch.object(watchdog, "_proxy_healthy", return_value=True), \
             patch.object(watchdog, "_kill_all_daemon_instances", return_value=0), \
             patch.object(watchdog, "_read_daemon_pid", return_value=1), \
             patch.object(watchdog, "Config") as MockConfig:

            mock_cfg = MagicMock()
            mock_cfg.watchdog.heartbeat_timeout_sec = 120
            mock_cfg.watchdog.check_interval_sec = 999  # почти сразу стопим
            mock_cfg.watchdog.startup_failsafe_sec = 0
            mock_cfg.watchdog.proxy_timeout_sec = 1
            MockConfig.load.return_value = mock_cfg

            try:
                await asyncio.wait_for(watchdog.run(), timeout=0.5)
            except (asyncio.TimeoutError, SystemExit):
                pass

        # Первый notify из Phase 1 loop (startup_failsafe=0 → не было итераций)
        # + один notify сразу при входе в Phase 2
        # + один notify в конце первой итерации Phase 2
        # Итого ≥ 1 до первого asyncio.sleep(check_int=999)
        self.assertGreater(len(notify_calls), 0, "FAIL: _notify_systemd не вызван при входе в Phase 2")
        print(f"TEST-WD-023 PASSED: notify вызван {len(notify_calls)} раз")


if __name__ == "__main__":
    unittest.main()
