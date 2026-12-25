/** @file transport.js — POST payload to COLLECT_URL (:8766/observe) with retry logic */

import {
  COLLECT_URL,
  TRANSPORT_TIMEOUT_MS,
  TRANSPORT_RETRY_DELAYS,
} from './constants.js';

// Number of attempts = length of TRANSPORT_RETRY_DELAYS array (3)
// NOTE: no sleep between retries — setTimeout is unreliable in MV3 SW sleep cycles.
// Spec §7.6 backoff values kept in constants for future non-SW contexts.
const MAX_ATTEMPTS = TRANSPORT_RETRY_DELAYS.length;

/**
 * Отправляет exchange payload на :8766/observe.
 * 3 немедленных попытки. 4xx — выход без retry.
 * Never throws.
 * @param {Object} payload
 * @returns {Promise<'ok'|'rejected'|'server_error'|'offline'>}
 */
export async function sendCollect(payload) {
  let outcome = 'offline';
  for (let attempt = 0; attempt < MAX_ATTEMPTS; attempt++) {
    try {
      const res = await fetch(COLLECT_URL, {
        method:  'POST',
        headers: { 'Content-Type': 'application/json' },
        body:    JSON.stringify(payload),
        signal:  AbortSignal.timeout(TRANSPORT_TIMEOUT_MS),
      });

      if (res.ok) return 'ok';

      if (res.status >= 400 && res.status < 500 && res.status !== 408 && res.status !== 429) {
        console.error(`[Mnemostroma] transport: ${res.status} — payload rejected, no retry`);
        return 'rejected';
      }

      outcome = 'server_error';
      console.warn(`[Mnemostroma] transport: ${res.status} — attempt ${attempt + 1}/${MAX_ATTEMPTS}`);

    } catch (e) {
      console.warn(`[Mnemostroma] transport: error attempt ${attempt + 1}/${MAX_ATTEMPTS}:`, e.message);
    }
  }

  console.error('[Mnemostroma] transport: failed after all attempts');
  return outcome;
}

/** @returns {Promise<boolean>} true only when the daemon acknowledged the payload */
export async function postCollect(payload) {
  return (await sendCollect(payload)) === 'ok';
}
