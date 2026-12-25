/** @file index.js — world: MAIN.
 *  Центральный контент-скрипт: DOM-наблюдение, сбор обменов, SPA-навигация.
 *  Общается с service worker через bridge.js (world: ISOLATED) via postMessage. */

import {
  SUPPORTED_SITES,
  HOSTNAME_SHORT,
  STREAM_END_SETTLE_MS,
  SESSION_IDLE_TIMEOUT_MS,
  CAPTURE_SOURCE_DOM,
  CAPTURE_SOURCE_TRANSPORT,
  CAPTURE_MODE_DOM_ONLY,
  CAPTURE_MODE_TRANSPORT_FIRST,
  CAPTURE_MODE_TRANSPORT_ONLY,
  DEFAULT_CAPTURE_MODE,
  CAPTURE_KILL_SWITCH_KEY,
  IS_MCP_TUNNELING_ENABLED,
} from '../shared/constants.js';
import { generateSessionId, generateExchangeId, generateRegenerateId } from '../shared/session.js';
import { extractArtifacts } from '../shared/artifacts.js';
import { getSelectors, checkSelector } from '../shared/selectors.js';
import { discoverSelector, updateSelectorsTable } from '../shared/discovery.js';
import { createTransportCapture, installFetchHook } from './transport_capture.js';
import { shouldEnableDomObserver } from '../shared/capture_mode.js';
import { getProviderParser } from './providers/index.js';
import { createArbiter, watchStableText } from '../shared/arbiter.js';
import { deliver } from '../shared/deliver.js';
import { formatExchange } from '../shared/payload.js';

// ─── Глобальное состояние ───────────────────────────────────────────────────

const hostname  = window.location.hostname;
const shortName = HOSTNAME_SHORT[hostname] ?? hostname;

let adapter            = null;
let selectors          = null;
let sessionId          = null;
let chatId             = null;
let exchangeCounter    = 0;
let retryCounter       = 0;
let containerEl        = null;
let responseSelector   = null;
let pendingUserMessage = null;
let _idleTimer         = null;
let _observer          = null;   // ссылка на активный MutationObserver (патч #5)
let _streamActive      = false;  // флаг активного стрима (патч #1)
let _initialized       = false;
let _navEpoch          = 0;
let _transportCore     = null;
let _captureMode       = DEFAULT_CAPTURE_MODE;
let _uninstallFetchHook = null;
let _regenerateAt       = 0;
let _cancelWatch        = null;

const REGENERATE_TTL_MS = 120_000;

// Every capture, from any source, goes through this arbiter
const _arbiter = createArbiter({
  commit: (exchange) => {
    _commitExchange(exchange).catch(err => console.warn('[Mnemostroma] capture failed:', err?.name));
  },
  isTransportBusy: () => (_transportCore?.activeCount() ?? 0) > 0,
});

// ─── Мост к service worker ──────────────────────────────────────────────────

function _sendMessage(msg) {
  window.postMessage(
    { __mnemo: true, ...msg },
    window.location.origin
  );
}

/** Ждём ACK от bridge.js что он готов принимать сообщения */
function _waitForBridge() {
  return new Promise(resolve => {
    const handler = (event) => {
      if (event.origin !== window.location.origin) return;
      if (event.data?.__mnemo_bridge_ready) {
        window.removeEventListener('message', handler);
        resolve();
      }
    };
    window.addEventListener('message', handler);
    setTimeout(resolve, 150); // fallback: bridge уже отправил ready до нашего listener
  });
}

// ─── Idle timer ─────────────────────────────────────────────────────────────

function _resetIdleTimer() {
  clearTimeout(_idleTimer);
  _idleTimer = setTimeout(() => {
    sessionId       = null;
    exchangeCounter = 0;
    retryCounter    = 0;
    chatId          = null;
    console.info('[Mnemostroma] session idle timeout — reset');
  }, SESSION_IDLE_TIMEOUT_MS);
}

// ─── Сборка payload ─────────────────────────────────────────────────────────

