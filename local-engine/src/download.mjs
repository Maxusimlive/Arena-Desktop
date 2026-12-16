// Extracted from the official Arena desktop asar sources (Arena 2026.1208.2),
// src/on-device/download.ts - logic verbatim.

import { once } from "node:events";
import fs from "node:fs";
import { finished } from "node:stream/promises";
import { isAllowedDownloadUrl } from "../common/download-hosts.mjs";

export function isNodePauseState(state) {
  return state === null;
}

const DOWNLOAD_IDLE_TIMEOUT_MS = 6e4;

function parseContentRange(header) {
  const match = header ? /^bytes (\d+)-(\d+)\/(\d+|\*)$/.exec(header.trim()) : null;
  if (!match) return null;
  return { start: Number(match[1]), total: match[3] === "*" ? null : Number(match[3]) };
}

export function createNodeDownloadStarter({
  dir,
  files,
  fetch: fetch2,
  idleTimeoutMs = DOWNLOAD_IDLE_TIMEOUT_MS
}) {
  return function startNodeDownload({
    url,
    destination,
    bytes,
    onProgress
  }) {
    fs.mkdirSync(dir, { recursive: true });
    const file = files.pathOf(destination);
    const controller = new AbortController();
    let paused = false;
    let bytesWritten = 0;
    let stalled = false;
    let idleTimer;
    const armIdleTimer = () => {
      clearTimeout(idleTimer);
      idleTimer = setTimeout(() => {
        stalled = true;
        controller.abort();
      }, idleTimeoutMs);
    };
    const run = async () => {
      let offset = files.size(destination);
      if (offset > bytes) {
        fs.rmSync(file, { force: true });
        offset = 0;
      }
      if (!isAllowedDownloadUrl(url)) throw new Error("The download URL is not https on an allowed host.");
      armIdleTimer();
      const response = await fetch2(url, {
        signal: controller.signal,
        headers: offset > 0 ? { Range: `bytes=${offset}-` } : {}
      });
      if (offset > 0 && response.status === 416) {
        fs.rmSync(file, { force: true });
        throw new Error("The download answered 416 to the range of the part file.");
      }
      if (offset > 0 && response.status !== 206) {
        offset = 0;
      }
      if (!response.ok || !response.body) {
        throw new Error(`The download answered ${response.status}.`);
      }
      if (response.status === 206) {
        const range = parseContentRange(response.headers.get("content-range"));
        if (!range || range.start !== offset || range.total !== null && range.total !== bytes) {
          controller.abort();
          fs.rmSync(file, { force: true });
          throw new Error("The download answered another range than the one it asked for.");
        }
      }
      bytesWritten = offset;
      onProgress(bytesWritten);
      const reader = response.body.getReader();
      const out = fs.createWriteStream(file, { flags: offset > 0 ? "a" : "w" });
      let oversize = false;
      try {
        for (; ; ) {
          const { done, value } = await reader.read();
          if (done) break;
          armIdleTimer();
          if (bytesWritten + value.byteLength > bytes) {
            oversize = true;
            controller.abort();
            throw new Error("The download is larger than the size the manifest gave.");
          }
          if (!out.write(value)) await once(out, "drain");
          bytesWritten += value.byteLength;
          onProgress(bytesWritten);
        }
      } finally {
        out.end();
        await finished(out);
        if (oversize) fs.rmSync(file, { force: true });
      }
      return "complete";
    };
    const done = run().catch((error) => {
      if (paused) return "paused";
      if (stalled) throw new Error("The download received no data for too long.");
      throw error;
    }).finally(() => clearTimeout(idleTimer));
    return {
      done,
      pause: async () => {
        paused = true;
        controller.abort();
        await done;
        return null;
      },
      cancel: () => controller.abort()
    };
  };
}
