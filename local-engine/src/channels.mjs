// Extracted from the official Arena desktop asar sources (Arena 2026.1208.2),
// src/on-device/channels.ts - logic verbatim.
//
// In the official shell these names address Electron IPC channels between the
// window and the main process. The Node service (service.mjs) keeps the same
// names as the keys of its JSON-lines RPC, so the engine surface is unchanged.

export const ON_DEVICE_SNAPSHOT_CHANNEL = "desktop:on-device-snapshot";
export const ON_DEVICE_GET_SNAPSHOT_CHANNEL = "desktop:on-device-get-snapshot";
export const ON_DEVICE_DEVICE_FACTS_CHANNEL = "desktop:on-device-device-facts";
export const ON_DEVICE_MANIFEST_CHANNEL = "desktop:on-device-manifest";
export const ON_DEVICE_INSTALL_CHANNEL = "desktop:on-device-install";
export const ON_DEVICE_PAUSE_CHANNEL = "desktop:on-device-pause";
export const ON_DEVICE_REMOVE_CHANNEL = "desktop:on-device-remove";
export const ON_DEVICE_REMOVE_ALL_CHANNEL = "desktop:on-device-remove-all";
export const ON_DEVICE_READ_AGREEMENT_CHANNEL = "desktop:on-device-read-agreement";
export const ON_DEVICE_WRITE_AGREEMENT_CHANNEL = "desktop:on-device-write-agreement";
export const ON_DEVICE_CHAT_CHANNEL = "desktop:on-device-chat";
export const ON_DEVICE_CHAT_CHUNK_CHANNEL = "desktop:on-device-chat-chunk";
export const ON_DEVICE_CHAT_STOP_CHANNEL = "desktop:on-device-chat-stop";
export const ON_DEVICE_LIST_CHATS_CHANNEL = "desktop:on-device-list-chats";
export const ON_DEVICE_READ_CHAT_CHANNEL = "desktop:on-device-read-chat";
export const ON_DEVICE_SAVE_CHAT_CHANNEL = "desktop:on-device-save-chat";
export const ON_DEVICE_RESTORE_CHAT_CHANNEL = "desktop:on-device-restore-chat";
export const ON_DEVICE_DELETE_CHAT_CHANNEL = "desktop:on-device-delete-chat";
export const ON_DEVICE_PREPARE_CHANNEL = "desktop:on-device-prepare";
export const ON_DEVICE_ENGINE_STATUS_CHANNEL = "desktop:on-device-engine-status";
export const ON_DEVICE_GET_ENGINE_STATUS_CHANNEL = "desktop:on-device-get-engine-status";
export const ON_DEVICE_GENERATE_CHANNEL = "desktop:on-device-generate";
export const ON_DEVICE_CANCEL_CHANNEL = "desktop:on-device-cancel";
export const ON_DEVICE_TOKEN_CHANNEL = "desktop:on-device-token";
export const ON_DEVICE_SET_TELEMETRY_CHANNEL = "desktop:on-device-set-telemetry";
