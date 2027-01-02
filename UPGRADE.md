## v2.7.1

### The NER model leaves the memory when nobody is writing

The model that recognises names, technologies and dates is unloaded after ten minutes without new messages and comes back
with the next one, which takes about a second longer. Nothing to change in the settings. To keep it loaded, set
`resources.ner_idle_unload_min` to 0 in `config.json` and restart the daemon.

## v2.7.0

### Full texts are kept, the database grows faster

The text of a note used to be erased after 30 days without use. Now it stays. Texts erased before do not come back. At
60–100 exchanges a day expect roughly half a gigabyte a year, and the same again for each of the two daily copies.

### A new dependency

`sentencepiece` comes with the update. Where it cannot be installed, Mnemostroma uses the old tokenizer, which takes about
220 MB more.

### Nothing listens on port 8764 any more

The HTTPS interception that decrypted the traffic of opencode is removed.

- **If `HTTPS_PROXY=http://127.0.0.1:8764` is set globally** (shell profile, systemd unit, desktop
  launcher, settings of a tool), remove it. Otherwise the programs that use it lose the network. Also remove
  `NODE_EXTRA_CA_CERTS` if it points to `~/.mnemostroma/mitm-ca-cert.pem`.
- **Run `mnemostroma setup` once** after the update. It replaces an old `~/.local/bin/mnemo-opencode`
  made by an earlier setup with a script that only starts opencode.

### Long notes from before the summer

Notes over about 1500 characters stored by old versions have one vector, of their beginning only. To split them, with the
daemon stopped (a copy of the database is made first; a few seconds per note, up to a minute for a very long one):

```bash
mnemostroma off
~/.mnemostroma/venv/bin/python3 -m mnemostroma.tools.reembed --parts
mnemostroma on
```

### Settings that no longer do anything

The sections `anchor_guardian`, `open_loop`, `associative_surfacing`, `temporal_retrieval`, `urgency_pulse` and `session_closure` of `config.json` and the key `precision_guard.ram_cap`.
They may stay in the file. `precision_guard.enabled` still switches the record of exact values on and off.

### A new service: `mnemostroma-direct`

It keeps Claude Code connected while the proxy on port 8767 is down. Run `mnemostroma service install` once, then
`mnemostroma on`. Without it `mnemostroma claude on` works, but Claude Code has no connection while the proxy is down.

### opencode conversations are recorded by default

The daemon reads finished exchanges (your message and the answer) from the history of the local opencode
server. Only messages written after its first start are taken. Results of tools are kept as content, found with
`content_search`; of files only the names are kept.

To switch it off, or to leave out folders with their subfolders:

```bash
mnemostroma config set opencode.capture false
mnemostroma config set opencode.exclude_directories '["~/work/private"]'
```

The same keys are in the `opencode` section of `~/.mnemostroma/config.json`. `config set` restarts a running
daemon; after editing the file, restart it yourself (`mnemostroma off`, `mnemostroma on`).

### Claude Code is recorded through the proxy, if you switch it on

```bash
mnemostroma service install   # the proxy must no longer stop together with the daemon
mnemostroma claude on
```

This writes `HTTPS_PROXY`, `NO_PROXY` and `NODE_EXTRA_CA_CERTS` to the `env` section of
`~/.claude/settings.json`; `mnemostroma claude off` puts back what was there. Run `mnemostroma setup` to
renew the `mnemo` launcher: the old one sends Claude Code to the proxy the older way, which records only answers.

### The old certificate (optional, your decision)

The certificate "Mnemostroma MITM CA" is no longer needed. If you added it to the system trust store, it
stays there until you remove it; Mnemostroma does not do it. None of these commands were tested for this
release. The file names assume it was added as `mnemostroma-mitm-ca.crt`.

```bash
# Debian, Ubuntu
sudo rm /usr/local/share/ca-certificates/mnemostroma-mitm-ca.crt
sudo update-ca-certificates --fresh

# Fedora, RHEL
sudo rm /etc/pki/ca-trust/source/anchors/mnemostroma-mitm-ca.crt
sudo update-ca-trust

# macOS (system keychain)
sudo security delete-certificate -c "Mnemostroma MITM CA" /Library/Keychains/System.keychain
```

```powershell
# Windows, as Administrator (for the current user only: add -user before -delstore)
certutil -delstore Root "Mnemostroma MITM CA"
```

A browser's own certificate store is separate. The key `~/.mnemostroma/mitm-ca-key.pem`, the certificate
`mitm-ca-cert.pem` and the folder `mitm_certs/` also stay on disk. Do not remove the certificate of the
Claude Code proxy (port 8767): it is still in use.

