import { makeParser, parseJsonSafe } from './base.js';

export default makeParser('grok', '2.0.0', {
  allowlist: { hostnames: ['grok.com'], methods: ['POST'] },
  lineFormat: 'ndjson',
  matchRequest(meta) {
    return /\/rest\/app-chat\/conversations\/(new|[\w-]+\/responses)(\?|$)/.test(meta.url);
  },
  extractUserInput(requestText) {
    const message = parseJsonSafe(requestText).value?.message;
    return typeof message === 'string' ? message : null;
  },
  createState: () => ({ hasText: false }),
  parseDelta(data, state = this.createState()) {
    const parsed = parseJsonSafe(data);
    if (!parsed.ok) return { control: { type: 'MALFORMED_CHUNK' } };
    const result = parsed.value?.result;
    // A new conversation wraps each part in "response", a reply in an old one does not
    const part = result?.response ?? result;
    if (!part || typeof part !== 'object') return { control: { type: 'MISSING_FIELD' } };

    if (part.modelResponse) { // the whole answer, sent last
      const text = state.hasText ? '' : part.modelResponse.message;
      return { textDelta: typeof text === 'string' ? text : '', done: true };
    }
    const isAnswer = !part.isThinking && (part.messageTag ?? 'final') === 'final';
    if (!isAnswer || typeof part.token !== 'string') return { textDelta: '' };
    state.hasText ||= part.token !== '';
    return { textDelta: part.token };
  },
});
