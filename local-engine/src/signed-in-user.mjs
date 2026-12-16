// Extracted from the official Arena desktop asar sources (Arena 2026.1208.2),
// src/on-device/signed-in-user.ts - logic verbatim.

import zod from "../vendor/zod.mjs";

const SIGNED_IN_USER_PATH = "/api/me";
const SIGNED_IN_USER_TIMEOUT_MS = 1e4;
const SIGNED_OUT_STATUS = 401;

const signedInUserSchema = zod.z.object({ user: zod.z.object({ id: zod.z.string().uuid() }) });

export function createSignedInUser({ webUrl, fetch: fetch2, reportFailure = () => {
} }) {
  let asked = null;
  const failed = (reason, httpStatus, error) => {
    console.error("[on-device] the signed-in user request failed", { failure_reason: reason, httpStatus }, error);
    reportFailure(reason);
    return new Error("The shell cannot tell who is signed in.");
  };
  const ask = async () => {
    const controller = new AbortController();
    let timedOut = false;
    const timer = setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, SIGNED_IN_USER_TIMEOUT_MS);
    let response;
    let body = null;
    try {
      response = await fetch2(new URL(SIGNED_IN_USER_PATH, webUrl).toString(), controller.signal);
      if (response.ok) body = await response.json();
    } catch (error) {
      if (timedOut) throw failed("timeout", void 0, error);
      throw failed(error instanceof SyntaxError ? "bad_shape" : "network_error", void 0, error);
    } finally {
      clearTimeout(timer);
    }
    if (response.status === SIGNED_OUT_STATUS) {
      console.warn("[on-device] no user is signed in, so the record calls are refused");
      throw new Error("No user is signed in.");
    }
    if (!response.ok) throw failed("http_error", response.status);
    const parsed = signedInUserSchema.safeParse(body);
    if (!parsed.success) throw failed("bad_shape");
    return parsed.data.user.id;
  };
  const answer = async () => {
    const request = asked ??= ask().catch((error) => {
      if (asked === request) asked = null;
      throw error;
    });
    const id = await request;
    return asked === request ? id : null;
  };
  return {
    userId: async () => {
      const id = await answer() ?? await answer();
      if (id === null) {
        console.warn("[on-device] the session changed two times during the check of the signed-in user");
        throw new Error("The shell cannot tell who is signed in.");
      }
      return id;
    },
    onCookieChange: (cookie) => {
      if (cookie.httpOnly === true) asked = null;
    }
  };
}
