import { makeParser, parseJsonSafe } from './base.js';

const TEXT_PATH = '/message/content/parts/0';
// Reasoning and tool talk share the stream with the answer
const HIDDEN_CHANNELS = new Set(['analysis', 'commentary']);

function isAnswer(message) {
  return message?.author?.role === 'assistant'
    && message.content?.content_type === 'text'
    && !HIDDEN_CHANNELS.has(message.channel)
    && (message.recipient ?? 'all') === 'all';
}

/** One operation of the "v1" delta encoding: path, operation, value. */
function applyDelta(state, path, op, value) {
  if (op === 'patch' && Array.isArray(value)) {
    return value.map(d => applyDelta(state, `${path}${d?.p ?? ''}`, d?.o, d?.v)).join('');
  }
  if (value?.message) {
    state.isAnswer = isAnswer(value.message);
    const text = value.message.content?.parts?.[0];
    return state.isAnswer && typeof text === 'string' ? text : '';
  }
  return state.isAnswer && path === TEXT_PATH && op === 'append' && typeof value === 'string' ? value : '';
}

export default makeParser('chatgpt', '2.0.0', {
  allowlist: {
    hostnames: ['chatgpt.com', 'chat.openai.com'],
    methods: ['POST'],
  },
  matchRequest(meta) {
    return /\/backend-(api|anon)\/(f\/)?conversation(\?|$)/.test(meta.url);
  },
  extractUserInput(requestText) {
    const parsed = parseJsonSafe(requestText);
    const msgs = parsed.value?.messages;
    if (!Array.isArray(msgs)) return null;
    const user = [...msgs].reverse().find((m) => m?.author?.role === 'user');
    const parts = user?.content?.parts;
    if (!Array.isArray(parts)) return null;
    return parts.filter((p) => typeof p === 'string').join('\n') || null; // images are objects
  },
  createState: () => ({ path: '', op: 'add', isAnswer: false }),
  parseDelta(data, state = this.createState()) {
    if (data === '[DONE]') return { done: true };
    const parsed = parseJsonSafe(data);
    if (!parsed.ok) return { control: { type: 'MALFORMED_CHUNK' } };
    const ev = parsed.value;
    if (ev?.type === 'message_stream_complete') return { done: true };
    if (!ev || typeof ev !== 'object' || !('v' in ev)) return { control: { type: 'MISSING_FIELD' } };
    // An omitted path or operation repeats the previous one
    state.path = ev.p ?? state.path;
    state.op = ev.o ?? state.op;
    return { textDelta: applyDelta(state, state.path, state.op, ev.v) };
  },
});
