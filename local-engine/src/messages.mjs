// Extracted from the official Arena desktop asar sources (Arena 2026.1208.2),
// src/messages.ts - logic verbatim. Only the formatter the engine's download
// question needs; the full i18n catalog of the shell is not part of the engine.

export function formatMessage(message, args) {
  return message.replace(/\{(\w+)\}/g, (placeholder, name) => args[name] ?? placeholder);
}
