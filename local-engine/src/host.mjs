// Extracted from the official Arena desktop asar sources (Arena 2026.1208.2),
// src/on-device/host.ts - logic verbatim.

import crypto from "node:crypto";
import os from "node:os";
import path from "node:path";
import { createNodePackFiles, diskSpace } from "./pack-files.mjs";
import { createJsonRecordFile, createJsonUserRecordFile } from "./json-record.mjs";
import { createRevocationStore, isRevokedModelHash } from "./model-revocations.mjs";
import { createDownloadConfirmation } from "./download-confirmation.mjs";
import { createPackManager } from "../common/pack-manager.mjs";
import { parseSignedRevocationDocument } from "../common/model-revocation.mjs";
import { parseDesktopManifest, desktopPackModelOf, pageManifestOf } from "../common/desktop-manifest.mjs";
import { createModelSignatureVerifier, createRevocationSignatureVerifier } from "./model-keyring.mjs";
import { deviceFactsFrom } from "./device-facts.mjs";
import { createNodeDownloadStarter, isNodePauseState } from "./download.mjs";
import { createLocalChatStore } from "./local-chat-store.mjs";
import { localChatRequestSchema, localChatRecordSchema } from "../common/local-chat.mjs";
import { parseOfflineAgreementRecord } from "../common/offline-agreement.mjs";
import { modelFilesIn } from "./remove-all.mjs";

const MODELS_FOLDER = "on-device-models";
const INSTALLED_RECORD = "on-device-installed";
const PAUSES_RECORD = "on-device-download-pauses";
const VERSIONS_RECORD = "on-device-model-versions";
const REVOCATIONS_RECORD = "on-device-revocations";
const AGREEMENT_RECORD = "on-device-agreement";
const LOCAL_CHATS_RECORD = "on-device-local-chats";
const DOWNLOAD_CONFIRMATIONS_RECORD = "on-device-download-confirmations";

export function onDeviceSupported(platform) {
  return platform !== "linux";
}

const REVOCATION_REFRESH = { maxAgeMs: 5 * 60 * 1e3, timeLimitMs: 3e3 };
const NO_CONNECTION_ERROR = "ERR_INTERNET_DISCONNECTED";

function sha256Hex(text) {
  return crypto.createHash("sha256").update(text, "utf8").digest("hex");
}

const MANIFEST_PATH = "/api/on-device/manifest";

export function manifestUrl(webUrl, facts) {
  const url = new URL(MANIFEST_PATH, webUrl);
  url.searchParams.set("platform", facts.platform);
  url.searchParams.set("deviceClass", facts.deviceClass);
  url.searchParams.set("ramMb", String(facts.ramMb));
  url.searchParams.set("freeDiskMb", String(facts.freeDiskMb));
  url.searchParams.set("runtime", facts.runtime);
  url.searchParams.set("appVersion", facts.appVersion);
  return url.toString();
}

