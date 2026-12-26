/** @file gemini.js — Adapter for gemini.google.com */

/** Where index.js keeps the id seen in Gemini's own responses. */
export const CHAT_ID_KEY = 'mnemo_gemini_chat_id';

/**
 * Chat id: address, page attributes, the id seen in a response, a generated one.
 * Never null, unlike the other adapters: a new Gemini chat has no id in its address.
 * @param {string} url
 * @returns {string}
 */
export function extractChatId(url) {
  const fromUrl = String(url).match(/\/(?:app|gem\/[^/]+)\/([a-zA-Z0-9_-]+)/);
  if (fromUrl) return fromUrl[1];
  const el = document.querySelector('[data-thread-id], [data-conversation-id]');
  const fromPage = el?.dataset.threadId ?? el?.dataset.conversationId;
  if (fromPage) return fromPage;
  try {
    const stored = sessionStorage.getItem(CHAT_ID_KEY);
    if (stored) return stored;
  } catch { /* storage is blocked: generate below */ }
  const id = crypto.randomUUID();
  try { sessionStorage.setItem(CHAT_ID_KEY, id); } catch { /* same */ }
  return id;
}

export function extractUserMessage(selector = 'user-query, .user-query') {
  try {
    const messages = document.querySelectorAll(selector);
    if (messages.length === 0) return '';
    return messages[messages.length - 1].textContent.trim();
  } catch { return ''; }
}

export function extractLlmResponse(responseEl) {
  // `responseEl` is DOM element passed from `index.js` or string selector
  if (typeof responseEl === 'string') {
    try {
      const all = document.querySelectorAll(responseEl);
      if (all.length === 0) return '';
      for (let i = all.length - 1; i >= 0; i--) {
        if (all[i].childNodes.length === 0) continue;
        const text = all[i].textContent.trim();
        if (text.length > 0) return text;
      }
      return '';
    } catch { return ''; }
  }
  return responseEl?.innerText || '';
}

export function onRegenerate(cb) {
  const handler = (e) => {
    if (e.target.closest('[aria-label="Regenerate draft"], [aria-label="Regenerate"], [aria-label="Retry"], [aria-label="Повторить"]')) cb();
  };
  document.addEventListener('click', handler);
  return () => document.removeEventListener('click', handler);
}
