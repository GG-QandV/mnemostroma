/** @file perplexity.js — Adapter for perplexity.ai */

const REGENERATE_SELECTORS = [
  '[aria-label="Rewrite"]',
  '[aria-label="Regenerate"]',
].join(', ');

/**
 * Извлекает chat_id из URL.
 * Поддерживает: /search/{id}, /session/{id}, /p/{slug}, /s/{shortId}
 * @param {string} url
 * @returns {string|null}
 */
export function extractChatId(url) {
  try {
    const { pathname } = new URL(url);
    const match = pathname.match(/\/(?:search|session|p|s)\/([a-zA-Z0-9_-]+)/);
    return match ? match[1] : null;
  } catch {
    return null;
  }
}

/**
 * The last question shown on the page. The input field is not read here:
 * by the time an answer is ready it may hold a draft of the next question.
 * @returns {string}
 */
export function extractUserMessage() {
  const sent = document.querySelectorAll('[class*="group/query"]');
  return sent.length ? sent[sent.length - 1].textContent.trim() : '';
}

/**
 * @param {string|Element} target selector or response element
 * @returns {string}
 */
export function extractLlmResponse(target) {
  if (typeof target !== 'string') return (target?.innerText ?? target?.textContent ?? '').trim();
  try {
    const all = document.querySelectorAll(target);
    if (all.length === 0) return '';
    return all[all.length - 1].textContent.trim();
  } catch {
    return '';
  }
}

/**
 * @param {() => void} cb
 * @returns {() => void} unsubscribe
 */
export function onRegenerate(cb) {
  const handler = (e) => {
    if (e.target.closest(REGENERATE_SELECTORS)) cb();
  };
  document.addEventListener('click', handler);
  return () => document.removeEventListener('click', handler);
}
