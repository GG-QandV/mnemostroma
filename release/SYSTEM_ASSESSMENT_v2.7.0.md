# System Assessment — Mnemostroma v2.7.0

**Date:** 2027-01-02

## Linux

| Check | Result |
|---|---|
| Full test suite of the public code, Python 3.12 | 3097 passed, 56 skipped |
| Clean installation of the release, write and search, in an isolated environment | passed: 12 and 12 checks, also after a restart; 617 MB |
| Working daemon, 9 minutes after the update: peak memory | 766 MB (1402 MB before) |
| Models under load, a test program: at the end / peak | 530 / 648 MB (960–1048 / 1150–1204 MB before) |
| Search on a copy of a real memory, 70 queries, old and new tokenizer | the same five notes in the same order |
| Names and technologies recognised in 32 labelled texts | 101 right of 146 (97 of 140 before) |

## Windows and macOS

Not run for this version. The last full check was 2.6.13, see `SYSTEM_ASSESSMENT_v2.6.13.md`. Every direct dependency has a
ready package for Windows x64 and Apple Silicon with Python 3.12–3.14, for Intel Macs with 3.12 and 3.13.

## Watch items

- The database grows faster: full texts are no longer erased.
- Python 3.15 is not supported until `onnxruntime` publishes packages for it.

## Not covered

Windows and macOS, Fedora and the RHEL family on this version (last checked with 2.6.14), a search in a database of more than
a gigabyte, start after a real reboot.
