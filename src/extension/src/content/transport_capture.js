/** @file transport_capture.js
 *  Transport-first capture core (phase: mid skeleton).
 *  Provides deterministic request IDs, state transitions, timeout handling,
 *  and nav-epoch stale chunk protection.
 */

import { isAllowed } from './providers/base.js';

const EVENT_TYPES = new Set([
  'request_start',
  'user_input',
  'assistant_delta',
  'assistant_done',
  'request_abort',
  'request_error',
]);

export function validateTransportEvent(event) {
  return !!event && typeof event === 'object' && EVENT_TYPES.has(event.event_type);
}

export function buildRequestId({
  provider = 'unknown',
  method = 'GET',
  canonicalPath = '/',
  tabId = 'tab0',
  navEpoch = 0,
  seq = 0,
} = {}) {
  const input = `${provider}|${method}|${canonicalPath}|${tabId}|${navEpoch}|${seq}`;
  // Lightweight deterministic hash (FNV-1a variant) to avoid async crypto dependency.
  let hash = 2166136261;
  for (let i = 0; i < input.length; i++) {
    hash ^= input.charCodeAt(i);
    hash = Math.imul(hash, 16777619);
  }
  return `req_${(hash >>> 0).toString(16)}`;
}

function createTimeoutMatrix(overrides = {}) {
  return {
    // Deltas arrive live: these must outlast a model that pauses to think
    first_delta_timeout_ms: 60000,
    stream_idle_timeout_ms: 60000,
    finalize_timeout_ms: 4000,
    ...overrides,
  };
}

export function createTransportCapture({
  onFinalized = () => {},
  onMetric = () => {},
  onStream = () => {},
  provider = 'generic',
  tabId = 'tab0',
  timeoutOverrides = {},
} = {}) {
  let navEpoch = 0;
  let seq = 0;
  const requests = new Map();
  const t = createTimeoutMatrix(timeoutOverrides);

  function _setTimer(req, key, ms, fn) {
    clearTimeout(req.timers[key]);
    req.timers[key] = setTimeout(fn, ms);
  }

  function _clearTimers(req) {
    for (const key of Object.keys(req.timers)) clearTimeout(req.timers[key]);
  }

  function _ensureTerminal(req, nextState) {
    if (req.terminal) return false;
    req.terminal = true;
    req.state = nextState;
    _clearTimers(req);
    return true;
  }

  function setNavEpoch(nextEpoch) {
    navEpoch = nextEpoch;
  }

  function getNavEpoch() {
    return navEpoch;
  }

  function startRequest(meta = {}) {
    const request_id = buildRequestId({
      provider,
      method: meta.method ?? 'POST',
      canonicalPath: meta.canonicalPath ?? '/',
      tabId,
      navEpoch,
      seq: ++seq,
    });
    const req = {
      request_id,
      state: 'REQUEST_STARTED',
      navEpoch,
      user: '',
      assistant: '',
      terminal: false,
      timers: {},
    };
    requests.set(request_id, req);
    _setTimer(req, 'firstDelta', t.first_delta_timeout_ms, () => failRequest(request_id, 'first_delta_timeout'));
    return request_id;
  }

  function addUserInput(request_id, text) {
    const req = requests.get(request_id);
    if (!req || req.terminal) return;
    req.user = String(text ?? '');
  }

  function addAssistantDelta(request_id, textDelta, chunkEpoch = navEpoch) {
    const req = requests.get(request_id);
    if (!req || req.terminal) return { ok: false, reason: 'missing_request' };
    if (chunkEpoch !== req.navEpoch) {
      onMetric('stale_chunk_drop');
      return { ok: false, reason: 'stale_chunk' };
    }
    if (req.state === 'REQUEST_STARTED') {
      req.state = 'STREAMING';
      onStream(request_id);
    }
    req.assistant += String(textDelta ?? '');
    _setTimer(req, 'streamIdle', t.stream_idle_timeout_ms, () => doneRequest(request_id));
    return { ok: true };
  }

  function doneRequest(request_id) {
    const req = requests.get(request_id);
    if (!req || !_ensureTerminal(req, 'FINALIZED')) return false;
    const payload = {
      request_id,
      provider,
      nav_epoch: req.navEpoch,
      userText: req.user,
      assistantText: req.assistant,
      state: req.state,
      capture_source: 'transport',
    };
    requests.delete(request_id);
    onFinalized(payload);
    return true;
  }

  function abortRequest(request_id) {
    const req = requests.get(request_id);
    if (!req || !_ensureTerminal(req, 'ABORTED')) return false;
    requests.delete(request_id);
    return true;
  }

  function failRequest(request_id, reason = 'unknown') {
    const req = requests.get(request_id);
    if (!req || !_ensureTerminal(req, 'FAILED')) return false;
    if (reason.endsWith('timeout')) onMetric('finalization_timeout_rate', reason);
    requests.delete(request_id);
    return true;
  }

  function getState(request_id) {
    return requests.get(request_id)?.state ?? null;
  }

  function activeCount() {
    return requests.size;
  }

  function stopAll() {
    for (const req of requests.values()) _clearTimers(req);
    requests.clear();
  }

  return {
    EVENT_TYPES,
    validateTransportEvent,
    startRequest,
    addUserInput,
    addAssistantDelta,
    doneRequest,
    abortRequest,
    failRequest,
    getState,
    activeCount,
    setNavEpoch,
    getNavEpoch,
    stopAll,
  };
}

