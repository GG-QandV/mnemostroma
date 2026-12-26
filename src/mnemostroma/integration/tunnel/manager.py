# manager.py — lifecycle туннеля + OAuth адаптера как единый процесс
import asyncio
import json
import logging
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from mnemostroma.core.instance_lock import InstanceLock
from mnemostroma.core.tasks import spawn

from .providers.serveo import ServeoTunnelManager
from .state import (
    PortBusyError,
    free_port_or_raise,
    open_private_log,
    recorded_process,
    remove_pid_record,
    rotate_log,
    write_pid_record,
)
from .token import get_or_create_tunnel_token
from .ui_meta import chat_routes, get_meta

logger = logging.getLogger("mnemostroma.tunnel.manager")

MNEMO_DIR: Path = Path.home() / ".mnemostroma"
TUNNEL_CONFIG_PATH: Path = MNEMO_DIR / "tunnel_config.json"
TUNNEL_URLS_DIR: Path = MNEMO_DIR / "tunnel_urls"
ADAPTER_PORT: int = 8769   # OAuth адаптер (не конфликтует с 8768 mcphttpadapter)
# Same contract as state.py TunnelState detection (ACTIVE = pid alive + url)
_STATE_PID_FILE: Path = MNEMO_DIR / "serveo_tunnel.pid"


_TUNNEL_LOCK = InstanceLock(MNEMO_DIR / "tunnel.lock")


def _mark_state_pid(pid: int | None) -> None:
    if pid is None:
        remove_pid_record(_STATE_PID_FILE)
    else:
        write_pid_record(_STATE_PID_FILE, pid)

# Respawn guard for the OAuth adapter child — caps restarts within a rolling
# window so a persistently broken adapter doesn't crash-loop forever.
ADAPTER_RESPAWN_MAX: int = 5
ADAPTER_RESPAWN_WINDOW_SEC: float = 300.0
ADAPTER_HEALTHCHECK_INTERVAL_SEC: float = 15.0
ADAPTER_HEALTHCHECK_TIMEOUT_SEC: float = 3.0
CLOUDFLARED_RETRY_DELAY_SEC: float = 5.0
# Serveo drops an address without HTTP traffic for about an hour, and ssh does not notice.
SERVEO_PING_INTERVAL_SEC: float = 25 * 60.0
SERVEO_PING_RETRY_SEC: float = 60.0


def _load_tunnel_config() -> dict[str, Any]:
    """Load tunnel config from ~/.mnemostroma/tunnel_config.json."""
    if TUNNEL_CONFIG_PATH.exists():
        return json.loads(TUNNEL_CONFIG_PATH.read_text(encoding="utf-8"))
    return {"provider": "serveo", "subdomain": None, "port": ADAPTER_PORT}


def _save_tunnel_config(config: dict[str, Any]) -> None:
    """Save tunnel config to ~/.mnemostroma/tunnel_config.json."""
    MNEMO_DIR.mkdir(parents=True, exist_ok=True)
    TUNNEL_CONFIG_PATH.write_text(json.dumps(config, indent=2), encoding="utf-8")


def _get_or_ask_subdomain() -> str | None:
    """Read subdomain from config, or ask user on first run in interactive mode."""
    from mnemostroma.integration.tunnel.resolve import _is_headless
    config = _load_tunnel_config()
    subdomain = config.get("subdomain")

    if subdomain is None:
        if _is_headless():
            return None  # Headless mode — do not prompt, launch anonymously

        # First run in interactive mode — generate unique random default
        import secrets
        random_suffix = secrets.token_hex(4)
        default_subdomain = f"mnemo-{random_suffix}"

        try:
            raw = input(f"Subdomain for Serveo tunnel [default: {default_subdomain}]: ").strip()
            subdomain = raw if raw else default_subdomain
            config["subdomain"] = subdomain
            _save_tunnel_config(config)
            print(f"  Saved unique subdomain: {subdomain}")
        except EOFError:
            return None

    return subdomain


def _save_tunnel_url(subdomain: str | None, public_url: str) -> None:
    """
    Save PUBLIC_URL:
    1. Каноническое хранилище: tunnel_urls/user-{subdomain}.txt
    2. Flat alias для UI: tunnel_url (атомарная запись через tmp→rename)
    """
    TUNNEL_URLS_DIR.mkdir(parents=True, exist_ok=True)
    filename = f"user-{subdomain}.txt" if subdomain else "user-anonymous.txt"
    (TUNNEL_URLS_DIR / filename).write_text(public_url, encoding="utf-8")

    flat = MNEMO_DIR / "tunnel_url"
    tmp  = flat.with_suffix(".tmp")
    tmp.write_text(public_url, encoding="utf-8")
    tmp.replace(flat)


