import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import fs from 'fs';
import path from 'path';
import { createCaptureQueue } from '../../src/shared/queue.js';
import { deliver } from '../../src/shared/deliver.js';
import { createArbiter } from '../../src/shared/arbiter.js';
import { createTransportCapture, installFetchHook } from '../../src/content/transport_capture.js';
import claude from '../../src/content/providers/claude.js';
import { extractLlmResponse as deepseekResponse } from '../../src/content/adapters/deepseek.js';
import { extractLlmResponse as chatgptResponse } from '../../src/content/adapters/chatgpt.js';
import * as constants from '../../src/shared/constants.js';

const root = path.resolve(__dirname, '../..');
const tick = () => new Promise(r => setTimeout(r, 5));

function fakeStorage(data = {}) {
  return {
    data,
    async get(keys) {
      return Object.fromEntries([].concat(keys).filter(k => k in data).map(k => [k, structuredClone(data[k])]));
    },
    async set(update) { Object.assign(data, structuredClone(update)); },
  };
}
const item = (n, text = 'x') => ({ exchangeId: `s-${n}`, timestamp: 't', text });

describe('offline queue', () => {
  it('keeps captures while offline and delivers once after a restart', async () => {
    const storage = fakeStorage();
    let online = false;
    const sent = [];
    const send = async (p) => { if (!online) return 'offline'; sent.push(p.exchangeId); return 'ok'; };
    const limits = { maxItems: 10, maxBytes: 1e6 };
    const first = createCaptureQueue({ storage, send, ...limits });
    await first.enqueue('claude.ai', item(1));
    expect(await first.flush()).toBe(false);

    online = true;
    const restarted = createCaptureQueue({ storage, send, ...limits });
    await Promise.all([restarted.flush(), restarted.flush()]);
    expect(await restarted.enqueue('claude.ai', item(1))).toBe('delivered');
    await restarted.flush();
    expect(sent).toEqual(['s-1']);
  });

  it('drops the oldest beyond the item and byte caps and counts them', async () => {
    const storage = fakeStorage();
    const byCount = createCaptureQueue({ storage, send: async () => 'offline', maxItems: 2, maxBytes: 1e6 });
    for (const n of [1, 2, 3]) await byCount.enqueue('h', item(n));
    expect(storage.data.captureQueue.map(i => i.payload.exchangeId)).toEqual(['s-2', 's-3']);
    const bySize = createCaptureQueue({ storage, send: async () => 'offline', maxItems: 99, maxBytes: 260 });
    await bySize.enqueue('h', item(4, 'a'.repeat(150)));
    expect(storage.data.captureQueue.map(i => i.payload.exchangeId)).toEqual(['s-4']);
    expect(storage.data.captureDropped).toBe(3);
    expect(await bySize.enqueue('h', item(5, 'a'.repeat(400)))).toBe('dropped');
  });

  it('does not let one failing payload block the rest', async () => {
    const storage = fakeStorage();
    const queue = createCaptureQueue({
      storage, maxItems: 9, maxBytes: 1e6,
      send: async (p) => (p.exchangeId === 's-1' ? 'server_error' : 'ok'),
    });
    await queue.enqueue('h', item(1));
    await queue.enqueue('h', item(2));
    await queue.flush();
    await queue.flush();
    expect(await queue.isDelivered(item(2))).toBe(true);
    expect(storage.data.captureQueue).toHaveLength(1);
  });
});

describe('service worker', () => {
  let storage, listeners, daemonUp, posted;

  beforeEach(async () => {
    storage = fakeStorage({ daemonAlive: false });
    listeners = {};
    daemonUp = false;
    posted = [];
    const on = name => ({ addListener: fn => { listeners[name] = fn; } });
    vi.stubGlobal('chrome', {
      storage: { local: storage, onChanged: on('changed') },
      action: { setBadgeText() {}, setBadgeBackgroundColor() {} },
      runtime: { onInstalled: on('installed'), onMessage: on('message') },
      alarms: { get() {}, create() {}, onAlarm: on('alarm') },
    });
    vi.stubGlobal('AbortSignal', { timeout: () => undefined });
    vi.stubGlobal('fetch', vi.fn(async (url, options) => {
      if (url.includes('githubusercontent')) return { ok: false, status: 404, json: async () => ({}) };
      if (!daemonUp) throw new Error('refused');
      if (url.endsWith('/observe')) posted.push(JSON.parse(options.body));
      return { ok: true, status: 200, json: async () => ({ status: 'ok' }) };
    }));
    vi.resetModules();
    await import('../../src/background/service_worker.js');
    await tick();
  });
  afterEach(() => vi.unstubAllGlobals());

  const send = msg => new Promise(resolve => listeners.message(msg, {}, resolve));
  const collect = () => ({
    type: 'COLLECT', hostname: 'www.perplexity.ai',
    payload: { ...item(1, 'secret chat'), capture_source: 'dom_fallback' },
  });

  it('queues while the daemon is down and delivers from the alarm exactly once', async () => {
    expect(await send(collect())).toMatchObject({ ok: false, queued: true });
    daemonUp = true;
    listeners.alarm({ name: 'healthCheck' });
    await vi.waitFor(() => expect(storage.data.captureQueue).toEqual([]));
    expect(await send(collect())).toEqual({ ok: true });
    expect(posted).toHaveLength(1);
    expect(storage.data.metrics_perplexity.dom_fallback).toBe(1);
  });

  it('does not print chat text for a malformed message', async () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    await send({ type: 'COLLECT', payload: { text: 'secret chat' } });
    expect(JSON.stringify(warn.mock.calls)).not.toContain('secret chat');
    warn.mockRestore();
  });

  it('reports a failed selector download', async () => {
    daemonUp = true;
    expect(await send({ type: 'FETCH_SELECTORS' })).toEqual({ ok: false });
    expect(fetch.mock.calls.at(-1)[1]).toHaveProperty('signal');
  });
});