---


### What changed for you

New in v2.6.14:

- **Linux: the daemon stops cleanly even right after its start.** Before, it could hang for 30 seconds and
  be killed. The update is recommended on Linux; on Windows and macOS nothing changes.
- The installation on Fedora, RHEL, AlmaLinux and Rocky Linux is documented.

If you come from v2.6.12 or earlier, also:

- **Only the last two automatic copies of the database are kept.** About a minute after the first start
  the older ones are deleted: files named `mnemo_<date>_<time>.db` in `~/.mnemostroma/backups`. Move a copy
  you want to keep to another directory before the update.
- **One copy a day is the new default, but your interval stays as it was** (3 hours by default). The step
  `mnemostroma db-dump-time 24` below changes it. Without it the two copies cover only a few hours.

If you come from v2.6.11 or earlier, also:

- **Search by meaning works again in installations made since 15 December 2026.** Updating replaces the
  incompatible `tokenizers` 1.0. Notes saved meanwhile need one more command after the update, with the
  daemon stopped: `~/.mnemostroma/venv/bin/python3 -m mnemostroma.tools.reembed`.
- **Python 3.12, 3.13 or 3.14 is required.** 3.15 is not supported yet.
- **macOS and Windows: `mnemostroma service install` registers the autostart** of the daemon, the proxy
  and the watchdog. On Windows run it as Administrator.

If you come from v2.6.10 or earlier, also:

- **Every web chat has its own address** and signs in with OAuth: copy it from the tray or from the
  output of `mnemostroma tunnel start`. An old Claude connector with `/sse` keeps working;
  `/mcp/claude` replaces it.
- **A sign-in is approved with one button** on the computer where Mnemostroma runs. The secret from
  `~/.mnemostroma/oauth_consent_secret` is needed only on another device.
- **Serveo needs a free account for a permanent address.** Without it a tunnel lasts 10 minutes.
  Steps: `docs/tunnel/TUNNEL_SETUP.md`.
- **The tray no longer stops with the daemon.** `mnemostroma service install` installs the new unit.
- **The extension is 1.4.0.** The daemon updates its files; reload it in the browser.

If you come from v2.6.6 or earlier, also:

- **OAuth clients (Claude.ai, ChatGPT, Perplexity) must be approved once.**
- **Links with a token in the URL stop working through the tunnel.** Copy a new link from the tray,
  the extension or `/mcp-config`. Local clients (`127.0.0.1`) keep working.
- **A custom domain in front of ports 8765 or 8768** must be listed in `MNEMO_ALLOWED_HOSTS`.
- **Adapters started by hand listen on 127.0.0.1** unless a host is given.
- **`mnemostroma run` refuses to start next to a running daemon** instead of killing it.
- **The first start adds a word index to the database.** It takes about a second and a few MB.

### Migration steps

Back up first, then update the package and the service files:

```bash
mnemostroma tunnel stop
mnemostroma off
cp -a ~/.mnemostroma/mnemostroma.db ~/.mnemostroma/mnemostroma.db.bak-2.7.1
~/.mnemostroma/venv/bin/pip install -U "mnemostroma @ git+https://github.com/GG-QandV/mnemostroma.git@v2.7.1"
mnemostroma service install     # keeps a .bak of unit files that differ
mnemostroma db-dump-time 24     # one copy of the database a day
mnemostroma on
mnemostroma status
```

Then:

1. Reload the extension on the browser's extensions page, then the open chat tabs.
2. If you ever used the tunnel, delete `~/.mnemostroma/adapter.log` and rotate the tokens: stop
   Mnemostroma, delete `~/.mnemostroma/sse_token` and `~/.mnemostroma/tunnel_token`, start it again
   and update your clients.
3. Optional, to mask credentials in older records (it backs up both databases, the daemon must be
   stopped): `~/.mnemostroma/venv/bin/python3 -m mnemostroma.tools.mask_history --dry-run`, then
   without `--dry-run`.

To go back, install the previous tag. The word index does not disturb older versions.

---

## Upgrading to v2.6.6

### What changed

- **Public MCP routes are fail-closed.** `/mcp` and `/mcp/chatgpt` accept OAuth tokens only;
  a Bearer token on those routes now returns 401. `/sse` and `/messages/` still accept OAuth
  or Bearer, and `/mcp/grok` still accepts a Bearer token in the query string. Clients that
  connected to `/mcp` without a token must register through the OAuth flow.