function _buildPayload({ userText, llmText, responseEl, isRegenerate }) {
  const exchangeId = isRegenerate
    ? generateRegenerateId(sessionId, exchangeCounter, retryCounter)
    : generateExchangeId(sessionId, exchangeCounter);

  return {
    type:    'COLLECT',
    hostname,
    payload: {
      session_id:  sessionId,
      chatId,
      exchangeId,
      url:         window.location.href,
      text:        formatExchange(userText, llmText),
      timestamp:   new Date().toISOString(),
      isRegenerate,
      capture_source: CAPTURE_SOURCE_DOM,
      capture_meta: { provider: shortName },
      artifacts:   responseEl ? extractArtifacts(responseEl) : [],
    },
  };
}

function _buildTransportPayload({ userText, llmText, isRegenerate }) {
  const exchangeId = isRegenerate
    ? generateRegenerateId(sessionId, exchangeCounter, retryCounter)
    : generateExchangeId(sessionId, exchangeCounter);
  return {
    type: 'COLLECT',
    hostname,
    payload: {
      session_id: sessionId,
      chatId,
      exchangeId,
      url: window.location.href,
      text: formatExchange(userText, llmText),
      timestamp: new Date().toISOString(),
      isRegenerate,
      capture_source: CAPTURE_SOURCE_TRANSPORT,
      capture_meta: { provider: shortName },
      artifacts: [],
    },
  };
}

function _readCaptureMode() {
  // RELEASE GUARD: If MCP network tunneling is globally disabled, force DOM-only mode for stability.
  if (!IS_MCP_TUNNELING_ENABLED) return CAPTURE_MODE_DOM_ONLY;

  if (localStorage.getItem(CAPTURE_KILL_SWITCH_KEY)) return CAPTURE_MODE_DOM_ONLY;
  const value = localStorage.getItem('mnemo_capture_mode');
  if (value === CAPTURE_MODE_DOM_ONLY || value === CAPTURE_MODE_TRANSPORT_FIRST || value === CAPTURE_MODE_TRANSPORT_ONLY) {
    return value;
  }
  return DEFAULT_CAPTURE_MODE;
}

function _initTransportCore() {
  const parser = getProviderParser(shortName);
  _transportCore = createTransportCapture({
    provider: shortName,
    tabId: 'tab0',
    onMetric: (name) => {
      // Mid phase: placeholder for transport metrics relay.
      if (name === 'stale_chunk_drop') {
        console.debug('[Mnemostroma] stale transport chunk dropped');
      }
      if (name === 'parse_error' || name === 'finalization_timeout_rate' || name === 'stale_chunk_drop') {
        _sendMessage({ type: 'TRANSPORT_METRIC', hostname, metric: name });
      }
    },
    onStream: () => _arbiter.transportStreaming(),
    onFinalized: (exchange) => _arbiter.transport(exchange),
  });
  _transportCore.setNavEpoch(_navEpoch);

  if (parser) {
    _uninstallFetchHook = installFetchHook({
      parser,
      core: _transportCore,
      getNavEpoch: () => _navEpoch,
      onMetric: (name) => _sendMessage({ type: 'TRANSPORT_METRIC', hostname, metric: name }),
    });
  }
}

// ─── Инициализация сессии ───────────────────────────────────────────────────

async function _initSession() {
  let newChatId = null;

  if (shortName === 'gemini') {
    // Шаг 1: DOM-атрибуты (§4.2)
    const threadEl = document.querySelector('[data-thread-id],[data-conversation-id]');
    newChatId = threadEl?.dataset.threadId ?? threadEl?.dataset.conversationId ?? null;

    // Шаг 3: sessionStorage — заполняется fetch-перехватчиком (шаг 2)
    if (!newChatId) {
      newChatId = sessionStorage.getItem('mnemo-gemini-chatid');
    }

    // Шаг 4: fallback UUID → сохранить в sessionStorage
    if (!newChatId) {
      newChatId = crypto.randomUUID();
      sessionStorage.setItem('mnemo-gemini-chatid', newChatId);
    }
  } else if (adapter?.extractChatId) {
    newChatId = adapter.extractChatId(window.location.href);
  }

  // Общий fallback: последний сегмент пути
  if (!newChatId) {
    const segments = new URL(window.location.href).pathname.split('/').filter(Boolean);
    newChatId = segments[segments.length - 1] ?? crypto.randomUUID();
  }

  if (newChatId === chatId) return; // та же беседа — не сбрасываем

  chatId          = newChatId;
  sessionId       = generateSessionId(shortName, chatId);
  exchangeCounter = 0;
  retryCounter    = 0;
  _streamActive   = false; // сброс флага стрима при смене сессии
  _resetIdleTimer();

  console.info(`[Mnemostroma] session init: ${sessionId}`);
}

