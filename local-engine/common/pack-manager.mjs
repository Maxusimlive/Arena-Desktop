// Extracted from the official Arena desktop asar sources (Arena 2026.1208.2),
// packages/common/dist/on-device/pack-manager.js - logic verbatim.

import { ON_DEVICE_ARTIFACT_KINDS } from "./on-device-types.mjs";
import { parseInstalledRecord, parsePauseRecord } from "./installed-record.mjs";

export const RESERVED_DISK_BYTES = 512 * 1024 * 1024;

export function parseVersionRecord(value) {
  const out = {};
  if (typeof value !== "object" || value === null)
    return out;
  for (const [modelId, version] of Object.entries(value)) {
    if (typeof version === "number" && Number.isInteger(version) && version > 0)
      out[modelId] = version;
  }
  return out;
}

export function artifactFileName(modelId, kind) {
  return `${modelId}-${kind}.gguf`;
}

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

export function isModelId(modelId) {
  return UUID.test(modelId);
}

export function partFileName(modelId, kind) {
  return `${artifactFileName(modelId, kind)}.part`;
}

const PACK_FILE_NAME = new RegExp(`^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})-(${ON_DEVICE_ARTIFACT_KINDS.join("|")})\\.gguf(\\.part)?$`, "i");

export function isPackFileName(fileName) {
  return PACK_FILE_NAME.test(fileName);
}

function activeArtifacts(model) {
  return model.artifacts.filter((artifact) => artifact.status === "active");
}

function sumBytes(artifacts) {
  return artifacts.reduce((sum, artifact) => sum + artifact.bytes, 0);
}

function recordEntry(model) {
  const active = activeArtifacts(model);
  return {
    label: model.label,
    license: model.license,
    bytes: sumBytes(active),
    kinds: active.map((artifact) => artifact.kind),
    artifacts: {}
  };
}

