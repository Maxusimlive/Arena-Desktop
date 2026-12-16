// Extracted from the official Arena desktop asar sources (Arena 2026.1208.2),
// src/on-device/inference/ipc.ts - logic verbatim.
//
// In the official shell these handlers sit on Electron IPC events from the
// app's page. The Node service (service.mjs) reuses the same validation and
// page-facing error mapping; only the transport differs.

import zod from "../../vendor/zod.mjs";
import { messagesSchema, MAX_TOKENS, MAX_TEMPERATURE, DEFAULT_TEMPERATURE } from "./frame-codec.mjs";
import { InferenceError } from "./inference-service.mjs";

const pageRequestIdSchema = zod.z.string().regex(/^[A-Za-z0-9_-]{1,64}$/);

const generateIpcRequestSchema = zod.z.object({
  requestId: pageRequestIdSchema,
  modelId: zod.z.string().regex(/^[A-Za-z0-9._:-]{1,128}$/),
  // The same limits as the helper: 1–64 messages, total content at most 64 KiB (X-7). No template here.
  messages: messagesSchema,
  maxTokens: zod.z.number().int().min(1).max(MAX_TOKENS),
  temperature: zod.z.number().min(0).max(MAX_TEMPERATURE).default(DEFAULT_TEMPERATURE)
}).strict();

const PAGE_ERROR_MESSAGES = {
  busy: "The local model is busy. Try again in a moment.",
  quarantined: "This local model stopped working repeatedly and is turned off until the app restarts.",
  unknown_model: "That local model isn't installed.",
  unavailable: "Local models aren't available on this computer right now.",
  crashed: "The local model stopped unexpectedly.",
  deadline: "The local model took too long to answer.",
  limit: "The request is over the local model's limits.",
  context_overflow: "The conversation is too long for this model.",
  template_unsupported: "This model can't run conversations.",
  failed: "The local model couldn't answer."
};

export function pageErrorCodeOf(err) {
  if (!(err instanceof InferenceError)) return "failed";
  switch (err.code) {
    case "busy":
    case "quarantined":
    case "unknown_model":
    case "crashed":
    case "deadline":
    case "limit":
    case "context_overflow":
    case "template_unsupported":
      return err.code;
    case "start_failed":
    case "sandbox_failed":
    case "sandbox_unavailable":
    case "load_failed":
    case "shutting_down":
      return "unavailable";
    // Each code is named, so a new code fails the type check until it gets a page code.
    case "bad_frame":
    case "bad_json":
    case "bad_message":
    case "tokenize_failed":
    case "context_failed":
    case "decode_failed":
      return "failed";
  }
}

export const SENDER_REFUSED = "Local inference answers the app's own page only.";

export function inferenceIpcHandlers({
  service,
  isAllowedSender,
  tokenChannel,
  log = (line) => console.warn(`[inference] ${line}`)
}) {
  const scoped = (event, pageId) => `${event.senderId}.${pageId}`;
  return {
    async generate(event, raw) {
      if (!isAllowedSender(event)) throw new Error(SENDER_REFUSED);
      const parsed = generateIpcRequestSchema.safeParse(raw);
      if (!parsed.success) throw new Error("The generate request is outside the limits.");
      const { requestId, modelId, messages, maxTokens, temperature } = parsed.data;
      const scopedId = scoped(event, requestId);
      const stopListening = event.onGone(() => service.cancel(scopedId));
      let refused = false;
      const { done } = service.generate({
        requestId: scopedId,
        modelId,
        messages,
        maxTokens,
        temperature,
        onToken: (text) => {
          if (refused) return;
          if (!isAllowedSender(event)) {
            refused = true;
            service.cancel(scopedId);
            return;
          }
          event.reply(tokenChannel, { requestId, text });
        }
      });
      return done.catch((err) => {
        const code = pageErrorCodeOf(err);
        log(`generate ${requestId} on ${modelId} failed: ${err instanceof Error ? err.message : String(err)}`);
        throw new Error(`${code}: ${PAGE_ERROR_MESSAGES[code]}`);
      }).finally(stopListening);
    },
    cancel(event, raw) {
      if (!isAllowedSender(event)) throw new Error(SENDER_REFUSED);
      const parsed = pageRequestIdSchema.safeParse(raw);
      if (!parsed.success) throw new Error("The cancel request is outside the limits.");
      service.cancel(scoped(event, parsed.data));
    }
  };
}
