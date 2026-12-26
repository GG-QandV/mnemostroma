/** @file submit_listener.js — Tells what the user has just asked, before the page clears the field */

const COMPOSER = 'textarea, [contenteditable="true"]';
const SEND_BUTTONS = [
  'button[type="submit"]',
  '[data-testid="send-button"]',
  '[aria-label*="Send" i]',
  '[aria-label*="Отправить" i]',
  '[aria-label*="Надіслати" i]',
  'button[aria-label="Grok message"]',
  'button.bg-button-bg',
].join(', ');

const REPEAT_MS = 1_000;

const textOf = (field) => (field?.value ?? field?.innerText ?? field?.textContent ?? '').trim();

function composerNear(button) {
  const fields = (button.closest('form') ?? document).querySelectorAll(COMPOSER);
  return [...fields].reverse().find(f => textOf(f)) ?? null;
}

/**
 * Capture phase: the page has not handled the event yet, so the text is still in the field.
 * @param {(text: string) => void} cb called once per question
 * @returns {() => void} unsubscribe
 */
export function listenForSubmit(cb) {
  let lastText = '';
  let lastAt = -Infinity;

  const report = (field) => {
    const text = textOf(field);
    if (!text) return;
    if (text === lastText && Date.now() - lastAt < REPEAT_MS) return;
    lastText = text;
    lastAt = Date.now();
    cb(text);
  };
  const origin = (e) => e.composedPath?.()[0] ?? e.target;

  const onKeyDown = (e) => {
    if (e.key !== 'Enter' || e.shiftKey || e.isComposing) return;
    report(origin(e)?.closest?.(COMPOSER));
  };
  const onClick = (e) => {
    const button = origin(e)?.closest?.(SEND_BUTTONS);
    if (button) report(composerNear(button));
  };

  document.addEventListener('keydown', onKeyDown, true);
  document.addEventListener('click', onClick, true);
  return () => {
    document.removeEventListener('keydown', onKeyDown, true);
    document.removeEventListener('click', onClick, true);
  };
}
