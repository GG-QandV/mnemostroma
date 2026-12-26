// src/background/service_worker.js
import {
  DAEMON_HEALTH_URL,
  HEALTH_CHECK_INTERVAL_S,
  SUPPORTED_SITES,
  SELECTORS_REMOTE_URL,
  HOSTNAME_SHORT,
  QUEUE_MAX_ITEMS,
  QUEUE_MAX_BYTES,
} from '../shared/constants.js';
import { sendCollect } from '../shared/transport.js';
import { createCaptureQueue } from '../shared/queue.js';
import { incrementMetric, METRIC_KEYS } from '../shared/metrics.js';
import api from '../shared/compat.js';

// ─── Contracts ────────────────────────────────────────────────────────────────
// transport.js MUST export:
//   export async function sendCollect(payload) → Promise<'ok'|'rejected'|'server_error'|'offline'>
//   never throws
//
// bridge.js MUST send messages in exactly this shape:
//   { type: 'COLLECT',         hostname: string, payload: object }
//   { type: 'SITE_CHANGED',    hostname: string }
//   { type: 'SELECTOR_BROKEN', hostname: string }
//   { type: 'TRANSPORT_METRIC', hostname: string, metric: string }

// Reset mcpConfirmed only after this many consecutive health failures —
// avoids losing user preference on a single transient network hiccup
const HEALTH_FAIL_THRESHOLD = 2;

// Runtime counters (Phase 0) — reset on SW start
let _runtimeCounters = { success: 0, fallback: 0, error: 0 };

// ─── Badge ────────────────────────────────────────────────────────────────────

function setBadge({ text = '', color = '#22c55e' } = {}) {
  api.action.setBadgeText({ text });
  api.action.setBadgeBackgroundColor({ color });
}
function badgeGreen()  { setBadge({ text: '',  color: '#22c55e' }); }
function badgeYellow() { setBadge({ text: '!', color: '#eab308' }); }
function badgeRed()    { setBadge({ text: 'X', color: '#ef4444' }); } // ASCII — badge-safe across platforms

// ─── Fetch with timeout ───────────────────────────────────────────────────────
// AbortSignal.timeout() is MV3-safe: no setTimeout that can outlive SW sleep.
// Minimum: Chrome 103, Firefox 100 — both covered by manifest requirements §2.2

function fetchWithTimeout(url, ms) {
  return fetch(url, { signal: AbortSignal.timeout(ms) });
}

// ─── Health check ─────────────────────────────────────────────────────────────
// Module-level flag prevents parallel health checks within one SW activation.
// Resets naturally when SW sleeps — no stale lock possible across activations.

let _healthCheck = null;

function runHealthCheck() {
  _healthCheck ??= _doHealthCheck().finally(() => { _healthCheck = null; });
  return _healthCheck;
}

async function isCaptureOn(hostname) {
  const { globalEnabled, siteEnabled } = await api.storage.local.get(['globalEnabled', 'siteEnabled']);
  return globalEnabled !== false && (siteEnabled ?? {})[hostname] !== false;
}

async function healthThenFlush() {
  await runHealthCheck();
  const { daemonAlive } = await api.storage.local.get('daemonAlive');
  if (daemonAlive) await captureQueue.flush();
}

async function _doHealthCheck() {
  try {
    const res  = await fetchWithTimeout(DAEMON_HEALTH_URL, 5000);
    const json = await res.json();
    const alive = json?.status === 'ok';
    const mcpConf = json?.mcpConfirmed === true;

    if (!alive) {
      await _handleDaemonDown();
      return;
    }

    // Daemon alive — reset fail counter, update mcpConfirmed
    // An unpacked extension keeps running its old code until it is reloaded
    const packaged = json.extension_version;
    const updateVersion = packaged && packaged !== api.runtime.getManifest?.().version ? packaged : null;
    await api.storage.local.set({
      daemonAlive: true, healthFailCount: 0, mcpConfirmed: mcpConf, updateVersion,
    });

    const { globalEnabled = true, lastPostOk = true, brokenSites = {} } =
      await api.storage.local.get(['globalEnabled', 'lastPostOk', 'brokenSites']);

    const ok = globalEnabled && lastPostOk && !updateVersion && !Object.keys(brokenSites).length;
    if (ok) badgeGreen(); else badgeYellow();

  } catch {
    await _handleDaemonDown();
  }
}

