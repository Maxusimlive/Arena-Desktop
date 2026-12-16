// Extracted from the official Arena desktop asar sources (Arena 2026.1208.2),
// packages/common/dist/on-device/model-revocation.js - logic verbatim.

import zod from "../vendor/zod.mjs";
import { sha256HexSchema } from "./on-device-types.mjs";
import { modelSignatureSchema, modelSigningKeyIdSchema, canonicalJson } from "./model-signature.mjs";

export const REVOCATION_SIGNATURE_DOMAIN = "arena-revocation-v1\0";
export const REVOCATION_ENVIRONMENTS = ["local", "staging", "production"];

const revokedArtifactSchema = zod.z.object({ modelId: zod.z.string().uuid(), sha256: sha256HexSchema });

export const revocationDocumentSchema = zod.z.object({
  environment: zod.z.enum(REVOCATION_ENVIRONMENTS),
  version: zod.z.number().int().positive().safe(),
  issuedAt: zod.z.string().datetime(),
  artifacts: zod.z.array(revokedArtifactSchema),
  keyIds: zod.z.array(modelSigningKeyIdSchema)
});

const signedRevocationDocumentSchema = zod.z.object({
  document: revocationDocumentSchema,
  keyId: modelSigningKeyIdSchema,
  signature: modelSignatureSchema
});

export function parseSignedRevocationDocument(value) {
  const parsed = signedRevocationDocumentSchema.safeParse(value);
  return parsed.success ? parsed.data : null;
}

export function revocationSignaturePayload(document) {
  const { environment, version, issuedAt, artifacts, keyIds } = document;
  return new TextEncoder().encode(REVOCATION_SIGNATURE_DOMAIN + canonicalJson({
    environment,
    version,
    issuedAt,
    artifacts: artifacts.map(({ modelId, sha256 }) => ({ modelId, sha256 })),
    keyIds
  }));
}
