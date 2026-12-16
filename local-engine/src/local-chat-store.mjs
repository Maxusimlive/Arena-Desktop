// Extracted from the official Arena desktop asar sources (Arena 2026.1208.2),
// src/on-device/local-chat-store.ts - logic verbatim.

import fs from "node:fs/promises";
import path from "node:path";
import { localChatRecordSchema, LOCAL_CHAT_MAX_SAVED, LOCAL_CHAT_MAX_USERS } from "../common/local-chat.mjs";

const UUID = /^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$/;

const ENCRYPTED_EXTENSION = ".chat";
const PLAIN_EXTENSION = ".json";

function hasErrorCode(error, code) {
  return typeof error === "object" && error !== null && "code" in error && error.code === code;
}

const isMissingFile = (error) => hasErrorCode(error, "ENOENT");

function canonicalUserId(userId) {
  if (!UUID.test(userId)) throw new Error("The user id is not a valid record name.");
  return userId.toLowerCase();
}

const summaryOf = ({ messages: _messages, ...summary }) => summary;
const isNewer = (a, b) => a.revision > b.revision || a.revision === b.revision && a.updatedAt > b.updatedAt;

export function createLocalChatStore({
  dir,
  cipher: cipherOf,
  log
}) {
  const indexes = new Map();
  const deleted = new Set();
  const deletedKey = (userId, chatId) => `${userId}/${chatId}`;
  let cipherReady = null;
  const getCipher = () => cipherReady ??= cipherOf().catch((error) => {
    cipherReady = null;
    console.error("[local-chats] the encryption of the saved local chats did not start", error);
    throw error;
  });
  let queue = Promise.resolve();
  const inOrder = (run) => {
    const next = queue.then(run, run);
    queue = next.catch(() => void 0);
    return next;
  };
  const userDir = (userId) => path.join(dir, userId);
  const fileOf = (userId, chatId, extension) => path.join(userDir(userId), `${chatId}${extension}`);
  const decode = async (data, cipher) => {
    let text = data.toString("utf8");
    let shouldReEncrypt = false;
    if (cipher) ({ text, shouldReEncrypt } = await cipher.decrypt(data));
    const parsed = localChatRecordSchema.safeParse(JSON.parse(text));
    return parsed.success ? { record: parsed.data, shouldReEncrypt } : null;
  };
  const readRecord = async (file, extension) => {
    const fail = (error) => {
      if (!isMissingFile(error)) log(`[local-chats] a chat file did not read: ${path.basename(file)}`);
      return null;
    };
    let data;
    try {
      data = await fs.readFile(file);
    } catch (error) {
      return fail(error);
    }
    const encrypted = extension === ENCRYPTED_EXTENSION;
    const cipher = encrypted ? await getCipher() : null;
    if (encrypted && !cipher) return null;
    try {
      return await decode(data, cipher);
    } catch (error) {
      return fail(error);
    }
  };
  const readLatest = async (userId, chatId) => {
    const encrypted = await readRecord(fileOf(userId, chatId, ENCRYPTED_EXTENSION), ENCRYPTED_EXTENSION);
    const plain = await readRecord(fileOf(userId, chatId, PLAIN_EXTENSION), PLAIN_EXTENSION);
    if (!encrypted || !plain) return encrypted ?? plain;
    return isNewer(plain.record, encrypted.record) ? plain : encrypted;
  };
  const writeRecord = async (userId, chat) => {
    const cipher = await getCipher();
    const extension = cipher ? ENCRYPTED_EXTENSION : PLAIN_EXTENSION;
    const file = fileOf(userId, chat.id, extension);
    const json = JSON.stringify(chat);
    await fs.mkdir(userDir(userId), { recursive: true });
    await fs.writeFile(`${file}.tmp`, cipher ? await cipher.encrypt(json) : json);
    await fs.rename(`${file}.tmp`, file);
    if (cipher) await fs.rm(fileOf(userId, chat.id, PLAIN_EXTENSION), { force: true });
  };
  const commit = async (userId, index, chat) => {
    if (!index.has(chat.id) && index.size >= LOCAL_CHAT_MAX_SAVED) {
      throw new Error("The user has the most local chats this computer keeps.");
    }
    if (index.size === 0 && await userCount(userId) >= LOCAL_CHAT_MAX_USERS) {
      throw new Error("This computer keeps local chats for the most accounts it can.");
    }
    const next = { ...chat, revision: chat.revision + 1 };
    await writeRecord(userId, next);
    index.set(next.id, summaryOf(next));
    return { status: "saved", revision: next.revision };
  };
  const userCount = async (userId) => {
    try {
      const entries = await fs.readdir(dir, { withFileTypes: true });
      return entries.filter((entry) => entry.isDirectory() && entry.name !== userId).length;
    } catch (error) {
      if (isMissingFile(error)) return 0;
      throw error;
    }
  };
  const removeEmptyUserDir = async (userId) => {
    try {
      await fs.rmdir(userDir(userId));
    } catch (error) {
      if (!isMissingFile(error) && !hasErrorCode(error, "ENOTEMPTY") && !hasErrorCode(error, "EEXIST")) {
        log("[local-chats] the empty folder of an account did not go");
      }
    }
  };
  const indexOf = async (userId) => {
    const cached = indexes.get(userId);
    if (cached) return cached;
    const index = new Map();
    let names = [];
    try {
      names = await fs.readdir(userDir(userId));
    } catch (error) {
      if (!isMissingFile(error)) throw error;
    }
    for (const name of names) {
      const extension = path.extname(name);
      if (extension !== ENCRYPTED_EXTENSION && extension !== PLAIN_EXTENSION) continue;
      const decoded = await readRecord(path.join(userDir(userId), name), extension);
      if (!decoded || `${decoded.record.id}${extension}` !== name) continue;
      const kept = index.get(decoded.record.id);
      if (!kept || isNewer(decoded.record, kept)) index.set(decoded.record.id, summaryOf(decoded.record));
    }
    indexes.set(userId, index);
    return index;
  };
  return {
    list: (anyUserId) => inOrder(async () => {
      const index = await indexOf(canonicalUserId(anyUserId));
      return [...index.values()].sort((a, b) => b.updatedAt - a.updatedAt);
    }),
    read: (anyUserId, chatId) => inOrder(async () => {
      const userId = canonicalUserId(anyUserId);
      if (!UUID.test(chatId) || !(await indexOf(userId)).has(chatId)) return null;
      const decoded = await readLatest(userId, chatId);
      if (decoded?.shouldReEncrypt) await writeRecord(userId, decoded.record);
      return decoded?.record ?? null;
    }),
    save: (anyUserId, chat) => inOrder(async () => {
      const userId = canonicalUserId(anyUserId);
      const index = await indexOf(userId);
      if (deleted.has(deletedKey(userId, chat.id))) return { status: "deleted" };
      const saved = index.get(chat.id);
      if (!saved) return chat.revision === 0 ? commit(userId, index, chat) : { status: "deleted" };
      if (saved.revision !== chat.revision) return { status: "stale" };
      return commit(userId, index, chat);
    }),
    restore: (anyUserId, chat) => inOrder(async () => {
      const userId = canonicalUserId(anyUserId);
      const index = await indexOf(userId);
      if (index.has(chat.id)) return { status: "stale" };
      const result = await commit(userId, index, chat);
      deleted.delete(deletedKey(userId, chat.id));
      return result;
    }),
    remove: (anyUserId, chatId) => inOrder(async () => {
      const userId = canonicalUserId(anyUserId);
      if (!UUID.test(chatId)) return;
      const index = await indexOf(userId);
      deleted.add(deletedKey(userId, chatId));
      await fs.rm(fileOf(userId, chatId, ENCRYPTED_EXTENSION), { force: true });
      await fs.rm(fileOf(userId, chatId, PLAIN_EXTENSION), { force: true });
      index.delete(chatId);
      if (index.size === 0) await removeEmptyUserDir(userId);
    })
  };
}
