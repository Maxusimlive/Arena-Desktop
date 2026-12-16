// Arena Desktop — local model engine service.
//
// This is the binding layer around the engine extracted from the official
// Arena desktop (asar sources, Arena 2026.1208.2). The engine modules in
// ./src and ./common are the official code, unmodified in logic; only the
// Electron-facing edges are re-provided here:
//
//   - Electron `app.getPath("userData")`        -> ARENA_ENGINE_USER_DATA_DIR
//   - Electron `ipcMain` channels                -> JSON lines on stdio
//   - Electron session download guard            -> fetch-level guard (same rule)
//   - Electron analytics capture                 -> telemetry events on stdio
//   - the app's chat cipher (keyring)           -> local at-rest AES-256-GCM key
//
// The service speaks one JSON object per line on stdout:
//   request:  {"id": <string>, "method": <string>, "params": {...}}
//   response: {"id": <string>, "ok": true, "result": {...}}
//            {"id": <string>, "ok": false, "error": {"code": ..., "message": ...}}
//   event:    {"event": <string>, ...payload}
//
// The native inference helper (arena-inference-helper, a llama.cpp build) is
// not part of the asar sources; it ships inside the official installer. Point
// ARENA_INFERENCE_HELPER_DIR at it (or drop the binaries into ./resources/
// inference/) and the engine loads and answers for real. Without it every
// load reports `engine-unavailable`, exactly as the official shell does when
// the binaries are absent.

import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import readline from "node:readline";
import { fileURLToPath } from "node:url";

import { createOnDeviceHost, onDeviceIpcHandlers } from "./src/host.mjs";
import { createLocalChatEngine, LocalEngineError } from "./src/local-chat-engine.mjs";
import { createHelperModelLoader } from "./src/helper-model-loader.mjs";
import { createInferenceService, InferenceError } from "./src/inference/inference-service.mjs";
import { createModelLaunch, } from "./src/inference/model-launch.mjs";
import { helperPathsOf, helperBinariesExist } from "./src/inference/helper-launcher.mjs";
import { inferenceIpcHandlers, pageErrorCodeOf } from "./src/inference/ipc.mjs";
import { createRemoveAll } from "./src/remove-all.mjs";
import { createLocalModelTelemetry } from "./src/local-model-telemetry.mjs";
import { createSignedInUser } from "./src/signed-in-user.mjs";
import { isAllowedDownloadUrl } from "./common/download-hosts.mjs";
import { localChatRequestSchema } from "./common/local-chat.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));

// Everything the engine logs must stay off stdout: stdout is the RPC channel.
console.log = (...args) => console.error(...args);

function envFlag(name, defaultValue = false) {
  const value = process.env[name];
  if (value === undefined || value === "") return defaultValue;
  return !["0", "false", "no", "off"].includes(value.toLowerCase());
}

// ---------------------------------------------------------------------------
// Configuration (bindings)
// ---------------------------------------------------------------------------

const userDataDir = process.env.ARENA_ENGINE_USER_DATA_DIR;
if (!userDataDir) {
  console.error("[engine] ARENA_ENGINE_USER_DATA_DIR is required");
  process.exit(2);
}
const appVersion = process.env.ARENA_ENGINE_APP_VERSION || "0.0.0";
const webUrl = process.env.ARENA_ENGINE_WEB_URL || "https://arena.ai";
// The engine itself refuses Linux (CX-3271); the override exists so the
// engine code paths can be exercised on any development machine.
const platform = process.env.ARENA_ENGINE_PLATFORM || process.platform;
const allowTestKeys = envFlag("ARENA_ENGINE_ALLOW_TEST_KEYS");

function devIdleTimeoutMs() {
  const value = Number(process.env.ARENA_LOCAL_MODEL_IDLE_MS);
  return Number.isFinite(value) && value > 0 ? value : void 0;
}

