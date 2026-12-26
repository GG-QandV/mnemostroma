/** @file arbiter.js — Single place that decides whether a finished response is a new capture */

function textHash(text) {
  let hash = 2166136261;
  for (let i = 0; i < text.length; i++) {
    hash ^= text.charCodeAt(i);
    hash = Math.imul(hash, 16777619);
  }
  return `${text.length}-${(hash >>> 0).toString(16)}`;
}

const words = (text) => new Set(text.toLowerCase().match(/[\p{L}\p{N}]{3,}/gu) ?? []);

/** The page renders markdown, the network brings its source: compare the words. */
function isSameAnswer(rendered, source) {
  const shown = [...words(rendered)];
  if (shown.length < 3) return false;
  const known = words(source);
  return shown.filter(w => known.has(w)).length / shown.length >= 0.6;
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
  maxWaitMs = 900_000, // a request without traffic ends itself much earlier
  claimTtlMs = 30_000,
  sameTextTtlMs = 900_000, // timers of a background tab may be a minute late
}) {
  let claim = null; // the last network capture the page has not shown us yet
  const waiting = new Set();

  // A new answer is streaming: an unused claim belongs to an older exchange.
  // Not on request start — providers also POST side requests to matching URLs.
  function transportStreaming() {
    claim = null;
  }

  function isClaimed(text) {
    if (!claim) return false;
    const age = now() - claim.at;
    return age < claimTtlMs || (age < sameTextTtlMs && isSameAnswer(text, claim.text));
  }

  function transport({ userText, assistantText }) {
    if (!assistantText?.trim()) return false;
    claim = { at: now(), text: assistantText };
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
      if (isClaimed(text)) {
        claim = null;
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