export function createOnDeviceHost({
  userDataDir,
  appVersion,
  platform,
  webUrl,
  fetch: fetch2,
  fetchManifest,
  signedInUserId,
  askToDownload,
  chatCipher,
  log,
  reportFailure = () => {
  },
  allowTestKeys = false,
  revocationEnvironment = "production",
  isRevoked = (sha256) => isRevokedModelHash(sha256),
  onManifestDrop = (drop) => console.warn("[on-device] dropped a manifest model", drop),
  verifySignature,
  onSignatureFailure = (failure) => console.error("[on-device] model signature check failed", failure),
  onRevocationsApplied = () => {
  }
}) {
  // The official desktop refuses to start the engine shell on Linux (the
  // helper binaries are only shipped for Windows/macOS). In this build the
  // guard is softened to a warning: the service still answers, the catalog,
  // downloads and chats work, and inference reports engine-unavailable - the
  // same outcome a supported platform gets when the helper binaries are absent.
  if (!onDeviceSupported(platform)) {
    console.error("[on-device] the official desktop does not ship local models on Linux; "
      + "the engine runs with inference disabled until helper binaries are provided.");
  }
  const dir = path.join(userDataDir, MODELS_FOLDER);
  const files = createNodePackFiles(dir);
  const revocations = createRevocationStore({
    storage: createJsonRecordFile(userDataDir, REVOCATIONS_RECORD),
    verifySignature: createRevocationSignatureVerifier(void 0, { allowTestKeys }),
    environment: revocationEnvironment
  });
  const onFailure = ({ modelId, kind, reason, error }) => {
    console.error("[on-device] a model install failed", { modelId, kind, failure_reason: reason }, error);
    reportFailure("download", reason);
  };
  const manifestFailed = (reason, detail, error) => {
    console.error("[on-device] the manifest request failed", { failure_reason: reason, detail }, error);
    reportFailure("manifest", reason);
    return new Error(`The manifest request failed (${detail}).`);
  };
  const downloadConfirmation = createDownloadConfirmation({
    storage: createJsonRecordFile(userDataDir, DOWNLOAD_CONFIRMATIONS_RECORD),
    signedInUserId,
    ask: askToDownload
  });
  const manager = createPackManager({
    files,
    startDownload: createNodeDownloadStarter({ dir, files, fetch: fetch2 }),
    isPauseState: isNodePauseState,
    // The Node starter goes on from any part file, so a part file that a quit left counts as received bytes.
    resumesPartFiles: true,
    // CX-3452: the pack manager asks here before each download, so no caller starts one around the question.
    confirmDownload: downloadConfirmation.confirm,
    onRemove: downloadConfirmation.forget,
    onFailure,
    installed: createJsonRecordFile(userDataDir, INSTALLED_RECORD),
    pauses: createJsonRecordFile(userDataDir, PAUSES_RECORD),
    verifySignature: verifySignature ?? createModelSignatureVerifier(void 0, { allowTestKeys, isRevokedKey: revocations.isRevokedKey }),
    onSignatureFailure,
    isRevoked: (sha256) => isRevoked(sha256) || revocations.isRevokedHash(sha256),
    versions: createJsonRecordFile(userDataDir, VERSIONS_RECORD)
  });
  const acceptRevocations = async (value) => {
    const outcome = await revocations.accept(value);
    if (outcome.status === "accepted") {
      log(`[on-device] accepted the revocation document version ${outcome.version}`);
      const document = parseSignedRevocationDocument(value)?.document;
      onRevocationsApplied({
        version: outcome.version,
        modelIds: [...new Set(document?.artifacts.map((artifact) => artifact.modelId) ?? [])],
        keyIds: [...new Set(document?.keyIds ?? [])]
      });
    }
    if (outcome.status !== "refused") return;
    console.error("[on-device] refused the revocation document of the manifest", { failure_reason: outcome.reason });
    reportFailure("revocations", outcome.reason);
  };
  let loading = null;
  const deviceFacts = () => deviceFactsFrom({
    platform,
    totalMemoryBytes: os.totalmem(),
    cpuModel: os.cpus()[0]?.model ?? "",
    arch: os.arch(),
    osVersion: os.release(),
    appVersion,
    disk: diskSpace(dir),
    // CX-3649: the files that "Delete all local models" deletes, so the page shows what the action frees.
    modelBytesOnDisk: modelFilesIn(dir).bytes
  });
  const snapshot = async () => {
    if (!manager.getSnapshot().ready) {
      loading ??= revocations.load().then(() => manager.load()).catch((error) => {
        loading = null;
        throw error;
      });
      await loading;
    }
    return manager.getSnapshot();
  };
  let lastManifestAt = null;
  const applyManifest = async (response) => {
    if (!response.ok) throw manifestFailed("http_error", response.status);
    const parsed = parseDesktopManifest(await response.json().catch(() => null));
    if (!parsed) throw manifestFailed("bad_shape", "another shape");
    for (const drop of parsed.dropped) onManifestDrop(drop);
    await snapshot();
    await acceptRevocations(parsed.revocations);
    const { manifest } = parsed;
    manager.sync(manifest.models.map((model) => desktopPackModelOf(manifest, model, sha256Hex)));
    lastManifestAt = Date.now();
    return pageManifestOf(parsed.manifest);
  };
  const refreshManifest = async () => {
    let response;
    try {
      response = await fetchManifest(manifestUrl(webUrl, deviceFacts()));
    } catch (error) {
      if (error instanceof Error && error.message.includes(NO_CONNECTION_ERROR)) {
        log("[on-device] no new manifest before the start of a model: no network");
      } else {
        manifestFailed("network_error", "network error", error);
      }
      return;
    }
    if (response.status === 401) {
      log("[on-device] no new manifest before the start of a model: no signed-in user");
      return;
    }
    await applyManifest(response).catch(() => {
    });
  };
  const snapshotBeforeStart = async () => {
    const age = lastManifestAt === null ? null : Date.now() - lastManifestAt;
    if (age === null || age < 0 || age > REVOCATION_REFRESH.maxAgeMs) {
      let timer;
      const timeLimit = new Promise((resolve) => {
        timer = setTimeout(resolve, REVOCATION_REFRESH.timeLimitMs);
      });
      const answered = await Promise.race([refreshManifest().then(() => true), timeLimit.then(() => false)]);
      clearTimeout(timer);
      if (!answered) log("[on-device] no new manifest before the start of a model: no answer in the time limit");
    }
    return snapshot();
  };
  return {
    manager,
    agreements: createJsonUserRecordFile(userDataDir, AGREEMENT_RECORD),
    chats: createLocalChatStore({ dir: path.join(userDataDir, LOCAL_CHATS_RECORD), cipher: chatCipher, log }),
    signedInUserId,
    deviceFacts,
    snapshot,
    snapshotBeforeStart,
    launchDeps: { manager, loadRecords: snapshotBeforeStart, pathOf: files.pathOf },
    pathOf: files.pathOf,
    modelsDir: dir,
    manifest: async () => {
      const response = await fetchManifest(manifestUrl(webUrl, deviceFacts())).catch((error) => {
        throw manifestFailed("network_error", "network error", error);
      });
      return applyManifest(response);
    }
  };
}

