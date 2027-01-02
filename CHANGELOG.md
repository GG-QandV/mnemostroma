## Unreleased

### Fixed
- The proxy on port 8767 and the direct line could drop the end of an answer when a program had closed its side of the connection first. Claude Code's recorded connections through the proxy were not affected. A connection with one side closed now ends after ten minutes of silence.

## 2.7.1 — 2027-01-02

### Changed
- The NER model leaves the memory after ten minutes without new messages and comes back with the next one, which takes about a second longer. `resources.ner_idle_unload_min` sets the minutes, 0 keeps the model loaded.

### Fixed
- Windows: the removal left the task "Mnemostroma Direct" in the Task Scheduler (already in the published scripts).

## 2.7.0 — 2027-01-02

Conversations of opencode and Claude Code are recorded, full texts are kept for good, the search finds older notes, and
the daemon takes about half the memory. The HTTPS interception on port 8764 is gone. See
[UPGRADE.md](UPGRADE.md).

### Added
- The daemon records finished opencode exchanges, and the results of its tools except the content of files, from the history of the local opencode server. On by default; `opencode.capture` and `opencode.exclude_directories` control it.
- Claude Code, its desktop app included, is recorded through the proxy on port 8767: your messages, the answers and the results of tools. Switch it on with `mnemostroma claude on` (tested on Linux). `claude.capture` and `claude.exclude_directories` control it.
- Claude Code stays connected when that proxy is down: a small service, `mnemostroma-direct`, takes its port and passes the encrypted connection straight to Anthropic. Nothing is recorded meanwhile; a desktop notification says so. Run `mnemostroma service install` to get it.
- Results of tools are kept as content and found with `content_search`.

### Changed
- The proxy no longer adds memory to Claude's requests. `proxy.inject_memory` brings it back for clients that use `ANTHROPIC_BASE_URL`.
- The proxy keeps running when the daemon stops, and its `/health` answers 200 without the daemon.
- The tokenizer of the embedder is `sentencepiece`, the library its vocabulary was made for: 59 MB instead of 283 MB. New dependency, with ready packages for Linux, Windows and macOS. Where it is missing, the old tokenizer is used. Stored vectors stay valid.
- The recognition of names, technologies and dates uses `resources.onnx_intra_threads` (2) instead of every core: a third faster and a fifth of the CPU time.
- On Linux the daemon gives the memory of a model run back to the system at once. With the new tokenizer, the models under load take 650 MB at most instead of 1200 MB.

### Removed
- `mnemo` no longer switches to another provider when Anthropic is unreachable.
- The HTTPS interception on port 8764, its client registry (`mitm_proxy` in the config) and its certificate generation. Remove a global `HTTPS_PROXY=http://127.0.0.1:8764`. `mnemostroma setup` replaces an old `mnemo-opencode`. The old certificate is not removed.

### Fixed
- The full text of a note was erased after 30 days without use, even of a principle; its description, tags and exact values remained. Full texts are kept for good now. On a copy of a real memory the search put the right note in the first five in 94% of cases with the texts and in 49% without them. Texts erased before do not come back; the database grows faster.
- The health checks asked a memory tool whether the daemon is alive: a broken tool looked like a dead daemon, and about 8000 such calls a day made two thirds of the log. They ask the daemon itself now.
- Warnings about conflicts, open questions and changed values were collected on every message, but no agent has been able to read them since April. They are no longer made. What is stored and what `ctx_precision` returns has not changed.
- `<deadlines>` showed the id of a note instead of its text.
- A principle (kept in memory, first in the search) is made only of the user's own words, at most three a day; what an agent has read or repeated gets ordinary weight. Each sentence of a short message is compared with examples of standing rules in Russian, Ukrainian and English, so a rule is no longer lost next to the answer. Of the principles, the newest (a fifth of `resources.session_window_size`) are never evicted. `security.principle_confirmation_required` and `security.max_principles_per_session` take effect. `mnemostroma principles` lists them, `mnemostroma principles lower <id>` makes one an ordinary note.
- `python -m mnemostroma.tools.reembed --parts` splits long notes stored before long texts were split: the search by meaning knew only their beginning.
- Model files are compared with the hashes of the published ones: a wrong download is refused, a difference at start is reported in the log (`security.verify_models_on_bootstrap`).
- Reminders of deadlines and the farewell summary inside `ctx_active` are removed: they reached no agent.
- `ctx_semantic` and `ctx_recent` take the dates `after` and `before`, both days included: a question about a past day looks only at its notes. With the date among the words of the query the right older note was in the first five in 61% of cases, with the bounds in 89%.
- `content_search` can add up to three earlier decisions on the subject in a second block; the first block is unchanged. Off by default: `tool_hints.enabled` in `config.json`.
- Search put fresh notes before the right ones and halved the score of every note whose deadline was over, so an older note was often missing from the first five. On a copy of a real memory it is there in 94% of cases now (68% before). The settings `score.weight_*_search` take effect; the old values 0.6 / 0.3 / 0.1, which nothing read, are replaced by the new ones.
- After a restart the list of urgent things was empty: deadlines noted before it came back only when they were written again. It is restored from the database now.
- After a restart search missed the later parts of long notes outside the RAM window. All parts are loaded now.
- A start loaded the full window of sessions and dropped 30% of them at once. It loads what will be kept: principles and live deadlines first.
- A daemon whose event loop was stuck was never noticed, because its heartbeat went on. The watchdog now asks it a question and restarts it after two to three minutes without an answer.
- The watchdog took the last heartbeat of the previous daemon for a ready new one and warned about servers that had not started yet. It now warns about the MCP HTTP server too, and never about a server that is switched off.
- While the daemon was stuck, the watchdog also killed the proxy again and again, and with it the connection of Claude Code.
- After a cancelled request the proxy could take the reply to it for the reply to the next one. An error of a tool no longer costs a reconnect.
- A daemon that had been blocked for more than five seconds ended itself after it had recovered, and could lose what was not saved yet. It writes a warning now.
- The advice to raise `session_window_size` is gone, it rested on a wrong size of a session.
- The record of a stop in `logs.db` has the true reason and uptime and is no longer a warning.
- `logs.db` was never cleaned up, and the background worker logged an error every five minutes a day after the start. Entries older than 30 days are deleted now, and the file shrinks.
- The end of exchanges longer than about 27 thousand Cyrillic characters was not found by meaning. The limit is twice as high now (64 parts). Notes saved before are not changed.
- Any date or number like `3.5` or `1/2` in a text became a deadline in 24 hours. A coming date within 60 days is now a deadline on that very day; today's and past dates, versions and timestamps are none.
- A passed deadline stayed in the list of urgent things until the daemon was restarted.
- The record of an eviction from RAM named the memory limit as its reason even when it was the number of sessions. Passed deadlines and evictions are ordinary events and no longer warnings.
- The OAuth connector no longer tries to send `tools/list_changed` over a connection that is already closed.
- `content_search` returned what it had found in the order of the database and cut off the rest, so the best match was often missing. The nearest comes first now.
- The watchdog took a proxy without the TLS certificate for dead and killed it again and again.
- `anchor_replay` and other programs with a database of their own no longer read the history of opencode, which hid exchanges from the daemon.
- The vectors of the parts of a long note were lost, so search could miss text from its middle. Notes saved before are not changed.
- The `[user]` and `[assistant]` labels no longer get into descriptions and tags.
- The decision that a text does not need the NER model was ignored.
- Different conversations were marked as contradicting each other, which kept them in memory and could turn the tray icon yellow. Only decisions are compared now; the wrong marks are removed when the daemon starts.
- The retry queue keeps the role and time of a message, and marks it done only when it is on disk.

## 2.6.14 — 2026-12-27

Installation on Fedora and the RHEL family, and a clean stop on Linux.

### Fixed
- Linux: a daemon stopped about five seconds after its start hung for 30 seconds and was killed by systemd, so notes not yet saved could be lost.
- The README had no working commands for Fedora 45 and RHEL 9: their system Python (3.15 and 3.9) is not supported. It now names the packages: `sudo dnf install -y git-core python3.14`.
- The Linux installer says which command to run if git or a supported Python is missing.
- The hint about the system libraries of the tray icon names the packages for `dnf`, not only for `apt`.

## 2.6.13 — 2026-12-26

The daily copy of the database is made reliably.

### Fixed
- Automatic copies of the database were not made when the daemon was restarted more often than the interval. The time now counts from the last copy.

### Changed
- One automatic copy a day, the last two are kept. A new copy is verified before it replaces the oldest one. Older `mnemo_*.db` files in `~/.mnemostroma/backups` are removed.
- An existing installation keeps its interval (3 hours by default before). `mnemostroma db-dump-time 24` changes it.
- If the database has suddenly lost most of its sessions, the last full copy is kept.

## 2.6.12 — 2026-12-26

Installation works again: on every system with fresh libraries, and on Windows and macOS with autostart.

### Fixed
- A new installation got `tokenizers` 1.0 and search by meaning failed. The version is limited to below 1.
- Python 3.15, for which `onnxruntime` has no packages, is refused with a clear message. The installers look for 3.12, 3.13 or 3.14.
- The `pip` and `pipx` commands in the README did not work.
- macOS: the daemon did not start at login. `mnemostroma service install` now installs the LaunchAgents.
- Windows: the daemon could not open its named pipe, the watchdog and the proxy did not start, scheduled tasks were refused.
- Windows: `mnemostroma off` lets the daemon save its queue. Before, it was killed at once.
- Windows and macOS: `mnemostroma off` also stops the watchdog, which would start the daemon again.
- Windows: the installer no longer says "Done" after a failure.
- Linux: `install-daemon.sh` runs the setup and starts the daemon. Before, a new installation had no `config.json` and the daemon did not start.
- Windows: the uninstaller lets the daemon save its queue, closes the tray and reports when files stay.
- Intel Macs: libraries that still have packages for them are chosen.
- `mnemostroma on` waits for a daemon that is still stopping and starts a new one. Before, it said "already running" and nothing ran a second later.

## 2.6.11 — 2026-12-26

Web chats connect to the memory again, through Serveo as well, and the browser extension reads the
current sites. Updating is recommended for everyone who uses the tunnel or the extension.

### Fixed
- **fix(tools)**: `content_search` respects `top_k`; before, it always returned up to 5 results.
- **fix(tools)**: `ctx_help` no longer advertises the `section` argument, which did nothing.
- **fix(extension)**: answers that take longer than a minute are no longer lost by network capture,
  and a long pause for thinking or tools no longer cuts them.
- **fix(extension)**: Grok answers are stored with their own question, not with the previous one;
  the same for a race on Perplexity.
- **fix(extension)**: opening an old DeepSeek or Gemini chat no longer stores its last answer again;
  a pause no longer stores a partial answer. Gemini chats are told apart by their address.
- **fix(extension)**: if a site changes its layout, the extension looks for the answers itself and
  warns in the popup when it finds none.
- **fix(extension)**: nothing waiting in the queue is sent while capture is off; the queue can be
  cleared in the popup. A capture refused by the daemon is shown.
- **fix(extension)**: the popup shows correct chat addresses, starts the tunnel once and shows
  "starting" until it is up. Works in Firefox 121 and newer.
- **fix(extension)**: on x.com the extension runs on Grok pages only.
- **fix(extension)**: the end of an answer is found by its text on every site, so a translated or
  renamed button no longer matters. ChatGPT, Grok and DeepSeek are read in their current formats.
- **feat(connectors)**: Gemini (`/mcp/gemini`); Streamable HTTP for Claude (`/mcp/claude`, the old `/sse`
  still works); OAuth for Grok next to the token.
- **fix(connectors)**: every address describes itself in the sign-in metadata, with a scope and the issuer
  (RFC 9728, RFC 9207).
- **fix(tunnel)**: the first sign-in through Serveo no longer ends with `invalid_request` after its warning
  page; a changed address reaches the sign-in metadata; `tunnel start` tells how to get a permanent address;
  an expired temporary tunnel or a refused name connects again instead of staying dead. A key made only for
  Serveo (`~/.ssh/id_serveo`) is used when it exists. An idle Serveo tunnel is kept busy on every system, not
  only by the Linux timer, and connects again when its address is dead.
- **feat(connectors)**: a chat is approved with one button on the computer where Mnemostroma runs. The
  consent secret is needed only on another device and for a client that is not a known chat.
- **fix(connectors)**: a refused request names the sign-in page (`WWW-Authenticate`); the tray, the popup
  and the terminal show the same current addresses and steps, one per chat.
- **fix(daemon)**: the browser copy of the extension is refreshed after an upgrade; a capture keeps
  its own time, and a repeated delivery is stored once.
- **fix(tray)**: "Hard RAM Reset" starts the services again; before, it left memory switched off.
- **fix(tray)**: the tray stays when the daemon stops and shows "Offline". The state comes from the
  daemon, not from `logs.db`, which released builds do not fill.
- **fix(tray)**: dangerous actions ask first, results are shown, only one tray runs at a time, and
  a failed check no longer closes it. Run `mnemostroma service install` to update the unit.

## 2.6.10 — 2026-12-25

### Fixed
- **fix(dreamer)**: the automatic session summary is really created and stored. It looked for a
  session name that did not exist and kept its result only in internal logs, which the public
  build does not have. Summaries are now in the `session_summaries` table, one per session.

### Added
- **feat(tools)**: `ctx_bridge` returns the newest summary as `last_session_summary`.

## 2.6.9 — 2026-12-25

