export function parseJsonSafe(text) {
  try {
    return { ok: true, value: JSON.parse(text) };
  } catch {
    return { ok: false, value: null };
  }
}

/**
 * @param {Object} config
 * @param {() => Object} [config.createState] memory of one response, passed to parseDelta
 * @param {'sse'|'ndjson'} [config.lineFormat] ndjson = every line is an event
 */
export function makeParser(name, version, config) {
  return {
    name,
    version,
    allowlist: config.allowlist ?? null,
    lineFormat: config.lineFormat ?? 'sse',
    matchRequest: config.matchRequest,
    extractUserInput: config.extractUserInput,
    createState: config.createState ?? (() => ({})),
    parseDelta: config.parseDelta,
  };
}

/** Returns true if the request meta passes the parser's allowlist constraints. */
export function isAllowed(parser, meta) {
  const al = parser?.allowlist;
  if (!al) return parser?.matchRequest?.(meta) ?? false;
  const urlObj = (() => { try { return new URL(meta.url); } catch { return null; } })();
  if (!urlObj) return false;
  if (al.hostnames && !al.hostnames.includes(urlObj.hostname)) return false;
  if (al.methods && !al.methods.includes(meta.method)) return false;
  return true;
}
