# Mnemostroma Remote Tunnel Setup Guide

This guide explains how to connect Mnemostroma to web-based AI chats
(Claude.ai, ChatGPT, Perplexity, Gemini, Grok) through a Serveo or Cloudflare tunnel.

---

## Для нетехнических пользователей (For non-technical users)

**Что такое туннель и зачем он мне нужен?**

Обычно Мнемострома работает незаметно на вашем компьютере и общается с программами, которые установлены на этом же компьютере (например, VS Code или Claude Code). Для этого интернет не нужен.

Но с веб-чатами всё иначе. Когда вы открываете сайт Claude.ai или ChatGPT в браузере, сам искусственный интеллект работает на удаленных серверах (в облаке), а не на вашем компьютере. Эти облачные серверы не могут «увидеть» то, что запущено у вас на компьютере под адресом `localhost`. 

**Туннель — это безопасный временный мост.** Он создает специальный публичный интернет-адрес, который указывает прямо на вашу локальную Мнемострому. Облачный ИИ обращается по этому адресу, получает доступ к инструментам памяти, и вы можете пользоваться памятью Мнемостромы прямо в веб-интерфейсе вашего любимого чата!

**Это безопасно?**

- **Полное шифрование:** Все данные между веб-чатом и вашим компьютером надежно шифруются с помощью протокола HTTPS. Расшифровать их может только поставщик туннеля (Serveo или Cloudflare), который передаёт их вам.
- **Только запросы к памяти:** Через туннель проходят только запросы к инструментам памяти (например, «какое решение мы приняли на прошлой неделе?»).
- **Полный контроль:** Вы можете в любой момент мгновенно остановить туннель одной командой: `mnemostroma tunnel stop`.
- **Изоляция доступа:** Без входа подключиться нельзя: нужен секрет из `~/.mnemostroma/oauth_consent_secret` или отдельный токен туннеля (`tunnel_token`). Смена секрета отзывает все прежние входы; локальная работа в VS Code при этом не пострадает.

---

## Prerequisites (Предварительные требования)

- Установленная и запущенная Мнемострома версии **v2.3.0+** (`mnemostroma on`)
- Установка выполнена с поддержкой SSE (пакет `[sse]` или `[all]`)
- Активное подключение к интернету (для работы туннеля); для Serveo — программа `ssh`

---

## Quick Setup (Быстрая настройка)

```bash
mnemostroma on             # Запуск демона, если еще не запущен
mnemostroma tunnel start   # Запуск туннеля и OAuth-адаптера
```

По умолчанию используется Serveo. Для Cloudflare: `mnemostroma tunnel start --provider cloudflare`, при первом
запуске скачается `cloudflared` (около 35 МБ) в `~/.mnemostroma/bin/`.

Команда напечатает публичный адрес туннеля и отдельный URL для каждого чата. Те же адреса есть в
трее: **Tunnel →** чат **→ Copy URL**.

---

## Подключение чатов (Connecting each chat)

Для всех чатов одинаково: у каждого **свой путь** в адресе, вход — **OAuth**, поля Client ID и
Client Secret пустые, транспорт — **Streamable HTTP**. На открывшейся странице входа
нажмите **Approve on this computer**, затем **Allow**; с другого устройства введите секрет из файла
`~/.mnemostroma/oauth_consent_secret`. Подробно и с условиями по тарифам:
[TRAY_PROVIDER_CONNECT_GUIDE.md](../integration/connectors/TRAY_PROVIDER_CONNECT_GUIDE.md).

| Чат | URL (пример) | Где добавить |
|---|---|---|
| **Claude.ai** | `https://abc123.trycloudflare.com/mcp/claude` | Customize → Connectors → Add → Custom → Web |
| **ChatGPT** | `https://abc123.trycloudflare.com/mcp/chatgpt` | https://chatgpt.com/plugins → + → Add custom MCP server → Create as a plugin → установить плагин |
| **Perplexity** | `https://abc123.trycloudflare.com/mcp` | Plugins → Add custom → Add MCP connector → Remote, затем пройти вход в карточке коннектора |
| **Gemini** | `https://abc123.trycloudflare.com/mcp/gemini` | Connected apps → custom app (английский интерфейс, History включена) |
| **Grok** | `https://abc123.trycloudflare.com/mcp/grok` | https://grok.com/connectors → New Connector → Custom |

