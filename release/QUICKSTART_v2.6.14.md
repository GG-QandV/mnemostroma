# Quickstart — Mnemostroma v2.6.14

## Install

**Linux**

Fedora, RHEL, AlmaLinux, Rocky Linux (9 or 10) first need git and a supported Python:

```bash
sudo dnf install -y git-core python3.14
```

Then, on any Linux:

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/GG-QandV/mnemostroma/main/scripts/install-daemon.sh)
```

**macOS** (Python 3.12, 3.13 or 3.14; on Intel Macs 3.12 or 3.13)

```bash
python3 -m venv ~/.mnemostroma/venv
~/.mnemostroma/venv/bin/pip install "mnemostroma[all] @ git+https://github.com/GG-QandV/mnemostroma.git@v2.6.14"
~/.mnemostroma/venv/bin/mnemostroma setup
~/.mnemostroma/venv/bin/mnemostroma service install
```

**Windows:** install [Git](https://git-scm.com/download/win), download
[install-windows.bat](https://raw.githubusercontent.com/GG-QandV/mnemostroma/main/scripts/install-windows.bat),
right-click it and choose *Run as administrator*.

## Update

Linux and macOS:

```bash
mnemostroma off
cp -a ~/.mnemostroma/mnemostroma.db ~/.mnemostroma/mnemostroma.db.bak-2.6.14
~/.mnemostroma/venv/bin/pip install -U "mnemostroma[all] @ git+https://github.com/GG-QandV/mnemostroma.git@v2.6.14"
mnemostroma service install
mnemostroma db-dump-time 24
mnemostroma on
```

Windows: run the installer again. The memory is kept. Then, in a new terminal:

```powershell
mnemostroma db-dump-time 24
mnemostroma off
mnemostroma on
```

`db-dump-time 24` sets one automatic copy of the database a day. Only the last two copies are kept: before
the update, move older files you need out of `~/.mnemostroma/backups`.

## Restore search for notes saved since 15 December 2026

Only if Mnemostroma was installed or reinstalled on Linux or macOS since that day: those notes were saved
without the data for search by meaning. After the update run once; the database is backed up first.

```bash
mnemostroma off
~/.mnemostroma/venv/bin/python3 -m mnemostroma.tools.reembed
mnemostroma on
```

## Check

```bash
mnemostroma status                          # Daemon: running
curl -s http://127.0.0.1:8762/health        # "status":"ok"
```

If `mnemostroma` is not found, use `~/.mnemostroma/venv/bin/mnemostroma`.