// ─── Commit exchange ─────────────────────────────────────────────────────────

function _readResponse(el) {
  return adapter?.extractLlmResponse?.(el) || el?.innerText || '';
}

function _latestResponse() {
  if (!containerEl || !responseSelector) return null;
  const all = containerEl.querySelectorAll(responseSelector);
  return all.length ? all[all.length - 1] : null;
}

async function _commitExchange({ source, el, userText, llmText, onResult }) {
  // The idle timer clears the session; the same tab must keep capturing
  if (!sessionId) await _initSession();

  const user = userText || pendingUserMessage || adapter?.extractUserMessage?.() || '';
  pendingUserMessage = null;

  const isRegenerate = Date.now() - _regenerateAt < REGENERATE_TTL_MS;
  _regenerateAt = 0;
  if (isRegenerate) {
    retryCounter++;
  } else {
    exchangeCounter++;
    retryCounter = 0;
  }

  const payload = source === 'transport'
    ? _buildTransportPayload({ userText: user, llmText, isRegenerate })
    : _buildPayload({ userText: user, llmText, responseEl: el, isRegenerate });
  _resetIdleTimer();

  const taken = await deliver(payload);
  if (!taken) console.warn('[Mnemostroma] capture not accepted by the extension');
  onResult?.(taken);
}

// Captures the next response once it stops changing (regenerate, Grok submit)
function _captureWhenStable() {
  _cancelWatch?.();
  _cancelWatch = watchStableText({
    readText: () => _readResponse(_latestResponse()),
    isStreaming: () => !!(selectors?.stopButton && document.querySelector(selectors.stopButton)),
    onStable: () => {
      const el = _latestResponse();
      if (el) _arbiter.dom(el, _readResponse);
    },
  });
}

// ─── Regenerate ─────────────────────────────────────────────────────────────

function _onRegenerateCallback() {
  _regenerateAt = Date.now();
  _captureWhenStable();
}

// ─── MutationObserver ───────────────────────────────────────────────────────

function _observeContainer() {
  // Патч #5: disconnect предыдущего observer перед переустановкой
  if (_observer) {
    _observer.disconnect();
    _observer = null;
  }

  // Патч #2: containerEl всегда определён (fallback на body)
  if (!containerEl || !responseSelector) return;

  _observer = new MutationObserver(() => {
    const stopBtn = selectors?.stopButton
      ? document.querySelector(selectors.stopButton)
      : null;

    // Патч #1: отслеживаем появление и исчезновение stopButton
    if (stopBtn && !_streamActive) {
      _streamActive = true; // стрим начался
      return;
    }

    if (!stopBtn && _streamActive) {
      _streamActive = false; // стрим закончился

      clearTimeout(_observeContainer._debounce);
      _observeContainer._debounce = setTimeout(() => {
        const responseEl = _latestResponse();
        if (responseEl) _arbiter.dom(responseEl, _readResponse);
      }, STREAM_END_SETTLE_MS);
    }
  });

  _observer.observe(containerEl, { childList: true, subtree: true });
  console.info('[Mnemostroma] MutationObserver installed on', responseSelector);
}

// ─── Gemini fetch interceptor (world: MAIN, §3.2 / §13.3) ──────────────────

function _installGeminiFetchInterceptor() {
  if (shortName !== 'gemini') return;

  const _origFetch = window.fetch.bind(window);
  window.fetch = async function (input, init) {
    const response = await _origFetch(input, init);

    try {
      const url = typeof input === 'string' ? input : input?.url ?? '';
      if (url.includes('conversationId') || url.includes('/conversation')) {
        response.clone().json().then(data => {
          // Шаг 2 из §4.2: conversationId из Gemini API fetch
          const cid = data?.conversationId ?? data?.conversation?.id;
          if (cid) {
            sessionStorage.setItem('mnemo-gemini-chatid', cid);
            if (cid !== chatId) _onNavigation();
          }
        }).catch(() => {});
      }
    } catch (_) {}

    return response;
  };
}

