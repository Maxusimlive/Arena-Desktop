// Extracted from the official Arena desktop asar sources (Arena 2026.1208.2),
// packages/common/dist/on-device/catalog.js - logic verbatim.

import { RESERVED_DISK_BYTES } from "./pack-manager.mjs";

const PRECEDENCE = [
  "downloading",
  "verifying",
  "failed",
  "paused",
  "missing",
  "installed"
];

export function bytesOf(status) {
  switch (status.status) {
    case "installed":
    case "verifying":
      return status.bytesTotal;
    case "downloading":
    case "paused":
      return status.bytesDone;
    case "failed":
      return status.bytesDone ?? 0;
    case "missing":
      return 0;
  }
}

export function packBytesOnDisk(snapshot) {
  return Object.values(snapshot.models).reduce((sum, status) => sum + bytesOf(status), 0);
}

export function catalogStatus(models, snapshot) {
  const entries = [];
  for (const { modelId } of models) {
    const status = snapshot.models[modelId];
    if (!status)
      return null;
    entries.push({ modelId, status });
  }
  for (const kind of PRECEDENCE) {
    const index = entries.findIndex(({ status }) => status.status === kind);
    const entry = entries[index];
    if (entry) {
      return {
        modelId: entry.modelId,
        current: entry.status,
        count: entries.length,
        position: index + 1,
        bytesTotal: entries.reduce((sum, { status }) => sum + status.bytesTotal, 0),
        bytesDone: entries.reduce((sum, { status }) => sum + bytesOf(status), 0)
      };
    }
  }
  return null;
}

export function catalogShortfall(status, availableBytes) {
  const remaining = status.bytesTotal - status.bytesDone;
  if (remaining <= 0)
    return 0;
  return Math.max(0, remaining + RESERVED_DISK_BYTES - availableBytes);
}

export function modelShortfall(status, availableBytes) {
  if (status.status === "installed" || status.status === "downloading" || status.status === "verifying")
    return 0;
  const remaining = status.bytesTotal - bytesOf(status);
  return Math.max(0, remaining + RESERVED_DISK_BYTES - availableBytes);
}
