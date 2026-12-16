// Extracted from the official Arena desktop asar sources (Arena 2026.1208.2),
// src/on-device/model-keyring.ts - logic verbatim.
//
// The public keys below are the ones shipped in the official build's bundle
// (placeholder test keys); model manifests are signed by Arena's CI with the
// matching private keys, and every artifact signature is verified against this
// keyring before a model is installed or loaded.

import crypto from "node:crypto";
import { revocationSignaturePayload } from "../common/model-revocation.mjs";
import { modelSignaturePayload, modelSignatureSchema } from "../common/model-signature.mjs";

export const MODEL_SIGNING_KEYRING = {
  "test-placeholder-current": "mBG1CGshddRwTbqoJ5CvuS/k9CLrclkudVH9+fTFnzs=",
  // PLACEHOLDER, replace
  "test-placeholder-next": "nLsGA1iXZuOIk7Izyv/DXJgAYm3mrEdl6RMH/li7ltY="
  // PLACEHOLDER, replace
};

const TEST_KEY_ID_PREFIX = "test-";

function isTestKeyId(keyId) {
  return keyId.startsWith(TEST_KEY_ID_PREFIX);
}

function testKeyIdsOf(keyring = MODEL_SIGNING_KEYRING) {
  return Object.keys(keyring).filter(isTestKeyId);
}

function publicKeyOf(base64) {
  const raw = Buffer.from(base64, "base64");
  if (raw.length !== 32) return null;
  try {
    return crypto.createPublicKey({ key: { kty: "OKP", crv: "Ed25519", x: raw.toString("base64url") }, format: "jwk" });
  } catch {
    return null;
  }
}

export function createKeyringVerifier(keyring, { allowTestKeys = false, isRevokedKey = () => false }) {
  const keys = new Map();
  for (const [keyId, base64] of Object.entries(keyring)) {
    if (!allowTestKeys && isTestKeyId(keyId)) continue;
    const key = publicKeyOf(base64);
    if (key) keys.set(keyId, key);
  }
  return (payload, signature, keyId) => {
    const key = Object.hasOwn(keyring, keyId) && !isRevokedKey(keyId) ? keys.get(keyId) : void 0;
    if (!key || !modelSignatureSchema.safeParse(signature).success) return false;
    try {
      return crypto.verify(null, payload(), key, Buffer.from(signature, "base64"));
    } catch {
      return false;
    }
  };
}

export function createModelSignatureVerifier(keyring = MODEL_SIGNING_KEYRING, options = {}) {
  const verifyBytes = createKeyringVerifier(keyring, options);
  return (entry, signature, keyId) => verifyBytes(() => modelSignaturePayload(entry), signature, keyId);
}

export function createRevocationSignatureVerifier(keyring = MODEL_SIGNING_KEYRING, options = {}) {
  const verifyBytes = createKeyringVerifier(keyring, options);
  return ({ document, signature, keyId }) => verifyBytes(() => revocationSignaturePayload(document), signature, keyId);
}