// ---------------------------------------------------------------------------
// Fetch-level download guard (the official shell guards an Electron session's
// webRequest; the same rule applied at the fetch boundary)
// ---------------------------------------------------------------------------

const MAX_DOWNLOAD_REDIRECTS = 5;
// The official shell fetches through Electron's net stack; a plain Node fetch
// needs its own bound so an unreachable host cannot hang a request forever.
const FETCH_TIMEOUT_MS = 30e3;

async function guardedFetch(url, init = {}) {
  let hops = 0;
  let current = url;
  for (; ; ) {
    if (!isAllowedDownloadUrl(current)) {
      throw new Error(`The download URL is not https on an allowed host: ${current}`);
    }
    if (hops > MAX_DOWNLOAD_REDIRECTS) {
      throw new Error("The download redirected too many times.");
    }
    const response = await fetch(current, { ...init, redirect: "manual", signal: AbortSignal.timeout(FETCH_TIMEOUT_MS) });
    const status = response.status;
    if (status >= 300 && status < 400) {
      const location = response.headers.get("location");
      response.body?.cancel?.().catch(() => void 0);
      if (!location) {
        throw new Error(`The download answered ${status} without a location.`);
      }
      current = new URL(location, current).toString();
      hops += 1;
      continue;
    }
    return response;
  }
}

// ---------------------------------------------------------------------------
// Chat cipher (binding): the official shell encrypts saved local chats with a
// key from its keyring. Here a local at-rest key is generated once next to the
// user data and used with AES-256-GCM; without a key the store falls back to
// plain records, which the engine supports.
// ---------------------------------------------------------------------------

function createChatCipher(userData) {
  const keyFile = path.join(userData, "on-device-chat-key");
  let key = null;
  try {
    key = fs.readFileSync(keyFile);
  } catch {
    key = crypto.randomBytes(32);
    try {
      fs.mkdirSync(userData, { recursive: true });
      fs.writeFileSync(keyFile, key, { mode: 0o600 });
    } catch (error) {
      console.error("[engine] cannot store the local chat key; chats stay unencrypted", error);
      key = null;
    }
  }
  if (!key || key.length !== 32) return async () => null;
  return async () => ({
    encrypt: async (text) => {
      const nonce = crypto.randomBytes(12);
      const cipher = crypto.createCipheriv("aes-256-gcm", key, nonce);
      const body = Buffer.concat([cipher.update(text, "utf8"), cipher.final()]);
      const tag = cipher.getAuthTag();
      return Buffer.concat([nonce, tag, body]);
    },
    decrypt: async (data) => {
      const nonce = data.subarray(0, 12);
      const tag = data.subarray(12, 28);
      const body = data.subarray(28);
      const decipher = crypto.createDecipheriv("aes-256-gcm", key, nonce);
      decipher.setAuthTag(tag);
      return { text: Buffer.concat([decipher.update(body), decipher.final()]).toString("utf8"), shouldReEncrypt: false };
    }
  });
}

// ---------------------------------------------------------------------------
// RPC transport
// ---------------------------------------------------------------------------

const pending = new Map();
let nextId = 1;

function send(obj) {
  process.stdout.write(JSON.stringify(obj) + "\n");
}

function sendEvent(event, payload = {}) {
  send({ event, ...payload });
}

function reply(id, result) {
  send({ id, ok: true, result });
}

function replyError(id, code, message) {
  send({ id, ok: false, error: { code, message } });
}

function handleRpc(message) {
  const { id, method, params } = message;
  const settle = (fn) => {
    const entry = pending.get(id);
    if (entry) {
      pending.delete(id);
      fn(entry);
    }
  };
  try {
    const handler = handlers[method];
    if (!handler) throw new Error(`Unknown method '${method}'.`);
    Promise.resolve(handler(params ?? {})).then(
      (result) => settle((entry) => entry.resolve(result)),
      (error) => settle((entry) => entry.reject(error))
    );
  } catch (error) {
    settle((entry) => entry.reject(error));
  }
}

