# Adding a New Proxy Client

> **Obsolete (2026-12-27).** The interception on port 8764, the client registry and the `mitm_proxy` config
> section are removed from the code; nothing described below can be configured. See
> [ADR-007](../adr/ADR-007-opencode-history-reader.md) and, for users, [UPGRADE.md](../../UPGRADE.md).
> The text is kept as history.

**Scope:** Mnemostroma scoped MITM/passthrough proxy (ADR-005, port :8764)
**Audience:** Operator / developer adding a client to the Client Registry.

---

## Overview

The proxy only intercepts (MITM) traffic for explicitly registered clients.
Everything else is either tunneled transparently (`passthrough`, the default)
or rejected with an explicit HTTP 502 (`reject`). This is what eliminates the
`000` (bare connection reset) symptom caused by a global `HTTPS_PROXY`.

Adding a client is a **configuration operation** — no proxy code changes are
required, as long as a reusable `inject_hook` exists for the response protocol.

---

## 1. Decide the capture mode

| Mode | Behavior | When to use |
|---|---|---|
| `intercept` | TLS MITM + decrypt + `inject_hook` + forward | You need Observer capture / response inspection for this host |
| `passthrough` | Transparent TCP tunnel, TLS untouched | You only need the host to work through the proxy without interception |

If you need a new response protocol (not Anthropic/OpenAI/Gemini), you must
first implement a new `inject_hook` — the routing/matching logic does not change.

---

## 2. Add the client to the registry

Edit the `mitm_proxy.clients[]` section of `~/.mnemostroma/config.json`
(`config_default.json` in the repo is the shipped default):

```json
{
  "mitm_proxy": {
    "host": "127.0.0.1",
    "port": 8764,
    "unmatched_host_action": "passthrough",
    "clients": [
      {
        "client_id": "my-new-client",
        "match_hosts": ["api.myprovider.com"],
        "capture_mode": "intercept",
        "inject_hook": "mnemostroma.observer.pipeline.on_anthropic_response",
        "enabled": true,
        "description": "My new client — what it does"
      }
    ]
  }
}
```

### Host matching rules

- **Exact match** (`"api.myprovider.com"`) always wins over any wildcard.
- **Wildcard** (`"*.myprovider.com"`) matches any subdomain, but **not** the bare
  domain without a dot (`"notmyprovider.com"` does not match `"*.myprovider.com"`).
- If several wildcards match, the **most specific** (longest suffix) wins.
- Matching is case-insensitive.
- One `target_host` resolves to exactly one client or none — overlapping patterns
  claimed by different clients are a **config validation error** at load time.

---

## 3. Validate before restart

The config is validated at load time (fail-fast, before any socket is opened).
An invalid config makes the proxy fall back to legacy behavior with a warning —
it does not crash the process.

To validate manually:

```bash
python - <<'EOF'
from pathlib import Path
from mnemostroma.proxy.validation import load_mitm_proxy_config_from_file
cfg = load_mitm_proxy_config_from_file(Path.home() / ".mnemostroma/config.json")
print("OK:", cfg)
EOF
```

Validation rejects:
- Reserved ports (`8762, 8765, 8766, 8767, 8768, 8780`)
- Non-loopback bind host (only `127.0.0.1`, `::1`, `localhost`)
- Empty `match_hosts`
- `intercept` without `inject_hook`
- Host-pattern collisions between clients
- Credential-like keys (`api_key`, `authorization`, `token`, `secret`, `password`)

---

## 4. Restart the proxy

The proxy picks up `~/.mnemostroma/config.json` on start (the `mitm_proxy`
section). Restart the SSE adapter / daemon that hosts the MITM proxy:

```bash
mnemostroma off && mnemostroma on
```

To pass a config programmatically instead (e.g. embedded mode):

```python
from mnemostroma.integration.mnemo_mitm_proxy import set_proxy_config
set_proxy_config(cfg)  # validates fail-fast
```

---

## 5. Verify

1. Run your client through `HTTPS_PROXY=127.0.0.1:8764`.
2. Check the proxy logs for the connection line:
   ```
   proxy.connection client_id=my-new-client mode=intercept host=api.myprovider.com
   ```
3. If the host was **not** registered, you'll see:
   ```
   proxy.unmatched_host host=... action=passthrough
   ```
   That is the signal to either add a `ClientProfile` for it or investigate why
   this process is using our `HTTPS_PROXY` (it should use its own wrapper).

---

## Operational notes

- A host appearing in `proxy.unmatched_host_total` over 24h that *should* be an
  intercept client is a trigger to add a `ClientProfile` — not an incident.
- `unmatched_host_action=reject` (strict mode) should only be enabled after the
  registry is confirmed complete — it turns every unmatched host into an
  explicit HTTP 502.
- Passthrough traffic is **never** observable by the proxy (TLS terminates
  client→upstream directly); interception is a whitelist, passthrough is the
  default (ADR-005 §4).