// ─── SPA-навигация ──────────────────────────────────────────────────────────

async function _onNavigation() {
  await _initSession().catch(err =>
    console.warn('[Mnemostroma] navigation init error:', err)
  );

  // Патч #7: SITE_CHANGED только при навигации, не при init()
  _sendMessage({ type: 'SITE_CHANGED', hostname });
  _navEpoch++;
  if (_transportCore) _transportCore.setNavEpoch(_navEpoch);

  // Патч #6: переустановить observer при смене чата
  containerEl = document.querySelector(selectors?.container ?? 'body') ?? document.body;
  _observeContainer();
}

// ─── Точка входа ────────────────────────────────────────────────────────────

async function init() {
  if (_initialized) return;
  _initialized = true;

  // Ждём bridge.js
  await _waitForBridge();

  // Проверяем что сайт поддерживается
  if (!SUPPORTED_SITES.includes(hostname)) {
    console.info('[Mnemostroma] unsupported site, exiting');
    return;
  }

  _captureMode = _readCaptureMode();
  if (shortName === 'perplexity') {
    _captureMode = CAPTURE_MODE_DOM_ONLY;
  }
  if (_captureMode !== CAPTURE_MODE_DOM_ONLY) {
    _initTransportCore();
  }

  // Динамический импорт адаптера
  try {
    const mod = await import(`./adapters/${shortName}.js`);
    adapter = mod.default ?? mod;
  } catch (err) {
    console.warn('[Mnemostroma] adapter load failed:', err.message);
  }

  // Перехватчик для Gemini (до getSelectors, до _initSession)
  _installGeminiFetchInterceptor();

  // Загрузка селекторов
  selectors = await getSelectors(hostname);

  // Проверка рабочего селектора / discovery
  const selectorOk = await checkSelector(hostname, selectors?.responseContainer);
  if (!selectorOk) {
    const discovered = await discoverSelector(hostname);
    if (discovered) {
      await updateSelectorsTable(hostname, discovered);
      selectors = await getSelectors(hostname); // перечитать с обновлённым
    }
  }

  responseSelector = selectors?.responseContainer ?? null;
  // Патч #2: всегда fallback на body
  containerEl = document.querySelector(selectors?.container ?? 'body') ?? document.body;

  // Инициализация сессии
  await _initSession();

  // Подписка на регенерацию
  if (adapter?.onRegenerate) {
    adapter.onRegenerate(_onRegenerateCallback);
  }

  if (shortName === 'grok' && adapter?.initSubmitListener) {
    adapter.initSubmitListener(() => {
      _savePendingUserMessage();
      _captureWhenStable();
    });
  } else if ((shortName === 'gemini' || shortName === 'deepseek') && adapter?.initSubmitListener) {
    adapter.initSubmitListener((responseEl) => {
      _savePendingUserMessage();
      if (responseEl) _arbiter.dom(responseEl, _readResponse);
    });
  } else if (adapter?.initSubmitListener) {
    adapter.initSubmitListener(_savePendingUserMessage);
  }

  // DOM observer (disabled only in strict transport_only mode)
  if (shouldEnableDomObserver(_captureMode)) {
    _observeContainer();
  }

  // SPA-навигация: history override — строго внутри init()
  const _origPushState    = history.pushState.bind(history);
  const _origReplaceState = history.replaceState.bind(history);

  history.pushState = function (...args) {
    _origPushState(...args);
    _onNavigation();
  };
  history.replaceState = function (...args) {
    _origReplaceState(...args);
    _onNavigation();
  };

  window.addEventListener('popstate', _onNavigation);

  console.info(`[Mnemostroma] init complete on ${hostname}`);
}

// ─── Вспомогательные ────────────────────────────────────────────────────────

function _savePendingUserMessage() {
  if (adapter?.extractUserMessage) {
    pendingUserMessage = adapter.extractUserMessage();
  }
}

init().catch(err => console.error('[Mnemostroma] init failed:', err));