// ---------------------------------------------------------------------------
// Engine assembly (mirrors the official shell's wiring in src/main.ts)
// ---------------------------------------------------------------------------

const helperPaths = helperPathsOf({
  platform,
  isPackaged: false,
  env: process.env,
  execPath: process.execPath,
  resourcesPath: path.join(HERE, "resources")
});
// The official desktop gates availability on the platform (helpers ship only
// for Windows/macOS). Here helper presence decides: no binaries, no inference
// - engine-unavailable, exactly like the official shell without its binaries.
const engineAvailable = helperBinariesExist(helperPaths);

const telemetry = createLocalModelTelemetry({
  capture: (event) => sendEvent("telemetry", { event })
});

const signedInUser = process.env.ARENA_ENGINE_SIGNED_IN_USER_ID
  ? { userId: async () => process.env.ARENA_ENGINE_SIGNED_IN_USER_ID }
  : createSignedInUser({ webUrl, fetch: guardedFetch });

const host = createOnDeviceHost({
  userDataDir,
  appVersion,
  platform,
  webUrl,
  fetch: guardedFetch,
  fetchManifest: guardedFetch,
  signedInUserId: signedInUser.userId,
  askToDownload: askToDownload,
  chatCipher: createChatCipher(userDataDir),
  log: (line) => console.warn(line),
  reportFailure: (stage, code) => sendEvent("failure", { stage, code }),
  allowTestKeys
});

const inference = createInferenceService({
  // Only installed, verified models; any other id is refused and leaves no state (I-2).
  isKnownModel: (modelId) => host.manager.installedFiles(modelId) !== null,
  launch: createModelLaunch({ platform, paths: helperPaths, ...host.launchDeps }),
  idleTimeoutMs: devIdleTimeoutMs(),
  events: telemetry
});

const engine = createLocalChatEngine({
  load: createHelperModelLoader({
    service: inference,
    loadRecords: host.snapshot,
    available: engineAvailable
  }),
  onStatus: (status) => sendEvent("engine-status", { status })
});

const releaseModel = (modelId) => engine.release(modelId);

const removeAll = createRemoveAll({
  dir: host.modelsDir,
  snapshot: host.snapshot,
  manager: host.manager,
  release: releaseModel,
  forget: (modelId) => inference.forget(modelId),
  onOutcome: (outcome) => telemetry.onDeleteAll(outcome)
});

const ipcHandlers = inferenceIpcHandlers({
  service: inference,
  isAllowedSender: () => true,
  tokenChannel: "desktop:on-device-token",
  log: (line) => console.warn(line)
});

// The download question the pack manager asks before a download (CX-3452):
// the caller answers with the `download-answer` method.
const downloadQuestions = new Map();
let questionSeq = 1;

async function askToDownload(question) {
  const questionId = `q${questionSeq++}`;
  return new Promise((resolve) => {
    downloadQuestions.set(questionId, resolve);
    sendEvent("download-question", { questionId, question });
  });
}

function errorCodeOf(error) {
  if (error instanceof LocalEngineError) return error.code;
  if (error instanceof InferenceError) return error.code;
  return "failed";
}

// ---------------------------------------------------------------------------
// Methods (one per official channel)
// ---------------------------------------------------------------------------