### Fixed
- **fix(integration)**: the tunnel keepalive timer is part of the package again. In 2.6.8
  `mnemostroma service install` after a pip install reported "Service installation failed" and
  exited with code 1, although the four core services were installed.

## 2.6.8 — 2026-12-25

Security and reliability release. Updating is recommended for everyone, and strongly for anyone
who runs the tunnel. Version 2.6.7 was not published.

### Security
- **fix(oauth)**: `/authorize` shows a consent page; a code is issued only after you enter the
  secret from `~/.mnemostroma/oauth_consent_secret` (created on first use).
- **fix(oauth)**: request and response bodies are never logged. Earlier versions could write
  tokens and memory content to `~/.mnemostroma/adapter.log`: delete that file and rotate tokens.
- **fix(oauth)**: strangers can no longer lock the owner out or evict a pending approval.
- **fix(integration)**: links carry a key derived from the token. The token itself is accepted in
  a URL only for direct local calls.
- **fix(integration)**: the SSE and HTTP adapters check the `Host` header (DNS rebinding), listen
  on 127.0.0.1 unless told otherwise, and allow any origin only for discovery and registration.
- **fix(http)**: the observe adapter (8766), `/mcp-config` and `/tunnel/*` accept only direct local
  requests. Health endpoints without a token say only whether the service is alive.
- **fix(memory)**: API keys, tokens and passwords are masked before text is stored or logged.
  `python -m mnemostroma.tools.mask_history` does the same for older records.
- **fix(core)**: stop, restart and cleanup match the exact process and home directory and never
  kill editors, agents or tunnels of other programs.

### Added
- **feat(memory)**: search by words (SQLite FTS5) next to the vector search, over the whole memory
  and not only the sessions in RAM. In our measurement on a real memory, a query of four words
  finds the right session in the top 5 in 75 of 90 cases, before it was 19.
- **feat(oauth)**: approvals survive a restart, refresh tokens rotate.
- **feat(cli)**: `mnemostroma tunnel restart` and `tunnel start --subdomain NAME`.
- **feat(tools)**: `python -m mnemostroma.tools.reembed` rebuilds vectors after a model change.

### Fixed
- **fix(storage)**: late writes are saved on shutdown; counters, corrected values and memory of
  another embedding model are no longer lost; very old databases open again.
- **fix(cli)**: a second `run` no longer kills the working daemon; a failed start exits with an
  error, so systemd restarts it; `--help` never runs a command; `config set` refuses a config the
  daemon cannot load.
- **fix(tunnel)**: one tunnel per user, `stop` really stops it, a dead tunnel is shown as dead.
- **fix(extension)**: captures wait in a queue until the daemon confirms them, your own prompt is
  stored together with the answer, regenerated answers are captured. The `tabs` permission is gone.
- **fix(proxy)**: no lost requests after a daemon restart; oversized and broken requests are
  answered properly.
- **fix(watchdog)**: healthy daemon and proxy are no longer killed.
- **fix(dreamer)**: the automatic session summary no longer fails in the published build.
- **fix(scripts)**: `update.sh` backs up both databases first, stops on the first error and never
  opens the tunnel by itself.

### Tests
- Python: 3019 passed, 29 skipped. Extension: 322 passed.

## 2.6.6 — 2026-12-02

### Security
- **fix(oauth)**: public MCP routes are fail-closed. `/mcp` and `/mcp/chatgpt` accept OAuth
  tokens only; a Bearer token or no token returns `401 {"error":"unauthorized"}`. `/sse` and
  `/messages/` still accept OAuth or Bearer; `/mcp/grok` keeps query-string Bearer tokens.
- **fix(http-read)**: the adapter on port 8762 requires auth and error responses no longer
  echo internal details.

### Added
- **feat(bridge)**: `ctx_bridge` accepts handoff arguments and persists them — JSONL handoff
  file plus a session brief indexed in RAM, HNSW and SQLite.
- **fix(watchdog)**: restart only after three consecutive stale checks; atomic heartbeat;
  proxy probed with a live HTTP request instead of a TCP connect.
- **fix(tray)**: provider URLs shown while the tunnel is STALE, with current
  Claude/Perplexity connection hints; spawned children are reaped.
- **fix(cli)**: `mnemostroma off` waits 30 s (was 5 s) after SIGTERM before SIGKILL.
- **fix(tunnel)**: tray shows an honest state — PID re-marked, URL from canonical source.
- **fix(tests)**: stale expectation in `test_oauth_adapter_patched.py` updated to the
  fail-closed `/mcp` behavior (expects 401 without a token).

### Docs
- `docs/integration/connectors/` — connector specs and provider guides.
- `ALERT-SIGKILL.md`, `docs/ops/SIGKILL-ATTRIBUTION.md` — SIGKILL attribution runbook.
- README and `INSTALL.md` fully translated to English; anchors verified.
- Release assets: `release/RELEASE_NOTES_v2.6.6.md`, `release/QUICKSTART_v2.6.6.md`,
  `release/SYSTEM_ASSESSMENT_v2.6.6.md`.

### Tests
- Full run on `main`: 1899 passed, 25 skipped, 1 xfailed.

## 2.6.5 — 2026-12-02

### Fixed
- **fix(proc)**: daemon and helper processes are identified by `argv` tokens (`core/proc_match.py`) instead of substring matching. A stop or kill could previously land on the caller's own shell or on an unrelated Python process whose command line merely contained the pattern.
- **fix(integration)**: a tunnel restart no longer kills foreign `cloudflared` processes; the manager records the PID it spawned and `integration/tunnel/state.py` keeps ownership metadata for the tray.
- **fix(watchdog)**: proxy health is checked with an HTTPS `/health` request instead of a TCP connect, so an open port is no longer reported as ok while the proxy is dead.
- **fix(tray)**: spawned children are reaped; a discarded `Popen` handle no longer accumulates zombies.
- **fix(stability)**: `core/log_filters.py` suppresses `CancelledError` tracebacks emitted by adapters during a normal shutdown (HTTP read, MCP HTTP/SSE/OAuth).
- **fix(cli)**: the models manifest in `~/.mnemostroma` is refreshed when the installed version changes, and `_check_environment_ready()` is now actually called from `on` and `run`.
- **fix(gateway)**: `x-opencode-session` is forwarded to opencode.ai upstreams, which reject requests without it; the conversation id keeps routing stable across turns.

### Changed
- **fix(config)**: `ram_budget_mb` is the single source of truth for the memory budget (`conductor.py`, `memory/daemon_metrics.py`, `tools/admin.py`); previously the key was dead. Default raised 650 → 750 MB after the 2026-09-24 watchdog kill of a healthy daemon under memory pressure. Live deployment runs a 1050 MB budget with ~100 MB working daemon RSS.

### Tests
- New: `test_proc_match.py`, `test_ram_budget.py`, `test_log_filters.py`, `test_cli_environment_guard.py`, `test_tunnel_process_ownership.py`, plus the tunnel isolation smoke script `scripts/smoke_tunnel_isolation.py`.
- Four environment-dependent tests fixed. Full run at `2983f60`: 1843 passed, 44 skipped, 1 xfailed.

### Docs
- `docs/RESTART_WITH_NEW_NER.md`, `docs/TODO+NewPhase/INVESTIGATION_ram_oom_watchdog_kill_2026-09-24.md`, `docs/ops/2026-11-11-stability-fix.md`.
- Release assets: `release/RELEASE_NOTES_v2.6.5.md`, `release/QUICKSTART_v2.6.5.md`, `release/SYSTEM_ASSESSMENT_v2.6.5.md`.

## Unreleased

### Added
- **feat(models)**: режимы pooling `mean|cls` в `ONNXEmbeddingEngine` — нужны для эмбеддеров с CLS-пулингом (granite-embedding-r2). Неизвестный режим — `ValueError`, без молчаливого отката на mean.
- **feat(config)**: `ModelDefinition.model_key` — идентификатор эмбеддера для инвалидации индекса. Проверка по размерности не ловит смену модели 384 → 384: векторы читаются, но несравнимы.
- **feat(config)**: `ModelDefinition.graph_optimization_level` и `disable_prepacking` — настройки сессии ORT на модель. `ORT_ENABLE_ALL` сливает Gather+LayerNorm в `EmbedLayerNormalization` и разворачивает низкобитные таблицы эмбеддингов в fp32 (замерено: +486 MB на INT4-энкодере). Дефолт сохраняет прежнее поведение.
- **feat(storage)**: `DatabaseManager.check_embedding_model()` — инвалидация индекса по `model_key` поверх таблицы `embedding_model_registry`. Вайп запрещён, пока тексты сессий целы: пишется ERROR `reembed_required` и флаг `embedding_migration_pending`, память сохраняется.
- **feat(models)**: `models/footprint.py` — процесс-уровневый учёт памяти ONNX-сессий. Каждая сессия записывает свой прирост RSS при загрузке и снимает его при освобождении.
- **feat(models)**: `models/gliner_decode.py` — декодирование спанов GLiNER на numpy. Апстримный декодер (2076 строк) построен на torch, а рантайм проекта его запрещает; портирована одна ветка, которая нужна: uni-encoder span decoding, один сэмпл, без генеративных меток и связей.
- **feat(models)**: `models/gliner_engine.py` — инференс GLiNER поверх ONNX Runtime без torch. Типы сущностей передаются в промпте, поэтому те же веса обслуживают и `person`/`organization`, и доменные типы Мнемостромы. Контракт входов графа сверяется при загрузке: несовпадение даёт правдоподобный мусор вместо ошибки, поэтому оно останавливает загрузку.
- **feat(observer)**: гейт модельного NER — `needs_model_ner()` в `observer/filter.py`. Модель — самый дорогой шаг конвейера и запускалась на 100% наблюдений при цели 0.3. Гейт открывают детерминированные сигналы: заглавная буква в середине предложения, дата, precision-items, длинный текст. Решение детерминированное намеренно: сэмплирование ради попадания в целевую долю заставило бы один и тот же текст вести себя по-разному от прогона к прогону, а невоспроизводимую память нечем отлаживать. Регексная половина `HybridNER` работает всегда, гейт снимает только модель.
- **feat(config,models)**: выбор движка NER из манифеста — `ModelDefinition.engine` (`bert` | `gliner`) и `entity_types`. `bert` — токенная классификация с метками, зашитыми в веса; `gliner` — типы в промпте, поэтому одни веса обслуживают и `person`/`organization`/`location`/`date`, и доменные типы Мнемостромы. Отсутствие поля означает `bert`, то есть текущую модель: откат после переключения — одна строка в манифесте. Неизвестное значение — `ValueError`, без молчаливого отката на старую модель: сущности продолжали бы приходить, только без ru/uk, и ничего бы об этом не сказало.
- **test**: `tests/test_pooling_modes.py`, `tests/test_embedding_model_migration.py`, `tests/test_model_footprint.py`, `tests/test_ner_label_map.py`, `tests/test_gliner_decode.py`, `tests/test_gliner_engine.py`, `tests/test_ner_gate.py`, `tests/test_ner_engine_dispatch.py`, `tests/test_token_chunking.py`, `tests/test_chunk_vectors.py`.

- **feat(models)**: NER-модель переключена на `gliner_small-v2.5` INT8 (`GG-QandV/gliner_small-v2.5-onnx`, Apache-2.0). Действующая `distilbert-ner` покрывала 10 языков без русского и украинского и различала 4 типа сущностей. Новая на лобовом сравнении при рабочем пороге находит в 2–2.7 раза больше на ru/uk (замер: раунд 15) и проверена на 19 языках, минимум 23/30. Цена: +66 MB скачивания, RSS 241 против 188 MB, p50 107 мс против десятков на коротких текстах — гейт держит модель выключенной на большинстве наблюдений. Известный дефект: `organization` частично размечается как `location`. Бандл `distilbert-ner` из манифеста удалён: `_install_models` скачивает все бандлы, а не только активные, и оставленный фолбэк стоил бы каждому пользователю 130 MB мёртвого груза. Откат — вернуть запись бандла и `active_models.ner`, затем `mnemostroma install-models`. Код `BertNER` и движок `engine: "bert"` остаются на месте.

- **feat(models)**: токенный чанкинг — `chunk_content()` считает границы в токенах активного эмбеддера (цель 384, overlap 48). Прежняя реализация делила текст по `text.split("\n\n")` и токены не считала вовсе: длинный абзац становился одним чанком, энкодер обрезал его на 512 токенах, и остальной текст в память не попадал никогда. `enable_truncation` возвращается к роли последней защиты. Для `content_type == "code"` границы идут по определениям и строкам, для прозы — по абзацам и предложениям; фрагмент, который не влезает целиком, режется по словам, а слово длиннее окна — по символам: терять содержимое нельзя.

- **feat(memory,storage)**: инфраструктура мультивекторного индекса — таблица `session_chunk_vectors`, аллокатор `allocate_chunk_label()` и снятие меток `release_session_labels()`. Поиск умел несколько меток на сессию и раньше (дедупликация по `session_id`, `memory/search.py:55`) — не хватало только раздачи меток и хранилища. `sid_to_id` остаётся 1:1 и указывает на вектор саммари; чанковые метки живут в `sid_to_chunk_labels` и обратной карте `id_to_sid`. Поведение пока не меняется: векторы чанков никто не пишет, это следующий шаг.
- **fix(memory)**: `_next_session_label` после гидрации считается как `max(label) + 1`, а не `len(embeddings)`. С чанковыми метками последовательность длиннее числа сессий, и счёт по количеству выдавал бы уже занятые метки.
- **fix(memory)**: вытеснение снимает и чанковые метки тоже. Оставленная метка означает, что вытесненный текст продолжает отвечать на поиск — ровно тот дефект, ради которого писалась очистка меток саммари.