// Same ceiling as MAX_OBSERVE_CHARS in observer/pipeline.py
const MAX_CAPTURE_CHARS = 400_000;
const MAX_BUFFER_CHARS = 1_000_000;

/** Reads a response body chunk by chunk; onText returns false to stop early. */
async function readChunks(response, onText) {
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  for (;;) {
    const { done, value } = await reader.read();
    const text = done ? decoder.decode() : decoder.decode(value, { stream: true });
    if (onText(text, done) === false) {
      // Not awaited: a tee branch resolves cancel only when the page's branch ends too
      reader.cancel().catch(() => {});
      return;
    }
    if (done) return;
  }
}

async function consume({ response, parser, core, request_id, getNavEpoch, onMetric }) {
  const contentType = response.headers.get('content-type') || '';
  const isStream = contentType.includes('text/event-stream');
  const deltas = [];
  let size = 0;
  let stale = false;

  const push = (text) => {
    const delta = String(text).slice(0, MAX_CAPTURE_CHARS - size);
    if (!delta) return;
    size += delta.length;
    deltas.push(delta);
    const added = core.addAssistantDelta(request_id, delta, getNavEpoch());
    if (added?.reason === 'stale_chunk') stale = true;
  };

  const onLine = (line) => {
    if (!line.startsWith('data:')) return true;
    const parsed = parser.parseDelta(line.slice(5).trim());
    if (parsed?.textDelta) push(parsed.textDelta);
    if (parsed?.control?.type === 'MALFORMED_CHUNK') onMetric('parse_error');
    return !parsed?.done && !stale && size < MAX_CAPTURE_CHARS;
  };

  let buffer = '';
  await readChunks(response, (text, done) => {
    buffer += text;
    if (!isStream) return buffer.length <= MAX_BUFFER_CHARS;
    const lines = buffer.split('\n');
    buffer = done ? '' : lines.pop();
    if (buffer.length > MAX_BUFFER_CHARS) buffer = '';
    for (const line of lines) {
      if (!onLine(line)) return false;
    }
    return true;
  });

  if (!isStream && buffer && buffer.length <= MAX_BUFFER_CHARS) {
    const parsed = parser.parseDelta(buffer);
    // Non-stream fallback: preserve raw text only if parser made no explicit
    // control decision (MISSING_FIELD, SCHEMA_DRIFT, etc.).
    // If control is set the parser rejected this payload — do not write raw JSON.
    if (parsed?.textDelta) push(parsed.textDelta);
    else if (!parsed?.control) push(buffer);
  }

  // A navigation during the stream leaves a partial answer: let the DOM path take it
  if (stale) {
    core.abortRequest(request_id);
    return;
  }

  const finalized = parser.finalize({ deltas });
  if (finalized?.assistantText && deltas.length === 0) push(finalized.assistantText);
  core.doneRequest(request_id);
}

export function installFetchHook({
  parser,
  core,
  getNavEpoch = () => 0,
  onMetric = () => {},
} = {}) {
  if (!parser || !core || typeof window?.fetch !== 'function') return () => {};
  const origFetch = window.fetch.bind(window);

  // Capture failures are logged and counted; they never reach the page's fetch
  const captureFailed = (request_id, err) => {
    console.warn('[Mnemostroma] transport capture failed:', err?.name);
    onMetric('parse_error');
    if (request_id) core.failRequest(request_id, 'capture_error');
  };

  /** null when the request is not a chat request. */
  function begin(input, init) {
    const isRequest = typeof Request !== 'undefined' && input instanceof Request;
    const raw = typeof input === 'string' ? input : (input?.url ?? String(input ?? ''));
    const url = new URL(raw, window.location.href).href;
    const method = String(init?.method ?? (isRequest ? input.method : 'GET')).toUpperCase();
    const meta = { url, method };

    if (!isAllowed(parser, meta) || !parser.matchRequest(meta)) return null;

    // The clone must be taken before the original fetch consumes the body
    let body = Promise.resolve(typeof init?.body === 'string' ? init.body : '');
    if (init?.body === undefined && isRequest && input.body && !input.bodyUsed) {
      body = input.clone().text();
    }

    const request_id = core.startRequest({ method, canonicalPath: safePath(url) });
    body
      .then((text) => {
        const userInput = parser.extractUserInput(text);
        if (userInput) core.addUserInput(request_id, userInput);
      })
      .catch((err) => console.warn('[Mnemostroma] request body not read:', err?.name));
    return request_id;
  }

  window.fetch = async function transportCaptureFetch(input, init) {
    let request_id = null;
    try {
      request_id = begin(input, init);
    } catch (err) {
      captureFailed(null, err);
    }
    if (!request_id) return origFetch(input, init);

    let response;
    try {
      response = await origFetch(input, init);
    } catch (err) {
      core.failRequest(request_id, 'fetch_error');
      throw err;
    }

    try {
      consume({ response: response.clone(), parser, core, request_id, getNavEpoch, onMetric })
        .catch((err) => captureFailed(request_id, err));
    } catch (err) {
      captureFailed(request_id, err);
    }
    return response;
  };

  return function uninstall() {
    window.fetch = origFetch;
  };
}

function safePath(url) {
  try {
    return new URL(url, window.location.origin).pathname || '/';
  } catch {
    return '/';
  }
}
