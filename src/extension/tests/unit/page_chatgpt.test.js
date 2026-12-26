/**
 * @vitest-environment jsdom
 * @vitest-environment-options {"url": "https://chatgpt.com/c/abc"}
 */
import fs from 'node:fs';
import path from 'node:path';
import { it, expect, beforeAll, afterAll, beforeEach } from 'vitest';
import { openPage, closePage, add, ask, wait, collected, texts } from './page_lab.js';

const recorded = JSON.parse(fs.readFileSync(
  path.resolve(process.cwd(), 'tests/fixtures/providers/chatgpt_sse_lines.json'), 'utf-8'));
const answer = (text) => add('div', { 'data-message-author-role': 'assistant' }, text);

beforeAll(async () => {
  window.fetch = async () => new Response(recorded.map(l => `event: delta\ndata: ${l}\n\n`).join(''),
    { headers: { 'content-type': 'text/event-stream' } });
  // A translated interface: no label our selectors know
  await openPage('<textarea></textarea><button aria-label="Остановить">x</button>');
});
afterAll(closePage);
beforeEach(() => { collected.length = 0; });

it('stores the answer from the page although no button is recognized', async () => {
  ask('Q1');
  add('div', { 'data-message-author-role': 'user' }, 'Q1');
  answer('A1 from the page');
  await wait(11_000);
  expect(texts()).toEqual(['[user]\nQ1\n[assistant]\nA1 from the page']);
});

it('stores the answer once when the network and the page both have it', async () => {
  ask('Q2');
  window.fetch('https://chatgpt.com/backend-api/f/conversation', {
    method: 'POST',
    body: JSON.stringify({ messages: [{ author: { role: 'user' }, content: { parts: ['Q2'] } }] }),
  });
  await wait(100);
  answer('Hi there, friend');
  await wait(30_000);
  expect(texts()).toEqual(['[user]\nQ2\n[assistant]\nHi there, friend']);
  expect(collected[0].payload.capture_source).toBe('transport');
});
