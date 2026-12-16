// Extracted from the official Arena desktop asar sources (Arena 2026.1208.2),
// src/on-device/inference/install-gate.ts - logic verbatim.

export async function installAndReverify(install, service, modelId) {
  const outcome = await install(modelId);
  if (outcome === "verified" && typeof modelId === "string") service.reverified(modelId);
}

export async function removeAndForget(remove, service, modelId) {
  await remove(modelId);
  if (typeof modelId === "string") service.forget(modelId);
}
