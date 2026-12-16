// Extracted from the official Arena desktop asar sources (Arena 2026.1208.2),
// src/on-device/device-facts.ts - logic verbatim.

const BYTES_PER_MB = 1024 * 1024;
const PLATFORM = { darwin: "macos", win32: "windows", linux: "linux" };

export function deviceFactsFrom(source) {
  const cpu = source.cpuModel.trim();
  return {
    platform: PLATFORM[source.platform],
    deviceClass: "desktop",
    ramMb: Math.round(source.totalMemoryBytes / BYTES_PER_MB),
    freeDiskMb: Math.max(0, Math.floor(source.disk.free / BYTES_PER_MB)),
    runtime: "gguf",
    appVersion: source.appVersion,
    osVersion: source.osVersion,
    deviceModel: cpu ? `${cpu} (${source.arch})` : source.arch,
    totalDiskBytes: source.disk.total,
    freeDiskBytes: source.disk.free,
    modelBytesOnDisk: source.modelBytesOnDisk
  };
}
