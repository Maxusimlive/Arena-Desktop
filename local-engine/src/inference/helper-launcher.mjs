// Extracted from the official Arena desktop asar sources (Arena 2026.1208.2),
// src/on-device/inference/helper-launcher.ts - logic verbatim.
//
// Launches the native inference helper (arena-inference-helper, a llama.cpp
// build) with the model weights passed on fd 3 and speaks the frame codec over
// its stdio. The helper binaries themselves ship inside the official installer;
// this module only locates and spawns them (ARENA_INFERENCE_HELPER_DIR points a
// development checkout at them).

import { spawn } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { promisify } from "node:util";
import { encodeFrame, ProtocolViolation, HelperStream } from "./frame-codec.mjs";

const fstat = promisify(fs.fstat);
const read = promisify(fs.read);

const READY_TIMEOUT_MS = 9e4;
const SHUTDOWN_GRACE_MS = 2e3;
const LAUNCHER_ERROR_MESSAGE = /^[A-Za-z0-9 ]{1,48} failed \(error \d{1,10}\)$/;
const CRASH_LINE = /arena-inference-helper: exception (0x[0-9A-F]{8}) at ([^\r\n]*)\+(0x[0-9A-F]+)\r?\n/g;

function crashBreadcrumb(text) {
  let last = null;
  for (const m of text.matchAll(CRASH_LINE)) {
    const file = (m[2] ?? "?").split(/[\\/]/).pop() ?? "?";
    last = `${m[1]} at ${file.slice(0, 64)}+${m[3]}`;
  }
  return last;
}

function packagedHelperPaths(platform, execPath, resourcesPath) {
  if (platform === "darwin") {
    return { helper: path.join(path.dirname(execPath), "..", "Frameworks", "arena-inference-helper") };
  }
  const dir = path.join(resourcesPath, "inference");
  return {
    helper: path.join(dir, "arena-inference-helper.exe"),
    launcher: path.join(dir, "arena-sandbox-launcher.exe")
  };
}

export const DEV_HELPER_DIR_ENV = "ARENA_INFERENCE_HELPER_DIR";

export function helperPathsOf({
  platform,
  isPackaged,
  env,
  execPath,
  resourcesPath
}) {
  const devDir = isPackaged ? void 0 : env[DEV_HELPER_DIR_ENV];
  if (!devDir) return packagedHelperPaths(platform, execPath, resourcesPath);
  if (platform === "darwin") return { helper: path.join(devDir, "arena-inference-helper") };
  return {
    helper: path.join(devDir, "arena-inference-helper.exe"),
    launcher: path.join(devDir, "arena-sandbox-launcher.exe")
  };
}

export function helperBinariesExist(paths, exists = (file) => fs.existsSync(file)) {
  return exists(paths.helper) && (paths.launcher === void 0 || exists(paths.launcher));
}

