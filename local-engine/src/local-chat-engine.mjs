// Extracted from the official Arena desktop asar sources (Arena 2026.1208.2),
// src/on-device/local-chat-engine.ts - logic verbatim.

export const LOCAL_CHAT_SYSTEM_PROMPT = "You are a helpful assistant that runs offline on the user's computer. You have no internet access and no tools. Answer clearly and briefly. Use Markdown when it helps.";

export class LocalEngineError extends Error {
  constructor(code, options) {
    super(`The local engine failed (${code}).`, options);
    this.code = code;
    this.name = "LocalEngineError";
    this.counted = options?.counted ?? true;
  }
  /**
   * False for a stop that the app asked for: the app quits. That is not a failure of the engine, so the engine writes
   * no log and counts nothing for it. The page still gets `code`.
   */
  counted;
}

function codeOf(error) {
  return error instanceof LocalEngineError ? error.code : "failed";
}

function isCounted(error) {
  return !(error instanceof LocalEngineError) || error.counted;
}

const NOT_A_REPLY_FAILURE = ["crashed", "too-long", "busy", "not-installed"];

export function createLocalChatEngine(deps) {
  const reportFailure = deps.reportFailure ?? (() => {
  });
  let loaded = null;
  let running = null;
  let current = { modelId: null, phase: "idle" };
  let queue = Promise.resolve();
  const failed = (failure, error) => {
    const { stage, code, modelId } = failure;
    console.error("[local-models] the local engine failed", { stage, failure_reason: code, modelId }, error);
    reportFailure(stage, code);
  };
  const setStatus = (next) => {
    current = next;
    deps.onStatus(next);
  };
  const restingStatus = () => loaded ? { modelId: loaded.modelId, phase: "ready" } : { modelId: null, phase: "idle" };
  const unload = async () => {
    const previous = loaded;
    loaded = null;
    await previous?.handle.dispose();
  };
  const inOrder = (operation) => {
    const result = queue.then(operation);
    queue = result.catch(() => void 0);
    return result;
  };
  const ensureModel = async (modelId) => {
    if (loaded?.modelId === modelId && loaded.handle.isAlive()) return loaded.handle;
    await unload();
    setStatus({ modelId, phase: "verifying" });
    try {
      const handle = await deps.load(modelId, {
        onVerified: () => setStatus({ modelId, phase: "loading" }),
        onExit: ({ crashed }) => {
          if (loaded?.handle.isAlive() !== false) return;
          if (crashed) failed({ stage: "crash", code: "crashed", modelId: loaded.modelId });
          loaded = null;
          if (!running) setStatus({ modelId: null, phase: "idle" });
        }
      });
      loaded = { modelId, handle };
      setStatus({ modelId, phase: "ready" });
      return handle;
    } catch (error) {
      setStatus({ modelId: null, phase: "idle" });
      const code = codeOf(error);
      if (code !== "not-installed" && isCounted(error)) failed({ stage: "load", code, modelId }, error);
      throw error;
    }
  };
  return {
    prepare: (modelId) => inOrder(async () => {
      try {
        await ensureModel(modelId);
        return { status: "ready" };
      } catch (error) {
        return { status: "error", code: codeOf(error) };
      }
    }),
    async chat(request, onText) {
      if (running) return { status: "error", code: "busy" };
      const controller = new AbortController();
      running = { requestId: request.requestId, modelId: request.modelId, controller };
      try {
        return await inOrder(async () => {
          if (controller.signal.aborted) return { status: "stopped" };
          let handle;
          try {
            handle = await ensureModel(request.modelId);
          } catch (error) {
            return { status: "error", code: codeOf(error) };
          }
          if (controller.signal.aborted) return { status: "stopped" };
          setStatus({ modelId: request.modelId, phase: "replying" });
          try {
            const outcome = await handle.reply({
              system: LOCAL_CHAT_SYSTEM_PROMPT,
              history: request.messages.slice(0, -1),
              prompt: request.messages.at(-1)?.text ?? "",
              signal: controller.signal,
              onText
            });
            return outcome.stopped ? { status: "stopped" } : {
              status: "done",
              tokens: outcome.tokens,
              durationMs: outcome.durationMs,
              ...outcome.backend !== void 0 && { backend: outcome.backend }
            };
          } catch (error) {
            const code = codeOf(error);
            if (!NOT_A_REPLY_FAILURE.includes(code) && isCounted(error)) {
              failed({ stage: "reply", code, modelId: request.modelId }, error);
            }
            return { status: "error", code };
          } finally {
            setStatus(restingStatus());
          }
        });
      } finally {
        running = null;
      }
    },
    stop(requestId) {
      if (running?.requestId === requestId) running.controller.abort();
    },
    status: () => current,
    release(modelId) {
      if (running?.modelId === modelId) running.controller.abort();
      return inOrder(async () => {
        if (loaded?.modelId !== modelId) return;
        await unload();
        setStatus({ modelId: null, phase: "idle" });
      });
    }
  };
}
