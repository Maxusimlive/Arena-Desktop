// Extracted from the official Arena desktop asar sources (Arena 2026.1208.2),
// src/on-device/inference/frame-codec.ts - logic verbatim.
//
// The wire between the engine and the native inference helper: a 4-byte
// little-endian length header followed by one JSON message. Bounds, schemas
// and the stream state machine are the official ones.

import zod from "../../vendor/zod.mjs";

export const MAX_FRAME_BYTES = 1024 * 1024;
export const MAX_CONTENT_BYTES = 64 * 1024;
export const MAX_MESSAGES = 64;
export const MAX_TOKENS = 4096;
export const MAX_ID_BYTES = 128;
export const MAX_TEMPERATURE = 2;
export const DEFAULT_TEMPERATURE = 0.7;
const MAX_TOKEN_TEXT_BYTES = 4 * 1024;
const MAX_REPLY_BYTES = MAX_TOKENS * 64;
export const HELPER_GENERATE_DEADLINE_MS = 12e4;

const DONE_REASONS = ["stop", "length", "cancelled", "deadline"];

export const ERROR_CODES = [
  "bad_frame",
  "bad_json",
  "bad_message",
  "limit",
  "busy",
  "load_failed",
  "sandbox_failed",
  "sandbox_unavailable",
  "template_unsupported",
  "tokenize_failed",
  "context_overflow",
  "context_failed",
  "decode_failed"
];

const utf8Bytes = (s) => Buffer.byteLength(s, "utf8");

export const requestIdSchema = zod.z.string().min(1).max(MAX_ID_BYTES).regex(/^[\x21-\x7e]+$/);

const HELPER_BACKENDS = ["metal", "vulkan", "cpu"];
const backendSchema = zod.z.enum(HELPER_BACKENDS);
const messageTextSchema = zod.z.string().max(4096);

const helperMessageSchema = zod.z.discriminatedUnion("type", [
  zod.z.object({ type: zod.z.literal("ready"), backend: backendSchema }).strict(),
  zod.z.object({
    type: zod.z.literal("token"),
    id: requestIdSchema,
    text: zod.z.string().refine((text) => utf8Bytes(text) <= MAX_TOKEN_TEXT_BYTES, "A token is over 4 KiB.")
  }).strict(),
  zod.z.object({ type: zod.z.literal("done"), id: requestIdSchema, reason: zod.z.enum(DONE_REASONS) }).strict(),
  zod.z.object({
    type: zod.z.literal("error"),
    id: requestIdSchema.optional(),
    code: zod.z.enum(ERROR_CODES),
    message: messageTextSchema
  }).strict()
]);

const MESSAGE_ROLES = ["system", "user", "assistant"];

export const messagesSchema = zod.z.array(zod.z.object({ role: zod.z.enum(MESSAGE_ROLES), content: zod.z.string() }).strict()).min(1).max(MAX_MESSAGES).superRefine((messages, ctx) => {
  const total = messages.reduce((sum, m) => sum + utf8Bytes(m.content), 0);
  if (total === 0) ctx.addIssue({ code: zod.ZodIssueCode.custom, message: "Every message is empty." });
  if (total > MAX_CONTENT_BYTES)
    ctx.addIssue({ code: zod.ZodIssueCode.custom, message: "The content is over 64 KiB." });
});

export const generateParamsSchema = zod.z.object({
  messages: messagesSchema,
  maxTokens: zod.z.number().int().min(1).max(MAX_TOKENS),
  temperature: zod.z.number().min(0).max(MAX_TEMPERATURE)
}).strict();

const mainMessageSchema = zod.z.discriminatedUnion("type", [
  zod.z.object({ type: zod.z.literal("generate"), id: requestIdSchema }).merge(generateParamsSchema).strict(),
  zod.z.object({ type: zod.z.literal("cancel"), id: requestIdSchema }).strict(),
  zod.z.object({ type: zod.z.literal("shutdown") }).strict()
]);

export class ProtocolViolation extends Error {
  name = "ProtocolViolation";
}

export function encodeFrame(message) {
  const parsed = mainMessageSchema.parse(message);
  const payload = Buffer.from(JSON.stringify(parsed), "utf8");
  if (payload.length > MAX_FRAME_BYTES) throw new Error("The frame is over 1 MiB.");
  const header = Buffer.alloc(4);
  header.writeUInt32LE(payload.length, 0);
  return Buffer.concat([header, payload]);
}

