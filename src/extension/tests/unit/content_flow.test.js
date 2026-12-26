/**
 * @vitest-environment jsdom
 * @vitest-environment-options {"url": "https://claude.ai/chat/abc"}
 */
import { describe, it, expect, vi, beforeAll, afterAll } from 'vitest';

const collected = [];
let acknowledge = true;
const pendingAcks = [];

function reply(msg, res) {
  window.dispatchEvent(new MessageEvent('message', {
    source: window, origin: window.location.origin,
    data: { __mnemo_reply: true, id: msg.id, res },
  }));
}

async function streamResponse(el, text) {
  const stop = document.createElement('button');
  stop.setAttribute('aria-label', 'Stop Response');
  document.body.appendChild(stop);
  await vi.advanceTimersByTimeAsync(1);
  for (let part = 1; part <= 4; part++) {
    el.textContent = text.slice(0, Math.ceil(text.length * part / 4));
    await vi.advanceTimersByTimeAsync(500);
  }
  stop.remove();
  await vi.advanceTimersByTimeAsync(11_000);
}

describe('content script on claude.ai', () => {
  const user = () => document.querySelectorAll('[data-testid="user-message"]');
  let response;

  // Detach the observed body so the observer cannot fire during environment teardown
  afterAll(() => document.body.replaceWith(document.createElement('body')));

  beforeAll(async () => {
    vi.stubGlobal('chrome', {}); // Chrome pages have window.chrome; selectors.js reads it
    vi.useFakeTimers();
    document.body.innerHTML = `
      <div data-testid="user-message">old question</div>
      <div data-testid="user-message">my question</div>
      <div class="font-claude-response"></div>
      <button aria-label="Retry">retry</button>`;
    response = document.querySelector('.font-claude-response');
    vi.spyOn(window, 'postMessage').mockImplementation((msg) => {
      if (!msg?.__mnemo) return;
      if (msg.type === 'FETCH_SELECTORS') setTimeout(() => reply(msg, { ok: false }), 0);
      if (msg.type === 'COLLECT') {
        collected.push(msg);
        if (acknowledge) setTimeout(() => reply(msg, { ok: true }), 0);
        else pendingAcks.push(msg);
      }
    });
    const info = vi.spyOn(console, 'info');
    await import('../../src/content/index.js');
    // The adapter import is real I/O, so wait for init rather than for fake time
    await vi.waitFor(() => expect(info.mock.calls.join()).toContain('init complete'));
  });

  it('sends prompt and answer, and marks the element only after the ACK', async () => {
    acknowledge = false;
    await streamResponse(response, 'the answer');
    expect(user()).toHaveLength(2);
    expect(collected).toHaveLength(1);
    expect(collected[0].id).toBeTruthy();
    expect(collected[0].payload.text).toBe('[user]\nmy question\n[assistant]\nthe answer');
    expect(collected[0].payload.capture_meta).toEqual({ provider: 'claude' });
    expect(response.dataset.mnemoCaptured).toBeUndefined();
    reply(pendingAcks.pop(), { ok: true });
    await vi.advanceTimersByTimeAsync(1);
    expect(response.dataset.mnemoCaptured).toBeTruthy();
    acknowledge = true;
  });

  it('captures a regenerated answer once', async () => {
    collected.length = 0;
    document.querySelector('[aria-label="Retry"]').click();
    await streamResponse(response, 'a better answer');
    await vi.advanceTimersByTimeAsync(5_000);
    expect(collected).toHaveLength(1);
    expect(collected[0].payload.isRegenerate).toBe(true);
    expect(collected[0].payload.text).toContain('a better answer');
  });

  it('keeps capturing after the session idle timeout', async () => {
    collected.length = 0;
    await vi.advanceTimersByTimeAsync(31 * 60_000);
    await streamResponse(response, 'after a break');
    expect(collected).toHaveLength(1);
    expect(collected[0].payload.session_id).toMatch(/^browser-claude-abc-/);
  });
});
