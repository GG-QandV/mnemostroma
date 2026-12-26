/**
 * @vitest-environment jsdom
 * @vitest-environment-options {"url": "https://gemini.google.com/app/aaa111"}
 */
import { it, expect, beforeAll, afterAll, beforeEach } from 'vitest';
import { openPage, closePage, add, ask, wait, collected, texts } from './page_lab.js';

const spin = async () => {
  const spinner = add('div', { class: 'mat-mdc-progress-spinner' });
  await wait(1_000);
  spinner.remove();
};

beforeAll(() => openPage('<textarea></textarea><message-content>old answer</message-content>'));
afterAll(closePage);
beforeEach(() => { collected.length = 0; });

it('stores nothing when a spinner of a loading chat goes away', async () => {
  await spin();
  await wait(30_000);
  expect(texts()).toEqual([]);
});

it('takes the chat id from the address', async () => {
  ask('Q1');
  await spin();
  add('message-content', {}, 'A1');
  await wait(11_000);
  history.pushState({}, '', '/app/bbb222');
  await wait(20_000);
  ask('Q2');
  add('message-content', {}, 'A2');
  await wait(11_000);
  expect(collected.map(m => m.payload.chatId)).toEqual(['aaa111', 'bbb222']);
  expect(texts()).toEqual(['[user]\nQ1\n[assistant]\nA1', '[user]\nQ2\n[assistant]\nA2']);
});