const handlers = {
  ping: async () => ({ ok: true, platform, engineAvailable, appVersion }),

  info: async () => ({
    platform,
    engineAvailable,
    appVersion,
    webUrl,
    modelsDir: host.modelsDir,
    userDataDir,
    helperPaths
  }),

  snapshot: async () => host.snapshot(),
  deviceFacts: async () => host.deviceFacts(),
  manifest: async () => host.manifest(),

  install: async ({ modelId }) => host.manager.install(modelId),
  pause: async ({ modelId }) => host.manager.pause(modelId),
  remove: async ({ modelId }) => {
    await releaseModel(modelId);
    await host.manager.remove(modelId);
  },
  removeAll: async () => removeAll.run(),

  readAgreement: async ({ userId }) => host.agreements.read(userId),
  writeAgreement: async ({ userId, record }) => host.agreements.write(userId, record),

  prepare: async ({ modelId }) => engine.prepare(modelId),
  engineStatus: async () => engine.status(),

  chat: async (request) => {
    const parsed = localChatRequestSchema.safeParse(request);
    if (!parsed.success) throw new Error("The chat request has another shape.");
    const outcome = await engine.chat(parsed.data, (text) => {
      sendEvent("chat-chunk", { requestId: parsed.data.requestId, text });
    });
    return outcome;
  },

  chatStop: async ({ requestId }) => {
    engine.stop(requestId);
    return { status: "stopped" };
  },

  // The raw inference surface, same validation and page-facing codes as the
  // official IPC handlers (a synthetic event object stands in for Electron).
  generate: async (request) => {
    const event = {
      senderId: "engine-service",
      reply: (_channel, payload) => sendEvent("token", payload),
      onGone: () => () => {
      }
    };
    return ipcHandlers.generate(event, request);
  },
  cancel: async ({ requestId }) => {
    const event = { senderId: "engine-service" };
    ipcHandlers.cancel(event, requestId);
    return { status: "cancelled" };
  },

  downloadAnswer: async ({ questionId, answer }) => {
    const resolve = downloadQuestions.get(questionId);
    if (!resolve) throw new Error("The download question is gone.");
    downloadQuestions.delete(questionId);
    resolve(answer === true);
    return { answered: true };
  },

  setTelemetry: async ({ eligible }) => {
    telemetry.setEligible(Boolean(eligible));
    return { eligible: telemetry.eligible };
  },

  listChats: async ({ userId }) => host.chats.list(userId),
  readChat: async ({ userId, chatId }) => host.chats.read(userId, chatId),
  saveChat: async ({ userId, chat }) => host.chats.save(userId, chat),
  restoreChat: async ({ userId, chat }) => host.chats.restore(userId, chat),
  deleteChat: async ({ userId, chatId }) => host.chats.remove(userId, chatId),

  shutdown: async () => {
    inference.shutdown();
    return { status: "shutdown" };
  }
};

// ---------------------------------------------------------------------------
// Loop
// ---------------------------------------------------------------------------

const rl = readline.createInterface({ input: process.stdin, terminal: false });

rl.on("line", (line) => {
  const trimmed = line.trim();
  if (!trimmed) return;
  let message;
  try {
    message = JSON.parse(trimmed);
  } catch {
    replyError(null, "bad_frame", "The request is not JSON.");
    return;
  }
  if (!message || typeof message !== "object" || !message.id || !message.method) {
    replyError(null, "bad_frame", "The request has no id or method.");
    return;
  }
  const id = String(message.id);
  pending.set(id, { resolve: undefined, reject: undefined });
  const entry = pending.get(id);
  entry.resolve = (value) => reply(id, value);
  entry.reject = (error) => {
    const code = error instanceof InferenceError ? pageErrorCodeOf(error) : errorCodeOf(error);
    const messageText = error instanceof Error ? error.message : String(error);
    replyError(id, code || "failed", messageText);
  };
  handleRpc({ id, method: message.method, params: message.params });
});

rl.on("close", async () => {
  // Let requests that are already in flight finish before the service goes away.
  const deadline = Date.now() + 5000;
  while (pending.size > 0 && Date.now() < deadline) {
    await new Promise((resolve) => setTimeout(resolve, 50));
  }
  inference.shutdown();
  process.exit(0);
});

for (const signal of ["SIGINT", "SIGTERM"]) {
  process.on(signal, () => {
    inference.shutdown();
    process.exit(0);
  });
}

console.error(`[engine] local model engine service ready (platform=${platform}, engineAvailable=${engineAvailable}, models=${host.modelsDir})`);
