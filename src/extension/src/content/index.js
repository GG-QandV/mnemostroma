/** @file index.js — world: MAIN.
 *  Центральный контент-скрипт: DOM-наблюдение, сбор обменов, SPA-навигация.
 *  Общается с service worker через bridge.js (world: ISOLATED) via postMessage. */

import {
  SUPPORTED_SITES,
  HOSTNAME_SHORT,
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
import { getSelectors, checkSelector } from '../shared/selectors.js';
import { discoverSelector, rememberedSelector } from '../shared/discovery.js';
import { createTransportCapture, installNetworkHook } from './transport_capture.js';
import { shouldEnableDomObserver } from '../shared/capture_mode.js';
import { getProviderParser } from './providers/index.js';
import { createArbiter } from '../shared/arbiter.js';
import { createAnswerWatcher } from '../shared/answer_watcher.js';
import { listenForSubmit } from '../shared/submit_listener.js';
import { deliver } from '../shared/deliver.js';
import { formatExchange } from '../shared/payload.js';
import { CHAT_ID_KEY as GEMINI_CHAT_ID_KEY } from './adapters/gemini.js';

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
let _initialized       = false;
let _navEpoch          = 0;
let _transportCore     = null;
let _captureMode       = DEFAULT_CAPTURE_MODE;
let _uninstallNetworkHook = null;
let _regenerateAt       = 0;
let _watcher            = null;   // finds finished answers on the page
let _chatHasId          = false;  // the address names the chat, i.e. it is not a brand-new one
let _lastCommitAt       = 0;
let _expectTimer        = null;

const REGENERATE_TTL_MS = 600_000;
// A question without any capture after this long means the page layout is not understood
const CAPTURE_DEADLINE_MS = 180_000;
const CAPTURE_RECHECK_MS  = 60_000;
const CAPTURE_GIVE_UP_MS  = 1_800_000;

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

function _buildPayload({ source, userText, llmText, isRegenerate }) {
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
      capture_source: source === 'transport' ? CAPTURE_SOURCE_TRANSPORT : CAPTURE_SOURCE_DOM,
      capture_meta: { provider: shortName },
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
    _uninstallNetworkHook = installNetworkHook({
      parser,
      core: _transportCore,
      getNavEpoch: () => _navEpoch,
      onMetric: (name) => _sendMessage({ type: 'TRANSPORT_METRIC', hostname, metric: name }),
    });
  }
}

// ─── Инициализация сессии ───────────────────────────────────────────────────

function _currentChat() {
  const url = window.location.href;
  const ownId = adapter?.extractChatId?.(url) ?? null;
  const hasId = shortName === 'gemini' ? /\/(app|gem\/[^/]+)\/[\w-]/.test(url) : ownId !== null;
  const segments = new URL(url).pathname.split('/').filter(Boolean);
  // Without an id: the last path segment; a bare "/" keeps the id generated for it
  const id = ownId ?? segments.at(-1) ?? (_chatHasId ? null : chatId) ?? crypto.randomUUID();
  return { id, hasId };
}

async function _initSession({ id: newChatId, hasId } = _currentChat()) {
  _chatHasId = hasId;
  if (newChatId === chatId) return; // та же беседа — не сбрасываем

  chatId          = newChatId;
  sessionId       = generateSessionId(shortName, chatId);
  exchangeCounter = 0;
  retryCounter    = 0;
  _resetIdleTimer();

  console.info(`[Mnemostroma] session init: ${sessionId}`);
}

// ─── Commit exchange ─────────────────────────────────────────────────────────

function _readResponse(el) {
  return adapter?.extractLlmResponse?.(el) || el?.innerText || '';
}

async function _commitExchange({ source, userText, llmText, onResult }) {
  _lastCommitAt = Date.now();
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

  const payload = _buildPayload({ source, userText: user, llmText, isRegenerate });
  _resetIdleTimer();

  const taken = await deliver(payload);
  if (!taken) console.warn('[Mnemostroma] capture not accepted by the extension');
  onResult?.(taken);
}

const _isVisible = (el) => {
  const rect = el.getBoundingClientRect();
  return rect.width > 0 && rect.height > 0 && getComputedStyle(el).visibility !== 'hidden';
};

