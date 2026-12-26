import { makeParser, parseJsonSafe } from './base.js';

const ANSWER_TYPES = new Set(['RESPONSE', 'TEMPLATE_RESPONSE']); // not THINK, SEARCH
const FRAGMENT_TEXT = /^response\/fragments\/(-?\d+)\/content$/;

function addFragments(state, fragments) {
  let text = '';
  for (const fragment of Array.isArray(fragments) ? fragments : [fragments]) {
    const isAnswer = ANSWER_TYPES.has(fragment?.type);
    state.fragments.push(isAnswer);
    if (isAnswer && typeof fragment.content === 'string') text += fragment.content;
  }
  return text;
}

/** One operation on the message the server keeps building. */
function applyPatch(state, path, op, value) {
  if (op === 'BATCH' && Array.isArray(value)) {
    let last = 'SET';
    return value.map((item) => {
      last = item?.o ?? last;
      return applyPatch(state, [path, item?.p].filter(Boolean).join('/'), last, item?.v);
    }).join('');
  }
  if (value?.response) return addFragments(state, value.response.fragments ?? []);
  if (path === 'response/fragments' && op === 'APPEND') return addFragments(state, value);

  const index = path.match(FRAGMENT_TEXT)?.[1];
  if (index === undefined || op !== 'APPEND' || typeof value !== 'string') return '';
  return state.fragments.at(Number(index)) ? value : '';
}

export default makeParser('deepseek', '2.0.0', {
  allowlist: { hostnames: ['chat.deepseek.com'], methods: ['POST'] },
  // "continue" and "resume_stream" bring only the tail of an answer: the page has all of it
  matchRequest(meta) {
    return /\/api\/v0\/chat\/(completion|regenerate|edit_message)(\?|$)/.test(meta.url);
  },
  extractUserInput(requestText) {
    const prompt = parseJsonSafe(requestText).value?.prompt;
    return typeof prompt === 'string' ? prompt : null;
  },
  createState: () => ({ path: '', op: 'SET', fragments: [] }),
  parseDelta(data, state = this.createState()) {
    const parsed = parseJsonSafe(data);
    if (!parsed.ok) return { control: { type: 'MALFORMED_CHUNK' } };
    const ev = parsed.value;
    if (!ev || typeof ev !== 'object' || !('v' in ev)) return { control: { type: 'MISSING_FIELD' } };
    // An omitted path or operation repeats the previous one
    state.path = ev.p ?? state.path;
    state.op = ev.o ?? state.op;
    return { textDelta: applyPatch(state, String(state.path), state.op, ev.v) };
  },
});
