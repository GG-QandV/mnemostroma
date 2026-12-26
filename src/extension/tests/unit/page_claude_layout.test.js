/**
 * @vitest-environment jsdom
 * @vitest-environment-options {"url": "https://claude.ai/chat/abc"}
 */
import { it, expect, beforeAll, afterAll } from 'vitest';
import { openPage, closePage, add, ask, wait, messages, texts } from './page_lab.js';
import { discoverSelector } from '../../src/shared/discovery.js';

const long = 'word '.repeat(80).trim();
const broken = () => messages.filter(m => m.type === 'SELECTOR_BROKEN').length;

beforeAll(() => openPage('<textarea></textarea>'));
afterAll(closePage);

it('reports a page where no answer can be found', async () => {
  ask('Q1');
  await wait(181_000);
  expect(texts()).toEqual([]);
  expect(broken()).toBe(1);
});

it('finds the renamed answer container and stores the answer', async () => {
  ask('Q2');
  add('div', { class: 'user-bubble' }, 'Q2');
  add('div', { class: 'renamed-answer' }).innerHTML = `<p>${long}</p>`;
  await wait(181_000);
  await wait(12_000); // the same answer is not stored again
  expect(texts()).toEqual([`[user]\nQ2\n[assistant]\n${long}`]);
  expect(broken()).toBe(1);
});

it('does not mistake a layout class for an answer', () => {
  document.querySelector('.renamed-answer').remove();
  for (let i = 0; i < 5; i++) add('div', { class: 'flex' }).innerHTML = `<p>${long}</p>`;
  expect(discoverSelector('claude.ai')).toBeNull();
});

it('does not complain when the site did not answer but its layout is known', async () => {
  add('div', { class: 'renamed-answer' }).innerHTML = `<p>${long}</p>`;
  ask('Q3');
  await wait(181_000);
  expect(broken()).toBe(1);
  expect(texts()).toHaveLength(1);
});