def _spawn_adapter_proc(public_url: str, adapter_log_file) -> "asyncio.subprocess.Process":
    return asyncio.create_subprocess_exec(
        sys.executable, "-m", "mnemostroma.integration.mcp_oauth_adapter",
        "--port", str(ADAPTER_PORT),
        "--public-url", public_url,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=adapter_log_file,
        stderr=adapter_log_file,
    )


def _adapter_log_path() -> Path:
    return MNEMO_DIR / "adapter.log"


def _open_adapter_log():
    rotate_log(_adapter_log_path())
    return open_private_log(_adapter_log_path())


def _claim_adapter_port() -> None:
    try:
        free_port_or_raise(ADAPTER_PORT)
    except PortBusyError as e:
        print(f"\n✗ Cannot start the tunnel: {e}")
        raise SystemExit(1) from None


async def _adapter_port_healthy(timeout: float) -> bool:
    """TCP connect check — does the OAuth adapter actually accept connections."""
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection("127.0.0.1", ADAPTER_PORT), timeout=timeout,
        )
        writer.close()
        await writer.wait_closed()
        return True
    except Exception:
        return False


def _serveo_answer(url: str) -> bool | None:
    """True: our adapter answered; False: Serveo says the address leads nowhere; None: unknown."""
    import httpx
    try:
        # Nothing secret is sent and the reply is not trusted with anything, so a machine
        # without a usable list of root certificates may ping as well.
        reply = httpx.get(f"{url}/health", timeout=10, verify=False,
                          headers={"serveo-skip-browser-warning": "true"})
    except httpx.HTTPError as e:  # no network: ssh finds that out by itself
        logger.debug("tunnel ping failed: %s", type(e).__name__)
        return None
    if reply.status_code == 429:
        return None
    return reply.status_code == 200 and "mcpConfirmed" in reply.text


async def _keep_serveo_alive(tunnel_mgr: "ServeoTunnelManager", stop_event: asyncio.Event) -> None:
    """Traffic for an idle tunnel, and a new connection when its address is dead."""
    delay, dead = SERVEO_PING_INTERVAL_SEC, 0
    while True:
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=delay)
            return
        except asyncio.TimeoutError:
            delay = SERVEO_PING_RETRY_SEC
        url = tunnel_mgr.public_url
        # Without an address it is reconnecting; a stopped adapter is the supervisor's business.
        if not url or not await _adapter_port_healthy(ADAPTER_HEALTHCHECK_TIMEOUT_SEC):
            continue
        answer = await asyncio.to_thread(_serveo_answer, url)
        if answer is not False:
            dead = 0
            if answer:
                delay = SERVEO_PING_INTERVAL_SEC
            continue
        dead += 1
        if dead >= 2:
            logger.warning("the tunnel address does not answer, connecting again")
            tunnel_mgr.reconnect()
            dead = 0


