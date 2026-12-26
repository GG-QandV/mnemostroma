/** @file answer_watcher.js — Decides from the rendered page when an answer is finished */

const GROWTH_STEPS = 3;
const NAVIGATION_GRACE_MS = 15_000;
const STUCK_INDICATOR_MS = 120_000;

/**
 * Polls the latest answer. An answer is reported only after the user asked something
 * (`submitted`) or after its text was seen growing, so opening an old chat reports nothing.
 *
 * @param {Object} deps
 * @param {() => {el: Element|null, text: string, count: number}} deps.read latest answer on the page
 * @param {(el: Element) => void} deps.onAnswer
 * @param {() => boolean} [deps.isStreaming] true while the page shows a streaming indicator
 * @param {number} [deps.quietMs] silence that means "finished" when no indicator was seen
 * @param {number} [deps.quietAfterStopMs] the same after the indicator went away
 */
export function createAnswerWatcher({
  read, onAnswer, isStreaming = () => false,
  pollMs = 500, quietMs = 10_000, quietAfterStopMs = 1_500, now = () => Date.now(),
}) {
  let settled = read();
  let last = settled;
  let changedAt = now();
  let submittedAt = null;
  let growth = 0;
  let sawIndicator = false;

  function settle() {
    settled = last;
    growth = 0;
    sawIndicator = false;
  }

  const isNew = () => last.el && last.text.trim() !== '' &&
    // fewer answers than before: the page removed one, and an older one is the last now
    last.count >= settled.count && (last.text !== settled.text || last.count > settled.count);
  const expected = () => submittedAt !== null || growth >= GROWTH_STEPS;

  function report() {
    const { el } = last;
    settle();
    submittedAt = null;
    onAnswer(el);
  }

  function observe() {
    const current = read();
    if (current.el === last.el && current.text === last.text) return false;
    if (current.el === last.el && current.text.length > last.text.length) growth++;
    else if (current.el !== last.el) growth = 0;
    last = current;
    changedAt = now();
    return true;
  }

  function tick() {
    if (observe()) return;
    const quiet = now() - changedAt;
    if (isStreaming() && quiet < STUCK_INDICATOR_MS) {
      sawIndicator = true;
      return;
    }
    if (quiet < (sawIndicator ? quietAfterStopMs : quietMs) || !isNew()) return;
    if (expected()) report();
    else settle(); // history of a chat that was just opened
  }

  /** Reports an answer that is complete by circumstances: next question, page closing. */
  function flush() {
    observe();
    if (isNew() && expected()) report();
  }

  const timer = setInterval(tick, pollMs);

  return {
    submitted() {
      flush();
      settle();
      submittedAt = now();
    },
    /** A new chat gets its address right after the first question, hence the grace. */
    navigated() {
      if (submittedAt !== null && now() - submittedAt < NAVIGATION_GRACE_MS) return;
      flush();
      submittedAt = null;
      settle();
    },
    flush,
    stop: () => clearInterval(timer),
  };
}
