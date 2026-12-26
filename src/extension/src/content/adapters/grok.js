/** @file grok.js — Adapter for grok.com */

const REGENERATE_SELECTORS = [
  '[aria-label="Regenerate"]',
  '[aria-label="Retry"]',
].join(', ');

/**
 * Извлекает chat_id из URL.
 * @param {string} url
 * @returns {string|null}
 */
export function extractChatId(url) {
  try {
    const { pathname, searchParams } = new URL(url);
    if (searchParams.get('conversation')) return searchParams.get('conversation'); // x.com/i/grok
    const match = pathname.match(/\/(?:c|chat)\/([a-zA-Z0-9_-]+)/);
    return match ? match[1] : null;
  } catch {
    return null;
  }
}

/** @returns {string} the last question shown on the page */
export function extractUserMessage() {
  const messages = document.querySelectorAll('[data-testid="user-message"]');
  return messages.length ? messages[messages.length - 1].textContent.trim() : '';
}

/**
 * Извлекает последний ответ LLM.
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
 * Регистрация коллбека регенерации ответа.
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
