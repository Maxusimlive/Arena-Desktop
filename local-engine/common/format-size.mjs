// Extracted from the official Arena desktop asar sources (Arena 2026.1208.2),
// packages/common/dist/on-device/format-size.js - logic verbatim.

const BYTES_PER_GB = 1e9;

export function gigabytes(bytes) {
  return (bytes / BYTES_PER_GB).toFixed(1);
}

export function percentOf(done, total) {
  if (total <= 0)
    return 0;
  return Math.min(100, Math.max(0, Math.floor(done / total * 100)));
}
