/** Runs the content script against a made-up page; the caller sets the address in its docblock. */
import { vi } from 'vitest';

export const collected = [];
export const messages = [];
export const texts = () => collected.map(m => m.payload.text);
export const wait = (ms) => vi.advanceTimersByTimeAsync(ms);

function reply(msg, res) {
  window.dispatchEvent(new MessageEvent('message', {
    source: window, origin: window.location.origin,
    data: { __mnemo_reply: true, id: msg.id, res },
  }));
}

export async function openPage(html) {
  vi.stubGlobal('chrome', {});
  vi.useFakeTimers();
  document.body.innerHTML = html;
  // jsdom has no layout: everything attached is visible, innerText is the text
  Element.prototype.getBoundingClientRect = () => ({ width: 10, height: 10, top: 0 });
  Object.defineProperty(HTMLElement.prototype, 'innerText', {
    configurable: true, get() { return this.textContent; },
  });
  vi.spyOn(window, 'postMessage').mockImplementation((msg) => {
    if (!msg?.__mnemo) return;
    messages.push(msg);
    if (msg.type === 'FETCH_SELECTORS') setTimeout(() => reply(msg, { ok: false }), 0);
    if (msg.type === 'COLLECT') {
      collected.push(msg);
      setTimeout(() => reply(msg, { ok: true }), 0);
    }
  });
  const info = vi.spyOn(console, 'info').mockImplementation(() => {});
  await import('../../src/content/index.js');
  await vi.waitFor(() => {
    if (!info.mock.calls.join().includes('init complete')) throw new Error('not ready');
  });
}

/** Detaches the observed body, so nothing fires while the environment is torn down. */
export function closePage() {
  document.body.replaceWith(document.createElement('body'));
  vi.useRealTimers();
}

export function add(tag, attributes = {}, text = '') {
  const el = document.createElement(tag);
  for (const [name, value] of Object.entries(attributes)) el.setAttribute(name, value);
  el.textContent = text;
  document.body.appendChild(el);
  return el;
}

/** Types the question and presses Enter; the page empties the field while handling it. */
export function ask(text) {
  const field = document.querySelector('textarea, [contenteditable="true"]');
  const key = field.tagName === 'TEXTAREA' ? 'value' : 'textContent';
  field[key] = text;
  const clear = () => { field[key] = ''; };
  field.addEventListener('keydown', clear, { once: true });
  field.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, composed: true }));
}