const strictUtf8 = new TextDecoder("utf-8", { fatal: true, ignoreBOM: false });

function parseHelperPayload(payload) {
  let text;
  try {
    text = strictUtf8.decode(payload);
  } catch {
    throw new ProtocolViolation("The frame is not valid UTF-8.");
  }
  let json;
  try {
    json = JSON.parse(text);
  } catch {
    throw new ProtocolViolation("The frame is not JSON.");
  }
  const parsed = helperMessageSchema.safeParse(json);
  if (!parsed.success) throw new ProtocolViolation(`The frame breaks the schema: ${parsed.error.issues[0]?.message}`);
  if ("id" in parsed.data && parsed.data.id !== void 0 && utf8Bytes(parsed.data.id) > MAX_ID_BYTES) {
    throw new ProtocolViolation("The id is over 128 bytes.");
  }
  return parsed.data;
}

export class FrameDecoder {
  /** The 4-byte header being read. */
  header = Buffer.alloc(4);
  headerFill = 0;
  /** The body of the current frame, allocated once at its declared size (at most 1 MiB). */
  body = null;
  bodyFill = 0;
  broken = null;
  /** Linear in the input: every byte is copied once, into the header or into its frame's body (I-4). */
  push(chunk) {
    if (this.broken) throw this.broken;
    const out = [];
    let i = 0;
    while (i < chunk.length) {
      if (this.body === null) {
        const take = Math.min(4 - this.headerFill, chunk.length - i);
        this.header.set(chunk.subarray(i, i + take), this.headerFill);
        this.headerFill += take;
        i += take;
        if (this.headerFill < 4) break;
        const length = this.header.readUInt32LE(0);
        if (length === 0 || length > MAX_FRAME_BYTES) {
          this.broken = new ProtocolViolation(length === 0 ? "A frame has length 0." : "A frame is over 1 MiB.");
          throw this.broken;
        }
        this.body = Buffer.allocUnsafe(length);
        this.bodyFill = 0;
        continue;
      }
      const take = Math.min(this.body.length - this.bodyFill, chunk.length - i);
      this.body.set(chunk.subarray(i, i + take), this.bodyFill);
      this.bodyFill += take;
      i += take;
      if (this.bodyFill === this.body.length) {
        out.push(this.body);
        this.body = null;
        this.headerFill = 0;
      }
    }
    return out;
  }
  /** Bytes of an unfinished frame. Non-zero at the helper's exit means it died mid-frame. */
  get pending() {
    return this.body === null ? this.headerFill : 4 + this.bodyFill;
  }
}

export class HelperStream {
  decoder = new FrameDecoder();
  /** The ids in flight, each with the bytes of token text it got so far. */
  active = new Map();
  ready = false;
  /** Main calls this before it sends `generate`, so the answer to it is allowed. */
  begin(id) {
    requestIdSchema.parse(id);
    if (utf8Bytes(id) > MAX_ID_BYTES) throw new Error("The id is over 128 bytes.");
    this.active.set(id, 0);
  }
  isActive(id) {
    return this.active.has(id);
  }
  push(chunk) {
    return this.decoder.push(chunk).map((payload) => this.check(parseHelperPayload(payload)));
  }
  get pending() {
    return this.decoder.pending;
  }
  check(message) {
    if (message.type === "ready") {
      if (this.ready) throw new ProtocolViolation("A second ready frame.");
      this.ready = true;
      return message;
    }
    if (!this.ready && !(message.type === "error" && message.id === void 0)) {
      throw new ProtocolViolation(`A ${message.type} frame before ready.`);
    }
    if (message.type === "error" && message.id === void 0) return message;
    const id = message.id;
    const received = this.active.get(id);
    if (received === void 0) {
      throw new ProtocolViolation(`A ${message.type} frame for an id that is not in flight.`);
    }
    if (message.type === "token") {
      const total = received + utf8Bytes(message.text);
      if (total > MAX_REPLY_BYTES) throw new ProtocolViolation("A reply is over 256 KiB of token text.");
      this.active.set(id, total);
    }
    if (message.type === "done" || message.type === "error") this.active.delete(id);
    return message;
  }
}
