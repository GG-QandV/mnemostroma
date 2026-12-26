import { describe, it, expect } from 'vitest';
import fs from 'node:fs';
import path from 'node:path';
import claude from '../../src/content/providers/claude.js';
import chatgpt from '../../src/content/providers/chatgpt.js';
import deepseek from '../../src/content/providers/deepseek.js';
import grok from '../../src/content/providers/grok.js';
import perplexity from '../../src/content/providers/perplexity.js';
import { isAllowed } from '../../src/content/providers/base.js';
import { createTransportCapture, installNetworkHook } from '../../src/content/transport_capture.js';

const CASES = [
  { parser: claude, answer: 'Hello world' },
  { parser: chatgpt, answer: 'Hi there, friend' },
  { parser: deepseek, answer: 'Deep answer here.' },
  { parser: grok, answer: 'Hello from Grok' },
  { parser: perplexity, answer: 'Sure, here you go' },
];
const lines = (name) => JSON.parse(fs.readFileSync(
  path.resolve(process.cwd(), `tests/fixtures/providers/${name}_sse_lines.json`), 'utf-8'));

function replay(parser, input) {
  const state = parser.createState();
  let text = '';
  for (const line of input) {
    const r = parser.parseDelta(line, state);
    text += r.textDelta ?? '';
    if (r.done) break;
  }
  return text;
}

describe('recorded streams', () => {
  it.each(CASES)('$parser.name gives the answer without thinking, tools or the question', ({ parser, answer }) => {
    expect(replay(parser, lines(parser.name))).toBe(answer);
  });

  it('keeps the memory of one response apart from another', () => {
    const [a, b] = [chatgpt.createState(), chatgpt.createState()];
    for (const line of lines('chatgpt').slice(0, 7)) chatgpt.parseDelta(line, a);
    expect(chatgpt.parseDelta('{"v":"x"}', a).textDelta).toBe('x');
    expect(chatgpt.parseDelta('{"v":"x"}', b).textDelta).toBe('');
  });

  it('takes the whole Grok answer when its parts were not recognized', () => {
    const input = ['{"result":{"token":"?","messageTag":"new_tag"}}', '{"result":{"modelResponse":{"message":"whole"}}}'];
    expect(replay(grok, input)).toBe('whole');
  });
});

describe('requests of the sites', () => {
  const matches = (parser, url, method = 'POST') => isAllowed(parser, { url, method }) && parser.matchRequest({ url, method });

  it.each([
    [chatgpt, 'https://chatgpt.com/backend-api/f/conversation', true],
    [chatgpt, 'https://chatgpt.com/backend-api/conversation', true],
    [chatgpt, 'https://chatgpt.com/backend-anon/f/conversation', true],
    [chatgpt, 'https://chatgpt.com/backend-api/f/conversation/prepare', false],
    [chatgpt, 'https://chatgpt.com/backend-api/conversation/init', false],
    [chatgpt, 'https://chatgpt.com/backend-api/conversations', false],
    [grok, 'https://grok.com/rest/app-chat/conversations/new', true],
    [grok, 'https://grok.com/rest/app-chat/conversations/ab-12/responses', true],
    [grok, 'https://grok.com/rest/app-chat/conversations/ab-12/load-responses', false],
    [deepseek, 'https://chat.deepseek.com/api/v0/chat/completion', true],
    [deepseek, 'https://chat.deepseek.com/api/v0/chat/regenerate', true],
    [deepseek, 'https://chat.deepseek.com/api/v0/chat/continue', false],
    [deepseek, 'https://chat.deepseek.com/api/v0/chat/stop_stream', false],
    [grok, 'https://evil.example/rest/app-chat/conversations/new', false],
  ])('%#: %o', (parser, url, expected) => {
    expect(matches(parser, url)).toBe(expected);
    expect(matches(parser, url, 'GET')).toBe(false);
  });

  it.each([
    [chatgpt, { messages: [{ author: { role: 'user' }, content: { parts: ['q', { image: 1 }] } }] }],
    [grok, { message: 'q', modelName: 'm' }],
    [deepseek, { prompt: 'q', chat_session_id: 's' }],
  ])('%#: reads the question', (parser, body) => {
    expect(parser.extractUserInput(JSON.stringify(body))).toBe('q');
  });
});

describe('XMLHttpRequest', () => {
  class FakeXhr extends EventTarget {
    responseType = '';
    responseText = '';
    open() {}
    send(body) { this.sent = body; }
    getResponseHeader() { return 'text/event-stream'; }
    get(text) { this.responseText += text; this.dispatchEvent(new Event('progress')); }
  }

  function setup(responseType = '') {
    const original = window.XMLHttpRequest;
    window.XMLHttpRequest = FakeXhr;
    const finalized = [];
    const core = createTransportCapture({ onFinalized: x => finalized.push(x) });
    const uninstall = installNetworkHook({ parser: deepseek, core });
    const xhr = new window.XMLHttpRequest();
    xhr.responseType = responseType;
    return { xhr, core, finalized, restore() { uninstall(); window.XMLHttpRequest = original; } };
  }
  const stream = lines('deepseek').map(l => `event: x\ndata: ${l}\n\n`).join('');
  const url = 'https://chat.deepseek.com/api/v0/chat/completion';

  it('reads the stream in pieces that cut lines anywhere', async () => {
    const { xhr, finalized, restore } = setup();
    xhr.open('POST', url);
    xhr.send('{"prompt":"q"}');
    await Promise.resolve();
    for (let i = 0; i < stream.length; i += 7) xhr.get(stream.slice(i, i + 7));
    xhr.dispatchEvent(new Event('load'));
    expect(finalized).toHaveLength(1);
    expect(finalized[0]).toMatchObject({ userText: 'q', assistantText: 'Deep answer here.' });
    expect(xhr.sent).toBe('{"prompt":"q"}');
    restore();
  });

  it('gives up quietly on failures, binary replies and other requests', () => {
    for (const [type, event, target] of [['', 'error', url], ['blob', 'load', url], ['', 'load', '/other']]) {
      const { xhr, core, finalized, restore } = setup(type);
      xhr.open('POST', target);
      xhr.send(null);
      xhr.dispatchEvent(new Event(event));
      expect(core.activeCount()).toBe(0);
      expect(finalized).toEqual([]);
      restore();
    }
  });
});
