# SPDX-License-Identifier: FSL-1.1-MIT
"""Single-instance lock and daemon lifecycle (on/off/cleanup/systemd)."""
import os
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from mnemostroma.cli import commands
from mnemostroma.core.instance_lock import InstanceLock

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"


def wait_dead(proc, timeout=2.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if proc.poll() is not None:
            return
        time.sleep(0.02)
    raise AssertionError(f"child {proc.pid} still alive")


def wait_for(pred, timeout=2.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


FAKE_MAIN = '''
import os, signal, time
from pathlib import Path
if os.environ.get("FAKE_SIGTERM") == "ignore":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
home = Path(os.environ["HOME"])
mnemo = home / ".mnemostroma"
if os.environ.get("FAKE_LOCK") == "1":
    import fcntl
    fd = os.open(str(mnemo / "daemon.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    os.ftruncate(fd, 0); os.lseek(fd, 0, 0); os.write(fd, str(os.getpid()).encode())
if os.environ.get("FAKE_READY") == "1":
    mnemo.mkdir(parents=True, exist_ok=True)
    (mnemo / "daemon.ready").write_text("1")
    (mnemo / "daemon.pid").write_text(str(os.getpid()))
print("ready", flush=True)
while True:
    time.sleep(0.05)
'''


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    home = tmp_path / "home"
    mnemo = home / ".mnemostroma"
    mnemo.mkdir(parents=True)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MNEMO_DIR", str(mnemo))
    monkeypatch.setenv("PYTHONPATH", str(SRC))
    lock = InstanceLock(mnemo / "daemon.lock")
    monkeypatch.setattr(commands, "_MNEMO_DIR", mnemo)
    monkeypatch.setattr(commands, "_PID_FILE", mnemo / "daemon.pid")
    monkeypatch.setattr(commands, "_READY_FILE", mnemo / "daemon.ready")
    monkeypatch.setattr(commands, "_CONFIG_PATH", mnemo / "config.json")
    monkeypatch.setattr(commands, "_DAEMON_LOCK", lock)
    procs = []
    fake_pkg = tmp_path / "fakepkg"

    def env(**extra):
        e = {**os.environ, "HOME": str(home), "PYTHONPATH": str(SRC)}
        e.update(extra)
        return e

    def spawn_code(code, **env_extra):
        p = subprocess.Popen([sys.executable, "-c", code], env=env(**env_extra),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        procs.append(p)
        return p

    def spawn_fake(**env_extra):
        pkg = fake_pkg / "mnemostroma"
        if not pkg.exists():
            pkg.mkdir(parents=True)
            (pkg / "__init__.py").write_text("")
            (pkg / "__main__.py").write_text(FAKE_MAIN)
        p = subprocess.Popen([sys.executable, "-m", "mnemostroma", "run"],
                             env=env(PYTHONPATH=str(fake_pkg), **env_extra),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        procs.append(p)
        assert p.stdout.readline().strip() == "ready"
        return p

    def lock_owner():
        code = ("import os,time\nfrom mnemostroma.core.instance_lock import InstanceLock\n"
                "lk=InstanceLock(__import__('pathlib').Path(os.environ['LOCK_PATH'])); assert lk.acquire()\n"
                "print('ready', flush=True)\nwhile True: time.sleep(0.05)\n")
        p = spawn_code(code, LOCK_PATH=str(mnemo / "daemon.lock"))
        line = p.stdout.readline().strip()
        assert line == "ready", f"lock owner rc={p.poll()} err={p.stderr.read() if p.poll() is not None else ''}"
        return p

    ns = SimpleNamespace(home=home, mnemo=mnemo, bindir=bindir, lock_path=mnemo / "daemon.lock",
                         env=env, spawn_code=spawn_code, spawn_fake=spawn_fake,
                         lock_owner=lock_owner, procs=procs, fake_pkg=fake_pkg)
    yield ns
    lock.release()
    for p in procs:
        if hasattr(p, "poll") and p.poll() is None:
            try:
                p.kill()
            except Exception:
                pass
    for p in procs:
        try:
            p.wait(timeout=2)
        except Exception:
            pass


def try_acquire(path):
    r = subprocess.run([sys.executable, "-c",
                        "import os;from mnemostroma.core.instance_lock import InstanceLock;"
                        "lk=InstanceLock(__import__('pathlib').Path(os.environ['LOCK_PATH']));print(lk.acquire());lk.release()"],
                       env={**os.environ, "LOCK_PATH": str(path)}, capture_output=True, text=True, timeout=10)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def test_lock_second_process_blocked_and_holder_pid(ctx):
    owner = ctx.lock_owner()
    assert commands._DAEMON_LOCK.holder() == owner.pid
    assert try_acquire(ctx.lock_path) == "False"
    assert owner.poll() is None


def test_lock_holder_none_missing_and_free(ctx):
    assert InstanceLock(ctx.lock_path).holder() is None
    assert commands._DAEMON_LOCK.acquire() is True
    assert commands._DAEMON_LOCK.holder() == os.getpid()
    commands._DAEMON_LOCK.release()
    assert InstanceLock(ctx.lock_path).holder() is None


def test_lock_file_mode_and_double_acquire(ctx):
    lk = InstanceLock(ctx.lock_path)
    assert lk.acquire() is True
    assert lk.acquire() is True
    assert stat.S_IMODE(ctx.lock_path.stat().st_mode) == 0o600
    lk.release()
    assert lk.acquire() is True
    lk.release()


def test_lock_released_on_release_and_on_sigkill(ctx):
    lk = InstanceLock(ctx.lock_path)
    assert lk.acquire()
    lk.release()
    assert try_acquire(ctx.lock_path) == "True"
    owner = ctx.lock_owner()
    owner.send_signal(signal.SIGKILL)
    wait_dead(owner)
    assert InstanceLock(ctx.lock_path).holder() is None
    assert try_acquire(ctx.lock_path) == "True"


def test_lock_child_of_owner_does_not_keep_lock(ctx):
    code = ("import os,subprocess,sys,time\nfrom mnemostroma.core.instance_lock import InstanceLock\n"
            "lk=InstanceLock(__import__('pathlib').Path(os.environ['LOCK_PATH'])); assert lk.acquire()\n"
            "child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)'])\n"
            "print(child.pid, flush=True)\nwhile True: time.sleep(0.05)\n")
    owner = ctx.spawn_code(code, LOCK_PATH=str(ctx.lock_path))
    child_pid = int(owner.stdout.readline().strip())
    child = psutil.Process(child_pid)
    try:
        owner.send_signal(signal.SIGKILL)
        wait_dead(owner)
        assert InstanceLock(ctx.lock_path).holder() is None
        assert try_acquire(ctx.lock_path) == "True"
        assert child.is_running()
    finally:
        child.kill()
        child.wait(timeout=2)


def test_wait_free_returns_none(ctx):
    try:
        assert commands._wait_for_other_daemon(timeout=0.2) is None
    finally:
        commands._DAEMON_LOCK.release()


def test_wait_blocked_returns_pid_kills_nobody(ctx):
    owner = ctx.lock_owner()
    assert commands._wait_for_other_daemon(timeout=0.6) == owner.pid
    assert owner.poll() is None


def test_wait_succeeds_when_holder_exits(ctx):
    code = ("import os,time\nfrom mnemostroma.core.instance_lock import InstanceLock\n"
            "lk=InstanceLock(__import__('pathlib').Path(os.environ['LOCK_PATH'])); assert lk.acquire()\n"
            "print('ready', flush=True); time.sleep(0.3)\n")
    holder = ctx.spawn_code(code, LOCK_PATH=str(ctx.lock_path))
    assert holder.stdout.readline().strip() == "ready"
    try:
        assert commands._wait_for_other_daemon(timeout=2.0) is None
    finally:
        commands._DAEMON_LOCK.release()


def test_wait_sees_daemon_without_lock(ctx, monkeypatch):
    fake = ctx.spawn_fake()
    monkeypatch.setattr(commands, "_find_mnemo_processes",
                        lambda pattern="mnemostroma": [psutil.Process(fake.pid)])
    try:
        assert commands._wait_for_other_daemon(timeout=0.3) == fake.pid
        assert fake.poll() is None
    finally:
        commands._DAEMON_LOCK.release()


DISPATCH_SCRIPT = '''
import os, sys
from pathlib import Path
from types import SimpleNamespace
import mnemostroma.cli.commands as c
from mnemostroma.core.instance_lock import InstanceLock
mnemo = Path(sys.argv[1]); mode = sys.argv[2]; cwdfile = Path(sys.argv[3])
c._MNEMO_DIR = mnemo; c._PID_FILE = mnemo/"daemon.pid"; c._READY_FILE = mnemo/"daemon.ready"
c._CONFIG_PATH = mnemo/"config.json"; c._DAEMON_LOCK = InstanceLock(mnemo/"daemon.lock")
orig = c._wait_for_other_daemon
c._wait_for_other_daemon = lambda timeout=20.0: orig(float(os.environ.get("WAIT_TIMEOUT", "0.6")))
c._check_environment_ready = lambda *a: None
c._ensure_manifest = lambda: mnemo/"models_manifest.json"
async def fake():
    cwdfile.write_text(os.getcwd())
    if mode == "raise": raise RuntimeError("boom")
    if mode == "kbd": raise KeyboardInterrupt
c._run_daemon = fake
c.dispatch(SimpleNamespace(command="run", args=[]))
'''


def run_dispatch(ctx, tmp_path, mode):
    script = tmp_path / "dispatch_child.py"
    script.write_text(DISPATCH_SCRIPT)
    cwdfile = tmp_path / "cwd.txt"
    other = tmp_path / "elsewhere"; other.mkdir(exist_ok=True)
    return subprocess.run([sys.executable, str(script), str(ctx.mnemo), mode, str(cwdfile)],
                          cwd=str(other), env=ctx.env(WAIT_TIMEOUT="0.6"),
                          capture_output=True, text=True, timeout=15), cwdfile


def test_dispatch_run_chdirs_and_exits_zero(ctx, tmp_path):
    r, cwdfile = run_dispatch(ctx, tmp_path, "ok")
    assert r.returncode == 0, r.stderr
    assert Path(cwdfile.read_text().strip()) == ctx.mnemo.resolve()


def test_dispatch_run_raising_daemon_exits_one(ctx, tmp_path):
    r, _ = run_dispatch(ctx, tmp_path, "raise")
    assert r.returncode == 1


def test_dispatch_run_blocked_exits_one_with_message(ctx, tmp_path):
    owner = ctx.lock_owner()
    r, _ = run_dispatch(ctx, tmp_path, "ok")
    assert r.returncode == 1
    assert "Another daemon is running" in r.stderr
    assert str(owner.pid) in r.stderr
    assert owner.poll() is None


def test_dispatch_run_keyboard_interrupt_exits_zero(ctx, tmp_path):
    r, _ = run_dispatch(ctx, tmp_path, "kbd")
    assert r.returncode == 0


def test_foreign_pid_status_stopped_and_off_signals_nobody(ctx):
    foreign = ctx.spawn_code("import time;time.sleep(60)")
    (ctx.mnemo / "daemon.pid").write_text(str(foreign.pid))
    assert commands.get_daemon_status(ctx.mnemo / "daemon.pid") == {"status": "stopped", "pid": None}
    assert commands._read_pid(ctx.mnemo / "daemon.pid") is None
    commands._cmd_off()
    assert foreign.poll() is None


def test_missing_pid_file_live_daemon_found_by_status_and_off(ctx):
    fake = ctx.spawn_fake()
    assert not (ctx.mnemo / "daemon.pid").exists()
    assert commands.get_daemon_status(ctx.mnemo / "daemon.pid") == {"status": "running", "pid": fake.pid}
    assert (ctx.mnemo / "daemon.pid").read_text().strip() == str(fake.pid)
    commands._cmd_off()
    wait_dead(fake)


def test_stop_processes_term_then_kill_only_ignorer(ctx):
    polite = ctx.spawn_fake()
    assert commands._stop_processes([psutil.Process(polite.pid)], grace=0.5) == []
    wait_dead(polite)
    ignorer = ctx.spawn_fake(FAKE_SIGTERM="ignore")
    stuck = commands._stop_processes([psutil.Process(ignorer.pid)], grace=0.3)
    assert [p.pid for p in stuck] == [ignorer.pid]
    wait_dead(ignorer)


def _short_stop(monkeypatch):
    real = commands._stop_processes
    monkeypatch.setattr(commands, "_stop_processes", lambda procs, grace=30: real(procs, grace=0.3))


def test_cleanup_keeps_lock_holder_kills_duplicate(ctx, monkeypatch):
    holder = ctx.spawn_fake(FAKE_LOCK="1")
    dup = ctx.spawn_fake(FAKE_SIGTERM="ignore")
    _short_stop(monkeypatch)
    monkeypatch.setattr(commands, "_find_mnemo_processes",
                        lambda pattern="mnemostroma": [psutil.Process(holder.pid), psutil.Process(dup.pid)])
    assert commands._cmd_cleanup(["--silent"]) is True
    wait_dead(dup)
    assert holder.poll() is None


def test_on_keeps_lock_holder_without_socket(ctx, monkeypatch, capsys):
    monkeypatch.setattr(commands, "_SETTLE_SEC", 0.5)  # this fake never becomes ready
    holder = ctx.spawn_fake(FAKE_LOCK="1")
    (ctx.mnemo / "daemon.pid").write_text(str(holder.pid))
    assert not (ctx.mnemo / "daemon.sock").exists()
    monkeypatch.setattr(commands, "_check_environment_ready", lambda *a: None)
    monkeypatch.setattr(commands, "_ensure_manifest", lambda: ctx.mnemo / "models_manifest.json")
    monkeypatch.setattr(commands, "_find_mnemo_processes",
                        lambda pattern="mnemostroma": [psutil.Process(holder.pid)])
    commands._cmd_on()
    assert "already running" in capsys.readouterr().out
    assert holder.poll() is None


def install_fake_systemctl(ctx, monkeypatch, enabled=(), failed=False, start_rc=0):
    log = ctx.bindir / "systemctl.log"
    ready = ctx.mnemo / "daemon.ready"
    script = ctx.bindir / "systemctl"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import os,sys\n"
        f"ENABLED={set(enabled)!r}; FAILED={failed!r}; READY={str(ready)!r}; START_RC={start_rc!r}\n"
        "args=sys.argv[1:]\n"
        "args=args[1:] if args[:1]==['--user'] else args\n"
        "open(os.environ['FAKE_SYSTEMCTL_LOG'],'a').write(' '.join(args)+'\\n')\n"
        "if args and args[0]=='is-enabled': sys.exit(0 if args[-1] in ENABLED else 1)\n"
        "if args and args[0]=='is-failed': sys.exit(0 if FAILED else 1)\n"
        "if args and args[0]=='start':\n"
        + ("    pass\n" if failed else "    open(READY,'w').write('1')\n")
        + "    sys.exit(START_RC)\n"
        "if args and args[0]=='stop':\n"
        "    pid=os.environ.get('FAKE_DAEMON_PID','')\n"
        "    alive='0'\n"
        "    try:\n"
        "        os.kill(int(pid),0); alive='1'\n"
        "    except Exception: pass\n"
        "    open(os.environ['FAKE_SYSTEMCTL_LOG'],'a').write('stop-daemon-alive='+alive+'\\n')\n"
        "    sys.exit(0)\n"
        "sys.exit(0)\n"
    )
    script.chmod(0o755)
    monkeypatch.setenv("FAKE_SYSTEMCTL_LOG", str(log))
    monkeypatch.setenv("PATH", str(ctx.bindir) + os.pathsep + os.environ.get("PATH", ""))
    return log


def install_units(ctx, names=("daemon", "proxy", "ui", "watchdog")):
    unit_dir = ctx.home / ".config" / "systemd" / "user"
    unit_dir.mkdir(parents=True)
    for n in names:
        (unit_dir / f"mnemostroma-{n}.service").write_text("[Unit]\n")


def _patch_on_env(ctx, monkeypatch):
    monkeypatch.setattr(commands, "_check_environment_ready", lambda *a: None)
    monkeypatch.setattr(commands, "_ensure_manifest", lambda: ctx.mnemo / "models_manifest.json")
    monkeypatch.setattr(commands, "_find_mnemo_processes", lambda pattern="mnemostroma": [])


def test_on_with_units_starts_daemon_first_only_enabled(ctx, monkeypatch):
    install_units(ctx)
    log = install_fake_systemctl(ctx, monkeypatch, enabled={"mnemostroma-proxy.service"})
    _patch_on_env(ctx, monkeypatch)
    commands._cmd_on()
    lines = log.read_text().splitlines()
    assert [ln for ln in lines if ln.startswith("start ")] == [
        "start mnemostroma-daemon.service mnemostroma-proxy.service"]
    assert (ctx.mnemo / "daemon.ready").exists()


def test_on_with_units_exits_one_when_unit_fails(ctx, monkeypatch):
    install_units(ctx)
    install_fake_systemctl(ctx, monkeypatch, enabled=set(), failed=True)
    _patch_on_env(ctx, monkeypatch)
    with pytest.raises(SystemExit) as exc:
        commands._cmd_on()
    assert exc.value.code == 1


def test_off_with_units_stops_watchdog_before_daemon(ctx, monkeypatch):
    install_units(ctx)
    fake = ctx.spawn_fake()
    (ctx.mnemo / "daemon.pid").write_text(str(fake.pid))
    log = install_fake_systemctl(ctx, monkeypatch)
    monkeypatch.setenv("FAKE_DAEMON_PID", str(fake.pid))
    commands._cmd_off()
    lines = log.read_text().splitlines()
    stop_lines = [ln for ln in lines if ln.startswith("stop ")]
    assert stop_lines and stop_lines[0].split()[1] == "mnemostroma-watchdog.service"
    assert "stop-daemon-alive=1" in lines
    wait_dead(fake)


def test_on_off_without_units_work_directly(ctx, monkeypatch):
    # materialise fake package first via a spawn, then reuse it for `on`
    ctx.spawn_fake()
    log = install_fake_systemctl(ctx, monkeypatch)
    monkeypatch.setenv("PYTHONPATH", str(ctx.fake_pkg))
    monkeypatch.setenv("FAKE_READY", "1")
    _patch_on_env(ctx, monkeypatch)
    commands._cmd_on()
    assert (ctx.mnemo / "daemon.ready").exists()
    pid = int((ctx.mnemo / "daemon.pid").read_text().strip())
    child = psutil.Process(pid)
    try:
        assert commands._read_pid() == pid
        commands._cmd_off()
        assert wait_for(lambda: not child.is_running() or child.status() == psutil.STATUS_ZOMBIE)
    finally:
        try:
            child.kill()
        except psutil.NoSuchProcess:
            pass
    assert not log.exists()


def test_off_on_other_platform_ignores_units(ctx, monkeypatch):
    install_units(ctx)
    log = install_fake_systemctl(ctx, monkeypatch)
    fake = ctx.spawn_fake()
    (ctx.mnemo / "daemon.pid").write_text(str(fake.pid))
    monkeypatch.setattr(sys, "platform", "darwin")
    commands._cmd_off()
    wait_dead(fake)
    assert not log.exists()
