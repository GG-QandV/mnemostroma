/**
 * @vitest-environment jsdom
 * @vitest-environment-options {"url": "https://www.perplexity.ai/search/abc"}
 */
import { it, expect, beforeAll, afterAll } from 'vitest';
import { openPage, closePage, add, ask, wait, texts } from './page_lab.js';

beforeAll(() => openPage(
  '<div class="group/query">old Q</div><div class="prose">old A</div><div contenteditable="true"></div>'));
afterAll(closePage);

it('stores the question that was just asked, not the previous one or a draft', async () => {
  ask('new Q');
  await wait(300); // the page has not drawn the question yet
  const streaming = add('div', { 'data-status': 'streaming' });
  await wait(10);
  add('div', { class: 'prose' }, 'new A');
  document.querySelector('[contenteditable]').textContent = 'draft of the next one';
  streaming.remove();
  add('div', { class: 'prose max-w-none' }, 'an open document');
  await wait(11_000);
  expect(texts()).toEqual(['[user]\nnew Q\n[assistant]\nnew A']);
});
