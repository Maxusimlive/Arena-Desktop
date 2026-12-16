// Extracted from the official Arena desktop asar sources (Arena 2026.1208.2),
// src/on-device/model-revocations.ts - logic verbatim.

import { parseSignedRevocationDocument } from "../common/model-revocation.mjs";

export const MODEL_REVOCATIONS = new Set([]);

export function isRevokedModelHash(sha256, revocations = MODEL_REVOCATIONS) {
  return revocations.has(sha256.toLowerCase());
}

export function createRevocationStore({ storage, verifySignature, environment }) {
  let stored = null;
  let hashes = new Set();
  let keyIds = new Set();
  let loading = null;
  let unsaved = false;
  function keep(signed) {
    stored = signed;
    hashes = new Set(signed.document.artifacts.map((artifact) => artifact.sha256));
    keyIds = new Set(signed.document.keyIds);
  }
  async function read() {
    let value;
    try {
      value = await storage.read();
    } catch (error) {
      console.error("[on-device] the stored revocation document cannot be read; only the built-in list applies", error);
      return;
    }
    if (value === null) return;
    const signed = parseSignedRevocationDocument(value);
    if (!signed) {
      console.error("[on-device] the stored revocation document is damaged; only the built-in list applies");
      return;
    }
    if (signed.document.environment !== environment) return;
    keep(signed);
  }
  const load = () => loading ??= read();
  async function save(signed) {
    try {
      await storage.write(signed);
      unsaved = false;
    } catch (error) {
      unsaved = true;
      console.error("[on-device] the revocation document cannot be stored", error);
    }
  }
  return {
    load,
    accept: async (value) => {
      await load();
      if (value === void 0 || value === null) return { status: "absent" };
      const signed = parseSignedRevocationDocument(value);
      if (!signed) return { status: "refused", reason: "bad_shape" };
      if (stored && JSON.stringify(signed) === JSON.stringify(stored)) {
        if (unsaved) await save(stored);
        return { status: "current" };
      }
      if (signed.document.environment !== environment) return { status: "refused", reason: "wrong_environment" };
      if (keyIds.has(signed.keyId)) return { status: "refused", reason: "revoked_key" };
      if (!verifySignature(signed)) return { status: "refused", reason: "bad_signature" };
      if (signed.document.version <= (stored?.document.version ?? 0)) return { status: "refused", reason: "rollback" };
      keep(signed);
      await save(signed);
      return { status: "accepted", version: signed.document.version };
    },
    isRevokedHash: (sha256) => hashes.has(sha256.toLowerCase()),
    isRevokedKey: (keyId) => keyIds.has(keyId)
  };
}