Если Grok просит токен вместо входа, его покажет `mnemostroma tunnel status`.

> ⚠️ **Важное примечание:** Бесплатный адрес Cloudflare (`trycloudflare.com`) меняется при каждом запуске туннеля. Если вы хотите получить постоянный адрес, ознакомьтесь с разделом [Постоянный адрес туннеля](#permanent-url).

---

<a id="permanent-url"></a>
## Permanent URL (Постоянный адрес туннеля)

**Serveo (обычный вариант, свой домен не нужен).** Без аккаунта туннель Serveo живёт 10 минут, а потом
переподключается, иногда с другим адресом. Один раз настройте бесплатный аккаунт:

1. Создайте ключ только для Serveo: `ssh-keygen -t ed25519 -N "" -f ~/.ssh/id_serveo`. Мнемострома возьмёт его
   сама, другие ваши ключи Serveo не увидит.
2. Добавьте открытую часть (`~/.ssh/id_serveo.pub`) на https://console.serveo.net/ssh/keys.
3. Остановите туннель и запустите с именем, оно сохранится:

```bash
mnemostroma tunnel stop
```

```bash
mnemostroma tunnel start --subdomain my-name
```

Serveo закрывает адрес, через который долго нет запросов. Туннель сам обращается к нему раз в 25 минут и
подключается заново, если адрес перестал отвечать.

При первом открытии страницы входа браузер покажет предупреждение Serveo: нажмите кнопку продолжения, вход
пойдёт дальше сам. Адрес временного туннеля содержит ваш IP-адрес, у туннеля с именем его там нет.

**Свой домен в Cloudflare (для тех, у кого он есть).** Нужны домен в аккаунте Cloudflare и `cloudflared` как системная служба:

```bash
cloudflared tunnel login
```

```bash
cloudflared tunnel create mnemostroma
```

```bash
cloudflared tunnel route dns mnemostroma mnemo.example.com
```

В настройках туннеля (`config.yml`) направьте домен на адаптер, порт **8769**:

```yaml
tunnel: <tunnel-id>
credentials-file: /home/<user>/.cloudflared/<tunnel-id>.json
ingress:
  - hostname: mnemo.example.com
    service: http://localhost:8769
  - service: http_status:404
```

```bash
sudo cloudflared --config ~/.cloudflared/config.yml service install
```

Затем укажите адрес Мнемостроме в `~/.mnemostroma/tunnel_config.json` и запустите `mnemostroma tunnel start`:

```json
{"provider": "cloudflare", "public_url": "https://mnemo.example.com", "port": 8769}
```

Не направляйте домен на порты 8765 и 8768: там нет входа через OAuth.

**Bot Fight Mode** в Cloudflare не пропускает регистрацию ChatGPT. На бесплатном тарифе исключить один путь
нельзя, режим выключается для всего домена (Security → Settings).

---

## Autostart (Автозапуск туннеля при старте системы)

Вы можете зарегистрировать туннель как фоновую службу, чтобы он запускался автоматически при старте компьютера:

```bash
mnemostroma service install --component tunnel
```

Туннель будет запускаться при входе в систему.

---

## Устранение неполадок (Troubleshooting)

| Проблема (Problem) | Возможная причина (Cause) | Способ решения (Fix) |
|---|---|---|
| Ошибка `cloudflared download failed` | Нет интернета или неподдерживаемая ОС | Проверьте подключение. Установите `cloudflared` вручную (инструкция ниже). |
| Адрес URL не появляется после запуска | `cloudflared` запускается слишком медленно | Подождите 30 секунд. Если не помогло, перезапустите туннель: `mnemostroma tunnel stop && mnemostroma tunnel start`. |
| Нет адреса, `remote port forwarding failed` | Имя Serveo занято (в том числе вторым вашим туннелем) или открыто больше трёх туннелей | Закройте лишний туннель или выберите другое имя: `mnemostroma tunnel start --subdomain other-name`. |
| Чат не может подключиться | Адрес туннеля изменился после перезапуска | Запустите `mnemostroma tunnel status`, скопируйте новый URL и обновите его в настройках чата. |
| Ошибка `401 Unauthorized` | Вход не завершён или устарел; в Grok — неверный токен | Пройдите вход в чате заново. Для токена: `mnemostroma tunnel status`, скопируйте полностью. |
| Ошибка `404 Not Found` | В адресе нет пути чата | Возьмите полный URL из таблицы выше или из трея. |
| Не открывается окно OAuth | Браузер заблокировал всплывающее окно | Разрешите всплывающие окна для сайта чата и начните вход заново. |

### Manual cloudflared install (Ручная установка cloudflared)

Если автоматическое скачивание завершилось с ошибкой:
```bash
# Для Linux x64
curl -L https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64 \
  -o ~/.mnemostroma/bin/cloudflared
chmod +x ~/.mnemostroma/bin/cloudflared
```

---

## Developer reference

See [Developer Guide below](#developer-guide) or `src/mnemostroma/integration/tunnel/`.

---

## Developer Guide

### Architecture

```
Web Chat (Claude.ai / ChatGPT / Perplexity / Gemini / Grok)
        │ HTTPS
        ▼
Tunnel  ←── ssh (Serveo) or cloudflared
        │ HTTP localhost:8769
        ▼
mcp_oauth_adapter.py  (Starlette, port 8769)
  ├── /.well-known/oauth-authorization-server   RFC 8414
  ├── /.well-known/oauth-protected-resource     RFC 9728
  ├── /register   DCR
  ├── /authorize  PKCE S256
  ├── /token      code → access_token
  ├── /mcp, /mcp/<chat>   Streamable HTTP, served here
  └── /sse, /messages/    SSE proxy → :8765 (old Claude connectors)
        │
        └── Mnemostroma daemon
```

### Key files

| File | Role |
|---|---|
| `src/mnemostroma/integration/mcp_oauth_adapter.py` | Starlette OAuth gateway, port 8769 |
| `src/mnemostroma/integration/tunnel/manager.py` | Tunnel + adapter lifecycle |
| `src/mnemostroma/integration/tunnel/token.py` | `tunnel_token` generation and isolation |
| `src/mnemostroma/integration/tunnel/providers/serveo.py` | SSH tunnel through Serveo (default) |
| `src/mnemostroma/integration/tunnel/providers/cloudflare.py` | cloudflared download + process |
| `src/mnemostroma/service_templates/linux/mnemostroma-tunnel.service` | systemd unit |
| `src/mnemostroma/cli/commands.py` | CLI `tunnel start/restart/stop/status` |

### Token isolation

| Token | File | Used by | Scope |
|---|---|---|---|
| `sse_token` | `~/.mnemostroma/sse_token` | Claude Desktop, Claude Code, IDE adapters | Local only |
| `tunnel_token` | `~/.mnemostroma/tunnel_token` | Claude and Grok when they do not use OAuth | Internet-facing |

Revoking `tunnel_token` (delete + restart) does not affect local connections.

### OAuth flow (every chat)

```
Chat server
  0. POST /mcp/<chat>  → 401, WWW-Authenticate names the metadata (RFC 9728)
  1. GET /.well-known/oauth-authorization-server   → metadata (RFC 8414)
  2. POST /register                                → client_id + secret (DCR)
  3. GET /authorize?code_challenge=<S256>          → consent page; the owner's secret
                                                     gives a redirect with ?code=...
  4. POST /token  code + code_verifier             → access_token (30 min) + refresh_token
                                                     (30 days from the last use)
  5. POST /mcp/<chat>
     Authorization: Bearer <access_token>          → tools
```

Approved clients and token hashes are kept in `~/.mnemostroma/oauth_state.json` and survive a
restart. A new consent secret withdraws every approval.

### Adding a new provider

1. Create `src/mnemostroma/integration/tunnel/providers/<name>.py`
   with `ensure_<name>()` and `start_tunnel(port)` async functions
   matching the `cloudflare.py` interface
2. Add to `manager.py` provider dispatch:
   ```python
   if provider == "cloudflare":
       tunnel_proc, url = await start_tunnel(port=ADAPTER_PORT)
   elif provider == "your_provider":
       tunnel_proc, url = await your_provider.start_tunnel(port=ADAPTER_PORT)
   ```
3. Add CLI `--provider` option in `commands.py`

### Running tests

```bash
# New tunnel tests only
pytest tests/test_tunnel_token.py \
       tests/test_mcp_oauth_adapter.py \
       tests/test_tunnel_manager.py -v
```
