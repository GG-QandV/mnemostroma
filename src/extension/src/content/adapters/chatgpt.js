/** @file chatgpt.js — Adapter for chatgpt.com */

const REGENERATE_SELECTORS = [
  '[aria-label="Regenerate"]',
  '[aria-label="Regenerate response"]',
].join(', ');

export function extractChatId(url) {
  try {
    const { pathname } = new URL(url);
    // Работает для /c/{id} и /g/{gptId}/c/{id} (GPTs)
    const match = pathname.match(/\/c\/([a-zA-Z0-9_-]+)/);
    return match ? match[1] : null;
  } catch {
    return null;
  }
}

/**
 * @param {string} [selector]
 * @returns {string}
 */
export function extractUserMessage(selector = '[data-message-author-role="user"]') {
  try {
    const messages = document.querySelectorAll(selector);
    if (messages.length === 0) return '';
    const last = messages[messages.length - 1];
    const textEl = last.querySelector('.whitespace-pre-wrap')
                ?? last.querySelector('[data-message-text-content]')
                ?? last;
    return textEl.textContent.trim();
  } catch {
    return '';
  }
}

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

export function onRegenerate(cb) {
  const handler = (e) => {
    if (e.target.closest(REGENERATE_SELECTORS)) cb();
  };
  document.addEventListener('click', handler);
  return () => document.removeEventListener('click', handler);
}