async function _handleDaemonDown() {
  const { healthFailCount = 0 } = await api.storage.local.get('healthFailCount');
  const newCount = healthFailCount + 1;

  const update = { daemonAlive: false, healthFailCount: newCount };

  // Only reset mcpConfirmed after N consecutive failures — not on first hiccup §8.3
  if (newCount >= HEALTH_FAIL_THRESHOLD) {
    update.mcpConfirmed = false;
  }

  await api.storage.local.set(update);
  badgeRed();
}

// ─── Defaults ─────────────────────────────────────────────────────────────────

async function mergeDefaults() {
  const existing = await api.storage.local.get([
    'globalEnabled', 'siteEnabled', 'daemonAlive',
    'mcpConfirmed', 'lastPostOk', 'healthFailCount',
  ]);

  const defaultSiteEnabled = Object.fromEntries(SUPPORTED_SITES.map(s => [s, true]));

  const scalar = {
    globalEnabled:   true,
    daemonAlive:     false,
    mcpConfirmed:    false,
    lastPostOk:      true,
    healthFailCount: 0,
  };

  const toSet = {};

  for (const [k, v] of Object.entries(scalar)) {
    if (existing[k] === undefined) toSet[k] = v;
  }

  // Deep merge siteEnabled: add new sites, preserve existing user preferences.
  // Uses SITES.some() — avoids JSON.stringify key-order fragility.
  const needsUpdate = SUPPORTED_SITES.some(s => (existing.siteEnabled ?? {})[s] === undefined);
  if (needsUpdate) {
    toSet.siteEnabled = { ...defaultSiteEnabled, ...(existing.siteEnabled ?? {}) };
  }

  if (Object.keys(toSet).length) await api.storage.local.set(toSet);
}

// ─── Install / update ─────────────────────────────────────────────────────────

api.runtime.onInstalled.addListener(async ({ reason }) => {
  if (reason === 'install' || reason === 'update') await mergeDefaults();
  await healthThenFlush();
});

// ─── Alarms ───────────────────────────────────────────────────────────────────
// Callback API — works in Chrome and Firefox MV3 (Promise API absent pre-FF120)

api.alarms.get('healthCheck', (existing) => {
  if (!existing) {
    api.alarms.create('healthCheck', { periodInMinutes: HEALTH_CHECK_INTERVAL_S / 60 });
  }
});

api.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === 'healthCheck') healthThenFlush();
});

// ─── Storage change → badge refresh ──────────────────────────────────────────
// Popup writes toggles directly to storage — SW reflects the change in badge §8.1
// Compare newValue !== oldValue to skip no-op writes and avoid extra health checks

api.storage.onChanged.addListener((changes) => {
  const globalChanged = 'globalEnabled' in changes &&
    changes.globalEnabled.newValue !== changes.globalEnabled.oldValue;
  const siteChanged = 'siteEnabled' in changes; // object diff skipped — always refresh
  // Switching back on also sends what was waiting
  if (globalChanged || siteChanged) healthThenFlush();
});

// ─── Messages ─────────────────────────────────────────────────────────────────

/** The browser names the page; the message itself is written by code running in that page. */
function senderHostname(sender, msg) {
  try {
    return new URL(sender?.origin ?? sender?.url ?? sender?.tab?.url).hostname;
  } catch {
    return msg.hostname;
  }
}

api.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  const fromPage = !!sender?.tab;
  const checked = fromPage ? { ...msg, hostname: senderHostname(sender, msg) } : msg;
  handleMessage(checked, fromPage)
    .then(r  => { try { sendResponse(r); }                               catch (_) {} })
    .catch(e => { try { sendResponse({ ok: false, error: String(e) }); } catch (_) {} });
  return true; // synchronous true — keeps port open for async response (MV3 required)
});

async function handleMessage(msg, fromPage) {
  const { type } = msg;

  if (type === 'SELECTOR_BROKEN') {
    // Red takes priority over yellow — only set yellow if daemon is alive §8.1
    const { daemonAlive = true } = await api.storage.local.get('daemonAlive');
    const { brokenSites = {} } = await api.storage.local.get('brokenSites');
    await api.storage.local.set({ brokenSites: { ...brokenSites, [msg.hostname]: Date.now() } });
    if (daemonAlive) badgeYellow();
    return { ok: true };
  }

  if (type === 'SITE_CHANGED') {
    // Navigation signal only — do NOT trigger health check here.
    // SPA navigation fires this repeatedly; health check runs on its own alarm §6.5
    return { ok: true };
  }

  if (type === 'COLLECT') {
    return await handleCollect(msg);
  }

  if (type === 'FETCH_SELECTORS') {
    try {
      const res = await fetchWithTimeout(SELECTORS_REMOTE_URL, 5000);
      if (!res.ok) return { ok: false };
      const data = await res.json();
      return { ok: true, data };
    } catch (e) {
      return { ok: false };
    }
  }

  if (type === 'CLEAR_QUEUE' && !fromPage) {
    await captureQueue.clear();
    return { ok: true };
  }

  if (type === 'TRANSPORT_METRIC') {
    return await handleTransportMetric(msg);
  }

  return { ok: false, error: 'unknown message type' };
}

