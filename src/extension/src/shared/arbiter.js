/** @file arbiter.js — Single place that decides whether a finished response is a new capture */

function textHash(text) {
  let hash = 2166136261;
  for (let i = 0; i < text.length; i++) {
    hash ^= text.charCodeAt(i);
    hash = Math.imul(hash, 16777619);
  }
  return `${text.length}-${(hash >>> 0).toString(16)}`;
}

/**
 * Transport and DOM observe the same exchange. Transport wins: a DOM candidate waits
 * while a transport request is in flight and is discarded if that request was captured.
 *
 * @param {Object} deps
 * @param {(exchange: Object) => void} deps.commit
 * @param {() => boolean} [deps.isTransportBusy]
 */
export function createArbiter({
  commit,
  isTransportBusy = () => false,
  now = () => Date.now(),
  pollMs = 500,
  maxWaitMs = 120_000,
  claimTtlMs = 30_000,
}) {
  let claimedAt = null;
  const waiting = new Set();

  // A new answer is streaming: an unused claim belongs to an older exchange.
  // Not on request start — providers also POST side requests to matching URLs.
  function transportStreaming() {
    claimedAt = null;
  }

  function transport({ userText, assistantText }) {
    if (!assistantText?.trim()) return false;
    claimedAt = now();
    commit({ source: 'transport', userText, llmText: assistantText });
    return true;
  }

  /** @param {Element} el @param {(el: Element) => string} read */
  function dom(el, read) {
    if (waiting.has(el)) return;
    const started = now();
    const attempt = () => {
      if (isTransportBusy() && now() - started < maxWaitMs) {
        setTimeout(attempt, pollMs);
        return;
      }
      waiting.delete(el);
      const text = read(el);
      if (!text?.trim()) return;
      const hash = textHash(text);
      if (el.dataset.mnemoCaptured === hash || el.dataset.mnemoPending === hash) return;
      if (claimedAt !== null && now() - claimedAt < claimTtlMs) {
        claimedAt = null;
        el.dataset.mnemoCaptured = hash;
        return;
      }
      el.dataset.mnemoPending = hash;
      commit({
        source: 'dom',
        el,
        llmText: text,
        onResult(taken) {
          delete el.dataset.mnemoPending;
          if (taken) el.dataset.mnemoCaptured = hash;
        },
      });
    };
    waiting.add(el);
    attempt();
  }

  return { transportStreaming, transport, dom };
}

/**
 * Calls onStable once the latest response differs from what it was at the start
 * and has stopped changing.
 * @returns {() => void} cancel
 */
export function watchStableText({
  readText, onStable, isStreaming = () => false, pollMs = 500, stablePolls = 4, maxMs = 120_000,
}) {
  const baseline = readText();
  const started = Date.now();
  let last = baseline;
  let same = 0;
  const timer = setInterval(() => {
    const text = readText();
    same = text === last ? same + 1 : 0;
    last = text;
    if (text.trim() && text !== baseline && same >= stablePolls && !isStreaming()) {
      clearInterval(timer);
      onStable();
    } else if (Date.now() - started > maxMs) {
      clearInterval(timer);
    }
  }, pollMs);
  return () => clearInterval(timer);
}
