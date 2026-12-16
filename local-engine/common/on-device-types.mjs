// Extracted from the official Arena desktop asar sources (Arena 2026.1208.2),
// packages/common/dist/types/on-device.js - logic verbatim.

import zod from "../vendor/zod.mjs";
import { modelSignatureSchema, modelSigningKeyIdSchema } from "./model-signature.mjs";

export const ON_DEVICE_RUNTIMES = ["gguf"];
export const onDeviceRuntimeSchema = zod.z.enum(ON_DEVICE_RUNTIMES);

export const ON_DEVICE_DEVICE_CLASSES = ["phone", "desktop"];
export const onDeviceDeviceClassSchema = zod.z.enum(ON_DEVICE_DEVICE_CLASSES);

export const ON_DEVICE_PLATFORMS = ["ios", "android", "macos", "windows", "linux"];
export const onDevicePlatformSchema = zod.z.enum(ON_DEVICE_PLATFORMS);

export const ON_DEVICE_ARTIFACT_KINDS = ["weights", "projector"];
export const onDeviceArtifactKindSchema = zod.z.enum(ON_DEVICE_ARTIFACT_KINDS);

export const ON_DEVICE_ARTIFACT_STATUSES = ["active", "retired"];
export const onDeviceArtifactStatusSchema = zod.z.enum(ON_DEVICE_ARTIFACT_STATUSES);

export const ON_DEVICE_UPLOAD_MAX_MESSAGES = 200;

export const ON_DEVICE_PICKS = ["draw", "user"];
export const onDevicePickSchema = zod.z.enum(ON_DEVICE_PICKS);

export const onDeviceSamplingSchema = zod.z.object({ temperature: zod.z.number().min(0).max(2), topP: zod.z.number().min(0).max(1), topK: zod.z.number().int().positive() }).partial();

export const sha256HexSchema = zod.z.string().regex(/^[0-9a-f]{64}$/, "a lowercase hex SHA-256");

export const onDeviceArtifactSchema = zod.z.object({
  platform: onDevicePlatformSchema,
  deviceClass: onDeviceDeviceClassSchema,
  kind: onDeviceArtifactKindSchema,
  /** An immutable URL: a Hugging Face `resolve/<commit>/<file>` URL, never `resolve/main`. */
  artifactUrl: zod.z.string().url(),
  sha256: sha256HexSchema,
  bytes: zod.z.number().int().positive(),
  /** The quantization label of the file, for example `Q4_K_M`. The projector carries its precision, for example `F16`. */
  quantization: zod.z.string().min(1),
  status: onDeviceArtifactStatusSchema,
  retiredAt: zod.z.string().datetime({ offset: true }).optional(),
  /**
   * The Ed25519 signature of the artifact entry (`model-signature.ts`) and the id of the key that made it. CI
   * writes both (`apps/api/scripts/sign-model-manifest.ts`, then `db:seed:on-device:<env>`); the desktop refuses
   * an artifact without them. Optional here because the phone does not check them yet.
   */
  signature: modelSignatureSchema.optional(),
  keyId: modelSigningKeyIdSchema.optional()
}).strict();

export const onDeviceBenchSchema = zod.z.object({
  /** The phone the numbers come from, for example `iPhone 15 Pro`. */
  device: zod.z.string().min(1),
  measuredAt: zod.z.string().datetime({ offset: true }),
  tokensPerSecond: zod.z.number().positive(),
  peakMemoryMb: zod.z.number().int().positive(),
  /** Tasks passed out of the 20-prompt set. */
  tasksPassed: zod.z.number().int().min(0).max(20),
  /** Photos read out of ten. Absent for a text-only bench. */
  photosRead: zod.z.number().int().min(0).max(10).optional()
}).strict();

export const onDeviceToolCallBenchSchema = zod.z.object({
  measuredAt: zod.z.string().datetime({ offset: true }),
  /** Tool calls that parsed, out of `calls`. */
  parsed: zod.z.number().int().min(0),
  calls: zod.z.number().int().positive()
}).strict();

export const onDeviceModelMetadataSchema = zod.z.object({
  runtime: onDeviceRuntimeSchema,
  artifacts: zod.z.array(onDeviceArtifactSchema).min(1),
  /** Billions of parameters the forward pass uses; the parameter cap counts these. */
  paramsEffectiveB: zod.z.number().positive(),
  /** Billions of parameters on disk, for the row's own record. */
  paramsTotalB: zod.z.number().positive(),
  /** The least RAM a phone needs for the full set with the vision tower, in MB. */
  minRamMb: zod.z.number().int().positive(),
  /** An SPDX identifier or a vendor license name from the allow-list. */
  license: zod.z.string().min(1),
  /** The attribution text the app shows on the license screen. */
  licenseNotice: zod.z.string().min(1),
  /** How the file was made from the official weights, or the published source when a vendor made it. */
  buildRecipe: zod.z.string().min(1),
  /**
   * The signed version of the row's files (S-3b, CX-3276), a positive integer raised on every republish. The
   * desktop never accepts a lower version than the highest it has seen. Absent means 1.
   */
  version: zod.z.number().int().positive().optional(),
  toolCallBench: onDeviceToolCallBenchSchema.optional(),
  deviceBench: onDeviceBenchSchema.optional()
}).strict();

export const ON_DEVICE_ALLOWED_LICENSES = ["Apache-2.0", "MIT"];