async def _supervise_adapter(
    public_url: str, adapter_log_file, stop_event: asyncio.Event,
    adapter_proc: "asyncio.subprocess.Process",
    current_url: Callable[[], str | None] = lambda: None,
    on_new_url: Callable[[str], None] = lambda url: None,
) -> "asyncio.subprocess.Process":
    """Returns the currently-live adapter Process (may differ from the one
    passed in, if it was respawned) so the caller can shut down the right PID."""
    """Owns the OAuth adapter child for the life of the tunnel.

    Restarts it on unexpected exit (crash) or on a sustained TCP hang —
    systemd only watches THIS process (tunnel start --foreground), so if
    nobody here respawns the grandchild, a dead/hung adapter stays dead
    forever even though the service shows "active".
    """
    proc = adapter_proc
    respawn_times: list[float] = []

    async def _respawn(reason: str) -> bool:
        now = time.monotonic()
        respawn_times[:] = [t for t in respawn_times if now - t < ADAPTER_RESPAWN_WINDOW_SEC]
        if len(respawn_times) >= ADAPTER_RESPAWN_MAX:
            logger.error(
                f"OAuth adapter: {reason}, but already restarted "
                f"{len(respawn_times)}x in {ADAPTER_RESPAWN_WINDOW_SEC:.0f}s — giving up, "
                f"not respawning again (manual intervention needed)"
            )
            return False
        logger.warning(f"OAuth adapter: {reason} → respawning")
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except asyncio.TimeoutError:
            logger.warning("OAuth adapter PID %s still alive 5s after SIGKILL", proc.pid)
        respawn_times.append(now)
        return True

    while not stop_event.is_set():
        wait_exit = asyncio.ensure_future(proc.wait())
        wait_stop = asyncio.ensure_future(stop_event.wait())
        done, pending = await asyncio.wait(
            {wait_exit, wait_stop},
            timeout=ADAPTER_HEALTHCHECK_INTERVAL_SEC,
            return_when=asyncio.FIRST_COMPLETED,
        )
        for fut in pending:
            fut.cancel()

        if stop_event.is_set():
            return proc

        if wait_exit in done:
            ok = await _respawn(f"exited unexpectedly (code={proc.returncode})")
            if not ok:
                return proc
            proc = await _spawn_adapter_proc(public_url, adapter_log_file)
            _mark_state_pid(proc.pid)
            continue

        if (new_url := current_url()) and new_url != public_url:
            # The adapter names its address to the clients: with the old one nobody can sign in.
            logger.warning("the tunnel has a new address, connect the chats to it: %s", new_url)
            public_url = new_url
            on_new_url(public_url)
            await _stop_adapter(proc)
            proc = await _spawn_adapter_proc(public_url, adapter_log_file)
            _mark_state_pid(proc.pid)
            continue

        # On Windows the child's handle keeps its offset, so only rotate at start.
        if sys.platform != "win32":
            rotate_log(_adapter_log_path())

        # Timed out waiting (interval elapsed) — process still alive, check it actually responds.
        if not await _adapter_port_healthy(ADAPTER_HEALTHCHECK_TIMEOUT_SEC):
            ok = await _respawn(f"hung (port {ADAPTER_PORT} not responding)")
            if not ok:
                return proc
            proc = await _spawn_adapter_proc(public_url, adapter_log_file)
            _mark_state_pid(proc.pid)

    return proc


def _external_cloudflared_active() -> bool:
    """
    True if a named tunnel already runs outside: the system cloudflared.service or
    our cloudflared left from an earlier run (cloudflared.pid).

    Tunnels of other services do not count: a search for "cloudflared" in the
    command line used to take them for ours.
    """
    try:
        result = subprocess.run(
            ["systemctl", "is-active", "--quiet", "cloudflared"],
            capture_output=True,
        )
        if result.returncode == 0:
            return True
    except FileNotFoundError:
        pass

    from .state import _looks_own_cloudflared, cloudflared_pid_file

    return recorded_process(cloudflared_pid_file(), _looks_own_cloudflared) is not None


async def _start_quick_tunnel() -> "tuple[asyncio.subprocess.Process, str] | None":
    from .providers.cloudflare import start_tunnel
    from .state import save_cloudflared_pid

    print("  Starting Cloudflare tunnel...", end=" ", flush=True)
    try:
        # The pid is recorded at once, so `tunnel stop` finds it during startup too.
        proc, url = await start_tunnel(port=ADAPTER_PORT, on_spawn=save_cloudflared_pid)
    except Exception as e:
        print(f"\n✗ Failed to start Cloudflare tunnel: {e!r}")
        save_cloudflared_pid(None)
        return None
    print("✓")
    return proc, url


async def _restart_quick_tunnel(
    stop_event: asyncio.Event, restarts: list[float],
) -> "tuple[asyncio.subprocess.Process, str] | None":
    while not stop_event.is_set():
        now = time.monotonic()
        restarts[:] = [t for t in restarts if now - t < ADAPTER_RESPAWN_WINDOW_SEC]
        if len(restarts) >= ADAPTER_RESPAWN_MAX:
            logger.error("cloudflared: restarted %dx, giving up", len(restarts))
            return None
        restarts.append(now)
        started = await _start_quick_tunnel()
        if started is not None:
            return started
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=CLOUDFLARED_RETRY_DELAY_SEC)
        except TimeoutError:
            pass
    return None


async def _end_round_on(
    tunnel_proc: "asyncio.subprocess.Process", stop_event: asyncio.Event, round_stop: asyncio.Event,
) -> None:
    waits = {asyncio.ensure_future(tunnel_proc.wait()), asyncio.ensure_future(stop_event.wait())}
    try:
        await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
        round_stop.set()
    finally:
        for fut in waits:
            fut.cancel()


