// Extracted from the official Arena desktop asar sources (Arena 2026.1208.2),
// src/on-device/pack-files.ts - logic verbatim.

import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { pipeline } from "node:stream/promises";

export function createNodePackFiles(dir) {
  const root = path.resolve(dir);
  const pathOf = (fileName) => {
    const resolved = path.resolve(root, fileName);
    if (fileName.length === 0 || path.dirname(resolved) !== root) {
      throw new Error("The file name is not a name in the models folder.");
    }
    return resolved;
  };
  return {
    pathOf,
    size: (fileName) => {
      try {
        return fs.statSync(pathOf(fileName)).size;
      } catch {
        return 0;
      }
    },
    remove: (fileName) => fs.rmSync(pathOf(fileName), { force: true }),
    move: async (from, to) => {
      fs.mkdirSync(dir, { recursive: true });
      fs.renameSync(pathOf(from), pathOf(to));
    },
    availableBytes: () => diskSpace(dir).free,
    // The hash streams the file in chunks, so a 3 GB model does not sit in memory; a stream read runs off the
    // JavaScript thread, as the phone's native digest does.
    digestHex: async (fileName) => {
      const hash = crypto.createHash("sha256");
      await pipeline(fs.createReadStream(pathOf(fileName)), hash);
      return hash.digest("hex");
    }
  };
}

export function diskSpace(dir) {
  let probe = dir;
  for (; ; ) {
    try {
      const stats = fs.statfsSync(probe);
      return { total: stats.blocks * stats.bsize, free: stats.bavail * stats.bsize };
    } catch {
      const parent = path.dirname(probe);
      if (parent === probe) return { total: 0, free: 0 };
      probe = parent;
    }
  }
}
