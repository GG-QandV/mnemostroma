import { describe, it, expect } from 'vitest';
import claude from '../../src/content/providers/claude.js';
import chatgpt from '../../src/content/providers/chatgpt.js';
import perplexity from '../../src/content/providers/perplexity.js';
import grok from '../../src/content/providers/grok.js';
import deepseek from '../../src/content/providers/deepseek.js';

function basicParserContract(parser) {
  expect(typeof parser.name).toBe('string');
  expect(typeof parser.version).toBe('string');
  expect(typeof parser.matchRequest).toBe('function');
  expect(typeof parser.extractUserInput).toBe('function');
  expect(typeof parser.parseDelta).toBe('function');
  expect(typeof parser.createState()).toBe('object');
}

describe('provider parser contract', () => {
  it('claude parser contract', () => basicParserContract(claude));
  it('chatgpt parser contract', () => basicParserContract(chatgpt));
  it('perplexity parser contract', () => basicParserContract(perplexity));
  it('grok parser contract', () => basicParserContract(grok));
  it('deepseek parser contract', () => basicParserContract(deepseek));
});

describe('claude parser behavior', () => {
  it('matches anthropic messages endpoint', () => {
    expect(claude.matchRequest({ url: 'https://api.anthropic.com/v1/messages', method: 'POST' })).toBe(true);
  });

  it('extracts user input from messages[]', () => {
    const req = JSON.stringify({ messages: [{ role: 'user', content: 'hello' }] });
    expect(claude.extractUserInput(req)).toBe('hello');
  });

  it('parses text delta and done event', () => {
    const d = claude.parseDelta(JSON.stringify({ type: 'content_block_delta', delta: { type: 'text_delta', text: 'abc' } }));
    expect(d.textDelta).toBe('abc');
    const done = claude.parseDelta(JSON.stringify({ type: 'message_stop' }));
    expect(done.done).toBe(true);
  });

  it('handles malformed chunk', () => {
    const r = claude.parseDelta('not-json');
    expect(r.control?.type).toBe('MALFORMED_CHUNK');
  });
});

describe('chatgpt parser behavior', () => {
  it('chatgpt parses [DONE]', () => {
    expect(chatgpt.parseDelta('[DONE]').done).toBe(true);
  });
});

// ─── Perplexity — full 7-test suite ─────────────────────────────────────────

describe('perplexity parser — 7 required cases', () => {
  // 1. streaming happy path
  it('streaming happy path', () => {
    const r = perplexity.parseDelta(JSON.stringify({ choices: [{ delta: { content: 'px' } }] }));
    expect(r.textDelta).toBe('px');
  });


  // 3. abort flow: [DONE] terminates
  it('abort flow — [DONE] returns done', () => {
    expect(perplexity.parseDelta('[DONE]').done).toBe(true);
  });

  // 4. schema drift
  it('schema drift returns SCHEMA_DRIFT', () => {
    const r = perplexity.parseDelta(JSON.stringify({ choices: [{ delta: { other: 1 } }] }));
    expect(r.control?.type).toBe('SCHEMA_DRIFT');
  });

  // 5. malformed chunk resilience
  it('malformed chunk returns MALFORMED_CHUNK', () => {
    expect(perplexity.parseDelta('not-json').control?.type).toBe('MALFORMED_CHUNK');
    expect(perplexity.parseDelta('').control?.type).toBe('MALFORMED_CHUNK');
  });



  // 8. extractUserInput from query parameter (Perplexity specific)
  it('extracts user input from query parameter', () => {
    const req = JSON.stringify({ query: 'hello perplexity' });
    expect(perplexity.extractUserInput(req)).toBe('hello perplexity');
  });

  // 9. non-stream parseDelta supports choices[0].message.content
  it('parseDelta supports choices[0].message.content for non-stream responses', () => {
    const r = perplexity.parseDelta(JSON.stringify({ choices: [{ message: { content: 'full response' } }] }));
    expect(r.textDelta).toBe('full response');
  });

  // 10. parseDelta supports proprietary answer field
  it('parseDelta supports proprietary answer field', () => {
    const r = perplexity.parseDelta(JSON.stringify({ answer: 'direct answer text' }));
    expect(r.textDelta).toBe('direct answer text');
  });

  // 11. ACK response interception — request_id-only JSON must not be stored as text
  it('parseDelta returns ACK control for acknowledgement-only responses', () => {
    const ackPayload = JSON.stringify({ request_id: 'e4ce8144-bd76-49e2-8f11-abc' });
    const r = perplexity.parseDelta(ackPayload);
    expect(r.control?.type).toBe('ACK');
    expect(r.textDelta).toBeUndefined();
  });

  // 12. ACK with extra metadata fields still returns ACK (not a text response)
  it('parseDelta returns ACK for request_id responses with metadata but no text', () => {
    const ackPayload = JSON.stringify({ request_id: '03440bc1', status: 'queued', timestamp: 1234 });
    const r = perplexity.parseDelta(ackPayload);
    expect(r.control?.type).toBe('ACK');
    expect(r.textDelta).toBeUndefined();
  });
});
