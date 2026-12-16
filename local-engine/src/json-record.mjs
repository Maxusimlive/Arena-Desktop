// Extracted from the official Arena desktop asar sources (Arena 2026.1208.2),
// src/on-device/json-record.ts - logic verbatim.

import fs from "node:fs/promises";
import path from "node:path";

async function readJson(file) {
  try {
    return JSON.parse(await fs.readFile(file, "utf8"));
  } catch (error) {
    if (isMissingFile(error)) return null;
    throw error;
  }
}

const writes = new Map();

async function writeJson(file, value) {
  const text = JSON.stringify(value);
  const previous = writes.get(file) ?? Promise.resolve();
  const write = previous.catch(() => void 0).then(() => replaceFile(file, text));
  writes.set(file, write);
  const forget = () => {
    if (writes.get(file) === write) writes.delete(file);
  };
  write.then(forget, forget);
  return write;
}

async function replaceFile(file, text) {
  await fs.mkdir(path.dirname(file), { recursive: true });
  const temporary = `${file}.tmp`;
  await fs.writeFile(temporary, text);
  await fs.rename(temporary, file);
}

function isMissingFile(error) {
  return typeof error === "object" && error !== null && "code" in error && error.code === "ENOENT";
}

export function createJsonRecordFile(dir, name) {
  const file = path.join(dir, `${name}.json`);
  return {
    read: () => readJson(file),
    write: (value) => writeJson(file, value)
  };
}

const USER_ID = /^[0-9a-fA-F-]{1,64}$/;

export function createJsonUserRecordFile(dir, name) {
  const fileOf = (userId) => {
    if (!USER_ID.test(userId)) throw new Error("The user id is not a valid record name.");
    return path.join(dir, name, `${userId}.json`);
  };
  return {
    read: async (userId) => readJson(fileOf(userId)),
    write: async (userId, value) => writeJson(fileOf(userId), value)
  };
}
