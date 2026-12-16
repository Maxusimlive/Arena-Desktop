// Extracted from the official Arena desktop asar sources (Arena 2026.1208.2),
// src/on-device/inference/inference-service.ts - logic verbatim.

import crypto from "node:crypto";
import { HELPER_GENERATE_DEADLINE_MS, requestIdSchema, generateParamsSchema } from "./frame-codec.mjs";

const DEADLINE_GRACE_MS = 1e4;
const CANCEL_GRACE_MS = 5e3;
const CRASH_WINDOW_MS = 10 * 60 * 1e3;
const CRASH_LIMIT = 3;
const BACKOFF_BASE_MS = 1e3;
const BACKOFF_MAX_MS = 3e4;
const IDLE_TIMEOUT_MS = 5 * 60 * 1e3;
const MAX_HELPERS = 2;

export class InferenceError extends Error {
  constructor(code, message) {
    super(message);
    this.code = code;
  }
  name = "InferenceError";
}

function backoffMs(consecutiveFailures) {
  if (consecutiveFailures <= 0) return 0;
  return Math.min(BACKOFF_MAX_MS, BACKOFF_BASE_MS * 2 ** (consecutiveFailures - 1));
}

export function createInferenceService(deps) {
  const now = deps.now ?? Date.now;
  const setTimer = deps.setTimer ?? ((run, ms) => setTimeout(run, ms));
  const clearTimer = deps.clearTimer ?? ((t) => clearTimeout(t));
  const sleep = deps.sleep ?? ((ms) => new Promise((r) => setTimeout(r, ms)));
  const newId = deps.newId ?? crypto.randomUUID;
  const log = deps.log ?? ((line) => console.warn(`[inference] ${line}`));
  const models = new Map();
  const byRequest = new Map();
  const waitingForStart = new Map();
  const isKnownModel = deps.isKnownModel ?? (() => true);
  const idleTimeoutMs = deps.idleTimeoutMs ?? IDLE_TIMEOUT_MS;
  const maxHelpers = deps.maxHelpers ?? MAX_HELPERS;
  const events = deps.events ?? {};
  const retired = new WeakSet();
  const watchers = new WeakMap();
  const exits = new Map();
  const processes = new Set();
  let closed = false;
  const closing = new AbortController();
  const stateOf = (modelId) => {
    let s = models.get(modelId);
    if (!s) {
      s = {
        helper: null,
        starting: null,
        crashes: [],
        consecutiveFailures: 0,
        nextStartAt: 0,
        quarantined: false,
        current: null,
        lastUsed: now(),
        idleTimer: null
      };
      models.set(modelId, s);
    }
    return s;
  };
  const clearIdle = (s) => {
    if (s.idleTimer !== null) clearTimer(s.idleTimer);
    s.idleTimer = null;
  };
  const gone = (helper, crashed) => {
    const listeners = watchers.get(helper);
    watchers.delete(helper);
    for (const listener of listeners ?? []) listener({ crashed });
  };
  const retire = (s) => {
    clearIdle(s);
    const helper = s.helper;
    if (!helper) return;
    retired.add(helper);
    s.helper = null;
    helper.shutdown();
    gone(helper, false);
  };
  const killHelper = (s, helper) => {
    if (s.helper === helper) {
      clearIdle(s);
      s.helper = null;
    }
    retired.add(helper);
    helper.kill();
    gone(helper, false);
  };
  const armIdle = (s) => {
    clearIdle(s);
    s.lastUsed = now();
    s.idleTimer = setTimer(() => {
      s.idleTimer = null;
      if (!s.current && !s.starting) retire(s);
    }, idleTimeoutMs);
  };
  const forgetModel = (modelId) => {
    const s = models.get(modelId);
    if (!s) return;
    models.delete(modelId);
    if (s.current) finish(s, s.current, new InferenceError("unknown_model", "That model is not installed."));
    retire(s);
  };
  const prune = (keep) => {
    for (const [id, s] of models) {
      if (id === keep || isKnownModel(id) || s.current || s.starting) continue;
      retire(s);
      models.delete(id);
    }
  };
  const makeRoom = (forModel) => {
    const alive = [...models.values()].filter(
      (m) => m !== forModel && (m.helper?.alive === true || m.starting !== null)
    );
    if (alive.length < maxHelpers) return;
    const idle = alive.filter((m) => !m.current && !m.starting).sort((a, b) => a.lastUsed - b.lastUsed);
    if (idle.length <= alive.length - maxHelpers) {
      throw new InferenceError("busy", "Too many local models are running.");
    }
    for (const m of idle.slice(0, alive.length - maxHelpers + 1)) retire(m);
  };
  const finish = (s, f, outcome) => {
    if (s.current !== f) return;
    s.current = null;
    armIdle(s);
    byRequest.delete(f.requestId);
    clearTimer(f.deadline);
    if (f.cancelKill !== null) clearTimer(f.cancelKill);
    if (outcome instanceof Error) f.reject(outcome);
    else f.resolve(outcome);
  };
  const recordFailure = (modelId, s) => {
    const t = now();
    s.crashes = [...s.crashes.filter((c) => t - c < CRASH_WINDOW_MS), t];
    s.consecutiveFailures += 1;
    s.nextStartAt = t + backoffMs(s.consecutiveFailures);
    if (s.crashes.length >= CRASH_LIMIT && !s.quarantined) {
      s.quarantined = true;
      log(`model ${modelId} quarantined after ${CRASH_LIMIT} crashes in 10 minutes`);
    }
  };
  const wire = (modelId, s, helper) => {
    let markExited = () => {
    };
    const exited = new Promise((resolve) => {
      markExited = resolve;
    });
    const running = exits.get(modelId) ?? new Set();
    exits.set(modelId, running.add(exited));
    helper.onMessage((message) => {
      const f = s.current;
      if (message.type === "error" && message.id === void 0) {
        log(`helper for ${modelId} reported ${message.code}`);
        return;
      }
      if (!f || !("id" in message) || message.id !== f.requestId) return;
      if (message.type === "token") f.onToken(message.text);
      else if (message.type === "done") {
        s.consecutiveFailures = 0;
        finish(s, f, { reason: message.reason });
      } else if (message.type === "error") finish(s, f, new InferenceError(message.code, message.message));
    });
    helper.onExit(({ code, signal, violation }) => {
      if (s.helper === helper) s.helper = null;
      const expected = closed || retired.has(helper) || code === 0 && violation === null;
      if (!expected) {
        log(`helper for ${modelId} exited (${code ?? signal})${violation ? `: ${violation}` : ""}`);
        recordFailure(modelId, s);
        events.onUnexpectedExit?.(modelId, { code, signal, violation: violation !== null });
      }
      if (s.current?.helper === helper) {
        finish(s, s.current, new InferenceError("crashed", "The local model stopped unexpectedly."));
      }
      running.delete(exited);
      if (running.size === 0 && exits.get(modelId) === running) exits.delete(modelId);
      gone(helper, !expected);
      markExited();
    });
  };
  const admit = (modelId) => {
    if (deps.canUseModels?.() === false) {
      throw new InferenceError("busy", "The app is deleting local models.");
    }
    if (!isKnownModel(modelId)) {
      forgetModel(modelId);
      throw new InferenceError("unknown_model", "That model is not installed.");
    }
    prune(modelId);
    const s = stateOf(modelId);
    if (s.quarantined) throw new InferenceError("quarantined", "This model crashed repeatedly and is turned off.");
    return s;
  };
  const helperFor = async (modelId, s, hooks = {}) => {
    if (s.helper?.alive) return s.helper;
    if (s.starting) return s.starting;
    makeRoom(s);
    s.starting = (async () => {
      const wait = s.nextStartAt - now();
      if (wait > 0) await sleep(wait);
      if (s.quarantined) throw new InferenceError("quarantined", "This model crashed repeatedly and is turned off.");
      if (closed) throw new InferenceError("shutting_down", "The app is closing.");
      const launchedAt = now();
      try {
        const helper = await deps.launch(modelId, closing.signal, { onVerified: hooks.onVerified });
        processes.add(helper);
        helper.onExit(() => processes.delete(helper));
        if (closed) {
          helper.kill();
          throw new InferenceError("shutting_down", "The app is closing.");
        }
        if (models.get(modelId) !== s) {
          retired.add(helper);
          helper.shutdown();
          throw new InferenceError("unknown_model", "That model is not installed.");
        }
        s.helper = helper;
        wire(modelId, s, helper);
        events.onHelperStarted?.(modelId, { backend: helper.backend, durationMs: now() - launchedAt });
        armIdle(s);
        return helper;
      } catch (err) {
        if (err instanceof InferenceError) throw err;
        if (closed) throw new InferenceError("shutting_down", "The app is closing.");
        recordFailure(modelId, s);
        events.onHelperStartFailed?.(modelId, err);
        throw new InferenceError("start_failed", err instanceof Error ? err.message : "The local model did not start.");
      }
    })();
    try {
      return await s.starting;
    } finally {
      s.starting = null;
    }
  };
  return {
    async start(modelId, hooks = {}) {
      if (closed) throw new InferenceError("shutting_down", "The app is closing.");
      const helper = await helperFor(modelId, admit(modelId), hooks);
      hooks.onReady?.(helper.backend);
      if (hooks.onGone) watchers.set(helper, [...watchers.get(helper) ?? [], hooks.onGone]);
    },
    generate(request) {
      const requestId = request.requestId ?? newId();
      const done = (async () => {
        requestIdSchema.parse(requestId);
        if (byRequest.has(requestId) || waitingForStart.has(requestId)) {
          throw new InferenceError("busy", "That request id is already in flight.");
        }
        if (closed) throw new InferenceError("shutting_down", "The app is closing.");
        const params = generateParamsSchema.parse({
          messages: request.messages,
          maxTokens: request.maxTokens,
          temperature: request.temperature
        });
        const s = admit(request.modelId);
        clearIdle(s);
        s.lastUsed = now();
        if (s.current || s.starting) throw new InferenceError("busy", "The model is already answering.");
        const cancelled = new Promise(
          (resolve) => waitingForStart.set(requestId, () => resolve("cancelled"))
        );
        const started = await Promise.race([helperFor(request.modelId, s), cancelled]).finally(
          () => waitingForStart.delete(requestId)
        );
        if (started === "cancelled") return { reason: "cancelled" };
        const helper = started;
        if (s.current) throw new InferenceError("busy", "The model is already answering.");
        return new Promise((resolve, reject) => {
          const f = {
            requestId,
            modelId: request.modelId,
            helper,
            onToken: request.onToken,
            resolve,
            reject,
            deadline: null,
            cancelKill: null
          };
          f.deadline = setTimer(() => {
            log(`generate on ${request.modelId} passed its deadline; killing the helper`);
            finish(s, f, new InferenceError("deadline", "The local model took too long."));
            killHelper(s, helper);
          }, HELPER_GENERATE_DEADLINE_MS + DEADLINE_GRACE_MS);
          clearIdle(s);
          s.current = f;
          byRequest.set(requestId, f);
          try {
            helper.begin(requestId);
            helper.send({ type: "generate", id: requestId, ...params });
          } catch (err) {
            finish(s, f, new InferenceError("crashed", err instanceof Error ? err.message : "The helper is gone."));
          }
        });
      })();
      return { requestId, done };
    },
    cancel(requestId) {
      waitingForStart.get(requestId)?.();
      const f = byRequest.get(requestId);
      if (!f) return;
      const s = stateOf(f.modelId);
      const helper = f.helper;
      if (!helper.alive) return;
      try {
        helper.send({ type: "cancel", id: requestId });
      } catch {
        return;
      }
      if (f.cancelKill === null) {
        f.cancelKill = setTimer(() => {
          finish(s, f, { reason: "cancelled" });
          killHelper(s, helper);
        }, CANCEL_GRACE_MS);
      }
    },
    isQuarantined: (modelId) => models.get(modelId)?.quarantined ?? false,
    reverified(modelId) {
      const s = models.get(modelId);
      if (!s) return;
      s.quarantined = false;
      s.crashes = [];
      s.consecutiveFailures = 0;
      s.nextStartAt = 0;
      if (!s.current && !s.starting) retire(s);
    },
    forget: forgetModel,
    release(modelId) {
      const stop = async () => {
        const s = models.get(modelId);
        if (s?.current) finish(s, s.current, { reason: "cancelled" });
        if (s) retire(s);
        await Promise.all(exits.get(modelId) ?? []);
      };
      const starting = models.get(modelId)?.starting;
      return starting ? starting.then(stop, stop) : stop();
    },
    shutdown() {
      closed = true;
      closing.abort();
      for (const s of models.values()) {
        clearIdle(s);
        s.helper?.shutdown();
      }
      for (const helper of processes) helper.kill();
    }
  };
}
