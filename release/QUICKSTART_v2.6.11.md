# Quick Start — Mnemostroma v2.6.11

## Update

```bash
mnemostroma tunnel stop
mnemostroma off
cp -a ~/.mnemostroma/mnemostroma.db ~/.mnemostroma/mnemostroma.db.bak-2.6.11
~/.mnemostroma/venv/bin/pip install -U "mnemostroma @ git+https://github.com/GG-QandV/mnemostroma.git@v2.6.11"
mnemostroma service install     # keeps a .bak of unit files that differ
mnemostroma on
```

## Check

```bash
mnemostroma status                          # Daemon: running
curl -s http://127.0.0.1:8762/health        # "status":"ok"
```

Reload the extension on the browser's extensions page (version 1.4.0), then the open chat tabs.

## Connect a web chat

1. Once, for a permanent address:

   ```bash
   ssh-keygen -t ed25519 -N "" -f ~/.ssh/id_serveo
   ```

   Add `~/.ssh/id_serveo.pub` to a free account at https://console.serveo.net/ssh/keys.
2. `mnemostroma tunnel start --subdomain <your-name>`
3. Copy the URL of your chat from the output or the tray and add it to the chat. Authentication: **OAuth**.
4. On the page that opens press **Approve on this computer**, then **Allow**. Serveo may show its own
   warning first: continue.

Per chat: `docs/integration/connectors/TRAY_PROVIDER_CONNECT_GUIDE.md`.

## Go back

```bash
mnemostroma tunnel stop
mnemostroma off
~/.mnemostroma/venv/bin/pip install "mnemostroma @ git+https://github.com/GG-QandV/mnemostroma.git@v2.6.10"
mnemostroma on
```
