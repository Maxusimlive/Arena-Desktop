// Extracted from the official Arena desktop asar sources (Arena 2026.1208.2),
// packages/common/dist/on-device/desktop-manifest.js - logic verbatim.

import zod from "../vendor/zod.mjs";
import { onDeviceArtifactKindSchema, sha256HexSchema, onDeviceRuntimeSchema, onDeviceSamplingSchema } from "./on-device-types.mjs";
import { isAllowedDownloadUrl } from "./download-hosts.mjs";
import { modelSignatureSchema, modelSigningKeyIdSchema, modelVersionSchema, modelInferenceConfigJson } from "./model-signature.mjs";

const desktopManifestArtifactSchema = zod.z.object({
  kind: onDeviceArtifactKindSchema,
  /**
   * The shell downloads model files over https from an allowed host only (CX-3258): a plain-http URL or another host
   * in a tampered manifest downloads nothing.
   */
  url: zod.z.string().url().refine((url) => isAllowedDownloadUrl(url), "an https URL on an allowed download host"),
  sha256: sha256HexSchema,
  bytes: zod.z.number().int().positive(),
  status: zod.z.enum(["active", "retired"]),
  /** Required on the desktop (CX-3276): an artifact without a signature never reaches the pack manager. */
  signature: modelSignatureSchema,
  keyId: modelSigningKeyIdSchema
});

const desktopManifestModelSchema = zod.z.object({
  modelId: zod.z.string().uuid(),
  publicName: zod.z.string(),
  displayName: zod.z.string().nullable(),
  organization: zod.z.string().nullable(),
  license: zod.z.string(),
  /** Signed with each artifact. */
  runtime: onDeviceRuntimeSchema,
  /** The signed model version (S-3b). */
  version: modelVersionSchema,
  /** The sampling defaults the desktop applies; part of the signed config hash (S-4). */
  sampling: onDeviceSamplingSchema,
  minRamMb: zod.z.number().int().positive(),
  artifacts: zod.z.array(desktopManifestArtifactSchema).min(1)
});

const desktopManifestCapsSchema = zod.z.object({ contextTokens: zod.z.number().int().positive() });

export const desktopManifestSchema = zod.z.object({
  samplingConfigId: zod.z.string().uuid(),
  caps: desktopManifestCapsSchema,
  models: zod.z.array(desktopManifestModelSchema)
});

const desktopManifestEnvelopeSchema = zod.z.object({
  samplingConfigId: zod.z.string().uuid(),
  caps: desktopManifestCapsSchema,
  models: zod.z.array(zod.z.unknown()),
  revocations: zod.z.unknown().optional()
});

export function parseDesktopManifest(body) {
  const envelope = desktopManifestEnvelopeSchema.safeParse(body);
  if (!envelope.success)
    return null;
  const models = [];
  const dropped = [];
  for (const entry of envelope.data.models) {
    const parsed = desktopManifestModelSchema.safeParse(entry);
    if (parsed.success) {
      models.push(parsed.data);
      continue;
    }
    const id = zod.z.object({ modelId: zod.z.string().uuid() }).safeParse(entry);
    dropped.push({
      modelId: id.success ? id.data.modelId : null,
      reason: parsed.error.issues.map((issue) => `${issue.path.join(".")}: ${issue.message}`).join("; ")
    });
  }
  return {
    manifest: { samplingConfigId: envelope.data.samplingConfigId, caps: envelope.data.caps, models },
    dropped,
    revocations: envelope.data.revocations
  };
}

export function pageManifestOf(manifest) {
  return {
    samplingConfigId: manifest.samplingConfigId,
    models: manifest.models.map(({ artifacts, runtime: _runtime, version: _version, sampling: _sampling, ...model }) => ({
      ...model,
      acceptsImages: artifacts.some((artifact) => artifact.kind === "projector" && artifact.status === "active")
    }))
  };
}

export function desktopManifestLabel(model) {
  return model.displayName ?? model.publicName;
}

export function desktopInferenceConfigOf(manifest, model) {
  return { contextTokens: manifest.caps.contextTokens, sampling: model.sampling };
}

export function desktopPackModelOf(manifest, model, sha256Hex) {
  return {
    modelId: model.modelId,
    label: desktopManifestLabel(model),
    license: model.license,
    runtime: model.runtime,
    version: model.version,
    configHash: sha256Hex(modelInferenceConfigJson(desktopInferenceConfigOf(manifest, model))),
    artifacts: model.artifacts
  };
}
