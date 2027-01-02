# System Assessment — Mnemostroma v2.7.1

**Date:** 2027-01-02

## Checks

| Check | Result |
|---|---|
| Full test suite of the public code, Linux, Python 3.12 | 3115 passed, 56 skipped |
| Clean installation, writing, search, restart: Linux, Windows Server 2025, Windows 11 (ARM), macOS on Apple Silicon and Intel | passed |
| Update from 2.7.0: Windows Server 2025, macOS on Apple Silicon | passed |
| The idle model is unloaded, search works meanwhile, the next message brings it back: the same systems | passed |

## Memory of the daemon, MB

One run on each test machine with the limit set to one minute. On macOS it is the footprint, which Activity Monitor shows;
the RSS there also counts pages that are free already, and is given in brackets.

| System | Loaded | Unloaded | Loaded again |
|---|---|---|---|
| Linux | 573 | 274 | 601 |
| Windows Server 2025, clean | 555 | 276 | 576 |
| Windows Server 2025, from 2.7.0 | 555 | 277 | 575 |
| Windows 11 (ARM) | 549 | 265 | 565 |
| macOS, Intel | 474 (584) | 212 (347) | 432 (597) |
| macOS, Apple Silicon, clean | 487 (836) | 220 (560) | 426 (861) |
| macOS, Apple Silicon, from 2.7.0 | 466 (781) | 221 (519) | 474 (801) |

On a working Linux daemon with the default of ten minutes: 664 before, 367 after.

## Watch items

- macOS: `mnemostroma status` shows the RSS, which is higher than the memory really taken.

## Not covered

Windows 10, start after a real reboot, Fedora and the RHEL family on this version (last checked with 2.6.14).
