/** @file selectors.js — CSS selector loading: cache → GitHub → hardcoded fallback */

import api from './compat.js';
import { SELECTORS_REMOTE_URL, SELECTORS_CACHE_TTL_MS } from './constants.js';

/** @typedef {Object} SelectorConfig
 * @property {string} responseContainer
 * @property {string} stopButton
 * @property {string} userMessage
 * @property {string} regenerateButton
 */

export const HARDCODED_SELECTORS = {
  'claude.ai': {
    responseContainer: '.font-claude-response',
    stopButton:        '[aria-label="Stop Response" i]',
    userMessage:       '[data-testid="user-message"]',
    regenerateButton:  '[aria-label="Retry" i]',
  },
  'chatgpt.com': {
    responseContainer: '[data-message-author-role="assistant"]',
    stopButton:        '[aria-label="Stop" i], [aria-label="Stop streaming" i], [data-testid="stop-button"]',
    userMessage:       '[data-message-author-role="user"]',
    regenerateButton:  '[aria-label="Regenerate" i]',
  },
  'chat.openai.com': {
    responseContainer: '[data-message-author-role="assistant"]',
    stopButton:        '[aria-label="Stop" i], [aria-label="Stop streaming" i], [data-testid="stop-button"]',
    userMessage:       '[data-message-author-role="user"]',
    regenerateButton:  '[aria-label="Regenerate" i]',
  },
  'perplexity.ai': {
    responseContainer: '.prose:not(.max-w-none)', // max-w-none: documents and side panels
    stopButton:        '[data-status="streaming"], [aria-label*="Stop" i], [aria-label*="Зупинити" i], [aria-label*="Остановить" i], [aria-label*="Detener" i], [aria-label*="Stop generating" i]',
    userMessage:       '[contenteditable="true"]',
    regenerateButton:  '[aria-label="Rewrite" i]',
  },
  'www.perplexity.ai': {
    responseContainer: '.prose:not(.max-w-none)', // max-w-none: documents and side panels
    stopButton:        '[data-status="streaming"], [aria-label*="Stop" i], [aria-label*="Зупинити" i], [aria-label*="Остановить" i], [aria-label*="Detener" i], [aria-label*="Stop generating" i]',
    userMessage:       '[contenteditable="true"]',
    regenerateButton:  '[aria-label="Rewrite" i]',
  },
  'gemini.google.com': {
    responseContainer: 'message-content, .model-response-text',
    stopButton:        '.loading-content-spinner-container, .mat-mdc-progress-spinner, button[aria-label*="Stop generating" i], button[aria-label*="Stop response" i], button[aria-label*="Зупинити генерацію" i], button[aria-label*="Остановить генерацию" i], .stop-button',
    userMessage:       'user-query, .user-query',
    regenerateButton:  '[aria-label="Regenerate draft" i], [aria-label="Повторить" i]',
  },
  'deepseek.com': {
    responseContainer: '.ds-markdown',
    stopButton:        '.stop-button',
    userMessage:       '.fbb737a4',
    regenerateButton:  '[aria-label="Regenerate" i]',
  },
  'chat.deepseek.com': {
    responseContainer: '.ds-markdown',
    stopButton:        '.stop-button',
    userMessage:       '.fbb737a4',
    regenerateButton:  '[aria-label="Regenerate" i]',
  },
  'grok.com': {
    responseContainer: '[data-testid="assistant-message"]',
    stopButton:        '[aria-label="Stop" i]',
    userMessage:       '[data-testid="user-message"]',
    regenerateButton:  '[aria-label="Regenerate" i]',
  },
  'x.com': {
    responseContainer: '[data-testid="assistant-message"]',
    stopButton:        '[aria-label="Stop" i]',
    userMessage:       '[data-testid="user-message"]',
    regenerateButton:  '[aria-label="Regenerate" i]',
  },
};

async function _loadFromCache(hostname) {
  try {
    const raw = sessionStorage.getItem('mnemo_selectors_cache');
    if (!raw) return null;
    const { data, timestamp } = JSON.parse(raw);
    if (Date.now() - timestamp > SELECTORS_CACHE_TTL_MS) return null;
    return data[hostname] ?? null;
  } catch { return null; }
}

async function _fetchRemote() {
  return new Promise((resolve, reject) => {
    const id = Math.random().toString(36).substring(2);
    const timeout = setTimeout(() => {
      window.removeEventListener('message', handler);
      reject(new Error('timeout'));
    }, 5000);

    const handler = (event) => {
      if (event.source !== window || event.origin !== window.location.origin) return;
      const msg = event.data;
      if (msg && msg.__mnemo_reply && msg.id === id) {
        window.removeEventListener('message', handler);
        clearTimeout(timeout);
        if (msg.res && msg.res.ok) resolve(msg.res.data);
        else reject(new Error('Remote fetch via SW failed'));
      }
    };

    window.addEventListener('message', handler);
    window.postMessage({ __mnemo: true, type: 'FETCH_SELECTORS', id }, window.location.origin);
  });
}

async function _saveToCache(data) {
  try {
    sessionStorage.setItem('mnemo_selectors_cache', JSON.stringify({
      data, timestamp: Date.now()
    }));
  } catch { }
}

/**
 * Возвращает SelectorConfig для hostname.
 * Порядок: cache → GitHub JSON → hardcoded fallback.
 * v1.0: устаревший кеш не используется как fallback — known limitation.
 * @param {string} hostname
 * @returns {Promise<SelectorConfig|null>}
 */
export async function getSelectors(hostname) {
  const cached = await _loadFromCache(hostname);
  if (cached) return cached;

  try {
    const data = await _fetchRemote();
    await _saveToCache(data);
    if (data[hostname]) return data[hostname];
    console.warn(`[Mnemostroma] selectors: ${hostname} not in remote, using hardcoded`);
  } catch (err) {
    console.debug(`[Mnemostroma] selectors: remote fetch failed: ${err.message} (normal if selectors.json not deployed yet)`);
  }

  const fallback = HARDCODED_SELECTORS[hostname];
  if (!fallback) {
    console.warn(`[Mnemostroma] selectors: no config for: ${hostname}`);
    return null;
  }
  return fallback;
}

/**
 * Проверяет, находит ли CSS-селектор хотя бы один элемент в DOM.
 * Используется в index.js перед запуском discovery.
 * @param {string} hostname — для логирования
 * @param {string|undefined} selector
 * @returns {Promise<boolean>}
 */
export async function checkSelector(hostname, selector) {
  if (!selector) return false;
  try {
    const found = document.querySelector(selector) !== null;
    if (!found) {
      console.debug(`[Mnemostroma] checkSelector: not found "${selector}" on ${hostname} (normal on empty SPA load)`);
    }
    return found;
  } catch (err) {
    // Невалидный CSS-селектор
    console.warn(`[Mnemostroma] checkSelector: invalid selector "${selector}":`, err.message);
    return false;
  }
}
