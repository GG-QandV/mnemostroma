/** @file payload.js — Text format of one exchange sent to /observe */

// The "[user]\n" / "[assistant]\n" markers separate the two sides of the exchange.
export function formatExchange(userText, llmText) {
  const user = (userText ?? '').trim();
  const answer = `[assistant]\n${llmText ?? ''}`;
  return user ? `[user]\n${user}\n${answer}` : answer;
}
