/**
 * @vitest-environment jsdom
 * @vitest-environment-options {"url": "https://grok.com/c/abc"}
 */
import { it, expect, beforeAll, afterAll, beforeEach } from 'vitest';
import { openPage, closePage, add, ask, wait, collected, texts } from './page_lab.js';

async function exchange(question, answer, thinkingMs = 3_000) {
  ask(question);
  await wait(1);
  add('div', { 'data-testid': 'user-message' }, question);
  const bubble = add('div', { 'data-testid': 'assistant-message' });
  await wait(thinkingMs);
  bubble.textContent = answer;
  await wait(11_000);
}

beforeAll(() => openPage('<textarea></textarea>'));
afterAll(closePage);
beforeEach(() => { collected.length = 0; });

it('stores each answer with its own question', async () => {
  await exchange('Q1', 'A1');
  await exchange('Q2', 'A2');
  await exchange('Q3', 'A3');
  expect(new Set(collected.map(m => m.payload.chatId))).toEqual(new Set(['abc']));
  expect(texts()).toEqual([1, 2, 3].map(n => `[user]\nQ${n}\n[assistant]\nA${n}`));
});

it('stores an answer that takes more than two minutes', async () => {
  await exchange('Q4', 'A4', 150_000);
  expect(texts()).toEqual(['[user]\nQ4\n[assistant]\nA4']);
});

it('stores the same answer text to another question', async () => {
  await exchange('Q5', 'A4');
  expect(texts()).toEqual(['[user]\nQ5\n[assistant]\nA4']);
});

it('stores an unreported answer when the next question comes early', async () => {
  ask('Q6');
  add('div', { 'data-testid': 'assistant-message' }, 'A6');
  await wait(2_000);
  ask('Q7');
  expect(texts()).toEqual(['[user]\nQ6\n[assistant]\nA6']);
});
