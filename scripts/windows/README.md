# Mnemostroma Daemon Installation — Windows (Task Scheduler)

Task Scheduler tasks for the Mnemostroma daemon, proxy and watchdog.

## Files

- **install-daemon.ps1** — Installation script (PowerShell)

## Installation

**Requirements:**
- PowerShell 5.0+ (or PowerShell Core 7+)
- Administrator privileges

**Steps:**

1. Open PowerShell **as Administrator**

2. Allow script execution:
```powershell
Set-ExecutionPolicy -ExecutionPolicy RemoteSigned -Scope CurrentUser
```

3. Run the installer:
```powershell
cd C:\path\to\mnemostroma
.\scripts\windows\install-daemon.ps1
```

This will:
1. Create `%USERPROFILE%\.mnemostroma\venv` with Python 3.12, 3.13 or 3.14 and install Mnemostroma
2. Run `mnemostroma setup` (config, models, certificates)
3. Register the tasks "Mnemostroma Daemon", "Mnemostroma Direct", "Mnemostroma Proxy" and "Mnemostroma Watchdog" and start them

With Mnemostroma already installed, `mnemostroma service install` does step 3 alone.

## Management

```powershell
mnemostroma on       # start
mnemostroma off      # stop; the daemon saves its queue first
mnemostroma status

# Remove the autostart
'Daemon','Proxy','Watchdog' | ForEach-Object { Unregister-ScheduledTask -TaskName "Mnemostroma $_" -Confirm:$false }
```

Do not stop the daemon with `Stop-ScheduledTask`: it is killed at once and loses what was not saved.

**GUI:**
```powershell
taskschd.msc
```

Then navigate to: Task Scheduler Library → Mnemostroma Daemon

## Details

- User-level task (visible only to current user)
- Trigger: At logon (on user login)
- Restart: after a crash, in one minute
- Channel: named pipe `\\.\pipe\mnemostroma`
- Logs: `daemon.log`, `proxy.log`, `watchdog.log` in `%USERPROFILE%\.mnemostroma`
