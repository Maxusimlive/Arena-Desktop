// Extracted from the official Arena desktop asar sources (Arena 2026.1208.2),
// packages/common/dist/on-device/offline-agreement.js - logic verbatim.

import zod from "../vendor/zod.mjs";

const FIRST_SCOPE_NOTICE_VERSION = "2026-11-02";
export const OFFLINE_SCOPE_NOTICE_VERSION = "2026-11-05";
export const DESKTOP_OFFLINE_SCOPE_NOTICE_VERSION = "2026-11-20";

const OfflineModelAgreementSchema = zod.z.object({
  modelId: zod.z.string(),
  /** The license name of the model at the Download, for example `Apache-2.0`. */
  license: zod.z.string(),
  /** ISO time of the Download. */
  agreedAt: zod.z.string(),
  /** The agreement text the user saw at that Download. */
  noticeVersion: zod.z.string()
});

const OfflineAgreementRecordSchema = zod.z.object({
  /** ISO time of the first agreement (the phone's switch, the desktop's first Download), or null after a revoke. */
  agreedAt: zod.z.string().nullable(),
  /** The license names the agreement covers, for example `Apache-2.0`: the catalog's on the phone, the downloaded models' on the desktop. */
  licenses: zod.z.array(zod.z.string()),
  /** The agreement text the user saw. */
  noticeVersion: zod.z.string().default(FIRST_SCOPE_NOTICE_VERSION),
  /** One entry per model the user downloaded (the desktop). A phone record has none. */
  models: zod.z.array(OfflineModelAgreementSchema).default([])
});

export function parseOfflineAgreementRecord(value) {
  const parsed = OfflineAgreementRecordSchema.safeParse(value);
  return parsed.success ? parsed.data : null;
}

const NOT_READY = {
  ready: false,
  agreedAt: null,
  licenses: [],
  noticeVersion: OFFLINE_SCOPE_NOTICE_VERSION,
  models: []
};

export function createOfflineAgreementStore(storage, now = () => new Date(), noticeVersion = OFFLINE_SCOPE_NOTICE_VERSION) {
  const listeners = new Set();
  let snapshot = { ...NOT_READY, noticeVersion };
  let userId = null;
  function publish(next) {
    snapshot = next;
    for (const listener of listeners)
      listener();
  }
  function write(record) {
    if (!snapshot.ready || userId === null)
      return;
    publish({ ready: true, ...record });
    void storage.write(userId, record).catch(() => void 0);
  }
  function writeModels(models) {
    write({
      agreedAt: snapshot.agreedAt ?? models[0]?.agreedAt ?? null,
      licenses: [...new Set(models.map((entry) => entry.license))],
      noticeVersion: snapshot.agreedAt === null ? noticeVersion : snapshot.noticeVersion,
      models: [...models]
    });
  }
  return {
    subscribe: (listener) => {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    getSnapshot: () => snapshot,
    load: async (nextUserId) => {
      if (nextUserId !== null && nextUserId === userId && snapshot.ready)
        return;
      userId = nextUserId;
      publish({ ...NOT_READY, noticeVersion });
      if (nextUserId === null)
        return;
      let record;
      try {
        record = await storage.read(nextUserId);
      } catch {
        return;
      }
      const parsed = parseOfflineAgreementRecord(record);
      if (userId !== nextUserId)
        return;
      publish(parsed ? { ready: true, ...parsed } : { ...NOT_READY, ready: true, noticeVersion });
    },
    agree: (licenses) => write({ agreedAt: now().toISOString(), licenses: [...licenses], noticeVersion, models: [] }),
    revoke: () => write({ agreedAt: null, licenses: [], noticeVersion, models: [] }),
    agreeModel: (modelId, license) => writeModels([
      ...snapshot.models.filter((entry) => entry.modelId !== modelId),
      { modelId, license, agreedAt: now().toISOString(), noticeVersion }
    ]),
    revokeModel: (modelId) => writeModels(snapshot.models.filter((entry) => entry.modelId !== modelId)),
    revokeAllModels: () => writeModels([])
  };
}
