#!/usr/bin/env python3
"""
Mnemostroma Absolute Cleanup Utility
Kills leftover Mnemostroma processes remaining in RAM after crashes
or incorrect updates, without touching the local databases.
"""
import os
import sys

try:
    import psutil
except ImportError:
    # Auto-relaunch inside Mnemostroma's venv where psutil is guaranteed to exist
    venv_python = os.path.expanduser("~/.mnemostroma/venv/bin/python3")
    if os.name == 'nt':
        venv_python = os.path.expanduser("~\\.mnemostroma\\venv\\Scripts\\python.exe")
    if os.path.exists(venv_python) and sys.executable != venv_python:
        os.execv(venv_python, [venv_python] + sys.argv)
    else:
        print("Error: 'psutil' module not found and Mnemostroma venv is missing.")
        print("Please run inside the venv or install psutil: pip install psutil")
        sys.exit(1)

if __name__ == "__main__":
    # One implementation only: which processes are ours is decided by the package.
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
    try:
        from mnemostroma.tools.cleanup import emergency_cleanup
    except ImportError as e:
        print(f"Error: cannot import mnemostroma ({e}); nothing was stopped.")
        sys.exit(1)
    sys.exit(0 if emergency_cleanup(restart_services=True) else 1)
