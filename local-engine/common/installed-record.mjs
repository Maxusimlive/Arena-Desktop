// Extracted from the official Arena desktop asar sources (Arena 2026.1208.2),
// packages/common/dist/on-device/installed-record.js - logic verbatim.

import zod from "../vendor/zod.mjs";
import { sha256HexSchema, onDeviceArtifactKindSchema, onDeviceRuntimeSchema } from "./on-device-types.mjs";
import { modelSignatureSchema, modelSigningKeyIdSchema, modelVersionSchema, configHashSchema } from "./model-signature.mjs";

const VerifiedArtifactSchema = zod.z.object({
  fileName: zod.z.string().min(1),
  sha256: sha256HexSchema,
  bytes: zod.z.number().int().positive(),
  verifiedAt: zod.z.string(),
  /**
   * The signature facts of the file (CX-3276), kept so every load checks the signature again, even for a model the
   * current manifest no longer names. A desktop record without them fails that check; the phone writes none.
   */
  runtime: onDeviceRuntimeSchema.optional(),
  signature: modelSignatureSchema.optional(),
  keyId: modelSigningKeyIdSchema.optional(),
  /** The signed model version (S-3) and inference config hash (S-4) of the file, re-checked on every load. */
  version: modelVersionSchema.optional(),
  configHash: configHashSchema.optional()
});

const InstalledModelSchema = zod.z.object({
  label: zod.z.string().min(1),
  license: zod.z.string(),
  bytes: zod.z.number().int().nonnegative(),
  kinds: zod.z.array(onDeviceArtifactKindSchema).min(1),
  artifacts: zod.z.record(onDeviceArtifactKindSchema, VerifiedArtifactSchema)
});

const InstalledRecordSchema = zod.z.object({ models: zod.z.record(zod.z.string(), InstalledModelSchema) });

export function parseInstalledRecord(value) {
  const parsed = InstalledRecordSchema.safeParse(value);
  return parsed.success ? parsed.data : { models: {} };
}

const PauseEntrySchema = zod.z.object({ state: zod.z.unknown(), bytesWritten: zod.z.number().int().nonnegative() });

export function parsePauseRecord(value, isState) {
  const parsed = zod.z.record(zod.z.string(), zod.z.unknown()).safeParse(value);
  if (!parsed.success)
    return {};
  const record = {};
  for (const [fileName, raw] of Object.entries(parsed.data)) {
    const entry = PauseEntrySchema.safeParse(raw);
    if (entry.success && isState(entry.data.state)) {
      record[fileName] = { state: entry.data.state, bytesWritten: entry.data.bytesWritten };
    }
  }
  return record;
}
