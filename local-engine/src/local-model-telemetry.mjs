// Extracted from the official Arena desktop asar sources (Arena 2026.1208.2),
// src/on-device/local-model-telemetry.ts - logic verbatim.
//
// The events are defined here exactly as the official shell sends them; the
// service binding decides whether they are captured (the desktop build sends
// them to the app's own analytics when eligible).

import os from "node:os";
import { modelSigningKeyIdSchema } from "../common/model-signature.mjs";
import { ProtocolViolation } from "./inference/frame-codec.mjs";

function deleteAllEventOf({
  result,
  modelCount,
  fileCount,
  bytesFreed,
  durationMs
}) {
  return {
    action: "desktop_local_model_delete_all",
    params: {
      result: result.result,
      ...result.result === "failed" ? { failure_reason: result.reason } : {},
      model_count: modelCount,
      file_count: fileCount,
      bytes_freed: bytesFreed,
      duration_ms: Math.max(0, Math.round(durationMs))
    }
  };
}

const IN_DOWNLOAD = new Set(["downloading", "paused", "verifying"]);

function packEventsOf(previous, next, startedAt, now) {
  if (previous === null) return [];
  const events = [];
  for (const [modelId, status] of Object.entries(next.models)) {
    const last = previous[modelId];
    const before = last?.status;
    if (before === "installed" && status.status === "failed" && status.reason === "checksum") {
      events.push({
        action: "desktop_local_model_verification_failed",
        params: { model_id: modelId, check_point: "load", failure_reason: "checksum", key_id: null }
      });
      continue;
    }
    const failedBeforeStart = status.status === "failed" && (status.reason === "signature" || status.reason === "no_room") && (before === "missing" || before === "failed" && last !== status);
    if (failedBeforeStart) {
      startedAt.delete(modelId);
      events.push({
        action: "desktop_local_model_download_failed",
        params: { model_id: modelId, size_bytes: status.bytesTotal, failure_reason: status.reason }
      });
      continue;
    }
    if (before === status.status) continue;
    const size = { model_id: modelId, size_bytes: status.bytesTotal };
    if (status.status === "downloading" && (before === void 0 || before === "missing" || before === "failed")) {
      startedAt.set(modelId, now);
      events.push({ action: "desktop_local_model_download_started", params: size });
      continue;
    }
    if (before === void 0 || !IN_DOWNLOAD.has(before)) continue;
    if (status.status !== "installed" && status.status !== "failed") continue;
    const start = startedAt.get(modelId);
    startedAt.delete(modelId);
    const duration = start === void 0 ? {} : { duration_ms: Math.max(0, now - start) };
    events.push(
      status.status === "installed" ? { action: "desktop_local_model_download_done", params: { ...size, ...duration } } : {
        action: "desktop_local_model_download_failed",
        params: { ...size, failure_reason: status.reason, ...duration }
      }
    );
  }
  return events;
}

function eligibilityListener(telemetry, isAppSender) {
  const watched = new WeakSet();
  return (event, eligible) => {
    if (!isAppSender(event)) return;
    if (!watched.has(event.sender)) {
      watched.add(event.sender);
      event.sender.on("did-start-navigation", (details) => {
        if (details.isMainFrame && !details.isSameDocument) telemetry.setEligible(false);
      });
    }
    telemetry.setEligible(eligible);
  };
}

const SIGNAL_NAMES = new Set(Object.keys(os.constants.signals));

function exitSignalOf(signal) {
  if (signal === null) return null;
  return SIGNAL_NAMES.has(signal) ? signal : "other";
}

function helperStartFailureOf(error) {
  if (!(error instanceof Error)) return "other";
  if (error instanceof ProtocolViolation) return "protocol";
  const message = error.message;
  if (message.includes("signature check") || message.includes("not a regular file") || message.includes("shorter than its size")) {
    return "verification";
  }
  if (message.includes("did not report ready in time")) return "timeout";
  if (message.includes("exited before ready")) return "exited";
  if (message.includes("failed to start")) return "helper_error";
  if (message.includes("could not start") || message.includes("launcher is missing")) return "spawn";
  return "other";
}

export function createLocalModelTelemetry(analytics, now = Date.now) {
  let eligible = false;
  let lastModels = null;
  const startedAt = new Map();
  const send = (event) => {
    if (!eligible) return;
    analytics?.capture(event);
  };
  return {
    get eligible() {
      return eligible;
    },
    setEligible(value) {
      eligible = value === true;
    },
    onHelperStarted(modelId, { backend, durationMs }) {
      send({
        action: "desktop_local_model_helper_started",
        params: { model_id: modelId, backend, duration_ms: Math.max(0, Math.round(durationMs)) }
      });
    },
    onHelperStartFailed(modelId, error) {
      send({
        action: "desktop_local_model_helper_start_failed",
        params: { model_id: modelId, failure_reason: helperStartFailureOf(error) }
      });
    },
    onUnexpectedExit(modelId, { code, signal, violation }) {
      send({
        action: "desktop_local_model_helper_exited",
        params: {
          model_id: modelId,
          exit_code: code,
          exit_signal: exitSignalOf(signal),
          protocol_violation: violation
        }
      });
    },
    onRevocationsApplied({ version, modelIds, keyIds }) {
      send({
        action: "desktop_local_model_revocations_applied",
        params: { revocation_version: version, revoked_model_ids: modelIds, revoked_key_ids: keyIds }
      });
    },
    onVerificationFailed({ modelId, kind, point, cause, keyId }) {
      send({
        action: "desktop_local_model_verification_failed",
        params: {
          model_id: modelId,
          artifact_kind: kind,
          check_point: point,
          failure_reason: cause,
          // The key ID comes from the manifest: only a value of the key ID format goes out.
          key_id: modelSigningKeyIdSchema.safeParse(keyId).success ? keyId : null
        }
      });
    },
    onDeleteAll(outcome) {
      send(deleteAllEventOf(outcome));
    },
    onSnapshot(snapshot) {
      if (!snapshot.ready) return;
      for (const event of packEventsOf(lastModels, snapshot, startedAt, now())) send(event);
      lastModels = snapshot.models;
    }
  };
}

export { eligibilityListener };