async def _run_cloudflare(config: dict[str, Any]) -> None:
    """Cloudflare provider: named tunnel (external/systemd) или ephemeral fallback."""
    from .providers.cloudflare import stop_tunnel
    from .state import save_cloudflared_pid

    token: str = get_or_create_tunnel_token()
    public_url: str | None = config.get("public_url")
    _claim_adapter_port()

    loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()
    stop_event: asyncio.Event = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    tunnel_proc: asyncio.subprocess.Process | None = None
    if public_url and _external_cloudflared_active():
        # Attach mode: the tunnel is managed outside (systemd), we run only the OAuth adapter
        print(f"  Cloudflare tunnel already active (external): {public_url}")
    else:
        started = await _start_quick_tunnel()
        if started is None:
            raise SystemExit(1)
        tunnel_proc, public_url = started

    adapter_proc = None
    adapter_log_file = _open_adapter_log()
    restarts: list[float] = []
    tunnel_lost = False
    try:
        while not stop_event.is_set():
            _save_tunnel_url(None, public_url)
            adapter_proc = await _spawn_adapter_proc(public_url, adapter_log_file)
            _mark_state_pid(adapter_proc.pid)
            _print_connection_guide(public_url, token)

            if tunnel_proc is None:
                adapter_proc = await _supervise_adapter(
                    public_url, adapter_log_file, stop_event, adapter_proc)
                break
            round_stop = asyncio.Event()
            watcher = spawn(_end_round_on(tunnel_proc, stop_event, round_stop))
            try:
                adapter_proc = await _supervise_adapter(
                    public_url, adapter_log_file, round_stop, adapter_proc)
            finally:
                watcher.cancel()
            if stop_event.is_set() or tunnel_proc.returncode is None:
                break

            # A new quick tunnel has a new URL, so the adapter is restarted with it.
            logger.warning("cloudflared exited (code=%s), restarting", tunnel_proc.returncode)
            await _stop_adapter(adapter_proc)
            restarted = await _restart_quick_tunnel(stop_event, restarts)
            if restarted is None:
                tunnel_lost = not stop_event.is_set()
                break
            tunnel_proc, public_url = restarted
    finally:
        print("\n  Stopping OAuth adapter...")
        _mark_state_pid(None)
        adapter_stopped = adapter_proc is None or await _stop_adapter(adapter_proc)
        adapter_log_file.close()
        if tunnel_proc is not None:
            await stop_tunnel(tunnel_proc)
            save_cloudflared_pid(None)
        if adapter_stopped and tunnel_proc is not None:
            print("  ✓ Stopped.")
        elif adapter_stopped:
            print("  ✓ Stopped. (External Cloudflare tunnel left untouched)")
    if tunnel_lost:
        raise SystemExit(1)  # lets systemd restart the whole service


async def run(provider: str | None = None) -> None:
    # Two managers would take the port from each other and respawn their adapters forever.
    if not _TUNNEL_LOCK.acquire():
        print(f"✗ A tunnel is already running (PID {_TUNNEL_LOCK.holder()}).")
        raise SystemExit(1)
    try:
        await _run_provider(provider)
    finally:
        _TUNNEL_LOCK.release()


async def _run_provider(provider: str | None) -> None:
    config = _load_tunnel_config()
    provider = provider or config.get("provider", "serveo")

    if provider == "cloudflare":
        await _run_cloudflare(config)
        return

    token: str = get_or_create_tunnel_token()
    subdomain: str | None = _get_or_ask_subdomain()
    # Before the tunnel: a busy port must not leave a public URL pointing at it.
    _claim_adapter_port()

    # 1. Запустить Serveo туннель ПЕРВЫМ (чтобы получить PUBLIC_URL)
    print("  Starting Serveo tunnel...", end=" ", flush=True)
    tunnel_mgr = ServeoTunnelManager(port=ADAPTER_PORT, subdomain=subdomain)
    try:
        public_url = tunnel_mgr.start(timeout=15.0)
    except TimeoutError as e:
        print(f"\n✗ Failed to start tunnel: {e}")
        raise SystemExit(1) from None
    except RuntimeError as e:
        print(f"\n✗ SSH not available: {e}")
        raise SystemExit(1) from None
    print("✓")

    # Save PUBLIC_URL and token for multi-user access
    _save_tunnel_url(subdomain, public_url)

    # 2. Запустить OAuth адаптер с PUBLIC_URL
    print("  Starting OAuth adapter...", end=" ", flush=True)
    adapter_log_file = _open_adapter_log()
    adapter_proc: asyncio.subprocess.Process = await _spawn_adapter_proc(public_url, adapter_log_file)
    _mark_state_pid(adapter_proc.pid)
    print("✓\n")

    _print_connection_guide(public_url, token)

    # 3. Ждать сигнала остановки, супервизируя OAuth-адаптер (crash + hang)
    loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()
    stop_event: asyncio.Event = asyncio.Event()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass  # Windows

    pinger = spawn(_keep_serveo_alive(tunnel_mgr, stop_event), name="serveo-ping")
    adapter_proc = await _supervise_adapter(
        public_url, adapter_log_file, stop_event, adapter_proc,
        current_url=lambda: tunnel_mgr.public_url,
        on_new_url=lambda url: _save_tunnel_url(subdomain, url),
    )
    pinger.cancel()
    adapter_log_file.close()
    await _shutdown(adapter_proc, tunnel_mgr)


