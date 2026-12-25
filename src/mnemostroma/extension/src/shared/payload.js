/** @file payload.js — Text format of one exchange sent to /observe */

// Same "[assistant]\n" marker the MITM proxy capture uses (integration/mnemo_mitm_proxy.py).
export function formatExchange(userText, llmText) {
  const user = (userText ?? '').trim();
  const answer = `[assistant]\n${llmText ?? ''}`;
  return user ? `[user]\n${user}\n${answer}` : answer;
}