- **feat(observer)**: мультивектор включён в конвейере — длинный текст кодируется по чанкам, каждый вектор получает свою метку в индексе и строку в `session_chunk_vectors`. Вектор сессии остаётся агрегатом, поэтому continuation, conflict и скоринг видят то же, что видели. Короткий текст идёт одним проходом, как раньше: чанковый вектор дублировал бы вектор сессии и удваивал индекс впустую. Число чанков на сессию ограничено 32 (`MAX_CHUNKS_PER_SESSION`) — вставка целого файла иначе означала бы неограниченную работу в горячем пути обсервера; попадание в лимит пишется в лог и в `ctx.metrics["chunk_cap_hits"]`, потому что молчаливая потеря хвоста — ровно тот дефект, который этот этап и чинит.

- **fix(cli)**: манифест моделей в `~/.mnemostroma` обновляется при смене версии. Демон читает манифест оттуда, а не из пакета (`config.py:462`), и до этого обновление пакета оставляло старый файл: код новый, модели прежние, и ничего об этом не сообщало. Прежний манифест сохраняется рядом как `models_manifest.json.<версия>.bak`; одинаковые версии не трогаются, чтобы не стирать ручные правки.
- **fix(cli)**: `_check_environment_ready()` наконец вызывается — из `on` и `run`. Функция существовала и умела сказать «Run install-models --force», но её не вызывал никто: демон стартовал с неполными моделями молча, а отсутствие файла всплывало позже, при первой ленивой загрузке.
- **docs**: `UPGRADE.md` описывает обновление с новой NER-моделью и чанкингом, включая обязательный `install-models`; `README.md` помечает `mnemo-logs`/`mnemo-restart` как алиасы из `install-daemon.sh` и `mnemostroma-sse.service` как больше не устанавливаемый.

### Changed
- **fix(observer)**: при сбое эмбеддера сессия больше не индексируется случайным вектором. Случайный единичный вектор в 384 измерениях не нейтрален — он оказывается на среднем косинусе ко всему и всплывает в выдаче как шум, попутно смещая пороги continuation/conflict. Сессия сохраняется в SQLite с `embedding = NULL`, растёт счётчик `embed_failures`, вектор восстанавливается переэмбеддингом.
- **fix(models)**: `id2label` для NER читается из `config.json` модели, а не из захардкоженной карты на 9 меток. Модель с другим числом меток (WikiANN — 7, без DATE) сдвигала бы каждый id: PER читался бы как DATE, ORG как PER, без единой ошибки в логе. На первом прогоне число меток сверяется с размерностью логитов, при несовпадении — `ValueError`.
- **fix(models)**: ключ дедупликации `EnginePool` учитывает pooling и query-префикс. Раньше две записи манифеста на один файл с разным pooling получали один движок, и вторая роль молча работала в режиме первой.
- **fix(memory)**: `onnx_baseline_mb` больше не одноразовый снимок RSS. Модели грузятся лениво, поэтому их вес попадал на «вытесняемую» сторону `evictable_mb = rss - baseline` (`dissolver.py:44`) — и сессии вытеснялись, чтобы освободить память под веса моделей, которую вытеснение освободить не может. Теперь baseline хранит только процессную часть, а вес моделей учитывается динамически через `models/footprint.py`; Dissolver читает `ctx.onnx_baseline_total_mb`.
- **fix(models)**: `build_spans` отдаёт `span_mask` как `bool`, а не `int64`. Экспортированный граф GLiNER объявляет этот вход `tensor(bool)` (апстримный коллатор — `torch.bool`), и ORT отклонял запуск целиком: на реальных весах движок падал до логитов.
- **fix(models)**: дефолт `GLiNEREngine` по потокам — 0/0 (выбор ORT), как у апстрима. Жёсткие лимиты меняют разбиение и порядок накопления в INT8-ядрах: замерено max |Δlogits| 2.29 против апстрима при 1/1, 2/2 и 4/8 — и 0.0 при дефолте.
- **fix(cli)**: `mnemostroma --help` и `-h` завершались кодом 2. Парсер строится с `add_help=False` и своих опций не имеет, поэтому argparse считал флаг лишним аргументом. Теперь оба, как и `help`, печатают справку.
- **fix(deps)**: `mcp>=1.0` допускал mcp 2.x, где низкоуровневый `Server` лишился декораторов `list_tools`/`call_tool` — свежая установка падала на импорте `integration/mcp_server.py`. Пин `mcp>=1.0,<2`. В dev-extras добавлен `pytest-mock`: без него не собирались тесты с фикстурой `mocker`.
- **test**: полный прогон приведён в зелёное (1729 passed, 52 skipped). `tests/test_behavioral.py` был написан под давно удалённый API (`SQLiteStorage.create`, `ScoringComponents`, `HNSW`, `http_gateway`, `MCPStdioAdapter`, `Config.version`) и местами не запускался годами — переписан под живой код. Тесты, которым нужны веса моделей или установленный демон, теперь пропускаются с причиной, а не падают.
- **fix(storage)**: метка `embedding_model_version` берётся из активного манифеста, а не из литерала `"multilingual-e5-small"` в четырёх местах.

## 2.5.0 — 2026-07-01

### Added
- **feat(integration)**: HTTP Read Adapter на порту 8762 — третий read-only транспорт (наряду с SSE на 8765 и MCP HTTP на 8768). POST `/memory/<tool>` → `safe_ipc_call` → IPC → conductor → tools/read.py. Без write-маршрутов; использует тот же Bearer token что и MCP HTTP adapter.
- **feat(http-read)**: Новые READ-only маршруты: `/memory/ctx/semantic`, `/memory/ctx/anchors`, `/memory/ctx/search`, `/memory/ctx/recent`, `/memory/ctx/get`, `/memory/ctx/bridge`, `/memory/content/search`, `/memory/content/raw`.
- **feat(http-read)**: Health endpoint `/health` проверяет подключение к daemon через `safe_ipc_call("ctx_active")`.
- **feat(http-read)**: Routes discovery endpoint `/routes` — список доступных инструментов для IDE autocomplete.
- **feat(config)**: `HttpReadConfig` dataclass в config.py — `port: int = 8762`, `host: str = "127.0.0.1"`, `autostart: bool = True`.
- **feat(config)**: `config_default.json` содержит новую секцию `http_read` с default параметрами.
- **feat(monitoring)**: Встроенный http-read-server запускается в TaskGroup вместе с SSE и MCP HTTP (если `http_read.autostart=true` и порт 8762 свободен).
- **feat(cli)**: `mnemostroma http-read [--port=N] [--host=H]` — standalone режим для отладки, IPC fallback при conductor=None.
- **docs(arch)**: HTTP Read Adapter архитектурная документация — IPC паттерн, маршруты, auth, response shapes, порт 8762.
- **test(http-read)**: 28 компрехенсивных тестов (auth: Bearer/api-key/query, routing: 8 инструментов, response shapes, health, routes list, config, monitoring wiring).

### Documentation
- `docs/integration/HTTP_READ_ADAPTER_v2.5.md` — полная архитектура, маршруты, примеры, миграция с MCP, troubleshooting
- `docs/integration/TRANSPORT_COMPARISON_v2.5.md` — таблица сравнения всех трёх транспортов (SSE, MCP HTTP, HTTP Read) по latency, use-case, auth, dependency
- `docs/integration/IDE_CONFIG_EXAMPLES_v2.5.md` — примеры конфигов для Claude Code (curl/Python), OpenCode (MCP/HTTP Read), Antigravity (plugin), Cursor (custom commands)

- **feat(models)**: NER-модель переключена на `gliner_small-v2.5` INT8 (`GG-QandV/gliner_small-v2.5-onnx`, Apache-2.0). Действующая `distilbert-ner` покрывала 10 языков без русского и украинского и различала 4 типа сущностей. Новая на лобовом сравнении при рабочем пороге находит в 2–2.7 раза больше на ru/uk (замер: раунд 15) и проверена на 19 языках, минимум 23/30. Цена: +66 MB скачивания, RSS 241 против 188 MB, p50 107 мс против десятков на коротких текстах — гейт держит модель выключенной на большинстве наблюдений. Известный дефект: `organization` частично размечается как `location`. Бандл `distilbert-ner` из манифеста удалён: `_install_models` скачивает все бандлы, а не только активные, и оставленный фолбэк стоил бы каждому пользователю 130 MB мёртвого груза. Откат — вернуть запись бандла и `active_models.ner`, затем `mnemostroma install-models`. Код `BertNER` и движок `engine: "bert"` остаются на месте.

- **feat(models)**: токенный чанкинг — `chunk_content()` считает границы в токенах активного эмбеддера (цель 384, overlap 48). Прежняя реализация делила текст по `text.split("\n\n")` и токены не считала вовсе: длинный абзац становился одним чанком, энкодер обрезал его на 512 токенах, и остальной текст в память не попадал никогда. `enable_truncation` возвращается к роли последней защиты. Для `content_type == "code"` границы идут по определениям и строкам, для прозы — по абзацам и предложениям; фрагмент, который не влезает целиком, режется по словам, а слово длиннее окна — по символам: терять содержимое нельзя.

- **feat(memory,storage)**: инфраструктура мультивекторного индекса — таблица `session_chunk_vectors`, аллокатор `allocate_chunk_label()` и снятие меток `release_session_labels()`. Поиск умел несколько меток на сессию и раньше (дедупликация по `session_id`, `memory/search.py:55`) — не хватало только раздачи меток и хранилища. `sid_to_id` остаётся 1:1 и указывает на вектор саммари; чанковые метки живут в `sid_to_chunk_labels` и обратной карте `id_to_sid`. Поведение пока не меняется: векторы чанков никто не пишет, это следующий шаг.
- **fix(memory)**: `_next_session_label` после гидрации считается как `max(label) + 1`, а не `len(embeddings)`. С чанковыми метками последовательность длиннее числа сессий, и счёт по количеству выдавал бы уже занятые метки.
- **fix(memory)**: вытеснение снимает и чанковые метки тоже. Оставленная метка означает, что вытесненный текст продолжает отвечать на поиск — ровно тот дефект, ради которого писалась очистка меток саммари.

- **feat(observer)**: мультивектор включён в конвейере — длинный текст кодируется по чанкам, каждый вектор получает свою метку в индексе и строку в `session_chunk_vectors`. Вектор сессии остаётся агрегатом, поэтому continuation, conflict и скоринг видят то же, что видели. Короткий текст идёт одним проходом, как раньше: чанковый вектор дублировал бы вектор сессии и удваивал индекс впустую. Число чанков на сессию ограничено 32 (`MAX_CHUNKS_PER_SESSION`) — вставка целого файла иначе означала бы неограниченную работу в горячем пути обсервера; попадание в лимит пишется в лог и в `ctx.metrics["chunk_cap_hits"]`, потому что молчаливая потеря хвоста — ровно тот дефект, который этот этап и чинит.

- **fix(cli)**: манифест моделей в `~/.mnemostroma` обновляется при смене версии. Демон читает манифест оттуда, а не из пакета (`config.py:462`), и до этого обновление пакета оставляло старый файл: код новый, модели прежние, и ничего об этом не сообщало. Прежний манифест сохраняется рядом как `models_manifest.json.<версия>.bak`; одинаковые версии не трогаются, чтобы не стирать ручные правки.
- **fix(cli)**: `_check_environment_ready()` наконец вызывается — из `on` и `run`. Функция существовала и умела сказать «Run install-models --force», но её не вызывал никто: демон стартовал с неполными моделями молча, а отсутствие файла всплывало позже, при первой ленивой загрузке.
- **docs**: `UPGRADE.md` описывает обновление с новой NER-моделью и чанкингом, включая обязательный `install-models`; `README.md` помечает `mnemo-logs`/`mnemo-restart` как алиасы из `install-daemon.sh` и `mnemostroma-sse.service` как больше не устанавливаемый.

### Changed
- **chore**: Версия 2.4.0 → 2.5.0.
- **docs(README)**: Добавлена секция "Transports" с портами 8765/8766/8768/8762 и use-case каждого.

---

## 2.5.3 — 2026-07-29

### Added
- **fix(relevance)**: Wire intent_vector from search to observer pipeline — relevance is now computed as `dot(session_embedding, intent_vector)` instead of always defaulting to 0.5 (`core/__init__.py`, `memory/search.py`, `conductor.py`, `gateway/server.py`).
- **test**: Intent_vector relevance scoring (3 scenarios: no intent, matching intent, opposite intent) + passthrough flow validation.

### Fixed
- **fix(ner)**: Idempotent `BertNER.load()` with thread-safe lock — eliminates duplicate ONNX InferenceSession creation (was ~575 reloads/day); `close()` is now shutdown-only with RuntimeError guard; instance counter and load counter added.
- **fix(memory)**: Removed `calculate_score(0.5, ...)` from consolidation — was overwriting all session scores with hardcoded relevance every 300s. Added `calculate_retention_score()` (age/importance/feedback/usage) for eviction without query relevance component.
- **fix(logging)**: Score step now logs real temporal decay T instead of hardcoded 1.0.
- **fix(storage)**: Guard `created_at=None/0` during hydration — skips invalid sessions.
- **fix(analytics)**: Feedback signal field `signal` → `type` in log analyzer; added valid/invalid counters.

