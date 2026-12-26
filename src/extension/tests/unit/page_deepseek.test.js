/**
 * @vitest-environment jsdom
 * @vitest-environment-options {"url": "https://chat.deepseek.com/a/chat/s/old1"}
 */
import { it, expect, beforeAll, afterAll, beforeEach } from 'vitest';
import { openPage, closePage, add, ask, wait, collected, texts } from './page_lab.js';

beforeAll(() => openPage(
  '<textarea></textarea><div class="fbb737a4">old Q</div><div class="ds-markdown">old answer</div>'));
afterAll(closePage);
beforeEach(() => { collected.length = 0; });

it('stores nothing when an old chat is opened', async () => {
  add('div', { class: 'sidebar' }, 'x');
  await wait(30_000);
  history.pushState({}, '', '/a/chat/s/old2');
  await wait(100);
  document.querySelector('.ds-markdown').remove();
  add('div', { class: 'ds-markdown' }, 'answer from another old chat');
  await wait(30_000);
  expect(texts()).toEqual([]);
});

it('stores one record when the answer pauses', async () => {
  ask('new Q');
  const answer = add('div', { class: 'ds-markdown' }, 'part one');
  await wait(4_000);
  answer.textContent = 'part one part two';
  await wait(11_000);
  expect(texts()).toEqual(['[user]\nnew Q\n[assistant]\npart one part two']);
});

it('notices a streamed answer even if the question was sent in an unknown way', async () => {
  const answer = add('div', { class: 'ds-markdown' });
  for (const text of ['a', 'ab', 'abc', 'abcd', 'abcde']) {
    answer.textContent = text;
    await wait(500);
  }
  await wait(11_000);
  expect(texts()).toHaveLength(1);
  expect(texts()[0]).toContain('abcde');
});

it('keeps the answer when the site rewrites the address of the same chat', async () => {
  ask('slow Q');
  await wait(20_000);
  history.replaceState({}, '', window.location.href);
  add('div', { class: 'ds-markdown' }, 'slow answer');
  await wait(11_000);
  expect(texts()).toEqual(['[user]\nslow Q\n[assistant]\nslow answer']);
});
