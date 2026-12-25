/** @file compat.js — Cross-browser API polyfill for Chrome and Firefox */

/**
 * Полифилл для кросс-браузерного API.
 * Единственный файл в проекте где упоминается browser или chrome.
 * Везде остальном используется только импортированный api.
 */
// In the page itself Firefox defines neither name; a bare `chrome` would throw there.
const api = typeof browser !== 'undefined' ? browser : globalThis.chrome;
export default api;
