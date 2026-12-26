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

  /** Any traffic counts as life: a model may think or use tools between text fragments. */
  function touch(request_id) {
    const req = requests.get(request_id);
    if (!req || req.terminal) return;
    if (req.state === 'REQUEST_STARTED') {
      _setTimer(req, 'firstDelta', t.first_delta_timeout_ms, () => failRequest(request_id, 'first_delta_timeout'));
    } else {
      _setTimer(req, 'streamIdle', t.stream_idle_timeout_ms, () => doneRequest(request_id));
    }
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
      clearTimeout(req.timers.firstDelta);
      onStream(request_id);
    }
    req.assistant += String(textDelta ?? '');
    touch(request_id);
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
    touch,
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

/** Turns the text of a response, in whatever pieces it arrives, into one captured answer. */
function createResponseReader({ contentType, parser, core, request_id, getNavEpoch, onMetric }) {
  const isNdjson = parser.lineFormat === 'ndjson';
  const isStream = isNdjson || contentType.includes('text/event-stream');
  const state = parser.createState();
  let size = 0;
  let stale = false;
  let finished = false;
  let buffer = '';

  const push = (text) => {
    const delta = String(text).slice(0, MAX_CAPTURE_CHARS - size);
    if (!delta) return;
    size += delta.length;
    const added = core.addAssistantDelta(request_id, delta, getNavEpoch());
    if (added?.reason === 'stale_chunk') stale = true;
  };

  /** @returns {boolean} false when nothing more is needed */
  const onLine = (line) => {
    const data = (line.startsWith('data:') ? line.slice(5) : isNdjson ? line : '').trim();
    if (!data) return true;
    const parsed = parser.parseDelta(data, state);
    if (parsed?.textDelta) push(parsed.textDelta);
    if (parsed?.control?.type === 'MALFORMED_CHUNK') onMetric('parse_error');
    return !parsed?.done && !stale && size < MAX_CAPTURE_CHARS;
  };

  const takeLines = (lines) => {
    if (!lines.every(onLine)) finished = true;
  };

  return {
    /** @returns {boolean} false when the rest of the response is not needed */
    feed(text) {
      if (finished || !text) return !finished;
      core.touch(request_id);
      buffer += text;
      if (!isStream) return buffer.length <= MAX_BUFFER_CHARS;
      const lines = buffer.split('\n');
      buffer = lines.pop();
      if (buffer.length > MAX_BUFFER_CHARS) buffer = '';
      takeLines(lines);
      return !finished;
    },
    end() {
      if (isStream) {
        if (!finished) takeLines([buffer]);
      } else if (buffer && buffer.length <= MAX_BUFFER_CHARS) {
        const parsed = parser.parseDelta(buffer, state);
        if (parsed?.textDelta) push(parsed.textDelta);
      }
      // A navigation during the stream leaves a partial answer: let the DOM path take it
      if (stale) core.abortRequest(request_id);
      else core.doneRequest(request_id);
    },
  };
}

async function readBody(response, reader) {
  const source = response.body.getReader();
  const decoder = new TextDecoder();
  for (;;) {
    const { done, value } = await source.read();
    const wanted = reader.feed(done ? decoder.decode() : decoder.decode(value, { stream: true }));
    if (done) break;
    if (!wanted) {
      // Not awaited: a tee branch resolves cancel only when the page's branch ends too
      source.cancel().catch(() => {});
      break;
    }
  }
  reader.end();
}

/** Watches the page's own requests, sent with fetch or XMLHttpRequest. */
export function installNetworkHook({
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

  const readerFor = (request_id, contentType) => createResponseReader({
    contentType: contentType ?? '', parser, core, request_id, getNavEpoch, onMetric,
  });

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
      readBody(response.clone(), readerFor(request_id, response.headers.get('content-type')))
        .catch((err) => captureFailed(request_id, err));
    } catch (err) {
      captureFailed(request_id, err);
    }
    return response;
  };

  const uninstallXhr = hookXhr({ begin, readerFor, core, captureFailed });

  return function uninstall() {
    window.fetch = origFetch;
    uninstallXhr();
  };
}

function hookXhr({ begin, readerFor, core, captureFailed }) {
  const proto = window.XMLHttpRequest?.prototype;
  if (!proto) return () => {};
  const { open, send } = proto;
  const targets = new WeakMap();

  function follow(xhr, request_id) {
    let reader = null;
    let seen = 0;
    const guard = (fn) => () => {
      try { fn(); } catch (err) { captureFailed(request_id, err); }
    };
    const read = () => {
      if (xhr.responseType !== '' && xhr.responseType !== 'text') return;
      reader ??= readerFor(request_id, xhr.getResponseHeader('content-type'));
      const text = xhr.responseText;
      reader.feed(text.slice(seen));
      seen = text.length;
    };
    xhr.addEventListener('progress', guard(read));
    xhr.addEventListener('load', guard(() => {
      read();
      if (reader) reader.end();
      else core.failRequest(request_id, 'unreadable_response');
    }));
    for (const type of ['error', 'abort', 'timeout']) {
      xhr.addEventListener(type, () => core.failRequest(request_id, 'request_error'));
    }
  }

  proto.open = function (method, url, ...rest) {
    targets.set(this, { method, url: String(url) });
    return open.call(this, method, url, ...rest);
  };
  proto.send = function (body) {
    try {
      const target = targets.get(this);
      const request_id = target && begin(target.url, { method: target.method, body });
      if (request_id) follow(this, request_id);
    } catch (err) {
      captureFailed(null, err);
    }
    return send.call(this, body);
  };
  return () => Object.assign(proto, { open, send });
}

function safePath(url) {
  try {
    return new URL(url, window.location.origin).pathname || '/';
  } catch {
    return '/';
  }
}
