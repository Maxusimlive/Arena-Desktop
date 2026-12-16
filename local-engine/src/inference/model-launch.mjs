// Extracted from the official Arena desktop asar sources (Arena 2026.1208.2),
// src/on-device/inference/model-launch.ts - logic verbatim.

import { launchHelper, sha256OfFd } from "./helper-launcher.mjs";
import { InferenceError } from "./inference-service.mjs";

function notInstalled() {
  return new InferenceError("unknown_model", "That model is not installed.");
}

export function createModelLaunch(deps) {
  return async (modelId, signal, hooks = {}) => {
    const weights = deps.manager.installedFiles(modelId)?.find((file) => file.kind === "weights");
    if (!weights) throw notInstalled();
    return launchHelper({
      platform: deps.platform,
      paths: deps.paths,
      gpu: true,
      ...signal ? { signal } : {},
      modelPath: deps.pathOf(weights.fileName),
      verifyFd: async (fd) => {
        await deps.loadRecords();
        const files = await deps.manager.verifyInstalled(modelId, { [weights.fileName]: () => sha256OfFd(fd) });
        const verified = files?.some((file) => file.kind === "weights" && file.fileName === weights.fileName) ?? false;
        if (!verified) throw notInstalled();
        hooks.onVerified?.();
        return true;
      },
      ...deps.spawn ? { spawn: deps.spawn } : {},
      ...deps.readyTimeoutMs !== void 0 ? { readyTimeoutMs: deps.readyTimeoutMs } : {},
      ...deps.log ? { log: deps.log } : {}
    });
  };
}