### Infrastructure
- **ops**: Systemd override: `MemoryHigh=850M`, `MemoryMax=1000M` — eliminates OOM-kill cascade from 750M hard limit (was 17 SIGKILL/3 days).
- **ops**: cgroup observability in health check — memory.current/peak, OOM count, auto-snapshot + pmap at 650/700MB thresholds.
- **ops**: `duckdbInstallEnv()` in extension-loader — strips TLS-affecting env vars (NODE_EXTRA_CA_CERTS, HTTP_PROXY, etc.) from DuckDB installer child process.

- **feat(models)**: NER-модель переключена на `gliner_small-v2.5` INT8 (`GG-QandV/gliner_small-v2.5-onnx`, Apache-2.0). Действующая `distilbert-ner` покрывала 10 языков без русского и украинского и различала 4 типа сущностей. Новая на лобовом сравнении при рабочем пороге находит в 2–2.7 раза больше на ru/uk (замер: раунд 15) и проверена на 19 языках, минимум 23/30. Цена: +66 MB скачивания, RSS 241 против 188 MB, p50 107 мс против десятков на коротких текстах — гейт держит модель выключенной на большинстве наблюдений. Известный дефект: `organization` частично размечается как `location`. Бандл `distilbert-ner` из манифеста удалён: `_install_models` скачивает все бандлы, а не только активные, и оставленный фолбэк стоил бы каждому пользователю 130 MB мёртвого груза. Откат — вернуть запись бандла и `active_models.ner`, затем `mnemostroma install-models`. Код `BertNER` и движок `engine: "bert"` остаются на месте.

- **feat(models)**: токенный чанкинг — `chunk_content()` считает границы в токенах активного эмбеддера (цель 384, overlap 48). Прежняя реализация делила текст по `text.split("\n\n")` и токены не считала вовсе: длинный абзац становился одним чанком, энкодер обрезал его на 512 токенах, и остальной текст в память не попадал никогда. `enable_truncation` возвращается к роли последней защиты. Для `content_type == "code"` границы идут по определениям и строкам, для прозы — по абзацам и предложениям; фрагмент, который не влезает целиком, режется по словам, а слово длиннее окна — по символам: терять содержимое нельзя.

- **feat(memory,storage)**: инфраструктура мультивекторного индекса — таблица `session_chunk_vectors`, аллокатор `allocate_chunk_label()` и снятие меток `release_session_labels()`. Поиск умел несколько меток на сессию и раньше (дедупликация по `session_id`, `memory/search.py:55`) — не хватало только раздачи меток и хранилища. `sid_to_id` остаётся 1:1 и указывает на вектор саммари; чанковые метки живут в `sid_to_chunk_labels` и обратной карте `id_to_sid`. Поведение пока не меняется: векторы чанков никто не пишет, это следующий шаг.
- **fix(memory)**: `_next_session_label` после гидрации считается как `max(label) + 1`, а не `len(embeddings)`. С чанковыми метками последовательность длиннее числа сессий, и счёт по количеству выдавал бы уже занятые метки.
- **fix(memory)**: вытеснение снимает и чанковые метки тоже. Оставленная метка означает, что вытесненный текст продолжает отвечать на поиск — ровно тот дефект, ради которого писалась очистка меток саммари.

- **feat(observer)**: мультивектор включён в конвейере — длинный текст кодируется по чанкам, каждый вектор получает свою метку в индексе и строку в `session_chunk_vectors`. Вектор сессии остаётся агрегатом, поэтому continuation, conflict и скоринг видят то же, что видели. Короткий текст идёт одним проходом, как раньше: чанковый вектор дублировал бы вектор сессии и удваивал индекс впустую. Число чанков на сессию ограничено 32 (`MAX_CHUNKS_PER_SESSION`) — вставка целого файла иначе означала бы неограниченную работу в горячем пути обсервера; попадание в лимит пишется в лог и в `ctx.metrics["chunk_cap_hits"]`, потому что молчаливая потеря хвоста — ровно тот дефект, который этот этап и чинит.

- **fix(cli)**: манифест моделей в `~/.mnemostroma` обновляется при смене версии. Демон читает манифест оттуда, а не из пакета (`config.py:462`), и до этого обновление пакета оставляло старый файл: код новый, модели прежние, и ничего об этом не сообщало. Прежний манифест сохраняется рядом как `models_manifest.json.<версия>.bak`; одинаковые версии не трогаются, чтобы не стирать ручные правки.
- **fix(cli)**: `_check_environment_ready()` наконец вызывается — из `on` и `run`. Функция существовала и умела сказать «Run install-models --force», но её не вызывал никто: демон стартовал с неполными моделями молча, а отсутствие файла всплывало позже, при первой ленивой загрузке.
- **docs**: `UPGRADE.md` описывает обновление с новой NER-моделью и чанкингом, включая обязательный `install-models`; `README.md` помечает `mnemo-logs`/`mnemo-restart` как алиасы из `install-daemon.sh` и `mnemostroma-sse.service` как больше не устанавливаемый.

### Changed
- **chore**: Версия 2.5.2 → 2.5.3.

---

## 2.5.2 — 2026-07-28

### Fixed
- **fix(storage)**: WAL checkpoint in LogWriter every 5K writes — eliminates unbounded WAL growth (`mnemostroma.db-wal` 329 MB → ~3 MB).
- **fix(storage)**: QueueFull warning instead of silent drop — `logger.warning("LogWriter queue full, dropping log entry")`.
- **fix(storage)**: ONNX log cleanup — delete records older than 30 days (663K → 630K records).
- **fix(backups)**: Backup rotation — 611 files / 20 GB → 52 files / 8.5 GB (April–June: 3 per month, July: selective + keep all from 21st).

### Added
- **audit(memory)**: Full memory growth audit — WAL analysis, RSS measurement, ONNX model sizes, backup distribution, per-directory breakdown.
- **audit(memory)**: SessionBrief RAM weight measurement — direct `tracemalloc` measurement (~0.4 KB per instance, ~3–4 KB with embedding).

- **feat(models)**: NER-модель переключена на `gliner_small-v2.5` INT8 (`GG-QandV/gliner_small-v2.5-onnx`, Apache-2.0). Действующая `distilbert-ner` покрывала 10 языков без русского и украинского и различала 4 типа сущностей. Новая на лобовом сравнении при рабочем пороге находит в 2–2.7 раза больше на ru/uk (замер: раунд 15) и проверена на 19 языках, минимум 23/30. Цена: +66 MB скачивания, RSS 241 против 188 MB, p50 107 мс против десятков на коротких текстах — гейт держит модель выключенной на большинстве наблюдений. Известный дефект: `organization` частично размечается как `location`. Бандл `distilbert-ner` из манифеста удалён: `_install_models` скачивает все бандлы, а не только активные, и оставленный фолбэк стоил бы каждому пользователю 130 MB мёртвого груза. Откат — вернуть запись бандла и `active_models.ner`, затем `mnemostroma install-models`. Код `BertNER` и движок `engine: "bert"` остаются на месте.

- **feat(models)**: токенный чанкинг — `chunk_content()` считает границы в токенах активного эмбеддера (цель 384, overlap 48). Прежняя реализация делила текст по `text.split("\n\n")` и токены не считала вовсе: длинный абзац становился одним чанком, энкодер обрезал его на 512 токенах, и остальной текст в память не попадал никогда. `enable_truncation` возвращается к роли последней защиты. Для `content_type == "code"` границы идут по определениям и строкам, для прозы — по абзацам и предложениям; фрагмент, который не влезает целиком, режется по словам, а слово длиннее окна — по символам: терять содержимое нельзя.

- **feat(memory,storage)**: инфраструктура мультивекторного индекса — таблица `session_chunk_vectors`, аллокатор `allocate_chunk_label()` и снятие меток `release_session_labels()`. Поиск умел несколько меток на сессию и раньше (дедупликация по `session_id`, `memory/search.py:55`) — не хватало только раздачи меток и хранилища. `sid_to_id` остаётся 1:1 и указывает на вектор саммари; чанковые метки живут в `sid_to_chunk_labels` и обратной карте `id_to_sid`. Поведение пока не меняется: векторы чанков никто не пишет, это следующий шаг.
- **fix(memory)**: `_next_session_label` после гидрации считается как `max(label) + 1`, а не `len(embeddings)`. С чанковыми метками последовательность длиннее числа сессий, и счёт по количеству выдавал бы уже занятые метки.
- **fix(memory)**: вытеснение снимает и чанковые метки тоже. Оставленная метка означает, что вытесненный текст продолжает отвечать на поиск — ровно тот дефект, ради которого писалась очистка меток саммари.

- **feat(observer)**: мультивектор включён в конвейере — длинный текст кодируется по чанкам, каждый вектор получает свою метку в индексе и строку в `session_chunk_vectors`. Вектор сессии остаётся агрегатом, поэтому continuation, conflict и скоринг видят то же, что видели. Короткий текст идёт одним проходом, как раньше: чанковый вектор дублировал бы вектор сессии и удваивал индекс впустую. Число чанков на сессию ограничено 32 (`MAX_CHUNKS_PER_SESSION`) — вставка целого файла иначе означала бы неограниченную работу в горячем пути обсервера; попадание в лимит пишется в лог и в `ctx.metrics["chunk_cap_hits"]`, потому что молчаливая потеря хвоста — ровно тот дефект, который этот этап и чинит.

- **fix(cli)**: манифест моделей в `~/.mnemostroma` обновляется при смене версии. Демон читает манифест оттуда, а не из пакета (`config.py:462`), и до этого обновление пакета оставляло старый файл: код новый, модели прежние, и ничего об этом не сообщало. Прежний манифест сохраняется рядом как `models_manifest.json.<версия>.bak`; одинаковые версии не трогаются, чтобы не стирать ручные правки.
- **fix(cli)**: `_check_environment_ready()` наконец вызывается — из `on` и `run`. Функция существовала и умела сказать «Run install-models --force», но её не вызывал никто: демон стартовал с неполными моделями молча, а отсутствие файла всплывало позже, при первой ленивой загрузке.
- **docs**: `UPGRADE.md` описывает обновление с новой NER-моделью и чанкингом, включая обязательный `install-models`; `README.md` помечает `mnemo-logs`/`mnemo-restart` как алиасы из `install-daemon.sh` и `mnemostroma-sse.service` как больше не устанавливаемый.

### Changed
- **chore**: Версия 2.5.1 → 2.5.2.

---

## [Unreleased] — в процессе

### Planned
- B.2: continuation detection (HNSW + tags + recency combined scoring)
- B.3: mention_type (focus vs passing)
- Safe/debug logging mode
- mnemostroma install-models CLI
- Decay Engine (Stage C)

---

## 2.4.0 — 2026-06-30

### Added
- **feat(mitm)**: MITM observer proxy (порт 8764) для opencode — перехватывает HTTPS-трафик opencode через локальный CA, записывает user запросы (observe_raw) и ответы LLM (observe) в раздельные потоки.
- **feat(mitm)**: `setup/mitm_ca.py` — генерация изолированного корневого CA + per-host leaf-сертов (thread-safe кеш).
- **feat(mitm)**: `setup/opencode_wrapper.py` — `~/.local/bin/mnemo-opencode` с `HTTPS_PROXY` + `NODE_EXTRA_CA_CERTS`.
- **feat(mitm)**: Буферизация 100KB в `_pipe_and_observe` — complete messages, не отдельные TCP-чанки.
- **feat(ipc)**: `dispatch("observe_raw", ...)` — запись напрямую в `raw_observations`, минуя observer pipeline (NER, embedding, RAM, consolidation). Новая таблица `raw_observations`.
- **feat(watchdog)**: `BindsTo=mnemostroma-daemon.service` — автоматический стоп/старт вместе с daemon.
- **docs(mitm)**: `docs/mcp/opencode_mitm_observer.md` — архитектура, IPC, установка, безопасность.
- **test(mitm)**: `tests/test_mitm_proxy.py` — 16 тестов (парсинг CONNECT, роутинг user/assistant, буферизация, orphan tasks, concurrent).

### Fixed
- **fix(opencode)**: OpenCode MCP config переключён с SSE (:8765) на Streamable HTTP (:8768) — устраняет ошибку аутентификации (`type: "remote"` требует HTTP).
- **fix(sse)**: Убраны `NotificationOptions` и `install_signal_handlers` из SSE адаптера — конфликтовали с daemon event loop на Windows.

- **feat(models)**: NER-модель переключена на `gliner_small-v2.5` INT8 (`GG-QandV/gliner_small-v2.5-onnx`, Apache-2.0). Действующая `distilbert-ner` покрывала 10 языков без русского и украинского и различала 4 типа сущностей. Новая на лобовом сравнении при рабочем пороге находит в 2–2.7 раза больше на ru/uk (замер: раунд 15) и проверена на 19 языках, минимум 23/30. Цена: +66 MB скачивания, RSS 241 против 188 MB, p50 107 мс против десятков на коротких текстах — гейт держит модель выключенной на большинстве наблюдений. Известный дефект: `organization` частично размечается как `location`. Бандл `distilbert-ner` из манифеста удалён: `_install_models` скачивает все бандлы, а не только активные, и оставленный фолбэк стоил бы каждому пользователю 130 MB мёртвого груза. Откат — вернуть запись бандла и `active_models.ner`, затем `mnemostroma install-models`. Код `BertNER` и движок `engine: "bert"` остаются на месте.

