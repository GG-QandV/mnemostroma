/**
 * @vitest-environment jsdom
 * @vitest-environment-options {"url": "https://claude.ai/chat/abc"}
 */
import { it, expect, beforeAll, afterAll, beforeEach } from 'vitest';
import { openPage, closePage, add, wait, collected, texts } from './page_lab.js';

const encode = (event) => new TextEncoder().encode(`data: ${JSON.stringify(event)}\n\n`);
const text = (t) => encode({ type: 'content_block_delta', delta: { type: 'text_delta', text: t } });
const thinking = encode({ type: 'content_block_delta', delta: { type: 'thinking_delta', thinking: 'x' } });
let stream;

async function send(chat = 'abc') {
  window.fetch(`https://claude.ai/api/organizations/o/chat_conversations/${chat}/completion`,
    { method: 'POST', body: JSON.stringify({ prompt: 'Q' }) });
  await wait(10);
}
async function finish() {
  stream.enqueue(encode({ type: 'message_stop' }));
  stream.close();
  await wait(2_000);
}

beforeAll(async () => {
  window.fetch = async () => new Response(new ReadableStream({ start(c) { stream = c; } }),
    { headers: { 'content-type': 'text/event-stream' } });
  await openPage('<div></div>');
});
afterAll(closePage);
beforeEach(() => { collected.length = 0; });

it('stores a steady stream longer than a minute', async () => {
  await send();
  for (let i = 0; i < 90; i++) {
    stream.enqueue(text('x'));
    await wait(1_000);
  }
  await finish();
  expect(texts()).toEqual([`[user]\nQ\n[assistant]\n${'x'.repeat(90)}`]);
});

it('does not cut an answer with a long pause for thinking', async () => {
  await send();
  stream.enqueue(text('Let me check. '));
  for (let i = 0; i < 9; i++) {
    await wait(10_000);
    stream.enqueue(thinking);
  }
  await wait(10);
  stream.enqueue(text('Done.'));
  await wait(10);
  await finish();
  expect(texts()).toEqual(['[user]\nQ\n[assistant]\nLet me check. Done.']);
});

it('keeps the stream when the address of the same chat is rewritten', async () => {
  await send();
  stream.enqueue(text('one '));
  await wait(10);
  history.replaceState({}, '', window.location.href);
  await wait(10);
  stream.enqueue(text('two'));
  await wait(10);
  await finish();
  expect(texts()).toEqual(['[user]\nQ\n[assistant]\none two']);
});

it('drops the stream of a chat the user has left', async () => {
  await send();
  stream.enqueue(text('one '));
  await wait(10);
  history.pushState({}, '', '/chat/other');
  await wait(10);
  stream.enqueue(text('two'));
  await wait(10);
  await finish();
  expect(texts()).toEqual([]);
});

it('keeps the first answer of a new chat when the chat gets its address', async () => {
  history.pushState({}, '', '/new');
  await wait(10);
  await send('fresh');
  stream.enqueue(text('one '));
  await wait(10);
  history.replaceState({}, '', '/chat/fresh');
  await wait(10);
  stream.enqueue(text('two'));
  await wait(10);
  await finish();
  expect(collected.map(m => m.payload.chatId)).toEqual(['fresh']);
  expect(texts()).toEqual(['[user]\nQ\n[assistant]\none two']);
});

it('does not store the previous answer when a regenerated one is slow', async () => {
  add('div', { class: 'font-claude-response' }, 'A1');
  const second = add('div', { class: 'font-claude-response' }, 'A2');
  add('button', { 'aria-label': 'Retry' }).click();
  second.remove();
  await wait(60_000);
  expect(texts()).toEqual([]);
  add('div', { class: 'font-claude-response' }, 'A2 again');
  await wait(12_000);
  expect(collected).toHaveLength(1);
  expect(collected[0].payload.isRegenerate).toBe(true);
  expect(texts()[0]).toContain('A2 again');
});
