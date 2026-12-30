# SPDX-License-Identifier: FSL-1.1-MIT
"""The lock itself is outside this package: ``direct_line`` must not load the package."""
from mnemostroma.instance_lock import InstanceLock

__all__ = ["InstanceLock"]