- **feat(models)**: токенный чанкинг — `chunk_content()` считает границы в токенах активного эмбеддера (цель 384, overlap 48). Прежняя реализация делила текст по `text.split("\n\n")` и токены не считала вовсе: длинный абзац становился одним чанком, энкодер обрезал его на 512 токенах, и остальной текст в память не попадал никогда. `enable_truncation` возвращается к роли последней защиты. Для `content_type == "code"` границы идут по определениям и строкам, для прозы — по абзацам и предложениям; фрагмент, который не влезает целиком, режется по словам, а слово длиннее окна — по символам: терять содержимое нельзя.

- **feat(memory,storage)**: инфраструктура мультивекторного индекса — таблица `session_chunk_vectors`, аллокатор `allocate_chunk_label()` и снятие меток `release_session_labels()`. Поиск умел несколько меток на сессию и раньше (дедупликация по `session_id`, `memory/search.py:55`) — не хватало только раздачи меток и хранилища. `sid_to_id` остаётся 1:1 и указывает на вектор саммари; чанковые метки живут в `sid_to_chunk_labels` и обратной карте `id_to_sid`. Поведение пока не меняется: векторы чанков никто не пишет, это следующий шаг.
- **fix(memory)**: `_next_session_label` после гидрации считается как `max(label) + 1`, а не `len(embeddings)`. С чанковыми метками последовательность длиннее числа сессий, и счёт по количеству выдавал бы уже занятые метки.
- **fix(memory)**: вытеснение снимает и чанковые метки тоже. Оставленная метка означает, что вытесненный текст продолжает отвечать на поиск — ровно тот дефект, ради которого писалась очистка меток саммари.

- **feat(observer)**: мультивектор включён в конвейере — длинный текст кодируется по чанкам, каждый вектор получает свою метку в индексе и строку в `session_chunk_vectors`. Вектор сессии остаётся агрегатом, поэтому continuation, conflict и скоринг видят то же, что видели. Короткий текст идёт одним проходом, как раньше: чанковый вектор дублировал бы вектор сессии и удваивал индекс впустую. Число чанков на сессию ограничено 32 (`MAX_CHUNKS_PER_SESSION`) — вставка целого файла иначе означала бы неограниченную работу в горячем пути обсервера; попадание в лимит пишется в лог и в `ctx.metrics["chunk_cap_hits"]`, потому что молчаливая потеря хвоста — ровно тот дефект, который этот этап и чинит.

- **fix(cli)**: манифест моделей в `~/.mnemostroma` обновляется при смене версии. Демон читает манифест оттуда, а не из пакета (`config.py:462`), и до этого обновление пакета оставляло старый файл: код новый, модели прежние, и ничего об этом не сообщало. Прежний манифест сохраняется рядом как `models_manifest.json.<версия>.bak`; одинаковые версии не трогаются, чтобы не стирать ручные правки.
- **fix(cli)**: `_check_environment_ready()` наконец вызывается — из `on` и `run`. Функция существовала и умела сказать «Run install-models --force», но её не вызывал никто: демон стартовал с неполными моделями молча, а отсутствие файла всплывало позже, при первой ленивой загрузке.
- **docs**: `UPGRADE.md` описывает обновление с новой NER-моделью и чанкингом, включая обязательный `install-models`; `README.md` помечает `mnemo-logs`/`mnemo-restart` как алиасы из `install-daemon.sh` и `mnemostroma-sse.service` как больше не устанавливаемый.

### Changed
- **chore**: Версия 2.3.1 → 2.3.2.
- **chore**: Убрана метка Beta из CLI баннера и документации.
- **chore**: `.iss` installer файлы обновлены до версии 2.3.2.
- **docs(mcp)**: `SPEC_http_daemon_embed_v1.0.md` — архитектурная спека HTTP embed.

### Planned
- B.2: continuation detection (HNSW + tags + recency combined scoring)
- B.3: mention_type (focus vs passing)
- Safe/debug logging mode
- mnemostroma install-models CLI
- Decay Engine (Stage C)

---

## 2.3.3 — 2026-05-25

### Added
- **docs(adapter)**: Developer/Architect guide for `mcp_oauth_adapter` с ASCII-схемой, 7 ADR, component reference, request lifecycle, auth matrix, monitoring, testing guide и runbook.
- **docs(specs)**: 4 spec-файла для Sprint 0 (Perplexity fix), Sprint+1 (per-route auth), Sprint+2 (hot reload), Sprint+3 (watchfiles backend + reload metrics).
- **feat(adapter)**: Sprint+3 — watchfiles backend (`WatchBackend` Protocol + `InotifyBackend`/`PollingBackend`), `WatcherConfig`/`FullRouteConfig` dataclasses с валидацией в `routes.json`, `ReloadMetrics` thread-safe dataclass, extended `/health` с `routes.active_count`/`paths` и `reload` snapshot.
- **feat(adapter)**: `_SERVICE_ENTRIES` вынесен на уровень модуля — исправляет баг потери service routes при hot reload watcher.
- **feat(adapter)**: `load_route_config()` возвращает `FullRouteConfig` вместо `dict` — все каллеры обновлены.
- **test(adapter)**: 61 тест Sprint+3 (5 классов: `TestWatchBackends`, `TestWatcherConfig`, `TestReloadMetrics`, `TestWatcherMetrics`, `TestHealthExtended`).

### Fixed
- **fix(adapter)**: Watcher больше не сбрасывает service entries (`/health`, `/mcp-config`, OAuth endpoints) при reload — `_SERVICE_ENTRIES` всегда мержатся в `registry.update()`.
- **fix(test)**: Client fixture в тестах Sprint+3 использует `with TestClient(app)` — lifespan запускается, `app.state.registry`/`metrics` доступны в `/health`.
- **fix(test)**: `test_mcp_sprint1.py` — обновлены assertion для `load_route_config()` возвращающего `FullRouteConfig` (`.routes` accessor).
- **fix(test)**: `test_mcp_oauth_adapter.py::test_health` — обновлён под новый формат `/health` (удалён `adapter` field).

### Documentation
- `docs/mcp_oauth_adapter/guide.md` — полный Developer/Architect Guide (11 разделов, ASCII-схема, 7 ADR, 10 компонентов)
- `docs/mcp_oauth_adapter/spec_sprint0_perplexity_fix.md` — спека Sprint 0
- `docs/mcp_oauth_adapter/spec_sprint1_per_route_auth.md` — спека Sprint+1
- `docs/mcp_oauth_adapter/spec_sprint2_hot_reload.md` — спека Sprint+2
- `docs/mcp_oauth_adapter/spec_sprint3_watchfiles_metrics.md` — спека Sprint+3

---

## 2.3.2 — 2026-05-24

### Added
- **feat(logging)**: Добавлено полноценное `INFO`-логирование во все обработчики `mcp_oauth_adapter.py` (`_verify_bearer`, `mcp_http`, `mcp_sse`), позволяющее видеть входящие запросы клиентов и прокси-соединения.
- **feat(logging)**: Изменен дефолтный уровень логирования с `WARNING` на `INFO` для `mcp_oauth_adapter` и `uvicorn`.
- **fix(install)**: Добавлена переменная окружения `Environment=PYTHONUNBUFFERED=1` в systemd-сервис `mnemostroma-tunnel.service` для мгновенного сброса логов (гайда и URL туннеля) в журнал systemd.
- **fix(mcp)**: Исправлен баг `'dict' object has no attribute 'name'` в `mcp_http_adapter.py` путем конвертации плоских словарей `_TOOLS` в типизированные объекты `Tool(...)` из официального MCP SDK.
- **fix(proxy)**: Внедрена функция фильтрации заголовков ответов `_clean_response_headers` в `mcp_oauth_adapter.py`, исключающая транспортные заголовки (`content-length`, `content-encoding` и др.), ломавшие сжатие у внешних клиентов (Perplexity/ChatGPT).
- **fix(tunnel)**: Реализован чистый ASGI-мидлвар `ServeoHeaderASGIMiddleware` и подключен `CORSMiddleware` в `mcp_oauth_adapter.py` взамен бажного `BaseHTTPMiddleware`, вызывавшего зависание event loop на `StreamingResponse` (SSE-стримах) при авторизации, сохранив при этом обход предупреждений Serveo и CORS.
- **fix(auth)**: Ослаблена проверка `_verify_bearer` для `/mcp` маршрута — теперь любые запросы на `/mcp` гарантированно проксируются как no-auth (для беспрепятственного подключения Perplexity независимо от передаваемых им заголовков авторизации).

---

## 2.3.1 — 2026-05-23

### 🎯 КРИТИЧНАЯ ФИЧА: Полная поддержка 6 LLM чатов (2026-05-23 16:00 CEST)

**Расширение браузера обновлено до v1.2.7.8 — теперь Mnemostroma имеет прямой доступ к контексту 6 платформ LLM:**

#### Новые адаптеры с 100% надёжным захватом контента:
- ✅ **ChatGPT** — Full capture via network interception + DOM observer
- ✅ **Claude.ai** — Full capture via network interception + polling
- ✅ **Deepseek** — Robust container mutation polling + `/s/` path matching fix
- ✅ **Gemini** — Complete rewrite with polling observer (v1.2.7.7)
- ✅ **Grok** — Full transport capture + network fetch hook
- ✅ **Perplexity** — Multi-provider parsing with query + answer extraction

#### Технические улучшения:
- **Гибридный захват** (v1.2.7.8): Network fetch interception + DOM polling для максимальной надёжности
- **Исправления**:
  - ✅ Deepseek URL matching для `/s/` paths
  - ✅ Gemini adapter полностью переписан (из хрупкого в stable)
  - ✅ Bridge.js crash при обновлении расширения устранён
- **MCP интеграция**: Critical bug fix — `ctx_full()` и `ctx_precision()` больше не возвращают null благодаря восстановлению session_repo
- **Тестовое покрытие**: 103/103 unit-тестов для адаптеров и парсеров

#### Статус версии:
- Мнемострома готова к снятию бета-статуса
- Все 6 чатов протестированы маркерами `MNEMO-TEST-*-2026`

---

## 2.3.0 — 2026-05-20

### Added
- feat[tunnel] `mnemostroma tunnel start/stop/status` — единая команда для запуска
  Cloudflare Tunnel + MCP OAuth Adapter как фонового сервиса
- feat[tunnel] `mcp_oauth_adapter.py` — Starlette шлюз на порту 8769, поддерживает
  все 4 чата одновременно без ручной настройки
- feat[tunnel] Phase 0 Perplexity — прокси без авторизации
- feat[tunnel] Phase 1 Claude.ai — OAuth 2.0 + PKCE S256 + DCR (RFC 8414)
- feat[tunnel] Phase 2 ChatGPT — OAuth 2.0 + PKCE S256 + DCR (RFC 8414 + RFC 9728)
- feat[tunnel] Phase 3 Grok — статический Bearer token
- feat[tunnel] `tunnel/providers/cloudflare.py` — авто-загрузка платформо-специфичного
  `cloudflared` бинаря в `~/.mnemostroma/bin/` при первом запуске
- feat[tunnel] `tunnel/token.py` — изолированный `tunnel_token` (отдельный от `ssetoken`,
  права 0o600, 256 бит энтропии)
- feat[install] `mnemostroma-tunnel.service` — systemd user unit, регистрируется через
  `mnemostroma service install --component tunnel`
- feat[pyproject] `tunnel = ["mnemostroma[sse]"]` optional extras alias

### Removed
- refactor[cli] Удалена legacy логика Serveo SSH из `commands.py`
  (заменена Cloudflare Tunnel Manager)
- refactor[install] `mnemostroma-serveo.service` заменён на `mnemostroma-tunnel.service`

### Tests
- 10 новых unit-тестов: `test_tunnel_token.py`, `test_mcp_oauth_adapter.py`,
  `test_tunnel_manager.py`
- 22 интеграционных теста MCP routing + SSE auth
- Итого: 609 passed, 0 failed

---

## 2.2.7 — 2026-05-20

### Fixed
- fix[extension] Extension distribution: синхронизирован v1.0.5 (ES-модули, адаптер Grok,
  Transport-First, badge health check) в пакет демона, заменяя legacy v1.0.0
- fix[pyproject] Рекурсивный glob `extension/**/*` заменяет плоскую маску — все
  поддиректории модульного расширения корректно упакованы в wheel
- fix[extension] Создан полноценный ES-модульный адаптер `grok.js` для поддержки
  Grok (xAI)

### Added
- feat[scripts] `scripts/sync_extension.py` — автоматическая синхронизация
  `src/extension/ → src/mnemostroma/extension/` с исключением dev-артефактов
- feat[install] Вызов `python scripts/sync_extension.py` добавлен в Sync A→C
  pipeline (`GIT_RULES_v4.2.md`)
- feat[security] Git pre-commit hook `.git/hooks/pre-commit` — блокирует попадание
  приватных маркеров (`logevent`, `WATERMARK`, `INTERNAL`) в дистрибутив расширения

### Tests
- 577 passed, 0 failed (было 531 до релиза)

## [2.2.6] — 2026-05-18

### Added
- **feat(install)**: Создан полный Windows-инсталлятор `scripts/install-windows.ps1` — единый скрипт от нуля до `mnemostroma status`: автопроверка/автоустановка Python 3.12 через winget, Git-проверка, venv, pip install, PATH patch (User scope), `mnemostroma setup`, три задачи Task Scheduler (Daemon/Proxy/Watchdog), финальный статус. Не требует прав администратора.
- **feat(cli)**: install-extension: new command to deploy browser extension locally

