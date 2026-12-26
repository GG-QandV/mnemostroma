/** @file discovery.js — Finds the answer container when the known selector stopped working */

import { DISCOVERY_CONFIDENCE_MIN } from './constants.js';

const MAX_POSSIBLE_SCORE = 8;
const USER_MESSAGES = '[class*="user"], [data-message-author-role="user"], .my-query, .user-query';
const storageKey = (hostname) => `mnemo_discovered_${hostname}`;

function _escapeClass(cls) {
  if (typeof CSS !== 'undefined' && CSS.escape) return CSS.escape(cls);
  return cls.replace(/[^\w-]/g, '\\$&');
}

function _scoreCandidate(el, userMessageEl) {
  let score = 0;
  if (el.textContent.trim().length > 200) score += 3;
  if (el.querySelector('code, table, ul, p')) score += 2;
  if (userMessageEl) {
    if (userMessageEl.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING) score += 2;
    if (el.getBoundingClientRect().top > userMessageEl.getBoundingClientRect().top) score += 1;
  }
  return score;
}

/** A layout class such as "flex" matches half the page; an answer class matches answers only. */
function _isSpecific(selector, questions) {
  return document.querySelectorAll(selector).length <= questions + 1;
}

/** The selector found earlier in this tab, if it still matches. */
export function rememberedSelector(hostname) {
  try {
    const selector = sessionStorage.getItem(storageKey(hostname));
    return selector && document.querySelector(selector) ? selector : null;
  } catch {
    return null;
  }
}

/**
 * Needs a question on the page: without one the confidence stays below the threshold.
 * @param {string} hostname
 * @returns {string|null}
 */
export function discoverSelector(hostname) {
  try {
    const questions = document.querySelectorAll(USER_MESSAGES);
    const lastQuestion = questions[questions.length - 1] ?? null;
    const seen = new Set();
    let best = null;

    for (const el of document.querySelectorAll('div, article, section, main')) {
      const firstClass = typeof el.className === 'string' && el.className.trim().split(/\s+/)[0];
      if (!firstClass) continue;
      const selector = `.${_escapeClass(firstClass)}`;
      if (seen.has(selector)) continue;
      seen.add(selector);
      if (!_isSpecific(selector, questions.length)) continue;

      // Scored on the last match: that is the element a capture would read
      const matches = document.querySelectorAll(selector);
      const score = _scoreCandidate(matches[matches.length - 1], lastQuestion);
      if (!best || score > best.score) best = { selector, score };
    }

    if (!best || best.score / MAX_POSSIBLE_SCORE < DISCOVERY_CONFIDENCE_MIN) return null;
    console.info(`[Mnemostroma] discovery: found "${best.selector}"`);
    sessionStorage.setItem(storageKey(hostname), best.selector);
    return best.selector;
  } catch (err) {
    console.warn('[Mnemostroma] discovery failed:', err?.message);
    return null;
  }
}
