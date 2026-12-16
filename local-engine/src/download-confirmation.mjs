// Extracted from the official Arena desktop asar sources (Arena 2026.1208.2),
// src/on-device/download-confirmation.ts - logic verbatim.

import zod from "../vendor/zod.mjs";
import { gigabytes } from "../common/format-size.mjs";
import { formatMessage } from "./messages.mjs";

const DOWNLOAD_BUTTON = 0;
const CANCEL_BUTTON = 1;

function modelDownloadPrompt(text, question) {
  return {
    type: "question",
    message: formatMessage(text.message, { model: question.label }),
    detail: formatMessage(text.detail, { gigabytes: gigabytes(question.bytes), license: question.license }),
    buttons: [text.downloadButton, text.cancelButton],
    defaultId: CANCEL_BUTTON,
    cancelId: CANCEL_BUTTON
  };
}

export async function askToDownloadModel(env, question) {
  const { response } = await env.showMessageBox(modelDownloadPrompt(env.text, question));
  return response === DOWNLOAD_BUTTON;
}

const downloadConfirmationRecordSchema = zod.z.record(zod.z.string().uuid(), zod.z.array(zod.z.string().uuid()));

function usersOf(record, modelId) {
  return Object.hasOwn(record, modelId) ? record[modelId] ?? [] : [];
}

export function createDownloadConfirmation({
  storage,
  signedInUserId,
  ask
}) {
  const read = async () => {
    let value;
    try {
      value = await storage.read();
    } catch (error) {
      console.warn("[on-device] the record of the download answers did not read, so each download asks again", error);
      return {};
    }
    if (value === null) return {};
    const parsed = downloadConfirmationRecordSchema.safeParse(value);
    if (parsed.success) return parsed.data;
    console.warn("[on-device] the record of the download answers has another shape, so each download asks again");
    return {};
  };
  let queue = Promise.resolve();
  const inOrder = (run) => {
    const next = queue.then(run, run);
    queue = next.catch(() => void 0);
    return next;
  };
  const removals = new Map();
  const removalsOf = (modelId) => removals.get(modelId) ?? 0;
  const readForRemove = async () => {
    let value;
    try {
      value = await storage.read();
    } catch (error) {
      if (error instanceof SyntaxError) return { record: {}, damaged: true };
      console.error("[on-device] cannot read the answers of a removed model, so the remove stops", error);
      throw error;
    }
    if (value === null) return { record: {}, damaged: false };
    const parsed = downloadConfirmationRecordSchema.safeParse(value);
    return parsed.success ? { record: parsed.data, damaged: false } : { record: {}, damaged: true };
  };
  const keep = (userId, modelId, removalsBefore) => inOrder(async () => {
    if (removalsOf(modelId) !== removalsBefore) return;
    const record = await read();
    const users = usersOf(record, modelId);
    if (!users.includes(userId)) await storage.write({ ...record, [modelId]: [...users, userId] });
  });
  return {
    confirm: async (question) => {
      const removalsBefore = removalsOf(question.modelId);
      const userId = await signedInUserId();
      if (usersOf(await read(), question.modelId).includes(userId)) return true;
      if (removalsOf(question.modelId) !== removalsBefore) return false;
      let yes;
      try {
        yes = await ask(question);
      } catch (error) {
        console.error("[on-device] the question before a model download failed, so no download starts", error);
        throw error;
      }
      if (!yes) return false;
      if (removalsOf(question.modelId) !== removalsBefore) return false;
      try {
        await keep(userId, question.modelId, removalsBefore);
      } catch (error) {
        console.error("[on-device] cannot store the yes to a model download", error);
      }
      return true;
    },
    forget: (modelId) => {
      removals.set(modelId, removalsOf(modelId) + 1);
      return inOrder(async () => {
        const { record, damaged } = await readForRemove();
        if (!damaged && !Object.hasOwn(record, modelId)) return;
        const { [modelId]: _dropped, ...rest } = record;
        try {
          await storage.write(rest);
        } catch (error) {
          console.error("[on-device] cannot delete the answers of a removed model", error);
          throw error;
        }
      });
    }
  };
}