function fakeWindow(replies) {
  const sent = [];
  const listeners = new Set();
  const win = {
    location: { origin: 'https://x' },
    addEventListener: (_t, fn) => listeners.add(fn),
    removeEventListener: (_t, fn) => listeners.delete(fn),
    postMessage(msg) {
      sent.push(msg);
      const res = replies.shift();
      if (res === undefined) return;
      const event = { source: win, origin: 'https://x', data: { __mnemo_reply: true, id: msg.id, res } };
      queueMicrotask(() => [...listeners].forEach(fn => fn(event)));
    },
  };
  return { win, sent };
}

describe('page to service worker ACK', () => {
  const options = win => ({ win, timeoutMs: 5, retryDelays: [1, 1] });

  it('resends the same payload until it is taken', async () => {
    const { win, sent } = fakeWindow([undefined, { ok: false }, { ok: false, queued: true }]);
    expect(await deliver({ type: 'COLLECT', payload: item(1) }, options(win))).toBe(true);
    expect(sent.map(m => m.payload.exchangeId)).toEqual(['s-1', 's-1', 's-1']);
  });

  it('reports failure when nobody answers', async () => {
    const { win } = fakeWindow([]);
    expect(await deliver({ type: 'COLLECT' }, options(win))).toBe(false);
  });
});

describe('finalize arbiter', () => {
  const element = text => Object.assign(document.createElement('div'), { textContent: text });
  const read = el => el.textContent;

  it('captures once when transport finishes before or after the DOM', async () => {
    const commit = vi.fn();
    let busy = true;
    const arbiter = createArbiter({ commit, isTransportBusy: () => busy, pollMs: 1 });
    const late = element('partial');
    arbiter.dom(late, read);
    arbiter.dom(late, read);
    expect(commit).not.toHaveBeenCalled();
    busy = false;
    arbiter.transport({ assistantText: 'full' });
    await tick();
    arbiter.dom(late, read);
    expect(commit).toHaveBeenCalledTimes(1);
    expect(commit.mock.calls[0][0].source).toBe('transport');
  });

  it('falls back to the DOM when transport has no text, once per element text', () => {
    const commit = vi.fn(x => x.onResult?.(true));
    const arbiter = createArbiter({ commit });
    expect(arbiter.transport({ assistantText: '  ' })).toBe(false);
    const el = element('answer');
    arbiter.dom(el, read);
    arbiter.dom(el, read);
    el.textContent = 'another answer';
    arbiter.dom(el, read);
    expect(commit.mock.calls.map(c => c[0].llmText)).toEqual(['answer', 'another answer']);
  });

  it('does not let an unused transport claim swallow the next exchange', () => {
    const commit = vi.fn();
    const arbiter = createArbiter({ commit });
    const core = createTransportCapture({
      onStream: () => arbiter.transportStreaming(),
      onFinalized: x => arbiter.transport(x),
    });
    const first = core.startRequest({});
    core.addAssistantDelta(first, 'one');
    core.doneRequest(first);
    core.doneRequest(core.startRequest({})); // side request without an answer
    arbiter.dom(element('one rendered'), read);
    expect(commit).toHaveBeenCalledTimes(1);

    const second = core.startRequest({});
    core.addAssistantDelta(second, 'two');
    core.doneRequest(second);
    core.addAssistantDelta(core.startRequest({}), 'par'); // next answer starts, DOM never fired for 'two'
    arbiter.dom(element('three'), read);
    expect(commit.mock.calls.at(-1)[0]).toMatchObject({ source: 'dom', llmText: 'three' });
    core.stopAll();
  });

  it('offers the element again when the capture was not taken', () => {
    const commit = vi.fn(x => x.onResult(false));
    const arbiter = createArbiter({ commit });
    const el = element('answer');
    arbiter.dom(el, read);
    arbiter.dom(el, read);
    expect(commit).toHaveBeenCalledTimes(2);
  });
});