### Fixed
- **fix(windows)**: extension: include dist/ in package_data — closes WIN-BUG-002
- **fix(setup)**: mnemostroma setup now prints extension path after install
- **fix(windows)**: status: replace `os.kill(pid, 0)` with `psutil.pid_exists()` / `_is_process_alive()`
  — PermissionError no longer triggers `_remove_pid()` on Windows
  — PID file self-healing: restored if process alive but file missing
  — Closes WIN-BUG-001: daemon shows 'stopped' despite running process
- **fix(docs)**: Переработана Windows-секция `README.md`: добавлена полная инструкция Option A (однострочник `irm`/`iex`-совместимый) и Option B (ручная), таблица Windows Troubleshooting, обновлён URL установщика в секции Task Scheduler.

## [2.1.5] — 2026-05-17

### Added
- **feat(cli)**: Интегрированы системные действия управления туннелем Serveo через CLI (`mnemostroma tunnel start/stop/status`).
- **feat(install)**: Создан systemd-шаблон `mnemostroma-serveo.service` в `src/mnemostroma/service_templates/linux/` для автоматического управления туннелем Serveo в пользовательском пространстве systemd.
- **feat(test)**: Разработан асинхронный тестовый сьют `tests/test_watchdog.py` (6 новых тестов), проверяющий крайние случаи поведения вочдога (медленный запуск, зависание, отсутствие heartbeat, ложные срабатывания).

### Fixed
- **fix(integration)**: Устранен критический ASGI-баг Starlette (`TypeError` / `Response already started`) при вызове HTTP/SSE адаптеров. Реализован оберточный класс `ASGIAppWrapper` в `mcp_http_adapter.py` и `mcp_sse_adapter.py`, гарантирующий корректное ASGI-выполнение.
- **fix(watchdog)**: Исправлена «мертвая ветка» проверки сокета в `_check_daemon()` при зависании heartbeat.
- **fix(watchdog)**: Переработан Boot-период (`Phase 1`): вочдог больше не убивает демон Мнемостромы при медленной гидратации, если UNIX-сокет активен.
- **fix(watchdog)**: Добавлены превентивные уведомления `sd_notify` (`_notify_systemd()`) во время Boot-фазы для удержания таймера systemd WatchdogSec.
- **fix(watchdog)**: Сужен паттерн `pgrep` (`python.*-m mnemostroma run`) для исключения ложного убийства сторонних процессов и утилит grep.
- **fix(watchdog)**: Интегрирован параметр `proxy_timeout` из конфигурационного файла `config.json` взамен жестко захардкоженной константы в Phase 2.
- **fix(watchdog)**: Добавлен лог активности "watchdog alive" каждые 10 итераций в Phase 2.

## [2.0.5] — 2026-05-17

### Added
- **feat(extension)**: Release Guard предохранитель в браузере. Внедрен флаг `IS_MCP_TUNNELING_ENABLED`. При значении `false` сетевой транспорт и хуки на `fetch`/`XHR` полностью отключаются, переключая расширение в 100% стабильный локальный режим `dom_only` (наблюдатель DOM перехватывает сессии чата и передает на локальный демон).
- **feat(extension)**: Полная обратная совместимость с Claude, Perplexity, Gemini, ChatGPT, DeepSeek и Grok.

### Fixed
- **fix(extension)**: Адрес `localhost` заменен на `127.0.0.1` в сетевых запросах для устранения падения соединений по протоколу IPv6 в Chrome.
- **fix(extension)**: Логирование загрузки SPA-страниц понижено до уровня `debug`, что устранило избыточный шум и загрязнение логов в консоли браузера.
- **fix(install)**: Исправлена опечатка с импортом `LogWriter` в `conductor.py` при сборках.
- **fix(docs)**: Исправлены некорректные и устаревшие пути установки браузерного расширения (`browser_extension` -> `src/extension`) во всех файлах README и инструкциях.

## [1.11.2] - 2026-05-10

### Fixed

- fix(core): missing `LogWriter` import in `conductor.py` caused `NameError`
  and daemon crash on startup after fresh install from GitHub.
  Discovered during v1.11.1 field upgrade on Linux. Patched in venv,
  fixed in source. Introduced `scripts/update_version.py` for automated
  version management across all docs.

## [1.11.1] — 2026-05-03
### Fixed
- **fix(install)**: `_ensure_manifest()` — provisioned manifest before model download, eliminating `FileNotFoundError` on fresh installs (reported by user on curl-pipe path).
- **fix(install)**: `linux/install.sh` replaced with thin wrapper delegating to `mnemostroma service install` — eliminates `/dev/fd/linux/install.sh: No such file or directory` in curl-pipe mode.
- **fix(install)**: `install-daemon.sh` — editable install detection prevents GitHub pip from silently overwriting local source link (`R-09`).
- **fix(install)**: `systemctl enable` loop now reports per-unit failures instead of silent success (`R-05`).
- **fix(install)**: `mnemostroma-sse.service` `WorkingDirectory` uses systemd-native `%h` specifier (consistent with all other units) (`R-06`).
- **fix(install)**: `service install` failure in `install-daemon.sh` is now fatal (`exit 1`) rather than silently ignored (`R-02`).

## [1.11.0] — 2026-04-28
### Added
- **feat(storage)**: `Exact Time` search — exact time window queries capability for high-precision temporal routing.
- **feat(observer)**: `Content Branch` automation — mechanism #12 automatically intercepts, classifies, and saves `content` sessions to `ContentManager`.
- **feat(models)**: NER-модель переключена на `gliner_small-v2.5` INT8 (`GG-QandV/gliner_small-v2.5-onnx`, Apache-2.0). Действующая `distilbert-ner` покрывала 10 языков без русского и украинского и различала 4 типа сущностей. Новая на лобовом сравнении при рабочем пороге находит в 2–2.7 раза больше на ru/uk (замер: раунд 15) и проверена на 19 языках, минимум 23/30. Цена: +66 MB скачивания, RSS 241 против 188 MB, p50 107 мс против десятков на коротких текстах — гейт держит модель выключенной на большинстве наблюдений. Известный дефект: `organization` частично размечается как `location`. Бандл `distilbert-ner` из манифеста удалён: `_install_models` скачивает все бандлы, а не только активные, и оставленный фолбэк стоил бы каждому пользователю 130 MB мёртвого груза. Откат — вернуть запись бандла и `active_models.ner`, затем `mnemostroma install-models`. Код `BertNER` и движок `engine: "bert"` остаются на месте.

- **feat(models)**: токенный чанкинг — `chunk_content()` считает границы в токенах активного эмбеддера (цель 384, overlap 48). Прежняя реализация делила текст по `text.split("\n\n")` и токены не считала вовсе: длинный абзац становился одним чанком, энкодер обрезал его на 512 токенах, и остальной текст в память не попадал никогда. `enable_truncation` возвращается к роли последней защиты. Для `content_type == "code"` границы идут по определениям и строкам, для прозы — по абзацам и предложениям; фрагмент, который не влезает целиком, режется по словам, а слово длиннее окна — по символам: терять содержимое нельзя.

- **feat(memory,storage)**: инфраструктура мультивекторного индекса — таблица `session_chunk_vectors`, аллокатор `allocate_chunk_label()` и снятие меток `release_session_labels()`. Поиск умел несколько меток на сессию и раньше (дедупликация по `session_id`, `memory/search.py:55`) — не хватало только раздачи меток и хранилища. `sid_to_id` остаётся 1:1 и указывает на вектор саммари; чанковые метки живут в `sid_to_chunk_labels` и обратной карте `id_to_sid`. Поведение пока не меняется: векторы чанков никто не пишет, это следующий шаг.
- **fix(memory)**: `_next_session_label` после гидрации считается как `max(label) + 1`, а не `len(embeddings)`. С чанковыми метками последовательность длиннее числа сессий, и счёт по количеству выдавал бы уже занятые метки.
- **fix(memory)**: вытеснение снимает и чанковые метки тоже. Оставленная метка означает, что вытесненный текст продолжает отвечать на поиск — ровно тот дефект, ради которого писалась очистка меток саммари.

- **feat(observer)**: мультивектор включён в конвейере — длинный текст кодируется по чанкам, каждый вектор получает свою метку в индексе и строку в `session_chunk_vectors`. Вектор сессии остаётся агрегатом, поэтому continuation, conflict и скоринг видят то же, что видели. Короткий текст идёт одним проходом, как раньше: чанковый вектор дублировал бы вектор сессии и удваивал индекс впустую. Число чанков на сессию ограничено 32 (`MAX_CHUNKS_PER_SESSION`) — вставка целого файла иначе означала бы неограниченную работу в горячем пути обсервера; попадание в лимит пишется в лог и в `ctx.metrics["chunk_cap_hits"]`, потому что молчаливая потеря хвоста — ровно тот дефект, который этот этап и чинит.

- **fix(cli)**: манифест моделей в `~/.mnemostroma` обновляется при смене версии. Демон читает манифест оттуда, а не из пакета (`config.py:462`), и до этого обновление пакета оставляло старый файл: код новый, модели прежние, и ничего об этом не сообщало. Прежний манифест сохраняется рядом как `models_manifest.json.<версия>.bak`; одинаковые версии не трогаются, чтобы не стирать ручные правки.
- **fix(cli)**: `_check_environment_ready()` наконец вызывается — из `on` и `run`. Функция существовала и умела сказать «Run install-models --force», но её не вызывал никто: демон стартовал с неполными моделями молча, а отсутствие файла всплывало позже, при первой ленивой загрузке.
- **docs**: `UPGRADE.md` описывает обновление с новой NER-моделью и чанкингом, включая обязательный `install-models`; `README.md` помечает `mnemo-logs`/`mnemo-restart` как алиасы из `install-daemon.sh` и `mnemostroma-sse.service` как больше не устанавливаемый.

### Changed
- **refactor(api)**: Disabled explicit `save_content`, `content_get`, `ctx_expire`, and `ctx_urgent` MCP routes to enforce API minimization and "Agent does not write memory" invariant.

## [1.9.1] — 2026-04-27
### Added
- **feat(autobridge)**: `AutoBridgeWorker` — autonomous background context bridge generation for seamless AI agent handoffs (L5).
- **feat(windows)**: Full Windows feature-parity installer with Proxy and Watchdog via Task Scheduler (closes GAP-11, GAP-12).
- **feat(macos)**: Full macOS feature-parity with native `launchctl bootstrap` and multi-agent Proxy/Watchdog `.plist` injection (closes GAP-8, 9, 10).
- **feat(installer)**: All platforms now auto-download ONNX models during `setup` or service installation (closes GAP-5).
### Fixed
- **fix(linux)**: `mnemostroma-sse` is now correctly enabled by `install.sh` (closes GAP-1).
- **fix(linux)**: Improved Python detector fallback for pyenv/conda and fixed `clean-zombies` invocation edge cases (closes GAP-2, GAP-3, GAP-4).
- **fix(cli)**: `update.sh` and `mnemo-health.sh` now correctly track and reset `mnemostroma-ui` and `mnemostroma-sse` (closes GAP-14, 15).

## [1.8.5] — 2026-04-25
### Added
- **feat(observer)**: `anchor_replay.py` — A/B Testing tool for anchor logic evaluation.
- **feat(ner)**: Outcome entity extraction ("успешным", "провалено").
### Fixed
- **fix(ner)**: Decision/prohibition priority over technology [BUG-001].
- **fix(observer)**: Dynamic `SourceType` detection in pipeline [BUG-002].
- **fix(pipeline)**: Explicit entity attachment to `SessionBrief` for downstream tool consistency.
### Results
- Reached 33% decision coverage on real-world session data (baseline was 0%).

## [1.8.4] — 2026-04-23
### Fixed
- **Urgency Bug**: Expired sessions now correctly persist `urgency_active=False` to SQLite. Resolved 51 "frozen" sessions.
- **Dissolver Loop**: Implemented Rule 2 (RSS-based eviction) in `dissolver.py`. Eviction now considers actual RAM usage via `psutil`.
- **Memory Scaling**: Increased `session_window_size` to 400 (from 200) to better utilize the 650MB RAM budget.
### Added
- **Critical Guard**: Important and critical sessions are now protected from eviction unless RAM usage exceeds 90% of the hard limit.
- **Anchor Stoplist**: Observer now filters parasitic phrases using a configurable stop-list to prevent noisy anchor creation.
- **Regressions**: Added `tests/test_v184_regressions.py` covering memory and persistence invariants.

## [1.8.3] — 2026-04-20

### Fixed

- **Watchdog & UI Stabilization**: Finalized 2-phase watchdog and UI systemd integration for reliable background operation.
- **Daemon Detachment**: Fixed CLI stdin redirection to allow proper daemon detachment without terminal tethering.
- **Log Stripping**: Improved regex in `strip_logs_v2.py` for more reliable removal of sensitive diagnostic markers.

## [1.8.2] — 2026-04-20

### Added

- **Emergency RAM Reset**: Added "Hard RAM Reset (Emergency)" option to tray menu and `clean-zombies.py` script for aggressive process hunting.
- **Installation Pipeline**: Overhauled daemon installation logic for Linux (systemd), macOS (launchd), and Windows (Task Scheduler).

## [1.8.1] — 2026-04-17

### Fixed

- **Proxy Lifecycle**: Resolved runtime errors in the passthrough proxy lifecycle and unified versioning.

## [1.8.0] — 2026-04-14

