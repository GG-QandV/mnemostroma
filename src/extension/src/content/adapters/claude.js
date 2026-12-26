/** @file claude.js — Adapter for claude.ai */

const REGENERATE_SELECTORS = [
  '[aria-label="Retry"]',
  '[aria-label="Retry message"]',
  '[aria-label="Regenerate response"]',
].join(', ');

/**
 * Извлекает chat_id из URL.
 * @param {string} url
 * @returns {string|null}
 */
export function extractChatId(url) {
  try {
    const { pathname } = new URL(url);
    const match = pathname.match(/\/chat\/([a-zA-Z0-9_-]+)/);
    return match ? match[1] : null;
  } catch {
    return null;
  }
}

/**
 * Возвращает текст последнего промпта пользователя.
 * @param {string} [selector]
 * @returns {string}
 */
export function extractUserMessage(selector = '[data-testid="user-message"]') {
  try {
    const messages = document.querySelectorAll(selector);
    if (messages.length === 0) return '';
    return messages[messages.length - 1].textContent.trim();
  } catch {
    return '';
  }
}

/**
 * Возвращает текст последнего ответа LLM.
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
 * Регистрирует слушатель кнопки Regenerate.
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