function scrubbedEnv(platform, source) {
  if (platform === "darwin") return {};
  const env = { __GL_SHADER_DISK_CACHE: "0" };
  const pick = (name, pattern) => {
    const value = source[name] ?? source[name.toUpperCase()];
    if (value && pattern.test(value)) env[name] = value;
  };
  const windowsPath = /^[A-Za-z]:\\[^"\r\n]*$/;
  pick("SystemRoot", windowsPath);
  pick("windir", windowsPath);
  pick("LOCALAPPDATA", windowsPath);
  pick("SystemDrive", /^[A-Za-z]:$/);
  return env;
}

function macHelperArgs(gpu) {
  return ["--model-fd", "3", gpu ? "--gpu" : "--no-gpu"];
}

function windowsLauncherArgs(helper, gpu, memoryMb) {
  const args = ["--helper", helper, "--model-crt-fd", "3", gpu ? "--gpu" : "--no-gpu"];
  if (memoryMb !== void 0) {
    if (!Number.isInteger(memoryMb) || memoryMb < 256) throw new Error("The memory limit is too small.");
    args.push("--memory-mb", String(memoryMb));
  }
  return args;
}

const LAUNCHER_USAGE_EXIT = 124;
const LAUNCHER_SANDBOX_EXIT = 125;

function describeExit(platform, code) {
  if (platform === "win32" && code === LAUNCHER_USAGE_EXIT) return "launcher usage error (124)";
  if (platform === "win32" && code === LAUNCHER_SANDBOX_EXIT) return "sandbox unavailable (125)";
  if (code === null) return "killed by a signal";
  switch (code) {
    case 0:
      return "clean exit";
    case 2:
      return "bad arguments or model descriptor (2)";
    case 3:
      return "sandbox could not be entered (3)";
    case 4:
      return "model or backend failed to load (4)";
    case 5:
      return "protocol error (5)";
    default:
      return `crash (${code})`;
  }
}

export async function sha256OfFd(fd) {
  const size = (await fstat(fd)).size;
  const hash = crypto.createHash("sha256");
  const buf = Buffer.allocUnsafe(1024 * 1024);
  let position = 0;
  while (position < size) {
    const { bytesRead } = await read(fd, buf, 0, Math.min(buf.length, size - position), position);
    if (bytesRead === 0) throw new Error("The model file is shorter than its size.");
    hash.update(buf.subarray(0, bytesRead));
    position += bytesRead;
  }
  return hash.digest("hex");
}

async function openVerifiedModel(modelPath, verifyFd) {
  const fd = fs.openSync(modelPath, fs.constants.O_RDONLY | (fs.constants.O_NOFOLLOW ?? 0));
  try {
    if (!(await fstat(fd)).isFile()) throw new Error("The model is not a regular file.");
    if (!await verifyFd(fd)) throw new Error("The model failed its signature check.");
    return fd;
  } catch (err) {
    fs.closeSync(fd);
    throw err;
  }
}

export async function launchHelper(input) {
  const { platform, paths, gpu } = input;
  const spawnFn = input.spawn ?? spawn;
  const log = input.log ?? ((line) => console.warn(`[inference-helper] ${line}`));
  const env = scrubbedEnv(platform, input.env ?? process.env);
  input.signal?.throwIfAborted();
  const fd = await openVerifiedModel(input.modelPath, input.verifyFd);
  let child;
  try {
    const [command, args] = platform === "win32" ? [requireLauncher(paths), windowsLauncherArgs(paths.helper, gpu, input.memoryMb)] : [paths.helper, macHelperArgs(gpu)];
    child = spawnFn(command, args, {
      stdio: ["pipe", "pipe", "pipe", fd],
      env,
      cwd: platform === "win32" ? path.dirname(paths.helper) : "/",
      detached: false,
      windowsHide: true
    });
  } finally {
    fs.closeSync(fd);
  }
  return attach(child, {
    readyTimeoutMs: input.readyTimeoutMs ?? READY_TIMEOUT_MS,
    log: (line) => log(line),
    platform,
    signal: input.signal
  });
}

function requireLauncher(paths) {
  if (!paths.launcher) throw new Error("The Windows sandbox launcher is missing.");
  return paths.launcher;
}

function attach(child, {
  readyTimeoutMs,
  log,
  platform = "darwin",
  signal
}) {
  const stream = new HelperStream();
  const messageListeners = [];
  const exitListeners = [];
  let alive = true;
  let violation = null;
  let backend = "cpu";
  let stderrBytes = 0;
  let stderrTail = "";
  let crash = null;
  const kill = (why) => {
    if (why && violation === null) violation = why;
    if (alive) child.kill("SIGKILL");
  };
  return new Promise((resolve, reject) => {
    let settled = false;
    const fail = (err) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      signal?.removeEventListener("abort", onAbort);
      kill();
      reject(err);
    };
    const timer = setTimeout(() => fail(new Error("The helper did not report ready in time.")), readyTimeoutMs);
    const onAbort = () => fail(new Error("The app is closing."));
    if (signal?.aborted) onAbort();
    else signal?.addEventListener("abort", onAbort, { once: true });
    const handle = {
      get backend() {
        return backend;
      },
      get alive() {
        return alive;
      },
      send(message) {
        if (!alive || !child.stdin || child.stdin.destroyed) throw new Error("The helper is not running.");
        child.stdin.write(encodeFrame(message));
      },
      begin: (id) => stream.begin(id),
      onMessage: (l) => messageListeners.push(l),
      onExit: (l) => exitListeners.push(l),
      shutdown() {
        if (!alive) return;
        try {
          handle.send({ type: "shutdown" });
          child.stdin?.end();
        } catch {
        }
        setTimeout(() => kill(), SHUTDOWN_GRACE_MS).unref?.();
      },
      kill: () => kill()
    };
    child.stdout?.on("data", (chunk) => {
      if (violation !== null) return;
      let messages;
      try {
        messages = stream.push(chunk);
      } catch (err) {
        const why = err instanceof ProtocolViolation ? err.message : "The helper sent an unreadable frame.";
        log(`protocol violation, killing: ${why}`);
        kill(why);
        fail(new ProtocolViolation(why));
        return;
      }
      for (const message of messages) {
        if (!settled) {
          if (message.type === "ready") {
            settled = true;
            clearTimeout(timer);
            signal?.removeEventListener("abort", onAbort);
            backend = message.backend;
            resolve(handle);
            continue;
          }
          const detail = message.type === "error" ? LAUNCHER_ERROR_MESSAGE.test(message.message) ? `${message.code}: ${message.message}` : message.code : message.type;
          log(`failed before ready: ${detail}`);
          fail(new Error(`The helper failed to start (${detail}).`));
          return;
        }
        for (const l of messageListeners) l(message);
      }
    });
    child.stderr?.on("data", (chunk) => {
      stderrBytes += chunk.length;
      stderrTail = (stderrTail + chunk.toString("latin1")).slice(-4096);
      const found = crashBreadcrumb(stderrTail);
      if (found !== null) crash = found;
    });
    child.stdin?.on("error", () => {
    });
    child.on("error", (err) => fail(new Error(`The helper could not start: ${err.message}`)));
    child.on("close", (code, signal2) => {
      alive = false;
      if (stream.pending > 0 && violation === null) violation = "The helper exited in the middle of a frame.";
      const why = describeExit(platform, code);
      if (code !== 0 || violation) {
        log(`exited: ${why}; ${stderrBytes} bytes on stderr, not kept${crash ? `; crash: ${crash}` : ""}`);
      }
      fail(new Error(`The helper exited before ready: ${why}.`));
      for (const l of exitListeners) l({ code, signal: signal2, violation });
    });
  });
}