const captureQueue = createCaptureQueue({
  storage: api.storage.local,
  send: sendCollect,
  maxItems: QUEUE_MAX_ITEMS,
  maxBytes: QUEUE_MAX_BYTES,
  canSend: ({ hostname }) => isCaptureOn(hostname),
  onDelivered: async ({ hostname, payload }) => {
    // POST confirmed daemon is alive — reset fail state
    const { brokenSites = {} } = await api.storage.local.get('brokenSites');
    delete brokenSites[hostname];
    await api.storage.local.set({ lastPostOk: true, daemonAlive: true, healthFailCount: 0, brokenSites });
    if (!Object.keys(brokenSites).length) badgeGreen();

    // Increment metrics (Phase 0)
    _runtimeCounters.success++;
    const shortName = payload?.capture_meta?.provider || HOSTNAME_SHORT[hostname] || hostname;
    if (payload?.capture_source === 'transport') {
      await incrementMetric(shortName, METRIC_KEYS.TRANSPORT_SUCCESS);
    } else {
      await incrementMetric(shortName, METRIC_KEYS.DOM_FALLBACK);
    }
  },
});

// ok = the daemon acknowledged; queued = kept in storage and retried from the alarm
async function handleCollect(msg) {
  const { hostname, payload } = msg;

  // Guard: bridge.js contract violation. Never log msg: it holds chat text.
  if (!hostname || !payload) {
    console.warn('[Mnemostroma] COLLECT missing hostname or payload', msg.type, hostname);
    return { ok: false, error: 'invalid message' };
  }

  if (!SUPPORTED_SITES.includes(hostname) || typeof payload.text !== 'string') {
    return { ok: false, rejected: true };
  }

  const stored = await api.storage.local.get('daemonAlive');

  if (!await isCaptureOn(hostname)) {
    badgeYellow(); // capture disabled — §8.1
    return { ok: false, dropped: true, reason: 'disabled' };
  }

  const state = await captureQueue.enqueue(hostname, payload);
  if (state === 'delivered') return { ok: true };
  if (state === 'dropped') return { ok: false, dropped: true, reason: 'too large' };

  // Daemon known offline — skip the POST, the alarm flushes once health returns
  if (stored.daemonAlive === false) {
    badgeRed();
    return { ok: false, queued: true };
  }

  if (!await captureQueue.flush()) {
    // POST failed — update lastPostOk and refresh daemon status for accurate badge
    _runtimeCounters.error++;
    await api.storage.local.set({ lastPostOk: false });
    await runHealthCheck(); // will set badge red/yellow based on fresh daemon state
  }
  if (captureQueue.isRejected(payload)) {
    await api.storage.local.set({ lastPostOk: false });
    badgeYellow();
    return { ok: false, rejected: true };
  }
  return await captureQueue.isDelivered(payload) ? { ok: true } : { ok: false, queued: true };
}

async function handleTransportMetric(msg) {
  const shortName = HOSTNAME_SHORT[msg.hostname] || msg.hostname || 'unknown';
  const m = msg.metric;
  if (m === 'parse_error') {
    await incrementMetric(shortName, METRIC_KEYS.PARSE_ERROR);
    return { ok: true };
  }
  if (m === 'finalization_timeout_rate') {
    await incrementMetric(shortName, METRIC_KEYS.TIMEOUT);
    return { ok: true };
  }
  if (m === 'stale_chunk_drop') {
    await incrementMetric(shortName, METRIC_KEYS.DUPLICATE_DROP);
    return { ok: true };
  }
  return { ok: false, error: 'unknown transport metric' };
}

// ─── Wake-up health check ─────────────────────────────────────────────────────
// Covers SW activations NOT triggered by install/update (alarm wake, message wake).
// The shared _healthCheck promise serialises any concurrent call from onInstalled.
healthThenFlush();