describe('fetch hook', () => {
  const url = 'https://claude.ai/api/completion';
  const delta = text => `data: {"type":"completion","completion":"${text}"}\n`;
  let original;
  beforeEach(() => { original = window.fetch; });
  afterEach(() => { window.fetch = original; });

  function hook(response, parser = claude) {
    const finalized = vi.fn();
    const metric = vi.fn();
    const core = createTransportCapture({ onFinalized: finalized });
    window.fetch = vi.fn(async () => response);
    installFetchHook({ parser, core, onMetric: metric });
    return { core, finalized, metric };
  }
  const sse = body => new Response(body, { headers: { 'content-type': 'text/event-stream' } });

  it('returns the response even if the parser throws', async () => {
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    const response = sse(delta('a'));
    const { metric } = hook(response, { ...claude, finalize() { throw new Error('boom'); } });
    await expect(window.fetch(url, { method: 'POST' })).resolves.toBe(response);
    await tick();
    expect(metric).toHaveBeenCalledWith('parse_error');
    vi.restoreAllMocks();
  });

  it('reads a Request object and parses the stream before it closes', async () => {
    let stream;
    const { core, finalized } = hook(sse(new ReadableStream({ start: c => { stream = c; } })));
    const added = vi.spyOn(core, 'addAssistantDelta');
    const body = JSON.stringify({ prompt: 'question' });
    await window.fetch(new Request(url, { method: 'POST', body }));
    stream.enqueue(new TextEncoder().encode(delta('Hel')));
    await tick();
    expect(added).toHaveBeenCalledTimes(1);
    expect(finalized).not.toHaveBeenCalled();
    stream.enqueue(new TextEncoder().encode(delta('lo')));
    stream.close();
    await tick();
    expect(finalized.mock.calls[0][0]).toMatchObject({ userText: 'question', assistantText: 'Hello' });
  });

  it('counts malformed chunks', async () => {
    const { metric } = hook(sse('data: {bad\n' + delta('a')));
    await window.fetch(url, { method: 'POST' });
    await tick();
    expect(metric).toHaveBeenCalledWith('parse_error');
  });

  it('ignores a foreign host that only contains the path', async () => {
    const { core } = hook(sse(delta('a')));
    const start = vi.spyOn(core, 'startRequest');
    await window.fetch('https://evil.example/v1/messages', { method: 'POST' });
    expect(start).not.toHaveBeenCalled();
  });
});

describe('adapters accept the response element', () => {
  it('returns its text and strips DeepSeek thinking', () => {
    const el = document.createElement('div');
    el.innerHTML = '<div class="think">hidden</div><p>answer</p>';
    expect(deepseekResponse(el)).toBe('answer');
    expect(chatgptResponse(el)).toBe('hiddenanswer');
  });
});

describe('popup and manifest', () => {
  it('shows a running tunnel reported by the :8766 daemon', async () => {
    const html = fs.readFileSync(path.join(root, 'src/popup/popup.html'), 'utf8');
    document.body.innerHTML = html.slice(html.indexOf('<body'), html.indexOf('<script'));
    const chats = [{ label: 'Claude', icon: 'c', hint: 'h', full_url: 'https://t.example/mcp', needs_token: false }];
    vi.stubGlobal('fetch', vi.fn(async () => ({
      ok: true, json: async () => ({ running: true, url: 'https://t.example', chats }),
    })));
    const api = {
      runtime: { getManifest: () => ({ version: '1' }) },
      tabs: { query: async () => [] },
      storage: { local: fakeStorage({ captureQueue: [1, 2] }), onChanged: { addListener() {} } },
    };
    const code = fs.readFileSync(path.join(root, 'src/popup/popup.js'), 'utf8');
    const timers = vi.spyOn(globalThis, 'setInterval').mockImplementation(() => 1);
    new Function('chrome', code)(api);
    await tick();
    expect(document.getElementById('tunnel-running').classList.contains('hidden')).toBe(false);
    expect(document.querySelectorAll('.chat-row')).toHaveLength(1);
    expect(document.getElementById('queue-status').textContent).toContain('2');
    timers.mockRestore();
    vi.unstubAllGlobals();
  });

  it('keeps the popup site lists equal to the shared ones', () => {
    const code = fs.readFileSync(path.join(root, 'src/popup/popup.js'), 'utf8');
    const list = name => new Function(`return ${code.match(new RegExp(`const ${name} = (\\[[^\\]]*\\])`))[1]}`)();
    expect(list('SUPPORTED_SITES')).toEqual(constants.SUPPORTED_SITES);
    expect(list('MCP_SITES')).toEqual(constants.MCP_SITES);
  });

  it('asks for activeTab rather than all tabs', () => {
    const { permissions } = JSON.parse(fs.readFileSync(path.join(root, 'manifest.json'), 'utf8'));
    expect(permissions).toContain('activeTab');
    expect(permissions).not.toContain('tabs');
  });
});
