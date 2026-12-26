/** @file deliver.js — Page side of a COLLECT: send with an id and wait for the ACK */

export const ACK_TIMEOUT_MS = 30_000;
export const ACK_RETRY_DELAYS = [2_000, 10_000, 30_000];

function sendOnce(msg, win, timeoutMs) {
  return new Promise(resolve => {
    const id = Math.random().toString(36).slice(2);
    const done = (res) => {
      clearTimeout(timer);
      win.removeEventListener('message', handler);
      resolve(res);
    };
    const handler = (event) => {
      if (event.source !== win || event.origin !== win.location.origin) return;
      if (event.data?.__mnemo_reply && event.data.id === id) done(event.data.res ?? null);
    };
    const timer = setTimeout(() => done(null), timeoutMs);
    win.addEventListener('message', handler);
    win.postMessage({ __mnemo: true, id, ...msg }, win.location.origin);
  });
}

/**
 * Resends the same payload until the service worker takes custody of it
 * (delivered or queued).
 * @returns {Promise<boolean>} true when the capture needs no further action
 */
export async function deliver(msg, {
  win = window, timeoutMs = ACK_TIMEOUT_MS, retryDelays = ACK_RETRY_DELAYS,
} = {}) {
  for (let attempt = 0; ; attempt++) {
    const res = await sendOnce(msg, win, timeoutMs);
    if (res?.ok || res?.queued) return true;
    if (res?.rejected) {
      console.warn('[Mnemostroma] the daemon refused this capture');
      return true; // sending the same text again would not help
    }
    if (res?.dropped) return res.reason === 'disabled';
    if (attempt >= retryDelays.length) return false;
    await new Promise(r => setTimeout(r, retryDelays[attempt]));
  }
}