- **feat(models)**: NER-модель переключена на `gliner_small-v2.5` INT8 (`GG-QandV/gliner_small-v2.5-onnx`, Apache-2.0). Действующая `distilbert-ner` покрывала 10 языков без русского и украинского и различала 4 типа сущностей. Новая на лобовом сравнении при рабочем пороге находит в 2–2.7 раза больше на ru/uk (замер: раунд 15) и проверена на 19 языках, минимум 23/30. Цена: +66 MB скачивания, RSS 241 против 188 MB, p50 107 мс против десятков на коротких текстах — гейт держит модель выключенной на большинстве наблюдений. Известный дефект: `organization` частично размечается как `location`. Бандл `distilbert-ner` из манифеста удалён: `_install_models` скачивает все бандлы, а не только активные, и оставленный фолбэк стоил бы каждому пользователю 130 MB мёртвого груза. Откат — вернуть запись бандла и `active_models.ner`, затем `mnemostroma install-models`. Код `BertNER` и движок `engine: "bert"` остаются на месте.

- **feat(models)**: токенный чанкинг — `chunk_content()` считает границы в токенах активного эмбеддера (цель 384, overlap 48). Прежняя реализация делила текст по `text.split("\n\n")` и токены не считала вовсе: длинный абзац становился одним чанком, энкодер обрезал его на 512 токенах, и остальной текст в память не попадал никогда. `enable_truncation` возвращается к роли последней защиты. Для `content_type == "code"` границы идут по определениям и строкам, для прозы — по абзацам и предложениям; фрагмент, который не влезает целиком, режется по словам, а слово длиннее окна — по символам: терять содержимое нельзя.

- **feat(memory,storage)**: инфраструктура мультивекторного индекса — таблица `session_chunk_vectors`, аллокатор `allocate_chunk_label()` и снятие меток `release_session_labels()`. Поиск умел несколько меток на сессию и раньше (дедупликация по `session_id`, `memory/search.py:55`) — не хватало только раздачи меток и хранилища. `sid_to_id` остаётся 1:1 и указывает на вектор саммари; чанковые метки живут в `sid_to_chunk_labels` и обратной карте `id_to_sid`. Поведение пока не меняется: векторы чанков никто не пишет, это следующий шаг.
- **fix(memory)**: `_next_session_label` после гидрации считается как `max(label) + 1`, а не `len(embeddings)`. С чанковыми метками последовательность длиннее числа сессий, и счёт по количеству выдавал бы уже занятые метки.
- **fix(memory)**: вытеснение снимает и чанковые метки тоже. Оставленная метка означает, что вытесненный текст продолжает отвечать на поиск — ровно тот дефект, ради которого писалась очистка меток саммари.

- **feat(observer)**: мультивектор включён в конвейере — длинный текст кодируется по чанкам, каждый вектор получает свою метку в индексе и строку в `session_chunk_vectors`. Вектор сессии остаётся агрегатом, поэтому continuation, conflict и скоринг видят то же, что видели. Короткий текст идёт одним проходом, как раньше: чанковый вектор дублировал бы вектор сессии и удваивал индекс впустую. Число чанков на сессию ограничено 32 (`MAX_CHUNKS_PER_SESSION`) — вставка целого файла иначе означала бы неограниченную работу в горячем пути обсервера; попадание в лимит пишется в лог и в `ctx.metrics["chunk_cap_hits"]`, потому что молчаливая потеря хвоста — ровно тот дефект, который этот этап и чинит.

- **fix(cli)**: манифест моделей в `~/.mnemostroma` обновляется при смене версии. Демон читает манифест оттуда, а не из пакета (`config.py:462`), и до этого обновление пакета оставляло старый файл: код новый, модели прежние, и ничего об этом не сообщало. Прежний манифест сохраняется рядом как `models_manifest.json.<версия>.bak`; одинаковые версии не трогаются, чтобы не стирать ручные правки.
- **fix(cli)**: `_check_environment_ready()` наконец вызывается — из `on` и `run`. Функция существовала и умела сказать «Run install-models --force», но её не вызывал никто: демон стартовал с неполными моделями молча, а отсутствие файла всплывало позже, при первой ленивой загрузке.
- **docs**: `UPGRADE.md` описывает обновление с новой NER-моделью и чанкингом, включая обязательный `install-models`; `README.md` помечает `mnemo-logs`/`mnemo-restart` как алиасы из `install-daemon.sh` и `mnemostroma-sse.service` как больше не устанавливаемый.

### Changed

- **Hexagonal Architecture**: Completed full transition to Ports & Adapters; decoupled toolset from direct SQLite dependencies.
- **API Minimization**: Streamlined MCP API to 12 core tools (8 Recollection / 4 Navigation).
- **Tool Removal**: Formally removed legacy tools (`ctx_active`, `ctx_urgent`, `ctx_expire`, `save_content`).

### Tests

- 100% test pass rate with updated architecture (435/435 tests).

## [1.7.5] — 2026-04-10

### Added

- **Passthrough HTTPS proxy** (`:8767`) — captures Claude Code ↔ Anthropic API traffic to Observer without modifying requests; self-signed TLS cert generated by `mnemostroma setup`
- `src/mnemostroma/integration/proxy_passthrough.py` — Starlette ASGI app, SSE-aware streaming, fire-and-forget `observe()` calls, in-process metrics
- `src/mnemostroma/setup/tls.py` — idempotent TLS cert generation (CA + server cert, 10-year, localhost SAN)
- `mcp_sse_adapter.py`: starts proxy server conditionally when cert files exist
- `mcp_stdio_adapter.py`: writes `~/.mnemostroma/current_session` on startup for proxy session binding
- `py.typed` — PEP 561 marker; `pyproject.toml` metadata (authors, keywords, OS classifiers, `[sse]`/`[all]` extras, `[project.urls]`)
- README: platform-specific install (pip/pipx), service table, Claude Desktop/Claude Code/IDE/proxy configs for Linux/macOS/Windows

### Removed

- `ctx_expire` and `save_content` removed from MCP public interface (stdio adapter + SSE adapter). Observer-internal `tools/write.py` unchanged.

### Fixed

- `mcp_stdio_adapter._ipc_call`: removed TOCTOU socket existence check; added `asyncio.wait_for(reader.readline(), timeout=10s)` to prevent hang on unresponsive daemon
- `proxy_passthrough.py`: `httpx.AsyncClient` lifecycle — manual close in SSE generator's `finally` block (not `async with`) to prevent connection closure before streaming starts

### Tests

- 23 new integration tests: `tests/test_integration/test_proxy_passthrough.py` (Layers A–F + tail invariants)
- Total: 403 tests

## [1.7.1] — 2026-04-07

### Added

- `PersistenceLayer` — формальный интерфейс между WorkingMemory и SQLite (Phase 9.2)
- CLI user mode: `mnemostroma setup / on / off / status`
- `config_default.json` — копируется при `setup` в `~/.mnemostroma/`
- `pyproject.toml`: package-data для config_default.json + models_manifest.json

### Fixed

- `pipeline.py`, `consolidation.py`, `dreamer.py`: `create_task(save_anchor/upsert_experience)` → `await ctx.persistence.*` — устранён fire-and-forget на священных записях
- `bridge.py`: ctx_sync делегирует в `PersistenceLayer.sync()` — WAL логика централизована
- `content_manager.py`, `daemon_metrics.py`, `dissolver.py`, `admin.py`, `__main__.py`: все db_manager → persistence

### Architecture

- `SystemContext.db_manager` → `SystemContext.persistence: Optional[PersistenceLayer]`
- `conductor.py`: `PersistenceLayer(db_manager)` + `persistence.wire_ctx(ctx)`
- Два явных пути записи зафиксированы: enqueue_session (5-sec batch) vs save_anchor/save_experience (immediate, never lost)

### Tests

- 303 passed (было 303 до 9.2, все сохранены + переписан test_bridge.py)
- `test_bridge.py`: переписан с `_make_persistence_mock()`
- `test_dissolver.py`, `test_anchor_decay.py`, `test_daemon_infra.py`: переведены на использование ctx.persistence

## [1.7.0] — 2026-04-04

### Added

- **Numpy MatrixSearch**: Replaced `hnswlib` with pure numpy implementation for semantic search (ADR-002).
- **Core Memory Features**: Implemented `marker()`, `Entity`, `Emotion`, `Atmosphere`, and `TemporalRelations`.
- **Subconscious Layers**: Added `Anchor Decay` engine and `Dreamer` background re-evaluation.
- **Persistence**: `t_rel` (temporal relations) persistence in SQLite with `check_anchor_schema` migration.
- **Experience Layer**: Added Emotional Patterns (`ATTRACT`/`REPEL`/`AMBIVALENT`) to `ExperienceCluster`.
- **Daemon Infra**: Added `PulseWriter`, `StatusWriter`, `flush()` mechanics, and signal handling (`SIGUSR1/2`).
- **CLI Tools**: Added `mnemostroma install-models` and `dump`/`growth` commands.
- **Reranker E2E**: Fully integrated `TinyBERT-L2-v2` with `multilingual-e5-small` (dim=384) embeddings.

- **feat(models)**: NER-модель переключена на `gliner_small-v2.5` INT8 (`GG-QandV/gliner_small-v2.5-onnx`, Apache-2.0). Действующая `distilbert-ner` покрывала 10 языков без русского и украинского и различала 4 типа сущностей. Новая на лобовом сравнении при рабочем пороге находит в 2–2.7 раза больше на ru/uk (замер: раунд 15) и проверена на 19 языках, минимум 23/30. Цена: +66 MB скачивания, RSS 241 против 188 MB, p50 107 мс против десятков на коротких текстах — гейт держит модель выключенной на большинстве наблюдений. Известный дефект: `organization` частично размечается как `location`. Бандл `distilbert-ner` из манифеста удалён: `_install_models` скачивает все бандлы, а не только активные, и оставленный фолбэк стоил бы каждому пользователю 130 MB мёртвого груза. Откат — вернуть запись бандла и `active_models.ner`, затем `mnemostroma install-models`. Код `BertNER` и движок `engine: "bert"` остаются на месте.

- **feat(models)**: токенный чанкинг — `chunk_content()` считает границы в токенах активного эмбеддера (цель 384, overlap 48). Прежняя реализация делила текст по `text.split("\n\n")` и токены не считала вовсе: длинный абзац становился одним чанком, энкодер обрезал его на 512 токенах, и остальной текст в память не попадал никогда. `enable_truncation` возвращается к роли последней защиты. Для `content_type == "code"` границы идут по определениям и строкам, для прозы — по абзацам и предложениям; фрагмент, который не влезает целиком, режется по словам, а слово длиннее окна — по символам: терять содержимое нельзя.

- **feat(memory,storage)**: инфраструктура мультивекторного индекса — таблица `session_chunk_vectors`, аллокатор `allocate_chunk_label()` и снятие меток `release_session_labels()`. Поиск умел несколько меток на сессию и раньше (дедупликация по `session_id`, `memory/search.py:55`) — не хватало только раздачи меток и хранилища. `sid_to_id` остаётся 1:1 и указывает на вектор саммари; чанковые метки живут в `sid_to_chunk_labels` и обратной карте `id_to_sid`. Поведение пока не меняется: векторы чанков никто не пишет, это следующий шаг.
- **fix(memory)**: `_next_session_label` после гидрации считается как `max(label) + 1`, а не `len(embeddings)`. С чанковыми метками последовательность длиннее числа сессий, и счёт по количеству выдавал бы уже занятые метки.
- **fix(memory)**: вытеснение снимает и чанковые метки тоже. Оставленная метка означает, что вытесненный текст продолжает отвечать на поиск — ровно тот дефект, ради которого писалась очистка меток саммари.

- **feat(observer)**: мультивектор включён в конвейере — длинный текст кодируется по чанкам, каждый вектор получает свою метку в индексе и строку в `session_chunk_vectors`. Вектор сессии остаётся агрегатом, поэтому continuation, conflict и скоринг видят то же, что видели. Короткий текст идёт одним проходом, как раньше: чанковый вектор дублировал бы вектор сессии и удваивал индекс впустую. Число чанков на сессию ограничено 32 (`MAX_CHUNKS_PER_SESSION`) — вставка целого файла иначе означала бы неограниченную работу в горячем пути обсервера; попадание в лимит пишется в лог и в `ctx.metrics["chunk_cap_hits"]`, потому что молчаливая потеря хвоста — ровно тот дефект, который этот этап и чинит.

- **fix(cli)**: манифест моделей в `~/.mnemostroma` обновляется при смене версии. Демон читает манифест оттуда, а не из пакета (`config.py:462`), и до этого обновление пакета оставляло старый файл: код новый, модели прежние, и ничего об этом не сообщало. Прежний манифест сохраняется рядом как `models_manifest.json.<версия>.bak`; одинаковые версии не трогаются, чтобы не стирать ручные правки.
- **fix(cli)**: `_check_environment_ready()` наконец вызывается — из `on` и `run`. Функция существовала и умела сказать «Run install-models --force», но её не вызывал никто: демон стартовал с неполными моделями молча, а отсутствие файла всплывало позже, при первой ленивой загрузке.
- **docs**: `UPGRADE.md` описывает обновление с новой NER-моделью и чанкингом, включая обязательный `install-models`; `README.md` помечает `mnemo-logs`/`mnemo-restart` как алиасы из `install-daemon.sh` и `mnemostroma-sse.service` как больше не устанавливаемый.

### Changed

- **MCP API**: Streamlined tools from 22 to 16, removing daemon-only tools and clarifying urgency policy.
- **Eviction Strategy**: Implemented Eviction Formula v2 for smarter RAM management.
- **Logging**: Added Safe/Debug logging mode to protect sensitive data.

