// Extracted from the official Arena desktop asar sources (Arena 2026.1208.2),
// src/on-device/download-guard.ts - logic verbatim.
//
// In the official shell the guard sits on an Electron session's webRequest and
// cancels any request that leaves the allowed download hosts. The Node service
// applies the same rule where it actually fetches (service.mjs wraps the fetch
// it hands to the engine with isAllowedDownloadUrl + a redirect count), so the
// security property is identical without an Electron session.

import { isAllowedDownloadUrl } from "../common/download-hosts.mjs";

const ON_DEVICE_DOWNLOAD_PARTITION = "on-device-downloads";
const MAX_DOWNLOAD_REDIRECTS = 5;

export function createGuardedArtifactFetch(session) {
  const redirectsOf = new Map();
  session.webRequest.onBeforeRequest((details, callback) => {
    const previous = redirectsOf.get(details.id);
    const redirects = previous === void 0 ? 0 : previous + 1;
    redirectsOf.set(details.id, redirects);
    const refusal = !isAllowedDownloadUrl(details.url) ? "not https on an allowed host" : redirects > MAX_DOWNLOAD_REDIRECTS ? "too many redirects" : null;
    if (refusal)
      console.warn("[on-device] the download guard refused a request", { host: hostOf(details.url), refusal });
    callback({ cancel: refusal !== null });
  });
  const forget = (details) => {
    redirectsOf.delete(details.id);
  };
  session.webRequest.onCompleted(forget);
  session.webRequest.onErrorOccurred(forget);
  return (url, init) => session.fetch(url, init);
}

function hostOf(url) {
  return URL.parse(url)?.host ?? "an unreadable URL";
}