async def _stop_adapter(proc: "asyncio.subprocess.Process") -> bool:
    """Terminate the adapter, kill it if that fails. False if it may still be running."""
    try:
        proc.terminate()
        await asyncio.wait_for(proc.wait(), timeout=5)
    except ProcessLookupError:
        return True  # already exited
    except Exception as e:  # shutting down: whatever went wrong, still try SIGKILL
        logger.warning("OAuth adapter did not stop on SIGTERM (%r), killing it", e)
        try:
            proc.kill()
        except ProcessLookupError:
            return True
        except OSError as kill_err:
            logger.warning("Failed to kill OAuth adapter PID %s: %s", proc.pid, kill_err)
            print(f"  Warning: OAuth adapter PID {proc.pid} is still running.")
            return False
    return True


async def _shutdown(
    adapter_proc: asyncio.subprocess.Process,
    tunnel_mgr: "ServeoTunnelManager | None" = None,
) -> None:
    print("\n  Stopping tunnel and adapter...")
    if tunnel_mgr is not None:
        try:
            tunnel_mgr.stop()
        except Exception as e:
            print(f"    Warning: Failed to stop tunnel: {e}")

    _mark_state_pid(None)
    if await _stop_adapter(adapter_proc):
        print("  ✓ Stopped.")


def _serveo_notice(url: str) -> str:
    """What to do when Serveo gave a temporary address instead of the reserved name."""
    host = urlsplit(url).hostname or ""
    subdomain = _load_tunnel_config().get("subdomain")
    if not host.endswith((".serveo.net", ".serveousercontent.com")) or (
            subdomain and host.startswith(f"{subdomain}.")):
        return ""
    return """
  ⚠ This is a temporary address: without a free Serveo account the tunnel ends after
    10 minutes and the address may change. For a permanent one, once:
      1. Create a key for Serveo only:  ssh-keygen -t ed25519 -N "" -f ~/.ssh/id_serveo
      2. Add its public part (~/.ssh/id_serveo.pub) at https://console.serveo.net/ssh/keys
      3. mnemostroma tunnel stop
         mnemostroma tunnel start --subdomain <your-name>"""


def _print_connection_guide(url: str, token: str) -> None:
    """Addresses and steps per chat, the same as in the tray and the browser popup."""
    from mnemostroma.integration.mcp_oauth_adapter import DEFAULT_ROUTES, load_route_config
    try:
        routes = load_route_config().routes
    except (OSError, ValueError) as e:
        logger.warning("routes.json is broken, showing the built-in addresses: %s", e)
        routes = DEFAULT_ROUTES

    print(f"\n  🌐 Tunnel: {url}{_serveo_notice(url)}\n\n  Connect your chats:")
    for path, cfg in chat_routes(routes):
        meta = get_meta(cfg["client"])
        print(f"\n  {meta['icon']} {meta['label']}\n     URL:   {url}{path}\n     Where: {meta['hint']}")
        if meta["needs_token"] and "bearer" in cfg.get("auth", []):
            print("     Token: run `mnemostroma tunnel status` to see it")
    print("""
  When a chat opens our sign-in page, press "Approve on this computer".
  On another device enter the secret from ~/.mnemostroma/oauth_consent_secret
  Serveo may show its own warning first: press the button that continues.

  Stop the tunnel:  mnemostroma tunnel stop
  Adapter log:      ~/.mnemostroma/adapter.log
""")