### Planned

- **B.2: Continuation Detection**: implementation of scoring logic (HNSW + tags + recency).
- **B.3: Mention Type**: classifier for focus vs passing entities.
- **Safe Logging**: mode to disable diagnostic logs in `config.json`.
- **CLI**: `mnemostroma install-models` for automated environment setup.
- **Decay Engine**: background memory resolution reduction (Stage C).

## [1.6.2] - 2026-03-30

### Fixed

- **Regex Patterns**: Changed `DECISION` and `PROHIBITION` patterns from matching trailing character to positive lookahead `(?=[.,;!\n]|$)`. This enables catching entities at the end of the line and prevents delimiter consumption in the entity value.

## [1.6.1] - 2026-03-30

### Added

- **Hybrid NER**: Introduced `HybridNER` which combines DistilBERT token classification with regex patterns to improve extraction of technology-specific entities, decisions (RU/EN/UA), and prohibitions.

- **feat(models)**: NER-модель переключена на `gliner_small-v2.5` INT8 (`GG-QandV/gliner_small-v2.5-onnx`, Apache-2.0). Действующая `distilbert-ner` покрывала 10 языков без русского и украинского и различала 4 типа сущностей. Новая на лобовом сравнении при рабочем пороге находит в 2–2.7 раза больше на ru/uk (замер: раунд 15) и проверена на 19 языках, минимум 23/30. Цена: +66 MB скачивания, RSS 241 против 188 MB, p50 107 мс против десятков на коротких текстах — гейт держит модель выключенной на большинстве наблюдений. Известный дефект: `organization` частично размечается как `location`. Бандл `distilbert-ner` из манифеста удалён: `_install_models` скачивает все бандлы, а не только активные, и оставленный фолбэк стоил бы каждому пользователю 130 MB мёртвого груза. Откат — вернуть запись бандла и `active_models.ner`, затем `mnemostroma install-models`. Код `BertNER` и движок `engine: "bert"` остаются на месте.

- **feat(models)**: токенный чанкинг — `chunk_content()` считает границы в токенах активного эмбеддера (цель 384, overlap 48). Прежняя реализация делила текст по `text.split("\n\n")` и токены не считала вовсе: длинный абзац становился одним чанком, энкодер обрезал его на 512 токенах, и остальной текст в память не попадал никогда. `enable_truncation` возвращается к роли последней защиты. Для `content_type == "code"` границы идут по определениям и строкам, для прозы — по абзацам и предложениям; фрагмент, который не влезает целиком, режется по словам, а слово длиннее окна — по символам: терять содержимое нельзя.

- **feat(memory,storage)**: инфраструктура мультивекторного индекса — таблица `session_chunk_vectors`, аллокатор `allocate_chunk_label()` и снятие меток `release_session_labels()`. Поиск умел несколько меток на сессию и раньше (дедупликация по `session_id`, `memory/search.py:55`) — не хватало только раздачи меток и хранилища. `sid_to_id` остаётся 1:1 и указывает на вектор саммари; чанковые метки живут в `sid_to_chunk_labels` и обратной карте `id_to_sid`. Поведение пока не меняется: векторы чанков никто не пишет, это следующий шаг.
- **fix(memory)**: `_next_session_label` после гидрации считается как `max(label) + 1`, а не `len(embeddings)`. С чанковыми метками последовательность длиннее числа сессий, и счёт по количеству выдавал бы уже занятые метки.
- **fix(memory)**: вытеснение снимает и чанковые метки тоже. Оставленная метка означает, что вытесненный текст продолжает отвечать на поиск — ровно тот дефект, ради которого писалась очистка меток саммари.

- **feat(observer)**: мультивектор включён в конвейере — длинный текст кодируется по чанкам, каждый вектор получает свою метку в индексе и строку в `session_chunk_vectors`. Вектор сессии остаётся агрегатом, поэтому continuation, conflict и скоринг видят то же, что видели. Короткий текст идёт одним проходом, как раньше: чанковый вектор дублировал бы вектор сессии и удваивал индекс впустую. Число чанков на сессию ограничено 32 (`MAX_CHUNKS_PER_SESSION`) — вставка целого файла иначе означала бы неограниченную работу в горячем пути обсервера; попадание в лимит пишется в лог и в `ctx.metrics["chunk_cap_hits"]`, потому что молчаливая потеря хвоста — ровно тот дефект, который этот этап и чинит.

- **fix(cli)**: манифест моделей в `~/.mnemostroma` обновляется при смене версии. Демон читает манифест оттуда, а не из пакета (`config.py:462`), и до этого обновление пакета оставляло старый файл: код новый, модели прежние, и ничего об этом не сообщало. Прежний манифест сохраняется рядом как `models_manifest.json.<версия>.bak`; одинаковые версии не трогаются, чтобы не стирать ручные правки.
- **fix(cli)**: `_check_environment_ready()` наконец вызывается — из `on` и `run`. Функция существовала и умела сказать «Run install-models --force», но её не вызывал никто: демон стартовал с неполными моделями молча, а отсутствие файла всплывало позже, при первой ленивой загрузке.
- **docs**: `UPGRADE.md` описывает обновление с новой NER-моделью и чанкингом, включая обязательный `install-models`; `README.md` помечает `mnemo-logs`/`mnemo-restart` как алиасы из `install-daemon.sh` и `mnemostroma-sse.service` как больше не устанавливаемый.

### Changed

- **NER Pipeline**: Migrated `NERObserver` from `BertNER` to `HybridNER`. Full compliance with Rule 2 for CPU-bound offloading via `run_in_executor`.

## [1.6.0] - 2026-03-29

### Added

- **Config-Driven Model Manifest**: Introduced `models_manifest.json` to decouple model paths and parameters from the code.
- **Shared Model Architecture**: Transitioned to a single `gte-multilingual-base` (ONNX INT8) model shared between session and content embedding.
- **ONNX Memory Optimization**: Implemented the `enable_cpu_mem_arena = False` hack in `ModelRegistry` to keep RAM usage within limits.

- **feat(models)**: NER-модель переключена на `gliner_small-v2.5` INT8 (`GG-QandV/gliner_small-v2.5-onnx`, Apache-2.0). Действующая `distilbert-ner` покрывала 10 языков без русского и украинского и различала 4 типа сущностей. Новая на лобовом сравнении при рабочем пороге находит в 2–2.7 раза больше на ru/uk (замер: раунд 15) и проверена на 19 языках, минимум 23/30. Цена: +66 MB скачивания, RSS 241 против 188 MB, p50 107 мс против десятков на коротких текстах — гейт держит модель выключенной на большинстве наблюдений. Известный дефект: `organization` частично размечается как `location`. Бандл `distilbert-ner` из манифеста удалён: `_install_models` скачивает все бандлы, а не только активные, и оставленный фолбэк стоил бы каждому пользователю 130 MB мёртвого груза. Откат — вернуть запись бандла и `active_models.ner`, затем `mnemostroma install-models`. Код `BertNER` и движок `engine: "bert"` остаются на месте.

- **feat(models)**: токенный чанкинг — `chunk_content()` считает границы в токенах активного эмбеддера (цель 384, overlap 48). Прежняя реализация делила текст по `text.split("\n\n")` и токены не считала вовсе: длинный абзац становился одним чанком, энкодер обрезал его на 512 токенах, и остальной текст в память не попадал никогда. `enable_truncation` возвращается к роли последней защиты. Для `content_type == "code"` границы идут по определениям и строкам, для прозы — по абзацам и предложениям; фрагмент, который не влезает целиком, режется по словам, а слово длиннее окна — по символам: терять содержимое нельзя.

- **feat(memory,storage)**: инфраструктура мультивекторного индекса — таблица `session_chunk_vectors`, аллокатор `allocate_chunk_label()` и снятие меток `release_session_labels()`. Поиск умел несколько меток на сессию и раньше (дедупликация по `session_id`, `memory/search.py:55`) — не хватало только раздачи меток и хранилища. `sid_to_id` остаётся 1:1 и указывает на вектор саммари; чанковые метки живут в `sid_to_chunk_labels` и обратной карте `id_to_sid`. Поведение пока не меняется: векторы чанков никто не пишет, это следующий шаг.
- **fix(memory)**: `_next_session_label` после гидрации считается как `max(label) + 1`, а не `len(embeddings)`. С чанковыми метками последовательность длиннее числа сессий, и счёт по количеству выдавал бы уже занятые метки.
- **fix(memory)**: вытеснение снимает и чанковые метки тоже. Оставленная метка означает, что вытесненный текст продолжает отвечать на поиск — ровно тот дефект, ради которого писалась очистка меток саммари.

- **feat(observer)**: мультивектор включён в конвейере — длинный текст кодируется по чанкам, каждый вектор получает свою метку в индексе и строку в `session_chunk_vectors`. Вектор сессии остаётся агрегатом, поэтому continuation, conflict и скоринг видят то же, что видели. Короткий текст идёт одним проходом, как раньше: чанковый вектор дублировал бы вектор сессии и удваивал индекс впустую. Число чанков на сессию ограничено 32 (`MAX_CHUNKS_PER_SESSION`) — вставка целого файла иначе означала бы неограниченную работу в горячем пути обсервера; попадание в лимит пишется в лог и в `ctx.metrics["chunk_cap_hits"]`, потому что молчаливая потеря хвоста — ровно тот дефект, который этот этап и чинит.

- **fix(cli)**: манифест моделей в `~/.mnemostroma` обновляется при смене версии. Демон читает манифест оттуда, а не из пакета (`config.py:462`), и до этого обновление пакета оставляло старый файл: код новый, модели прежние, и ничего об этом не сообщало. Прежний манифест сохраняется рядом как `models_manifest.json.<версия>.bak`; одинаковые версии не трогаются, чтобы не стирать ручные правки.
- **fix(cli)**: `_check_environment_ready()` наконец вызывается — из `on` и `run`. Функция существовала и умела сказать «Run install-models --force», но её не вызывал никто: демон стартовал с неполными моделями молча, а отсутствие файла всплывало позже, при первой ленивой загрузке.
- **docs**: `UPGRADE.md` описывает обновление с новой NER-моделью и чанкингом, включая обязательный `install-models`; `README.md` помечает `mnemo-logs`/`mnemo-restart` как алиасы из `install-daemon.sh` и `mnemostroma-sse.service` как больше не устанавливаемый.

### Changed

- **Embedding Dimension**: Unified embedding dimension to **768d** (removing MRL truncation).
- **RAM Limits**: Increased resource limits to **650MB (soft)** and **750MB (hard)** to accommodate the new model requirements.
- **Model Registry**: Refactored `ModelRegistry` to use the manifest and provide pre-initialized shared sessions.

### Fixed

- **Content lazy-loading**: Unified the loading logic for all embedding operations.

## [1.5.1] - 2026-03-26

### Added

- **Configuration Centralization**: All implicit feedback weights, EMA alpha, and SQLite resource Pragmas moved to `config.json`.
- **Modular Pipeline**: Extracted `compress_text` and scoring helpers to `observer/utils.py` and `memory/scoring.py`.

### Fixed

- **EMA Calculation**: Corrected formula in `implicit.py` to ensure baseline scaling (neutral signals no longer drift to 0.9).
- **Shutdown Reliability**: Fixed race condition in `DatabaseManager.stop()` ensuring full queue flush before worker exit.
- **Index Consistency**: Unified HNSW labeling logic in `SystemContext.get_hnsw_label()` to resolve `sid_to_id` mapping errors.
- **SQLite Performance**: Pragmas (cache/mmap) are now dynamically loaded from config.

## [1.5.0] - 2026-03-26

### Added

- **Phase 7 Implementation**: 
  - `ModelRegistry` ONNX lazy-loading wrappers (`session_embedder`, `content_embedder`, `ner_observer`, `reranker`).
  - `ConductorProxy` integration layer for XML-based context injection into LLM prompts.
  - `tools/admin.py` with `ctx.status()`, `ctx.sync()`, and `ctx.dump()`.
- **Conflict Detector (Phase 3)**: Semantic dissonance detection using HNSW cosine similarity and Levenshtein distance.
- **Feedback Loop (v1.5)**: `ImplicitFeedbackTracker` for automated USE/IGNORE signal processing.
- **Persistence Layer**: Log instrumentation (18 points) and `logs.db` storage.

### Fixed

- **Architectural Compliance**: 
  - Added missing `deep_use_count` and `last_use_ts` to `sessions` table.
  - Enabled feedback field persistence in `DatabaseManager` flush logic.
  - Refactored `ContentManager` to use unified async queue for non-blocking writes.
  - Resolved `Dissolver` operational gap by enabling background RAM eviction loop.
  - Normalized Content branch embeddings to `float16` for system-wide consistency.
- **EMA Scoring**: Corrected formula in `ImplicitFeedbackTracker` for neutral/negative signals.
- **HNSW Content Index**: Corrected initialization with high-precision parameters (M=32, ef=400).
- **SystemContext (T04)**: Migrated from `Optional[Any]` to strict typing and unified infrastructure access.
- **HNSW Safety**: Added checks for empty indices in `knn_query` to prevent runtime crashes.
- **NER Mock**: Fixed TypeError in `observer_pipeline` regarding empty metadata.

### Security

- **Fail-fast Core**: Added `__post_init__` to `ModelRegistry` to ensure local model storage directory existence.

## [1.0.0] - 2026-03-24

- Initial project bootstrap: Conductor, Observer, RAM Index.
