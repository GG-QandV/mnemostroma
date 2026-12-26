/** @file session.js — Session and exchange ID generation logic */

import { HOSTNAME_SHORT } from './constants.js';

export function shortHostname(hostname) {
  return HOSTNAME_SHORT[hostname] || hostname;
}

export function generateSessionId(hostname, chatId) {
  const shortName  = shortHostname(hostname);
  const unixSeconds = Math.floor(Date.now() / 1000);
  return `browser-${shortName}-${chatId}-${unixSeconds}`;
}

export function generateExchangeId(sessionId, counter) {
  return `${sessionId}-${counter}`;
}

export function generateRegenerateId(sessionId, counter, n) {
  return `${sessionId}-${counter}-r${n}`;
}