- **HTTP Read adapter (port 8762) requires auth.** Requests without a valid token are
  rejected, and error responses no longer echo internal details.
- **`ctx_bridge` actually writes the handoff.** The JSONL handoff and the session brief are
  persisted and indexed; a call that used to report success without storing anything now
  stores data.
- **Watchdog verdict.** The daemon is restarted only after three consecutive stale checks,
  heartbeat writes are atomic, and the proxy is probed with a live HTTP request instead of a
  TCP connect.
- **`mnemostroma off` grace is 30 s** (was 5 s) before SIGKILL, so an in-flight write can
  finish.
- **Tray** shows provider URLs while the tunnel is STALE and reaps spawned children.
- **RAM:** working set is ~100MB daemon RSS (at ~200 sessions); peak budget is 1050MB
  (`ram_budget_mb`, live deployment). Keep at least 2GB free for headroom — the OS cap
  `MemoryMax=1800M` lives in the systemd drop-in, not in the app config.

### Migration steps

```bash
pip install -U "mnemostroma @ git+https://github.com/GG-QandV/mnemostroma.git@v2.6.6"
```

A single `restart mnemostroma-daemon` is NOT enough: proxy, tunnel and tray would stay
on the old code, and the live watchdog unit (`BindsTo=daemon`) would remain stopped
after the restart. Stop the full stack watchdog-first, then start it daemon-first:

```bash
systemctl --user stop mnemostroma-watchdog.service
systemctl --user stop mnemostroma-ui.service
systemctl --user stop mnemostroma-tunnel.service
systemctl --user stop mnemostroma-proxy.service
systemctl --user stop mnemostroma-daemon.service
mnemostroma off        # pidfile cleanup, no-op if already stopped
mnemostroma status     # must report stopped

systemctl --user start mnemostroma-daemon.service
sleep 3; curl -s http://127.0.0.1:8762/health
systemctl --user start mnemostroma-proxy.service mnemostroma-tunnel.service mnemostroma-ui.service
systemctl --user start mnemostroma-watchdog.service   # last: it reacts to a missing daemon
sleep 5 && mnemostroma status
```

No data migration is required. If a client used `/mcp` without a token, configure OAuth —
see "Remote MCP — Web Chat Integration" in `README.md`.

---

## Upgrading to v2.6.5

### Что изменилось

- **NER-модель заменена** на `gliner_small-v2.5`: русский и украинский вместо их
  отсутствия, 19 проверенных языков, 6 типов сущностей вместо 4.
- **Длинные тексты больше не обрезаются** на 512 токенах: текст режется на чанки,
  каждый получает свой вектор в индексе.
- Скачивание моделей выросло с 270 до 336 MB.

### Порядок обновления — install-models обязателен

```bash
mnemostroma off
mnemostroma install-models        # скачает новую модель
mnemostroma on
mnemostroma status
```

**Почему одного `off && on` недостаточно.** Демон читает манифест моделей не из
пакета, а из `~/.mnemostroma/models_manifest.json`. До этой версии обновление пакета
оставляло там старый манифест: код новый, модели прежние, и ничего об этом не
сообщало. Теперь манифест обновляется сам при смене версии (старый сохраняется рядом
как `models_manifest.json.<версия>.bak`), а старт демона останавливается с понятной
ошибкой, если файлов моделей не хватает.

Если обновляетесь с версии, которая этого ещё не умела, первый раз нужен флаг:

```bash
mnemostroma install-models --force
```

### Накопленная память

Чанкинг работает для **новых** сессий. Уже сохранённая память остаётся
проиндексированной по-старому — одним вектором на сессию. Скрипт переэмбеддинга
истории готовится отдельно.

### Откат на прежнюю NER-модель

В `~/.mnemostroma/models_manifest.json` вернуть бандл `distilbert-ner` и запись
`active_models.ner`, затем `mnemostroma install-models` и перезапуск. Код прежней
модели (`engine: "bert"`) остаётся в пакете — откат это правка манифеста, не кода.

---

## Upgrading to v2.5.4

### What changed
- SSE и HTTP адаптеры теперь запускаются **внутри daemon** — отдельные процессы и systemd-юниты больше не нужны.
- `mnemostroma-sse.service` — устарел, не устанавливается автоматически.
- `mnemostroma-http.service` — удалён.
- Команды `mnemostroma sse` и `mnemostroma http` сохраняются для debug/standalone режима.
- Версия 2.3.2, убрана метка Beta.

### Migration steps