export function createPackManager({ files, startDownload, isPauseState, resumesPartFiles = false, onFailure = () => {
}, installed, pauses, now = () => new Date(), verifySignature, onSignatureFailure, isRevoked, versions, confirmDownload, onRemove }) {
  const listeners = new Set();
  let snapshot = { ready: false, models: {}, orphans: [] };
  let record = { models: {} };
  let pauseRecord = {};
  let models = [];
  let current = null;
  let installing = null;
  const removing = new Set();
  let removingAll = false;
  let versionRecord = {};
  let versionWrite = Promise.resolve();
  function observeVersion(modelId, version) {
    if (!versions || version <= (versionRecord[modelId] ?? 0))
      return;
    versionRecord = { ...versionRecord, [modelId]: version };
    const next = versionRecord;
    versionWrite = versionWrite.then(() => versions.write(next)).catch(() => {
    });
  }
  function entryFailure(modelId, kind, facts) {
    if (isRevoked?.(facts.sha256))
      return "revoked";
    if (!verifySignature)
      return null;
    const { signature, keyId, version, configHash } = facts;
    if (!signature || !keyId || version === void 0 || configHash === void 0)
      return "signature";
    let holds = false;
    try {
      holds = verifySignature({
        modelId,
        kind,
        sha256: facts.sha256,
        size: facts.bytes,
        runtime: facts.runtime ?? "gguf",
        version,
        configHash
      }, signature, keyId);
    } catch {
      holds = false;
    }
    if (!holds)
      return "signature";
    if (versions && version < (versionRecord[modelId] ?? 0))
      return "rollback";
    return null;
  }
  function signatureHolds({ modelId, kind, facts, point }) {
    const cause = entryFailure(modelId, kind, facts);
    if (cause) {
      onSignatureFailure?.({ modelId, kind, keyId: facts.keyId ?? null, point, cause });
      return false;
    }
    if (facts.version !== void 0 && verifySignature)
      observeVersion(modelId, facts.version);
    return true;
  }
  function factsOf(model, artifact) {
    return { ...artifact, runtime: model.runtime, version: model.version, configHash: model.configHash };
  }
  function artifactSignatureHolds(model, artifact, point) {
    return signatureHolds({ modelId: model.modelId, kind: artifact.kind, facts: factsOf(model, artifact), point });
  }
  function publish(next) {
    snapshot = next;
    for (const listener of listeners)
      listener();
  }
  function setStatus(modelId, status) {
    publish({ ...snapshot, models: { ...snapshot.models, [modelId]: status } });
  }
  function modelOf(modelId) {
    return models.find((model) => model.modelId === modelId);
  }
  function isKnown(modelId) {
    return isModelId(modelId) && (modelOf(modelId) !== void 0 || Object.prototype.hasOwnProperty.call(record.models, modelId));
  }
  function intact(entry) {
    return entry && files.size(entry.fileName) === entry.bytes ? entry : null;
  }
  function verified(modelId, artifact) {
    const entry = record.models[modelId]?.artifacts[artifact.kind];
    if (!entry || entry.sha256 !== artifact.sha256 || entry.bytes !== artifact.bytes)
      return null;
    return intact(entry);
  }
  function collect(items, find) {
    const found = [];
    for (const item of items) {
      const file = find(item);
      if (!file)
        return null;
      found.push({ kind: item.kind, fileName: file.fileName, sha256: file.sha256 });
    }
    return found;
  }
  function recordedFiles(entry) {
    return collect(entry.kinds.map((kind) => ({ kind })), ({ kind }) => intact(entry.artifacts[kind]));
  }
  function completePart(modelId, artifact) {
    return files.size(partFileName(modelId, artifact.kind)) === artifact.bytes;
  }
  function receivedBytes(modelId, artifact) {
    if (completePart(modelId, artifact))
      return artifact.bytes;
    const part = partFileName(modelId, artifact.kind);
    const paused = pauseRecord[part]?.bytesWritten ?? 0;
    return resumesPartFiles ? Math.min(artifact.bytes, Math.max(files.size(part), paused)) : paused;
  }
  function derive(model) {
    const active = activeArtifacts(model);
    const bytesTotal = sumBytes(active);
    if (active.length > 0 && active.every((artifact) => verified(model.modelId, artifact))) {
      return { status: "installed", bytesTotal };
    }
    const bytesDone = bytesReceived(model);
    return bytesDone > 0 ? { status: "paused", bytesDone, bytesTotal } : { status: "missing", bytesTotal };
  }
  function bytesReceived(model) {
    return activeArtifacts(model).reduce((sum, artifact) => sum + (verified(model.modelId, artifact) ? artifact.bytes : receivedBytes(model.modelId, artifact)), 0);
  }
  function failedStatus(model, reason, bytesTotal) {
    const bytesDone = bytesReceived(model);
    return bytesDone > 0 ? { status: "failed", reason, bytesTotal, bytesDone } : { status: "failed", reason, bytesTotal };
  }
  function deriveOrphan(modelId, entry) {
    const bytesTotal = entry.bytes;
    if (recordedFiles(entry))
      return { status: "installed", bytesTotal };
    const bytesDone = entry.kinds.reduce((sum, kind) => {
      const file = intact(entry.artifacts[kind]);
      return sum + (file ? file.bytes : receivedBytes(modelId, { kind, bytes: bytesTotal }));
    }, 0);
    return bytesDone > 0 ? { status: "paused", bytesDone, bytesTotal } : { status: "missing", bytesTotal };
  }
  function live(modelId, reset) {
    const status = modelId === reset ? void 0 : snapshot.models[modelId];
    const keep = status && (status.status === "downloading" || status.status === "verifying" || status.status === "failed");
    return keep ? status : void 0;
  }
  function refresh(reset) {
    const next = {};
    for (const model of models) {
      next[model.modelId] = live(model.modelId, reset) ?? derive(model);
    }
    const orphans = [];
    for (const [modelId, entry] of Object.entries(record.models)) {
      if (modelId in next)
        continue;
      next[modelId] = live(modelId, reset) ?? deriveOrphan(modelId, entry);
      orphans.push({ modelId, label: entry.label, license: entry.license });
    }
    publish({ ready: true, models: next, orphans });
  }
  async function recheck(modelId, hash, openFiles) {
    const entry = record.models[modelId];
    if (!entry)
      return;
    let artifacts = entry.artifacts;
    let reason = null;
    const drop = (kind, fileName) => {
      files.remove(fileName);
      const { [kind]: _dropped, ...rest } = artifacts;
      artifacts = rest;
    };
    for (const kind of entry.kinds) {
      const file = intact(artifacts[kind]);
      if (!file)
        continue;
      if (!signatureHolds({ modelId, kind, facts: file, point: "load" })) {
        reason = "signature";
      } else if (hash && await digestOf(file.fileName, openFiles) !== file.sha256) {
        reason ??= "checksum";
      } else {
        continue;
      }
      drop(kind, file.fileName);
    }
    if (hash) {
      for (const kind of entry.kinds) {
        const file = intact(artifacts[kind]);
        if (!file || signatureHolds({ modelId, kind, facts: file, point: "load" }))
          continue;
        reason = "signature";
        drop(kind, file.fileName);
      }
    }
    if (artifacts === entry.artifacts || reason === null)
      return;
    record = { models: { ...record.models, [modelId]: { ...entry, artifacts } } };
    await installed.write(record);
    if (reason === "checksum")
      onFailure({ modelId, reason });
    setStatus(modelId, { status: "failed", reason, bytesTotal: entry.bytes });
  }
  function digestOf(fileName, openFiles) {
    const viaOpen = openFiles && Object.hasOwn(openFiles, fileName) ? openFiles[fileName] : void 0;
    return viaOpen ? viaOpen() : files.digestHex(fileName);
  }
  async function forgetPause(fileName) {
    if (!(fileName in pauseRecord))
      return;
    const { [fileName]: _dropped, ...rest } = pauseRecord;
    pauseRecord = rest;
    await pauses.write(pauseRecord);
  }
  async function download(model, artifact, bytesBefore) {
    if (completePart(model.modelId, artifact))
      return "complete";
    const part = partFileName(model.modelId, artifact.kind);
    const bytesTotal = sumBytes(activeArtifacts(model));
    const entry = {
      modelId: model.modelId,
      part,
      handle: null,
      bytesWritten: 0,
      cancelled: false
    };
    try {
      entry.handle = startDownload({
        url: artifact.url,
        destination: part,
        bytes: artifact.bytes,
        resume: pauseRecord[part]?.state ?? null,
        onProgress: (bytesWritten) => {
          if (current !== entry)
            return;
          entry.bytesWritten = bytesWritten;
          setStatus(model.modelId, { status: "downloading", bytesDone: bytesBefore + bytesWritten, bytesTotal });
        }
      });
      current = entry;
      return await entry.handle.done;
    } catch (error) {
      if (entry.cancelled)
        return "cancelled";
      onFailure({ modelId: model.modelId, kind: artifact.kind, reason: "download", error });
      await forgetPause(part);
      return "download";
    } finally {
      if (current === entry)
        current = null;
    }
  }
  async function fetchArtifact(model, artifact, bytesBefore) {
    const part = partFileName(model.modelId, artifact.kind);
    const final = artifactFileName(model.modelId, artifact.kind);
    const outcome = await download(model, artifact, bytesBefore);
    if (outcome !== "complete")
      return outcome;
    await forgetPause(part);
    setStatus(model.modelId, { status: "verifying", bytesTotal: sumBytes(activeArtifacts(model)) });
    if (files.size(part) !== artifact.bytes || await files.digestHex(part) !== artifact.sha256) {
      files.remove(part);
      onFailure({ modelId: model.modelId, kind: artifact.kind, reason: "checksum" });
      return "checksum";
    }
    if (!artifactSignatureHolds(model, artifact, "before_rename")) {
      files.remove(part);
      return "signature";
    }
    files.remove(final);
    await files.move(part, final);
    const entry = record.models[model.modelId] ?? recordEntry(model);
    record = {
      models: {
        ...record.models,
        [model.modelId]: {
          ...entry,
          artifacts: {
            ...entry.artifacts,
            [artifact.kind]: {
              fileName: final,
              sha256: artifact.sha256,
              bytes: artifact.bytes,
              verifiedAt: now().toISOString(),
              ...artifact.signature && artifact.keyId ? {
                runtime: model.runtime ?? "gguf",
                signature: artifact.signature,
                keyId: artifact.keyId,
                ...model.version !== void 0 ? { version: model.version } : {},
                ...model.configHash !== void 0 ? { configHash: model.configHash } : {}
              } : {}
            }
          }
        }
      }
    };
    await installed.write(record);
    return "verified";
  }
  async function install(modelId) {
    if (!isModelId(modelId))
      return "skipped";
    const model = modelOf(modelId);
    if (!model || !snapshot.ready || current !== null || installing !== null || removingAll || removing.has(modelId)) {
      return "skipped";
    }
    installing = { modelId, removed: false };
    try {
      return await installModel(model);
    } finally {
      installing = null;
    }
  }
  async function installModel(model) {
    const modelId = model.modelId;
    const active = activeArtifacts(model);
    const bytesTotal = sumBytes(active);
    const removed = () => installing?.removed === true;
    if (!active.every((artifact) => artifactSignatureHolds(model, artifact, "manifest"))) {
      for (const artifact of active) {
        const part = partFileName(modelId, artifact.kind);
        files.remove(part);
        await forgetPause(part);
      }
      setStatus(modelId, { status: "failed", reason: "signature", bytesTotal });
      return "failed";
    }
    if (confirmDownload && active.some((artifact) => !verified(modelId, artifact))) {
      const question = { modelId, label: model.label, license: model.license, bytes: bytesTotal };
      if (!await confirmDownload(question) || removed())
        return "cancelled";
    }
    const pending = active.filter((artifact) => !verified(modelId, artifact));
    const received = pending.reduce((sum, artifact) => sum + receivedBytes(modelId, artifact), 0);
    if (files.availableBytes() < sumBytes(pending) - received + RESERVED_DISK_BYTES) {
      onFailure({ modelId, reason: "no_room" });
      setStatus(modelId, failedStatus(model, "no_room", bytesTotal));
      return "failed";
    }
    if (!(modelId in record.models)) {
      record = { models: { ...record.models, [modelId]: recordEntry(model) } };
      await installed.write(record);
    }
    if (removed())
      return "cancelled";
    if (pending.length === 0) {
      setStatus(modelId, derive(model));
      return "skipped";
    }
    let bytesBefore = bytesTotal - sumBytes(pending);
    setStatus(modelId, { status: "downloading", bytesDone: bytesBefore + received, bytesTotal });
    for (const artifact of pending) {
      const outcome = await fetchArtifact(model, artifact, bytesBefore).catch((error) => {
        onFailure({ modelId, kind: artifact.kind, reason: "storage", error });
        return "storage";
      });
      if (outcome === "cancelled" || removed()) {
        if (removed())
          refresh(modelId);
        return "cancelled";
      }
      if (outcome === "paused") {
        setStatus(modelId, derive(model));
        return "paused";
      }
      if (outcome !== "verified") {
        setStatus(modelId, failedStatus(model, outcome, bytesTotal));
        return "failed";
      }
      bytesBefore += artifact.bytes;
    }
    const next = derive(model);
    setStatus(modelId, next);
    return next.status === "installed" ? "verified" : "failed";
  }
  function installedFiles(modelId) {
    const model = modelOf(modelId);
    if (model) {
      const active = activeArtifacts(model);
      return active.length > 0 ? collect(active, (artifact) => verified(modelId, artifact)) : null;
    }
    const entry = record.models[modelId];
    return entry ? recordedFiles(entry) : null;
  }
  async function remove(modelId) {
    if (!isKnown(modelId))
      return;
    if (installing?.modelId === modelId)
      installing.removed = true;
    removing.add(modelId);
    try {
      await removeFiles(modelId);
    } finally {
      removing.delete(modelId);
    }
  }
  async function removeFiles(modelId) {
    if (current?.modelId === modelId) {
      const handle = current.handle;
      current.cancelled = true;
      handle?.cancel();
      current = null;
      await handle?.done.catch(() => {
      });
    }
    for (const kind of ON_DEVICE_ARTIFACT_KINDS) {
      for (const fileName of [artifactFileName(modelId, kind), partFileName(modelId, kind)]) {
        files.remove(fileName);
        await forgetPause(fileName);
      }
    }
    await onRemove?.(modelId);
    if (modelId in record.models) {
      const { [modelId]: _dropped, ...rest } = record.models;
      record = { models: rest };
      await installed.write(record);
    }
    refresh(modelId);
  }
  return {
    subscribe: (listener) => {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    getSnapshot: () => snapshot,
    load: async () => {
      record = parseInstalledRecord(await installed.read().catch(() => null));
      pauseRecord = parsePauseRecord(await pauses.read().catch(() => null), isPauseState);
      if (versions) {
        const stored = parseVersionRecord(await versions.read().catch(() => null));
        for (const [modelId, version] of Object.entries(versionRecord)) {
          stored[modelId] = Math.max(stored[modelId] ?? 0, version);
        }
        versionRecord = stored;
      }
      for (const modelId of Object.keys(record.models))
        await recheck(modelId, false);
      refresh();
    },
    sync: (next) => {
      models = next;
      for (const model of next) {
        if (model.version === void 0 || !verifySignature)
          continue;
        const active = activeArtifacts(model);
        if (active.length > 0 && active.every((artifact) => !entryFailure(model.modelId, artifact.kind, factsOf(model, artifact)))) {
          observeVersion(model.modelId, model.version);
        }
      }
      if (snapshot.ready)
        refresh();
    },
    install,
    installAll: async () => {
      for (const model of models) {
        if (snapshot.models[model.modelId]?.status === "installed")
          continue;
        await install(model.modelId);
        if (snapshot.models[model.modelId]?.status !== "installed")
          return;
      }
    },
    pause: async (modelId) => {
      const entry = current;
      if (!isModelId(modelId) || !entry || entry.modelId !== modelId || !entry.handle)
        return;
      const state = await entry.handle.pause();
      pauseRecord = { ...pauseRecord, [entry.part]: { state, bytesWritten: entry.bytesWritten } };
      await pauses.write(pauseRecord);
    },
    remove,
    removeAll: async () => {
      removingAll = true;
      try {
        for (const modelId of Object.keys(snapshot.models))
          await remove(modelId);
      } finally {
        removingAll = false;
      }
    },
    installedFiles,
    verifyInstalled: async (modelId, openFiles) => {
      await recheck(modelId, true, openFiles);
      return installedFiles(modelId);
    }
  };
}
