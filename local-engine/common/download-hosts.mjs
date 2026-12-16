// Extracted from the official Arena desktop asar sources (Arena 2026.1208.2),
// packages/common/dist/on-device/download-hosts.js - logic verbatim.

export const ON_DEVICE_DOWNLOAD_HOSTS = [
  "download.arena.ai",
  // A future model mirror; today it serves the desktop app releases only.
  "huggingface.co"
];

export const ON_DEVICE_DOWNLOAD_HOST_SUFFIXES = [".hf.co"];

export function isAllowedDownloadUrl(url, hosts = ON_DEVICE_DOWNLOAD_HOSTS,
                                     suffixes = ON_DEVICE_DOWNLOAD_HOST_SUFFIXES) {
  let parsed;
  try {
    parsed = new URL(url);
  } catch {
    return false;
  }
  if (parsed.protocol !== "https:")
    return false;
  if (parsed.username !== "" || parsed.password !== "")
    return false;
  if (parsed.port !== "")
    return false;
  const host = parsed.hostname.toLowerCase();
  if (hosts.includes(host))
    return true;
  return suffixes.some((suffix) => host.endsWith(suffix) && host.length > suffix.length);
}