**Если использовали `mnemostroma-sse.service` или запускали адаптер вручную:**
```bash
systemctl --user stop mnemostroma-sse
systemctl --user disable mnemostroma-sse
mnemostroma off && mnemostroma on
```
SSE и HTTP стартуют автоматически внутри daemon.

**Если хотите отключить embedded SSE или HTTP:**
```bash
mnemostroma config set sse.autostart false
mnemostroma config set http.autostart false
```

**Если не использовали отдельные адаптеры** — никаких действий не нужно. Запустите `bash scripts/update.sh` как обычно.

---

## Upgrading to v2.3.1

### What changed
- `mnemostroma tunnel` now uses **Cloudflare Tunnel** instead of Serveo SSH.
  Serveo support is removed.
- A new `mnemostroma-tunnel.service` systemd unit replaces `mnemostroma-serveo.service`.
- New port **8769** for the MCP OAuth Adapter (does not conflict with existing ports).

### Migration steps

**If you used Serveo (`mnemostroma-serveo.service`):**
```bash
# Stop and disable the old unit
systemctl --user stop mnemostroma-serveo
systemctl --user disable mnemostroma-serveo

# Install the new tunnel unit
mnemostroma service install --component tunnel

# Start
mnemostroma tunnel start
```

**If you didn't use Serveo** — no action needed. Run `bash scripts/update.sh` as usual.

---

## Upgrading to v2.2.7

No breaking changes. The browser extension is automatically updated to v1.0.5
during `mnemostroma setup` or via `mnemostroma install-extension`.

**New in extension v1.0.5:**
- Grok (xAI / grok.com) adapter added
- ES modules architecture (replaces legacy bundle)
- Improved badge health check

If your extension was loaded from `~/.mnemostroma/extension/` (Simple Path),
run:
```bash
mnemostroma install-extension
# then reload the extension in your browser
```

---

## Upgrading to v1.11.1 (Previous)

This is a **stability patch** for the installer pipeline. No schema migrations required.

### Steps to Upgrade

**From v1.11.0 via GitHub:**
```bash
bash <(curl -fsSL https://raw.githubusercontent.com/GG-QandV/mnemostroma/main/scripts/install-daemon.sh)
```

**From local clone:**
```bash
git pull origin main
~/.mnemostroma/venv/bin/pip install --upgrade "mnemostroma[all] @ git+https://github.com/GG-QandV/mnemostroma.git"
mnemostroma off && mnemostroma on
```

**What changed:**
- Installer no longer crashes with `FileNotFoundError: models_manifest.json` on fresh installs
- `bash <(curl ...)` mode no longer fails with `/dev/fd/linux/install.sh: No such file or directory`
- Editable dev installs are now preserved across `install-daemon.sh` re-runs

No configuration changes. No DB migration needed.

### Do I need to run `mnemostroma service install`?

| Situation | Required? |
|---|---|
| Your v1.11.0 daemon was working normally | ❌ Not required |
| Your install failed with `/dev/fd/linux/install.sh: No such file or directory` | ✅ Required — your unit files were never written |
| Fresh install on a new machine | ✅ Called automatically by the installer |
| You want to refresh unit files to latest templates | ✅ Optional but safe (idempotent) |

`mnemostroma service install` is always safe to run — it is fully idempotent and will not affect your data or configuration.

---
# Mnemostroma Upgrade Guide

## Upgrading to v1.11.0

This version introduces **Content Branch automation** (Mechanism #12) and **Exact Time search** capabilities.

### Steps to Upgrade

1. **Update code:**
   ```bash
   git pull origin main
   ```
2. **Restart services:**
   ```bash
   mnemostroma off
   mnemostroma on
   ```

## Upgrading to v1.8.5 (Recommended)

This version is a critical stability release that unifies the single-daemon architecture and stabilizes service management.

### Steps to Upgrade

1. **Stop existing services:**
   ```bash
   mnemostroma off
   ```
2. **Clean up lingering processes:**
   ```bash
   python3 scripts/clean-zombies.py
   ```
3. **Update code and dependencies:**
   ```bash
   git pull origin main
   pip install -e ".[all]"
   ```
4. **Re-install systemd services:**
   ```bash
   mnemostroma service install
   ```
5. **Start:**
   ```bash
   mnemostroma on
   ```

### Major Changes Since v1.8.0

- **Hexagonal Architecture**: If you use custom adapters, note that the storage layer is now strictly decoupled via Ports.
- **Service Management**: `mnemostroma service install` is now the universal command for Linux, macOS, and Windows.
- **RAM Baseline**: Baseline RSS is ~420MB. Ensure your machine has at least 1GB available for peak usage.

---
[Back to README.md](./README.md)
