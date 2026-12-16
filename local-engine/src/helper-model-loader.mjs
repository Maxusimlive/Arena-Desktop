// Extracted from the official Arena desktop asar sources (Arena 2026.1208.2),
// src/on-device/helper-model-loader.ts - logic verbatim.

import { MAX_MESSAGES, MAX_CONTENT_BYTES, DEFAULT_TEMPERATURE } from "./inference/frame-codec.mjs";
import { InferenceError } from "./inference/inference-service.mjs";
import { LocalEngineError } from "./local-chat-engine.mjs";
import { LOCAL_CHAT_MAX_TEXT_LENGTH } from "../common/local-chat.mjs";

const MAX_REPLY_TOKENS = 2048;
const LOCAL_CHAT_TEMPERATURE = DEFAULT_TEMPERATURE;
const MAX_HISTORY_MESSAGES = MAX_MESSAGES - 2;

const utf8Bytes = (text) => Buffer.byteLength(text, "utf8");

function helperMessagesOf({ system, history, prompt }, maxHistory) {
  let room = MAX_CONTENT_BYTES - utf8Bytes(system) - utf8Bytes(prompt);
  if (room < 0) return null;
  const kept = [];
  const most = Math.min(maxHistory, MAX_HISTORY_MESSAGES);
  for (let index = history.length - 1; index >= 0 && kept.length < most; index--) {
    const message = history[index];
    if (!message) continue;
    const bytes = utf8Bytes(message.text);
    if (bytes > room) break;
    kept.unshift(message);
    room -= bytes;
  }
  while (kept[0]?.role === "assistant") kept.shift();
  return [
    { role: "system", content: system },
    ...kept.map(({ role, text }) => ({ role, content: text })),
    { role: "user", content: prompt }
  ];
}

export function localChatErrorCodeOf(error) {
  if (error instanceof LocalEngineError) return error.code;
  if (!(error instanceof InferenceError)) return "failed";
  switch (error.code) {
    case "unknown_model":
      return "not-installed";
    case "busy":
      return "busy";
    // A model in quarantine crashed three times in ten minutes. Local chat has no code of its own for that state.
    case "crashed":
    case "quarantined":
      return "crashed";
    // No helper that said `ready`: no binary, no sandbox, a model that did not load, or no answer in time.
    case "start_failed":
    case "sandbox_failed":
    case "sandbox_unavailable":
    case "load_failed":
      return "engine-unavailable";
    case "context_overflow":
    case "limit":
      return "too-long";
    // llama.cpp made no context for the turn. The helper names too little memory as the cause (PROTOCOL.md).
    case "context_failed":
      return "memory";
    case "deadline":
    case "template_unsupported":
    case "shutting_down":
    case "bad_frame":
    case "bad_json":
    case "bad_message":
    case "tokenize_failed":
    case "decode_failed":
      return "failed";
  }
}

function isQuit(error) {
  return error instanceof InferenceError && error.code === "shutting_down";
}

export function createHelperModelLoader({ service, loadRecords, available, now = Date.now }) {
  return async function load(modelId, callbacks) {
    if (!available) throw new LocalEngineError("engine-unavailable");
    let alive = true;
    let verified = false;
    let backend;
    try {
      await loadRecords();
      await service.start(modelId, {
        onVerified: () => {
          verified = true;
          callbacks.onVerified();
        },
        onGone: (info) => {
          alive = false;
          callbacks.onExit(info);
        },
        onReady: (value) => {
          backend = value;
        }
      });
    } catch (error) {
      const code = localChatErrorCodeOf(error);
      throw new LocalEngineError(code === "engine-unavailable" && !verified ? "failed" : code, {
        cause: error,
        counted: !isQuit(error)
      });
    }
    const generate = async (messages, input) => {
      let tokens = 0;
      let chars = 0;
      let firstTokenAt = null;
      let full = false;
      const { requestId, done } = service.generate({
        modelId,
        messages,
        maxTokens: MAX_REPLY_TOKENS,
        temperature: LOCAL_CHAT_TEMPERATURE,
        onToken: (text) => {
          if (full) return;
          firstTokenAt ??= now();
          tokens += 1;
          const room = LOCAL_CHAT_MAX_TEXT_LENGTH - chars;
          const piece = text.length > room ? text.slice(0, room) : text;
          chars += piece.length;
          if (piece) input.onText(piece);
          if (chars >= LOCAL_CHAT_MAX_TEXT_LENGTH) {
            full = true;
            service.cancel(requestId);
          }
        }
      });
      const stop = () => service.cancel(requestId);
      input.signal.addEventListener("abort", stop, { once: true });
      if (input.signal.aborted) stop();
      try {
        const { reason } = await done;
        if (reason === "deadline" && chars === 0) {
          throw new InferenceError("deadline", "The local model took too long.");
        }
        return {
          stopped: reason === "cancelled" && !full,
          tokens,
          durationMs: firstTokenAt === null ? 0 : now() - firstTokenAt,
          ...backend !== void 0 && { backend }
        };
      } finally {
        input.signal.removeEventListener("abort", stop);
      }
    };
    return {
      isAlive: () => alive,
      reply: async (input) => {
        let maxHistory = input.history.length;
        for (; ; ) {
          if (input.signal.aborted) return { stopped: true, tokens: 0, durationMs: 0 };
          if (!alive) throw new LocalEngineError("crashed");
          const messages = helperMessagesOf(input, maxHistory);
          if (!messages) throw new LocalEngineError("too-long");
          try {
            return await generate(messages, input);
          } catch (error) {
            const history = messages.length - 2;
            const overflow = error instanceof InferenceError && error.code === "context_overflow";
            if (overflow && history > 0) {
              maxHistory = Math.floor(history / 2);
              continue;
            }
            throw new LocalEngineError(localChatErrorCodeOf(error), {
              cause: error instanceof InferenceError ? error.code : error,
              counted: !isQuit(error)
            });
          }
        }
      },
      dispose: () => service.release(modelId)
    };
  };
}
