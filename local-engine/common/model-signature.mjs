// Extracted from the official Arena desktop asar sources (Arena 2026.1208.2),
// packages/common/dist/on-device/model-signature.js - logic verbatim.

import zod from "../vendor/zod.mjs";

export const MODEL_SIGNATURE_DOMAIN = "arena-model-v1\0";

export function modelInferenceConfigJson(config) {
  const { temperature, topP, topK } = config.sampling;
  return canonicalJson({ contextTokens: config.contextTokens, sampling: { temperature, topP, topK } });
}

export const modelVersionSchema = zod.z.number().int().positive();
export const configHashSchema = zod.z.string().regex(/^[0-9a-f]{64}$/, "a lowercase hex SHA-256");
export const modelSignatureSchema = zod.z.string().regex(/^[A-Za-z0-9+/]{86}==$/, "a base64 Ed25519 signature");
export const modelSigningKeyIdSchema = zod.z.string().regex(/^[a-z0-9][a-z0-9._-]{0,63}$/, "a model signing key id");

export function canonicalJson(value) {
  if (value === null || typeof value === "boolean" || typeof value === "string")
    return JSON.stringify(value);
  if (typeof value === "number") {
    if (!Number.isFinite(value))
      throw new Error("canonicalJson: a number that is not finite");
    return JSON.stringify(value);
  }
  if (Array.isArray(value))
    return `[${value.map(canonicalJson).join(",")}]`;
  if (typeof value === "object" && Object.getPrototypeOf(value) === Object.prototype) {
    const entries = Object.entries(value).filter(([, item]) => item !== void 0).sort(([a], [b]) => a < b ? -1 : a > b ? 1 : 0);
    return `{${entries.map(([key, item]) => `${JSON.stringify(key)}:${canonicalJson(item)}`).join(",")}}`;
  }
  throw new Error("canonicalJson: a value of another type");
}

export function modelSignaturePayload(entry) {
  const { modelId, kind, sha256, size, runtime, version, configHash } = entry;
  return new TextEncoder().encode(MODEL_SIGNATURE_DOMAIN + canonicalJson({ modelId, kind, sha256, size, runtime, version, configHash }));
}
