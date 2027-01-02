# SPDX-License-Identifier: FSL-1.1-MIT
"""The tests stopped the daemon of a developer once (2027-01-02)."""
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from mnemostroma.cli import commands


def test_home_is_not_the_real_one():
    for folder in (Path.home(), commands._MNEMO_DIR):
        assert folder.is_relative_to(tempfile.gettempdir()), folder


@pytest.mark.skipif(sys.platform != "linux" or not shutil.which("systemctl"), reason="no systemd")
def test_services_of_the_user_are_out_of_reach():
    assert commands._systemd_units() == []
    asked = subprocess.run(["systemctl", "--user", "is-system-running"], capture_output=True, text=True, timeout=20)
    assert asked.returncode != 0 and "running" not in asked.stdout.split()


def test_a_process_of_somebody_else_cannot_be_signalled():
    import os
    import signal

    import psutil
    parent = os.getppid()
    with pytest.raises(AssertionError, match="did not start"):
        os.kill(parent, signal.SIGCONT)
    with pytest.raises(AssertionError, match="did not start"):
        psutil.Process(parent).send_signal(signal.SIGCONT)
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    psutil.Process(child.pid).kill()
    assert child.wait(timeout=10) != 0
