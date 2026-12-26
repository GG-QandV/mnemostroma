/** @file queue.js — Bounded, persistent queue of captures waiting for the daemon */

export const QUEUE_KEY     = 'captureQueue';
export const DELIVERED_KEY = 'captureDelivered';
export const DROPPED_KEY   = 'captureDropped';
export const REJECTED_KEY  = 'captureRejected';

const DELIVERED_MEMORY = 200;

/** A retry carries the same id and timestamp, so it maps to the same key. */
export function captureKey(payload) {
  return `${payload?.exchangeId}|${payload?.timestamp}`;
}

/**
 * @param {Object} deps
 * @param {{get: Function, set: Function}} deps.storage  chrome.storage.local
 * @param {(payload: Object) => Promise<'ok'|'rejected'|'server_error'|'offline'>} deps.send
 * @param {(item: Object) => Promise<void>} [deps.onDelivered]
 * @param {(item: Object) => Promise<boolean>} [deps.canSend] false keeps the item in the queue
 */
export function createCaptureQueue({
  storage, send, onDelivered = async () => {}, canSend = async () => true, maxItems, maxBytes,
}) {
  const rejected = new Set(); // for the reply to the page; the total is kept in storage
  let lock = Promise.resolve();
  let flushing = Promise.resolve(true);

  function locked(fn) {
    const result = lock.then(fn);
    lock = result.catch(() => {});
    return result;
  }

  const sizeOf = (items) => new TextEncoder().encode(JSON.stringify(items)).length;

  async function isDelivered(payload) {
    const { [DELIVERED_KEY]: done = [] } = await storage.get(DELIVERED_KEY);
    return done.includes(captureKey(payload));
  }

  /** @returns {Promise<'queued'|'delivered'|'dropped'>} */
  function enqueue(hostname, payload) {
    return locked(async () => {
      if (await isDelivered(payload)) return 'delivered';
      const stored = await storage.get([QUEUE_KEY, DROPPED_KEY]);
      const key = captureKey(payload);
      const items = (stored[QUEUE_KEY] ?? []).filter(i => captureKey(i.payload) !== key);
      items.push({ hostname, payload });
      let dropped = 0;
      while (items.length && (items.length > maxItems || sizeOf(items) > maxBytes)) {
        items.shift();
        dropped++;
      }
      await storage.set({ [QUEUE_KEY]: items, [DROPPED_KEY]: (stored[DROPPED_KEY] ?? 0) + dropped });
      return items.some(i => captureKey(i.payload) === key) ? 'queued' : 'dropped';
    });
  }

  function settle(key, result) {
    return locked(async () => {
      const stored = await storage.get([QUEUE_KEY, DELIVERED_KEY, REJECTED_KEY]);
      const items = stored[QUEUE_KEY] ?? [];
      const index = items.findIndex(i => captureKey(i.payload) === key);
      const [item] = index === -1 ? [] : items.splice(index, 1);
      const update = { [QUEUE_KEY]: items };
      if (result === 'ok') {
        update[DELIVERED_KEY] = [...(stored[DELIVERED_KEY] ?? []), key].slice(-DELIVERED_MEMORY);
      } else if (result === 'rejected') {
        update[REJECTED_KEY] = (stored[REJECTED_KEY] ?? 0) + 1;
        rejected.add(key);
      } else if (item) {
        items.push(item); // a payload the daemon keeps failing on must not block the rest
      }
      await storage.set(update);
    });
  }

  async function firstAllowed() {
    for (const item of (await storage.get(QUEUE_KEY))[QUEUE_KEY] ?? []) {
      if (await canSend(item)) return item;
    }
    return null;
  }

  async function drain() {
    for (;;) {
      const head = await locked(firstAllowed);
      if (!head) return true;
      const result = await send(head.payload);
      if (result === 'offline') return false;
      await settle(captureKey(head.payload), result);
      if (result === 'server_error') return false;
      if (result === 'ok') await onDelivered(head);
    }
  }

  /** Sends what may be sent, one flush at a time. false = the daemon did not take it all. */
  function flush() {
    flushing = flushing.then(drain, drain);
    return flushing;
  }

  const isRejected = (payload) => rejected.has(captureKey(payload));

  function clear() {
    return locked(() => storage.set({ [QUEUE_KEY]: [] }));
  }

  return { enqueue, flush, isDelivered, isRejected, clear };
}
