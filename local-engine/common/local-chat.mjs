// Extracted from the official Arena desktop asar sources (Arena 2026.1208.2),
// packages/common/dist/on-device/local-chat.js - logic verbatim.

import zod from "../vendor/zod.mjs";

export const LOCAL_CHAT_MAX_TEXT_LENGTH = 32e3;
export const LOCAL_CHAT_MAX_MESSAGES = 200;
export const LOCAL_CHAT_MAX_REQUEST_CHARS = 64e3;
export const LOCAL_CHAT_MAX_SAVED_CHARS = 25e4;
export const LOCAL_CHAT_MAX_SAVED = 500;
export const LOCAL_CHAT_MAX_USERS = 20;
export const LOCAL_CHAT_MAX_TITLE_LENGTH = 200;

const localChatMessageSchema = zod.z.object({
  role: zod.z.enum(["user", "assistant"]),
  text: zod.z.string().max(LOCAL_CHAT_MAX_TEXT_LENGTH)
});

const totalChars = (messages) => messages.reduce((sum, message) => sum + message.text.length, 0);

export const localChatRequestSchema = zod.z.object({
  /** The page picks it, so a chunk and a stop name the turn they belong to. */
  requestId: zod.z.string().min(1).max(100),
  modelId: zod.z.string().uuid(),
  /** The newest part of the transcript, oldest first. The last message is the user prompt of this turn. */
  messages: zod.z.array(localChatMessageSchema).min(1).max(LOCAL_CHAT_MAX_MESSAGES).refine((messages) => messages.at(-1)?.role === "user", "The last message must be a user message.").refine((messages) => totalChars(messages) <= LOCAL_CHAT_MAX_REQUEST_CHARS, "The request is too long.")
});

export const LOCAL_CHAT_ERROR_CODES = [
  "not-installed",
  "busy",
  "memory",
  "engine-unavailable",
  "crashed",
  "too-long",
  "failed"
];

export function localChatRequestMessages(transcript) {
  const kept = [];
  let chars = 0;
  for (let index = transcript.length - 1; index >= 0 && kept.length < LOCAL_CHAT_MAX_MESSAGES; index--) {
    const message = transcript[index];
    if (!message)
      continue;
    if (kept.length > 0 && chars + message.text.length > LOCAL_CHAT_MAX_REQUEST_CHARS)
      break;
    kept.unshift(message);
    chars += message.text.length;
  }
  while (kept.length > 1 && kept[0]?.role === "assistant")
    kept.shift();
  return kept;
}

export function localChatHasRoomFor(transcript, promptLength) {
  return transcript.length + 2 <= LOCAL_CHAT_MAX_MESSAGES && totalChars(transcript) + promptLength + LOCAL_CHAT_MAX_TEXT_LENGTH <= LOCAL_CHAT_MAX_SAVED_CHARS;
}

export const localChatRecordSchema = zod.z.object({
  id: zod.z.string().uuid(),
  modelId: zod.z.string().uuid(),
  /** The name of the model when the chat was saved, so the chat still reads after the model leaves the computer. */
  modelName: zod.z.string().max(LOCAL_CHAT_MAX_TITLE_LENGTH).optional(),
  title: zod.z.string().max(LOCAL_CHAT_MAX_TITLE_LENGTH),
  /** Epoch milliseconds of the last save. */
  updatedAt: zod.z.number().int().nonnegative(),
  /**
   * The count of saves of this chat. In a save, it is the revision that the page last read or saved: the shell
   * writes the chat only when that revision is still the saved one, and then it stores the next revision
   * (`LocalChatSaveResult`). A record from before this field reads as 0.
   */
  revision: zod.z.number().int().nonnegative().default(0),
  messages: zod.z.array(localChatMessageSchema).max(LOCAL_CHAT_MAX_MESSAGES).refine((messages) => totalChars(messages) <= LOCAL_CHAT_MAX_SAVED_CHARS, "The chat is too long to save.")
});

export function localChatTitleOf(messages) {
  const first = messages.find((message) => message.role === "user")?.text ?? "";
  return first.replace(/\s+/g, " ").trim().slice(0, LOCAL_CHAT_MAX_TITLE_LENGTH);
}