export function onDeviceIpcHandlers(host, releaseModel) {
  const ownUserId = async (userId) => {
    const signedIn = await host.signedInUserId();
    if (userId !== signedIn) {
      console.warn("[on-device] refused a record call for a user id that is not the signed-in user");
      throw new Error("The user id is not the id of the signed-in user.");
    }
    return signedIn;
  };
  return {
    getSnapshot: () => host.snapshot(),
    deviceFacts: () => host.deviceFacts(),
    manifest: () => host.manifest(),
    install: async (modelId) => host.manager.install(stringOf(modelId, "model id")),
    pause: async (modelId) => host.manager.pause(stringOf(modelId, "model id")),
    remove: async (modelId) => {
      const id = stringOf(modelId, "model id");
      await releaseModel(id);
      await host.manager.remove(id);
    },
    readAgreement: async (userId) => host.agreements.read(await ownUserId(userId)),
    writeAgreement: async (userId, record) => host.agreements.write(await ownUserId(userId), agreementRecordOf(record)),
    chatRequest: (request) => {
      const parsed = localChatRequestSchema.safeParse(request);
      if (!parsed.success) throw new Error("The chat request has another shape.");
      return parsed.data;
    },
    stopChatRequestId: (requestId) => stringOf(requestId, "request id"),
    prepareModelId: (modelId) => {
      const parsed = localChatRequestSchema.shape.modelId.safeParse(modelId);
      if (!parsed.success) throw new Error("The model id is not a UUID.");
      return parsed.data;
    },
    listChats: async (userId) => host.chats.list(await ownUserId(userId)),
    readChat: async (userId, chatId) => host.chats.read(await ownUserId(userId), stringOf(chatId, "chat id")),
    saveChat: async (userId, chat) => host.chats.save(await ownUserId(userId), chatRecordOf(chat)),
    restoreChat: async (userId, chat) => host.chats.restore(await ownUserId(userId), chatRecordOf(chat)),
    deleteChat: async (userId, chatId) => host.chats.remove(await ownUserId(userId), stringOf(chatId, "chat id"))
  };
}

function stringOf(value, name) {
  if (typeof value !== "string" || value.length === 0) throw new Error(`The ${name} is not a string.`);
  return value;
}

function chatRecordOf(value) {
  const parsed = localChatRecordSchema.safeParse(value);
  if (!parsed.success) throw new Error("The chat has another shape.");
  return parsed.data;
}

function agreementRecordOf(value) {
  const record = parseOfflineAgreementRecord(value);
  if (!record) throw new Error("The record is not an agreement record.");
  return record;
}
