"""Shared pytest fixtures."""
import atexit
import os
import shutil
import site
import sys
import tempfile

import pytest

# The tests call the commands that start and stop Mnemostroma. On a machine where it is
# installed they stopped the real daemon. So: a home folder of their own, before anything of
# ours is imported, and no way to the services of the user.
os.environ.setdefault("PYTHONUSERBASE", site.getuserbase())  # packages installed for the user
_HOME = tempfile.mkdtemp(prefix="mnemostroma-tests-")
atexit.register(shutil.rmtree, _HOME, ignore_errors=True)
os.environ["HOME"] = os.environ["USERPROFILE"] = os.environ["MNEMOSTROMA_TESTS"] = _HOME
for _name in ("DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
    os.environ.pop(_name, None)

os.environ.setdefault("MNEMO_ALLOWED_HOSTS", "testserver")  # Starlette TestClient

@pytest.fixture(autouse=True)
def _reset_oauth_rate_limits():
    """OAuth rate limits are process-wide; give every test a fresh window."""
    oauth = sys.modules.get("mnemostroma.integration.mcp_oauth_adapter")
    if oauth is not None:
        oauth._register_limit.events.clear()
        oauth._secret_failures.events.clear()
    yield


def _only_our_own(pid: int) -> None:
    """Ours are those that inherited the mark, orphans of a test included."""
    import psutil
    try:
        if pid == os.getpid() or psutil.Process(pid).environ().get("MNEMOSTROMA_TESTS") == _HOME:
            return
    except psutil.NoSuchProcess:
        return
    except psutil.Error:
        pass
    raise AssertionError(f"a test tried to signal process {pid}, which it did not start")


@pytest.fixture(autouse=True, scope="session")
def _no_signals_to_others():
    """A test may end only what it has started itself."""
    import psutil
    patch = pytest.MonkeyPatch()
    kill = os.kill
    patch.setattr(os, "kill", lambda pid, sig: (_only_our_own(pid) if sig else None, kill(pid, sig))[1])
    for name in ("terminate", "kill", "send_signal"):
        real = getattr(psutil.Process, name)
        patch.setattr(psutil.Process, name,
                      lambda self, *a, _real=real: (_only_our_own(self.pid), _real(self, *a))[1])
    yield
    patch.undo()
