// Extracted from the official Arena desktop asar sources (Arena 2026.1208.2),
// src/on-device/remove-all.ts - logic verbatim.

import fs from "node:fs";
import path from "node:path";
import { bytesOf } from "../common/catalog.mjs";
import { isPackFileName } from "../common/pack-manager.mjs";

function isMissing(error) {
  return error instanceof Error && "code" in error && error.code === "ENOENT";
}

function folderIsSafe(dir) {
  try {
    return fs.lstatSync(dir).isDirectory();
  } catch (error) {
    return isMissing(error);
  }
}

function modelFoldersAreSafe(dir) {
  return folderIsSafe(path.dirname(dir)) && folderIsSafe(dir);
}

function scanModelFiles(dir) {
  if (!modelFoldersAreSafe(dir)) return null;
  let entries;
  try {
    entries = fs.readdirSync(dir, { withFileTypes: true });
  } catch (error) {
    return isMissing(error) ? { names: [], bytes: 0 } : null;
  }
  const names = [];
  let bytes = 0;
  for (const entry of entries) {
    if (!entry.isFile() || !isPackFileName(entry.name)) continue;
    try {
      const stats = fs.lstatSync(path.join(dir, entry.name));
      if (!stats.isFile()) continue;
      names.push(entry.name);
      bytes += stats.size;
    } catch (error) {
      if (!isMissing(error)) return null;
    }
  }
  return { names, bytes };
}

export function modelFilesIn(dir) {
  return scanModelFiles(dir) ?? { names: [], bytes: 0 };
}

export function createRemoveAll(deps) {
  let running = null;
  return {
    canUseModels: () => running === null,
    run: () => {
      running ??= Promise.resolve().then(() => removeAll(deps)).finally(() => {
        running = null;
      });
      return running;
    }
  };
}

export async function removeAll({
  dir,
  snapshot,
  manager,
  release,
  forget,
  onOutcome = () => {
  },
  now = Date.now
}) {
  const startedAt = now();
  const before = scanModelFiles(dir);
  let modelCount = 0;
  const end = (reason, after = scanModelFiles(dir)) => {
    const outcome = {
      result: reason === null ? { result: "deleted" } : { result: "failed", reason },
      modelCount,
      fileCount: before && after ? Math.max(0, before.names.length - after.names.length) : 0,
      bytesFreed: before && after ? Math.max(0, before.bytes - after.bytes) : 0,
      durationMs: Math.max(0, now() - startedAt)
    };
    if (reason !== null) console.error("[on-device] delete all local models failed", { failure_reason: reason });
    onOutcome(outcome);
    return outcome;
  };
  if (!before) return end("folder", null);
  let rows;
  try {
    rows = await snapshot();
  } catch {
    return end("records");
  }
  const modelIds = Object.keys(rows.models);
  modelCount = Object.values(rows.models).filter((status) => bytesOf(status) > 0).length;
  const releases = await Promise.allSettled(modelIds.map(async (modelId) => release(modelId)));
  if (releases.some((release2) => release2.status === "rejected")) return end("release");
  if (!modelFoldersAreSafe(dir)) return end("folder", null);
  try {
    await manager.removeAll();
  } catch {
    return end("records");
  }
  const remaining = scanModelFiles(dir);
  if (!remaining) return end("folder", null);
  let fileError = false;
  for (const name of remaining.names) {
    try {
      fs.rmSync(path.join(dir, name), { force: true });
    } catch {
      fileError = true;
    }
  }
  for (const modelId of modelIds) forget(modelId);
  const after = scanModelFiles(dir);
  return end(fileError || !after || after.names.length > 0 ? "files" : null, after);
}
