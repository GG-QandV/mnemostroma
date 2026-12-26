import { makeParser, parseJsonSafe } from './base.js';

export default makeParser('perplexity', '1.0.0', {
  allowlist: {
    hostnames: ['www.perplexity.ai', 'perplexity.ai'],
    methods: ['POST', 'GET'],
  },
  matchRequest(meta) {
    return meta.method === 'POST' && (meta.url.includes('/api') || meta.url.includes('/chat/completions'));
  },
  extractUserInput(requestText) {
    const parsed = parseJsonSafe(requestText);
    if (!parsed.ok) return null;
    
    // Поддержка формата Perplexity с полем query
    if (typeof parsed.value?.query === 'string') {
      return parsed.value.query;
    }
    
    // Стандартный fallback-формат с messages
    const msgs = parsed.value?.messages;
    if (Array.isArray(msgs)) {
      const user = [...msgs].reverse().find((m) => m?.role === 'user');
      return typeof user?.content === 'string' ? user.content : null;
    }
    return null;
  },
  parseDelta(dataLine) {
    if (dataLine === '[DONE]') return { done: true };
    const parsed = parseJsonSafe(dataLine);
    if (!parsed.ok) return { control: { type: 'MALFORMED_CHUNK' } };
    const ev = parsed.value;

    // Явный перехват: acknowledgement-ответы Perplexity содержат только request_id
    // без choices/answer — это служебные пакеты, не несущие текста.
    if (ev?.request_id && !ev?.choices && !ev?.answer) {
      return { control: { type: 'ACK' } };
    }

    // Извлекаем текст из разных возможных структур запросов/ответов
    const text = ev?.choices?.[0]?.delta?.content ??
                 ev?.choices?.[0]?.message?.content ??
                 ev?.choices?.[0]?.text ??
                 ev?.answer ??
                 '';

    if (text) return { textDelta: text };
    return { control: { type: ev?.choices || ev?.answer ? 'SCHEMA_DRIFT' : 'MISSING_FIELD' } };
  },
});
