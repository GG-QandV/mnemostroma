# Quick Start — Mnemostroma v2.6.10

## Update

```bash
mnemostroma tunnel stop
mnemostroma off
cp -a ~/.mnemostroma/mnemostroma.db ~/.mnemostroma/mnemostroma.db.bak-2.6.10
~/.mnemostroma/venv/bin/pip install -U "mnemostroma @ git+https://github.com/GG-QandV/mnemostroma.git@v2.6.10"
mnemostroma service install     # keeps a .bak of unit files that differ
mnemostroma on
```

## Check

```bash
mnemostroma status                          # Daemon: running
curl -s http://127.0.0.1:8762/health        # "status":"ok"
```

## After the update

1. Extension: `mnemostroma install-extension`, then reload it on the extensions page and reload the
   open chat tabs.
2. OAuth clients: open the connector again and enter the secret from
   `~/.mnemostroma/oauth_consent_secret`.
3. Clients with a token in a tunnel link: copy the new link from the tray or the extension.
4. If you ever used the tunnel: delete `~/.mnemostroma/adapter.log` and rotate the tokens, see
   `UPGRADE.md`.

## Go back

```bash
mnemostroma off
~/.mnemostroma/venv/bin/pip install "mnemostroma @ git+https://github.com/GG-QandV/mnemostroma.git@v2.6.6"
mnemostroma on
```