function _isStreaming() {
  return !!selectors?.stopButton && [...document.querySelectorAll(selectors.stopButton)].some(_isVisible);
}

function _readLatest() {
  const all = containerEl && responseSelector ? containerEl.querySelectorAll(responseSelector) : [];
  const el = all[all.length - 1] ?? null;
  return { el, text: el?.textContent ?? '', count: all.length };
}

/**
 * The answer text itself is watched on every site: button labels are translated
 * and renamed, so they only shorten the wait.
 */
function _createWatcher() {
  return createAnswerWatcher({
    read: _readLatest,
    isStreaming: _isStreaming,
    // Gemini hides its spinner when the text starts, not when it ends
    ...(shortName === 'gemini' ? { quietAfterStopMs: 10_000 } : {}),
    onAnswer: (el) => _arbiter.dom(el, _readResponse),
  });
}

// ─── Question asked ─────────────────────────────────────────────────────────

function _onSubmit(text) {
  _watcher?.submitted();
  pendingUserMessage = text;
  _regenerateAt = 0;
  _expectCapture();
}

/** Notices that a question was asked and nothing was captured, and reports it. */
function _expectCapture() {
  const askedAt = Date.now();
  const before = _readLatest();
  clearTimeout(_expectTimer);

  const check = () => {
    if (_lastCommitAt >= askedAt) return;
    const busy = (_transportCore?.activeCount() ?? 0) > 0 || _isStreaming();
    if (busy && Date.now() - askedAt < CAPTURE_GIVE_UP_MS) {
      _expectTimer = setTimeout(check, CAPTURE_RECHECK_MS);
      return;
    }
    const isFresh = (r) => r.el && r.text.trim() && (r.text !== before.text || r.count > before.count);
    if (!_readLatest().el) responseSelector = discoverSelector(hostname) ?? responseSelector;
    const latest = _readLatest();
    if (isFresh(latest)) _arbiter.dom(latest.el, _readResponse);
    // Answers of the known kind exist, just no new one: the site did not reply
    else if (!latest.el) _sendMessage({ type: 'SELECTOR_BROKEN', hostname });
  };
  _expectTimer = setTimeout(check, CAPTURE_DEADLINE_MS);
}

// ─── Regenerate ─────────────────────────────────────────────────────────────

function _onRegenerateCallback() {
  _watcher?.submitted();
  _regenerateAt = Date.now();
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
            sessionStorage.setItem(GEMINI_CHAT_ID_KEY, cid);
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
  const chat = _currentChat();
  // Sites call replaceState for their own needs; the same chat keeps its capture running
  if (chat.id === chatId) return;

  const wasNewChat = !_chatHasId;
  _watcher?.navigated(); // before the session changes: an unfinished answer belongs to the old chat
  await _initSession(chat).catch(err =>
    console.warn('[Mnemostroma] navigation init error:', err)
  );

  // Патч #7: SITE_CHANGED только при навигации, не при init()
  _sendMessage({ type: 'SITE_CHANGED', hostname });
  // A new chat gets its address while its first answer is streaming: the same conversation
  if (!wasNewChat) {
    _navEpoch++;
    _transportCore?.setNavEpoch(_navEpoch);
  }

  containerEl = document.querySelector(selectors?.container ?? 'body') ?? document.body;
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

  responseSelector = selectors?.responseContainer ?? null;
  if (!await checkSelector(hostname, responseSelector)) {
    responseSelector = rememberedSelector(hostname) ?? discoverSelector(hostname) ?? responseSelector;
  }

  // Патч #2: всегда fallback на body
  containerEl = document.querySelector(selectors?.container ?? 'body') ?? document.body;

  // Инициализация сессии
  await _initSession();

  // Подписка на регенерацию
  if (adapter?.onRegenerate) {
    adapter.onRegenerate(_onRegenerateCallback);
  }

  listenForSubmit(_onSubmit);

  // The page is read in every mode except strict transport_only
  if (shouldEnableDomObserver(_captureMode)) {
    _watcher = _createWatcher();
    window.addEventListener('pagehide', () => _watcher.flush());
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

init().catch(err => console.error('[Mnemostroma] init failed:', err));
