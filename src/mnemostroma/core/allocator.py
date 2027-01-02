# SPDX-License-Identifier: FSL-1.1-MIT
"""Keeps glibc from holding on to the memory of the models.

glibc takes large blocks straight from the system and gives them back at once, but after the
first one is freed it raises the limit of "large" up to 32 MB. From then on the tensors of a
model run come from its own pools: recognising the entities of one message took 240 MB instead
of the 80 MB it needs, and most of it stayed with the daemon. A limit set by hand stays put.

Only glibc does this; elsewhere there is nothing to set.
"""
import ctypes
import logging
import os
import sys

logger = logging.getLogger(__name__)

_M_MMAP_THRESHOLD = -3  # malloc.h
_LARGE_BLOCK = 1024 * 1024


def return_large_blocks() -> bool:
    """Fix the limit for this process; call it before the models load. False if not applied."""
    if not sys.platform.startswith("linux") or "MALLOC_MMAP_THRESHOLD_" in os.environ:
        return False  # the user's own limit wins
    try:
        libc = ctypes.CDLL(None)
        if not hasattr(libc, "gnu_get_libc_version"):  # musl has the name but not the habit
            return False
        return bool(libc.mallopt(_M_MMAP_THRESHOLD, _LARGE_BLOCK))
    except (OSError, AttributeError) as e:
        logger.warning("the allocator is left as it is: %r", e)
        return False
