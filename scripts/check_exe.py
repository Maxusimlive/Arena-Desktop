"""Verify the built onefile EXE really embeds the fixed code.

Parses the PyInstaller CArchive + PYZ with the stdlib only and byte-searches
the decompressed modules / data files for the markers that matter.
"""
import marshal
import os
import struct
import sys
import zlib
from pathlib import Path

MAGIC = b"MEI\014\013\012\013\016"
COOKIE_LEN = 24 + 64  # magic(8) + 4 * uint32 + pylib name(64)


def read_carchive(blob: bytes):
    pos = blob.rfind(MAGIC)
    assert pos != -1, "PyInstaller cookie not found"
    _, pkg_len, toc_off, toc_len, _pyvers = struct.unpack("!8sIIII", blob[pos:pos + 24])
    pkg_start = len(blob) - pkg_len
    toc = blob[pkg_start + toc_off: pkg_start + toc_off + toc_len]
    entries = {}
    p = 0
    while p < len(toc):
        (entry_len, off, comp_len, _uncomp_len, comp_flag, type_code) = struct.unpack("!iIIIBB", toc[p:p + 18])
        name = toc[p + 18:p + entry_len].split(b"\0")[0].decode("utf-8", "replace")
        raw = blob[pkg_start + off: pkg_start + off + comp_len]
        data = zlib.decompress(raw) if comp_flag else raw
        entries[name.replace("\\", "/")] = data
        p += entry_len
    return entries


def read_pyz(pyz: bytes):
    assert pyz[:4] == b"PYZ\0", "bad PYZ magic"
    (toc_off,) = struct.unpack("!I", pyz[8:12])
    toc = marshal.loads(pyz[toc_off:])
    out = {}
    failed = []
    for name, (typ, off, length) in toc:
        raw = pyz[off:off + length]
        if not raw:
            out[name] = b""
            continue
        try:
            out[name] = zlib.decompress(raw)
        except zlib.error as e:
            failed.append((name, typ, off, length, str(e), raw[:8].hex()))
    print(f"PYZ: {len(toc)} entries, {len(failed)} failed to decompress")
    for row in failed[:5]:
        print("  FAILED:", row)
    return out


def load_from_exe(path: str):
    """(modules, entries) out of a built onefile EXE."""
    blob = open(path, "rb").read()
    entries = read_carchive(blob)
    pyz_name = next(n for n in entries if n.endswith(".pyz"))
    return read_pyz(entries[pyz_name]), entries


def load_from_source(root: str = "."):
    """(modules, entries) built from the working tree the way the build does it.

    A PYZ holds *marshalled code objects*, not source text, so this compiles
    every arena module and marshals it, and reads the bundled assets raw. A
    marker that only matches how the code is written (``def foo(``, a dict
    literal spelled ``"a": 1``) passes on the source file and fails on the EXE;
    checking the markers here first is what keeps that mistake out of a release.
    """
    base = Path(root)
    modules = {}
    for py in sorted((base / "arena").rglob("*.py")):
        name = ".".join(py.relative_to(base).with_suffix("").parts)
        try:
            code = compile(py.read_text(encoding="utf-8"), str(py), "exec")
            modules[name] = marshal.dumps(code)
        except SyntaxError as exc:
            print(f"  could not compile {name}: {exc}")
            modules[name] = b""
    entries = {}
    static = base / "arena" / "web" / "static"
    for asset in sorted(static.rglob("*")):
        if asset.is_file():
            entries[str(asset.relative_to(base)).replace(os.sep, "/")] = asset.read_bytes()
    print(f"source: {len(modules)} modules, {len(entries)} assets")
    return modules, entries


def build_checks(modules, entries):
    checks = []

    engine = modules["arena.engine"]
    checks.append(("engine: fetch signature incl. cx args",
                   b"(function (rid, path, method, body, v3key, action, extraHeaders, wantCx, cxModuleId)" in engine))
    checks.append(("engine: broken 6-param signature absent",
                   b"(function (rid, path, method, body, v3key, action) {" not in engine))
    checks.append(("engine: native preflight present",
                   b"native_preflight" in engine and b"__arenaCx" in engine))
    checks.append(("engine: pairwise vote via Server Action",
                   b"pairwise_vote" in engine and b"pairwise_feedback" in engine
                   and b"createPairwiseFeedback" in engine))

    app = modules["arena.web.app"]
    na = modules.get("arena.native_agent", b"")
    app_js = entries.get("arena/web/static/app.js", b"")
    style_css = entries.get("arena/web/static/style.css", b"")
    checks.append(("app: APP_VERSION 6.14.1", b"6.14.1" in app))
    index_html = entries.get("arena/web/static/index.html", b"")
    gw = modules.get("arena.gateway", b"")
    hs = modules.get("arena.history_sync", b"")
    eco = modules.get("arena.economy", b"")
    ag = modules.get("arena.agent", b"")
    checks.append(("6.14.0: one round is one request, and the budget lives in one module",
                   b"DEFAULT_MAX_ROUNDS" in eco and b"TurnBudget" in eco
                   and b"used_outcomes" in eco and b"count_outcomes" in eco
                   and b"DEFAULT_MAX_ROUNDS" in ag))
    checks.append(("6.14.0: the model is told the budget and how to spend less",
                   b"Script instead of stepping" in eco and b"Plan first, then batch" in eco
                   and b"ONE run_cmd" in eco and b"Tool budget spent" in eco
                   and b"{economy}" in ag and b"max_rounds" in ag))
    checks.append(("6.14.0: Direct mode counts requests and reports what the turn cost",
                   b"used_outcomes" in app and b"TurnBudget" in app
                   and b"Requests spent:" in app and b"agent economy: chat=" in app
                   and b"[Arena Desktop] Budget: " in eco))
    own = modules.get("arena.own_api", b"")
    checks.append(("6.14.1: Test and Load model list try the form without storing it",
                   b"_own_request_config" in app and b"apply_patch" in own
                   and b"ownModelsDry" in app_js and b"dryBody" in app_js
                   and b"Nothing is stored yet" in app_js))
    checks.append(("6.14.1: an empty key field never wipes the stored key",
                   b"if (!body.api_key) delete body.api_key;" in app_js
                   and b"Forget key removes it" in app_js))
    checks.append(("6.13.0: own_api ships in the build and speaks OpenAI-compatible SSE",
                   b"chat/completions" in own and b"parse_sse_line" in own
                   and b"classify_status" in own and b"build_messages" in own
                   and b"PROVIDERS" in own and b"OwnAPIError" in own))
    checks.append(("6.13.0: the stored key is never returned to the UI or written to a log",
                   b"key_tail" in own and b"redact" in own and b"public" in own
                   and b"key_set" in own and b"api_own_config" in app
                   and b"own config: provider" in app))
    checks.append(("6.13.0: provider errors arrive as codes the UI can act on",
                   b"auth" in own and b"payment" in own and b"rate" in own
                   and b"model_not_found" in own and b"coming_soon" in own
                   and b"classify_status" in own and b"Retry-After" in own))
    checks.append(("6.13.0: API mode is a third track with its own chat source",
                   b"_own_track_stream" in app and b"own" in app
                   and b"wrong_track" in app and b"own turn: chat=" in app))
    checks.append(("6.13.0: the mode switcher is one dropdown of four modes",
                   b"modeMenu" in app_js and b"navOwnMode" in app_js
                   and b"navLocalMode" in app_js and b"modeMenu" in index_html
                   and b"navLocalMode" in index_html))
    checks.append(("6.13.0: Agent Integration is Config in API mode, with key and model fields",
                   b"openOwnConfigModal" in app_js and b"OWN_PROVIDER_COPY" in app_js
                   and b"openConfigPanel" in app_js and b"own-config" in style_css
                   and b"ownProvider" in app_js and b"ownBaseUrl" in app_js
                   and b"ownKey" in app_js and b"Load model list" in app_js))
    checks.append(("6.13.0: local models are a coming-soon placeholder, not a half-wired path",
                   b"coming soon" in app_js.lower() and b'"local"' in own
                   and b"coming_soon" in own))

    checks.append(("6.12.20: merge rebuilds the covered window in Arena order (no tail alignment)",
                   b"_segment_turns" in hs and b"_match_turns" in hs and b"_merge_turn" in hs
                   and b"_collapse_duplicate_turns" in hs and b"_turn_detail" in hs
                   and b"_merge_fragment" in hs and b"_fragment_compatible" in hs
                   and b"strip_injected_preamble" in hs
                   and b"_aligned_window" not in hs
                   and b"_collapse_preamble_duplicates" not in hs))
    checks.append(("6.12.20: identity is Arena's own message id, text only as a fallback",
                   b"_remote_ids" in hs and b"remote_id" in hs and b"agentic_message_ids" in hs
                   and b"native_user_message_id" in app and b"assistant_message_ids" in app
                   and b"message_ids_from_chunk" in na))
    checks.append(("6.12.20: replay guard no longer capped at 40 ids + cursor logged per turn",
                   b"_SEEN_MSG_IDS_CAP" in app and b"seen_msg_ids" in app
                   and b"before_turn_cursor" in app and b"seen_ids=" in app))
    checks.append(("6.12.20: snapshot and merge diagnostics, structure only",
                   b"snapshot diag" in app and b"pagination_keys=" in app
                   and b"chat refresh: merge" in app
                   and b"cannot be diagnosed from a message" in app
                   and " more\u2026".encode("utf-8") in app))
    checks.append(("6.12.19: injected preamble never reaches the chat UI",
                   b"batch related (?:calls|steps) into one job" in app_js
                   and b"splitPreamble" in app_js))
    checks.append(("6.12.19: compact per-turn credential card, full manual only on change",
                   b"compact" in gw and b"ONLY live credentials" in gw
                   and b"_GATEWAY_MANUAL_EVERY" in app))
    checks.append(("6.12.18: supersede line against stale gateway blocks + Copy token button",
                   b"SUPERSEDES every gateway URL" in gw and b"Copy token" in app_js))
    checks.append(("6.12.17: suspect-edge on-demand probe + down-note + GUI deadlock guard",
                   b"public_suspect" in gw and b"DOWN this turn" in app
                   and b"rebuild lock busy" in engine
                   and b"set_gui_thread" in engine))
    checks.append(("6.12.16: process/loopback-only liveness, no timer public probes",
                   b"local_alive" in gw and b"tunnel process is gone" in gw
                   and b"_public_probe_once" not in gw and b"_self_heal" not in gw
                   and b"gw=50" in app))
    checks.append(("6.12.15: quick tunnel rate-limit backoff + manual restart",
                   b"_apply_provision_backoff" in gw
                   and b"Tunnelstore request failed" in gw
                   and b"rate_limited_for" in gw
                   and b"manual restart works immediately" in gw
                   and b"Start a new gateway" in app_js))
    checks.append(("6.12.12: gateway watch token grace + rejection logs (heartbeat replaced by process liveness in 6.12.16)",
                   b"gateway watch: agent call" in app
                   and b"token_ok" in gw and b"local gateway server stopped responding" in gw
                   and b"grace window" in gw))
    checks.append(("6.12.11: hard stop kills local shell + repeats marker; mid-turn cookie resync",
                   b"native stop: append HTTP" in app
                   and b"cookies re-synced after HTTP" in app
                   and b"kill_shell_procs" in app))
    checks.append(("6.12.10: gateway block per turn + mid-turn recreate (public probe replaced by local_alive in 6.12.16)",
                   b"per-turn session block handed" in app
                   and b"local_alive" in app and b"_gateway_recreate_async" in app
                   and b"local liveness failed" in app))
    checks.append(("6.12.9: guide-file pointer gone, protocol blocks inline",
                   b"_write_session_guide" not in app
                   and b"Session guide file" not in app))
    checks.append(("app: native create direct with genuine-cx ladder",
                   b"genuine-cx+connectors" in app and b"_native_drive" not in app))
    checks.append(("app: turn-complete record detection + drain resume",
                   b"is_turn_complete_record" in app and b"needs_drain" in app
                   and b"_native_drain_cursor" in app))
    checks.append(("app: server-side snapshot cursor + idle-tolerant stream",
                   b"_native_refresh_cursor" in app and b"_iter_records_idle" in app))
    checks.append(("app: delete archives on Arena + cloud archive route",
                   b"/archive" in app and b"_archive_session_on_arena" in app
                   and b"arena_connectors_off" in app))
    checks.append(("engine: archiveEvaluationSession probe",
                   b"archiveEvaluationSession" in engine and b"archive_evaluation" in engine))
    checks.append(("app: uploads endpoint + attachment rules",
                   b"/api/uploads" in app and b"_validate_upload" in app
                   and b"generate-agent-upload-url" not in app and b"storage_agent_upload_url" in app))
    checks.append(("engine: vote action rediscovery + stale retry",
                   b"discoverActionId" in engine and b"UnrecognizedAction" in engine
                   and b"ratelimit-modality" in engine))
    checks.append(("app: battle vote endpoint + id resolver",
                   b"_evaluation_pair_message_ids" in app and b"/vote" in app
                   and b"arena_message_ids" in app))
    checks.append(("6.2.1 engine: vote dispatched on the chat route with the router tree",
                   b"Next-Router-State-Tree" in engine and b"flightAttempts" in engine
                   and b"(evaluation)" in engine and b"_navigate_for_vote" in engine
                   and b"x-arena-web-deployment" in engine))
    checks.append(("6.2.1 app: vote carries the lane model ids",
                   b"arena_model_ids" in app and b"modelAId" in app))
    checks.append(("6.2.1 app: a file without a text is refused locally",
                   b"text_required" in app and b"does not accept a file without a text" in app))
    checks.append(("6.2.1 app.js: composer asks for a text and the menu closes inside Settings",
                   b"Add a text to the file" in app_js
                   and b"refuses a photo without a text" in app_js
                   and b"event.target.closest?.('.modal-backdrop')) return" not in app_js
                   and b"activePopover.trigger === trigger" in app_js))

    checks.append(("6.3.0 app: Google AI mode reports a file it cannot send",
                   b"google_no_files" in app and b"_google_track_stream" in app
                   and b"takes pictures, not documents" in app))
    checks.append(("6.3.0 app.js: Google composer refuses files instead of dropping them",
                   b"googleBlockedAttachments" in app_js
                   and b"Google AI mode: pictures only" in app_js))
    checks.append(("6.3.0 app.js: lane toolbar (regenerate / copy / collapse / wide)",
                   b"data-regen-lane" in app_js and b"data-collapse-lane" in app_js
                   and b"data-expand-lane" in app_js and b"laneCardRefs" in app_js
                   and b"regenerateFromLane" in app_js))
    checks.append(("6.3.0 app.js: measured thinking window + sealed lane timing",
                   b"function thoughtLabel" in app_js and b"Thought for " in app_js
                   and b"reasoningStartedAt" in app_js and b"function sealLane" in app_js))
    checks.append(("6.3.0 app.js: anonymous Battle slot title + mode on <body>",
                   b"Assistant ${key.toUpperCase()}" in app_js
                   and b"model-id-mono" in app_js and b"lane-slot-title" in app_js
                   and b"setAttribute('data-mode'" in app_js))
    checks.append(("6.3.0 style.css: lane cards, winner edge, tools, thought block",
                   b".model-id-mono" in style_css and b".lane-slot-title" in style_css
                   and b".assistant-lane.is-winner" in style_css and b".lane-tools" in style_css
                   and b".lane-collapsed-note" in style_css and b".thought-summary" in style_css
                   and b'body[data-mode="battle"] .message-list' in style_css))

    google_m = modules["arena.google_http"]
    checks.append(("6.4.0 google_http: Lens upload channel (protobuf, signed, vsrid)",
                   b"LENS_UPLOAD_URL" in google_m and b"/v1/crupload" in google_m
                   and b"/v1/gsessionid" in google_m and b"X-Goog-Api-Key" in google_m
                   and b"sapisid_authorization" in google_m and b"SAPISID1PHASH" in google_m
                   and b"build_crupload_request" in google_m and b"build_upload_meta" in google_m
                   and b"vsrid_from_meta" in google_m and b"parse_crupload_response" in google_m
                   and b"upload_image" in google_m))
    checks.append(("6.4.0 google_http: the picture travels on /async/folif",
                   b"FOLIF_URL" in google_m and b"folif_params" in google_m
                   and b"vit" in google_m and b"cvst" in google_m and b"image_query_url" in google_m
                   and b"folwr_params" in google_m
                   and b"IMAGE_VED" in google_m))
    checks.append(("6.4.0 app: a Google turn uploads the picture before asking",
                   b"_google_download_image" in app and b"_google_split_files" in app
                   and b"upload_image" in app and b"_google_ask_with_deadline" in app
                   and b"Sending the picture to Google" in app
                   and b"image_query_url" in app))
    checks.append(("6.4.0 app: documents are refused, not silently dropped",
                   b"takes pictures, not documents" in app and b"google_no_files" in app))
    checks.append(("6.4.0 app.js: Google composer refuses documents only",
                   b"googleBlockedAttachments" in app_js
                   and b"Google AI mode: pictures only" in app_js))
    checks.append(("6.4.0 app.js: a token no longer rebuilds the whole chat",
                   b"function patchStreamingLanes" in app_js
                   and b"function laneStructureSignature" in app_js
                   and b"function collectLaneNodes" in app_js
                   and b"data-lane-body" in app_js and b"data-lane-key" in app_js
                   and b".stream-cursor" in app_js))

    history_sync = modules["arena.history_sync"]
    checks.append(("history_sync: snapshot lastEventId cursor",
                   b"agentic_last_event_id" in history_sync))

    native = modules["arena.native_agent"]
    checks.append(("native_agent: batch trigger-control detection",
                   b"is_turn_complete_record" in native and b"trigger-control" in native))

    index = entries.get("arena/web/static/index.html", b"")
    checks.append(("index.html: assets v=6.0.0", b"?v=6.0.0" in index))
    checks.append(("index.html: Arena dropdown chips + resize handles, no segmented bars",
                   b'id="modeButton"' in index and b'id="modalityButton"' in index
                   and b'id="workspaceResizeCorner"' in index
                   and b'id="modeBar"' not in index and b'id="modalityBar"' not in index
                   and b'id="attachButton"' in index and b'id="fileInput"' in index
                   and b"workspaceSync" in app_js
                   and b'id="welcomeComposerSlot"' in index and b'quick-card' not in index
                   and b'id="connectionPill"' not in index and b'id="artifactsButton"' not in index))
    checks.append(("index.html: no tiny composer/footer captions or Ctrl N chip",
                   b'id="composerHint"' not in index and b'class="status-bar"' not in index
                   and b"Ctrl N" not in index and b'id="connectorsNavBtn"' not in index))
    checks.append(("index.html: Arena legal links under profile",
                   b"terms-of-use" in index and b"privacy-policy" in index
                   and b"cookie-policy" in index))

    checks.append(("app.js: demo app_version 6.0.0", b"app_version: '6.0.0'" in app_js))
    checks.append(("app.js: cloud chat open passes title",
                   b"openArenaChat(id, type, title)" in app_js))
    checks.append(("app.js: Arena dropdowns + vote + chat lock",
                   b"openModePopover" in app_js and b"openModalityPopover" in app_js
                   and b"modalityOptionsForMode" in app_js and b"renderVoteBar" in app_js
                   and b"chatLocked" in app_js))
    checks.append(("app.js: persistent resize + real icon helpers + local MCP Add",
                   b"setupLayoutResize" in app_js and b"arenaDesktop.layout.v1" in app_js
                   and b"ORG_LOGOS" in app_js and b"connectorLogoNode" in app_js
                   and b"accountAvatarNode" in app_js and b"openAddMcpPopover" in app_js))
    checks.append(("app.js: no composer agent switch",
                   b"agent-kind-btn" not in app_js))
    checks.append(("app.js: composer refresh syncs selection controls and models nav",
                   b"renderModeBars();" in app_js and b"renderModelsNavCount();" in app_js))
    checks.append(("app.js: attachments + minimalist menus + 4-tab settings",
                   b"uploadAttachment" in app_js and b"attachment-chip" in app_js
                   and b"Drop files to attach" not in app_js and b"dropOverlay" in app_js
                   and b"Use default folder" in app_js and b"settings-tab-diagnostics" not in app_js
                   and b"openArtifacts" not in app_js and b"connectionPill" not in app_js))
    checks.append(("app.js: v4.9 centered composer, connector switches, fixed resize vars",
                   b"welcomeComposerSlot" in app_js and b"setArenaConnectorEnabled" in app_js
                   and b"--sidebar-w" in app_js and b"--workspace-panel-w" in app_js
                   and b"archiveArenaChat" in app_js))
    checks.append(("app.js: workspace tree root row",
                   b"workspace-tree-root" in app_js))
    checks.append(("app: multi-account store + switch/add routes",
                   b"/api/accounts/switch" in app and b"/api/accounts/add" in app
                   and b"_register_account" in app and b"generating_chat_ids" in app
                   and b"_chat_stop_event" in app))
    checks.append(("engine: local-only session clear for account switching",
                   b"clear_session_cookies" in engine))
    agent_mod = modules.get("arena.agent", b"")
    checks.append(("app+agent: lean tool context (artifact offload + repeat guard)",
                   b".arena-artifacts" in agent_mod and b"trim_output" in agent_mod
                   and b"sig_counts" in app and b"mcp_guide_hash" in app))
    checks.append(("app: compact + cross-chat memory",
                   b"/compact" in app and b"pending_digest" in app
                   and b"MEMORY.md" in app and b"_build_digest" in app
                   and b"Persistent memory" in agent_mod))
    checks.append(("app: sub-agents + updates + settings backup + diagnostics",
                   b"delegate_task" in app and b"_run_subagent" in app
                   and b"/api/update-check" in app and b"/api/settings/export" in app
                   and b"/api/diagnostics" in app and b"delegate_guide" in agent_mod))
    checks.append(("app: v5 agent core (fan-out, checkpoints, automations, watchdogs)",
                   b"_fanout_run" in app and b"/api/checkpoints/" in app
                   and b"/api/automations" in app and b"STREAM_IDLE_TIMEOUT" in app
                   and b"read_files" in agent_mod and b"run_shell_command" in agent_mod))
    checks.append(("app: v5 chats (search, export.md, fork, snapshot, elo, beta)",
                   b"/api/search" in app and b"/export.md" in app and b"/fork" in app
                   and b"/api/workspace/snapshot" in app and b"/api/elo" in app
                   and b"beta_updates" in app))
    checks.append(("app.js: v5 UI (fan-out, pins, automations, undo, jump pill)",
                   b"fanoutModels" in app_js and b"arenaDesktop.modelFavs" in app_js
                   and b"renderAutomationsPanel" in app_js and b"Undo file changes" in app_js
                   and b"initJumpPill" in app_js))
    checks.append(("app: plan approval + checklist + AGENTS.md (v4.20)",
                   b"propose_plan" in app and b"set_todos" in app and b"AGENTS.md" in app
                   and b"propose_plan" in agent_mod))
    checks.append(("app: model questions to the user (ask_user)",
                   b"ask_user" in app and b"/api/questions" in app and b"ask_user" in agent_mod))
    checks.append(("app: Arena Agent file bridge (Workspace Sync downloads)",
                   b"_native_file_bridge" in app and b"synced_files" in app))
    checks.append(("app.js: Workspace Sync switch + settings in accounts menu, no old Tools pill",
                   b"workspaceSyncToggle" in app_js and b"setWorkspaceSync" in app_js and b"visibleLaneText" in app_js
                   and b"account-settings" in app_js and b"tools-toggle" not in app_js))
    checks.append(("app.js: accounts menu + per-chat generations + status marks",
                   b"openAccountMenu" in app_js and b"switchToAccount" in app_js
                   and b"syncGenerationState" in app_js and b"run-dot" in app_js
                   and b"done-dot" in app_js and b"unreadDone" in app_js))

    style = entries.get("arena/web/static/style.css", b"")
    checks.append(("style.css: Arena Reskin + vote bar",
                   b"Arena-style Reskin" in style and b".vote-bar" in style))
    checks.append(("style.css: v4.7 dropdowns, icons and resize handles",
                   b".popover-menu" in style and b".mode-chip" in style
                   and b".modality-chip" in style and b".model-org-logo" in style
                   and b".resize-handle" in style and b".workspace-card" in style
                   and b".attachment-chip" in style and b".attach-button" in style))
    static_text = (index + app_js + style).decode("utf-8", "ignore")
    # A language picker names its languages in their own script ("Русский"),
    # which is the one place Cyrillic belongs in an otherwise English UI.
    language_names = "\u0420\u0443\u0441\u0441\u043a\u0438\u0439"
    checks.append(("static UI: English only, no Cyrillic or old product name",
                   not any("\u0400" <= ch <= "\u04ff"
                           for ch in static_text.replace(language_names, ""))
                   and b"Arena Personal" not in index + app_js + style))

    agent_m = modules["arena.agent"]
    contracts_m = modules["arena.contracts"]
    checks.append(("v5.1: auto-continue + soft anti-loop + delete_subagent",
                   b"_turn_auto" in app and b"auto_retry" in app
                   and b"blocked: repeated call" in app and b"delete_subagent" in app
                   and b"delete_subagent" in agent_m))
    checks.append(("v5.1 UI: back-to-bottom + add account cookies + no rate-limit lock",
                   b"scrollBottomBtn" in app_js and b"Add an account with cookies" in app_js
                   and b"auto_continue" in app_js
                   and b"Arena asked to wait before sending again" not in app_js))
    checks.append(("v5.1.1: adaptive pacing governor + precise 429 waits",
                   b"_pacer_acquire" in app and b"_pacer_note_429" in app
                   and b"Pacing requests to stay under Arena" in app
                   and b"Wait a moment, then send again" in contracts_m))
    checks.append(("v5.1.1 UI: pacing toggle + strength preset",
                   b"Pace requests (avoid Arena rate limits)" in app_js
                   and b"pacing_preset" in app_js))
    checks.append(("v5.1.5: usage telemetry + agent diet + light subagents",
                   b"/api/usage" in app and b"_usage_note_send" in app
                   and b"not repeated to save context" in app
                   and b"_LIGHT_MODEL_TOKENS" in app))
    checks.append(("v5.1.5: opt-in account failover + Usage tab UI",
                   b"_activate_failover" in app and b"account_switched" in app
                   and b"Usage &amp; Arena limits" in app_js
                   and b"Continue on another account at daily limit" in app_js))
    checks.append(("v5.1.6: captcha raised on screen + composer QoL pack",
                   b"on_top" in engine and b"restore" in engine and b"showChallengeModal" in app_js
                   and (b"Message queued" in app_js or b"Notification queued" in app_js) and b"arena-drafts-v1" in app_js
                   and b"find-hit" in app_js and b"/api/workspace/download" in app))
    gateway_m = modules["arena.gateway"]
    native_m = modules["arena.native_agent"]
    checks.append(("v5.5.1: rich workspace previews + agent audio",
                   b"/api/workspace/preview/" in app
                   and b"file-preview-frame" in app_js
                   and b"_note_unknown" in native_m and b"is-audio" in app_js))
    components_m = modules["arena.components"]
    checks.append(("v5.5: Agent Gateway tunnel sessions + injection",
                   b"/v1/jobs" in gateway_m and b"trycloudflare" in gateway_m
                   and b"never repeat it in your replies" in gateway_m
                   and b"_gateway_injection" in app and b"/api/gateway/start" in app))
    checks.append(("v5.5 UI: Gateway + Components tabs with install flow",
                   b"cloudflared-windows-amd64.exe" in components_m
                   and b"Start automatically with Workspace Sync" in app_js
                   and b"renderComponentsPanel" in app_js and b"gatewayChip" in app_js))
    models_m = modules["arena.models"]
    checks.append(("catalog: signed-in fetch + force refresh (new models appear)",
                   b"_catalog_fetch_json" in app and b"model catalog fetch failed" in app
                   and b"fetch_json" in models_m))
    checks.append(("parallel: fan-out pairs + live fork anchor + automations edit",
                   b"_run_children_pair" in app and b"msg_index" in app
                   and b"Edit automation" in app_js and b"Save changes" in app_js
                   and b"force ? '&force=1'" in app_js))
    checks.append(("v5.6: linked-chat refresh endpoint + transcript merge",
                   b"/refresh" in app and b"arena_refresh" in app
                   and b"merge_messages" in history_sync
                   and b"Refresh from Arena" in app_js))
    checks.append(("v5.6: native Arena HITL ask_user + tool-results append",
                   b"_native_ask_user_hitl" in app and b"build_hitl_append_body" in app
                   and b"data-tool-results" in native_m
                   and b"awaiting_user_response" in native_m))
    checks.append(("v5.6: native image choice, CAS proxy and model reveal",
                   b"_native_media_choice_hitl" in app and b"/api/native-cas/" in app
                   and b"data-image-battle-reveal" in native_m
                   and b"renderMediaChoiceCard" in app_js
                   and b"Use this" in app_js and b"Full size" in app_js))
    checks.append(("v5.6.1: cursor never rewinds + stale turn-complete guard",
                   b"_native_cursor_max" in app
                   and b"ignoring stale turn-complete" in app
                   and b"turn_content_seen" in app))
    checks.append(("v5.6.1: gateway block handed to continued chats (per turn since 6.12.10)",
                   b"_gateway_session_key" in app and b"gateway_session" in app
                   and b"per-turn session block handed" in app))
    checks.append(("v5.6.1: workspace folder as a gateway server",
                   b"__workspace__" in app and b"_gateway_workspace_call" in app
                   and b"paths are relative to that folder" in gateway_m
                   and b"Expose the picked Workspace folder" in app_js))
    crypto_m = modules["arena.crypto"]
    deep_links_m = modules["arena.deep_links"]
    desktop_m = modules["arena.desktop"]
    checks.append(("v5.7: native Arena Agent voice choice + listening stats",
                   b"voice_choice_from_output" in native_m
                   and b"_native_media_choice_hitl" in app
                   and b"voiceListeningPayload" in app_js
                   and b"Use this" in app_js))
    checks.append(("v5.7: streaming state + final Summary below work timeline",
                   b"data-lane-summary" in app_js
                   and b"Jump to the final summary" in app_js
                   and b"data-preserve-key" in app_js))
    checks.append(("v5.7: safe upload diagnostics + attachment compatibility",
                   b"_record_upload_diagnostic" in app
                   and b"unsupported_attachment_model" in app
                   and b"diagnostic_id" in app_js))
    checks.append(("v5.7: Ctrl+K palette incl. Compact and HTML export",
                   b"openCommandPalette" in app_js and b"action:compact" in app_js
                   and b"action:export-html" in app_js))
    checks.append(("v5.7: Workspace Git panel + standalone HTML chat export",
                   b"/api/workspace/git/status" in app
                   and b"/export.html" in app and b"Stage all changes" in app_js))
    checks.append(("v5.7: opt-in multi-session sub-agents",
                   b"_run_subagent_scheduled" in app
                   and b"/api/account-sessions" in app
                   and b"multi_session_subagents" in app_js))
    checks.append(("v5.7: arenadesktop:// handoff + versioned DPAPI cookies",
                   b"register_protocol" in deep_links_m
                   and b"__arenaDeepLink" in desktop_m and b"__arenaDeepLink" in app_js
                   and b"ARENA-DPAPI-v1:" in crypto_m))

    checks.append(("v5.8: native children and Gateway lifecycle", "arena.native_subagents" in modules
                   and b"_run_native_child" in app and b"_watchdog_loop" in modules["arena.gateway"]))
    checks.append(("v5.8: token guard, native questions and scriptless previews",
                   b"_API_TOKEN" in app and b"unresolved_questions" in app
                   and b"sandbox: ''" in app_js and b"mediaBlobUrl" in app_js))
    checks.append(("v5.8: webdev deployment lookup and bounded polling",
                   b"/api/evaluation/webdev/" in app and b"_collect_webdev_previews" in app))

    # ---- v6.6.0: the startup screen (dependencies + accounts), and the picture
    #      uploaded by the session that answers ----
    bootstrap_m = modules.get("arena.bootstrap", b"")
    google_ai_m = modules.get("arena.google_ai", b"")
    orchestrator_m = modules.get("arena.orchestrator_mcp", b"")
    boot_html = entries.get("arena/web/static/boot.html", b"")
    boot_js = entries.get("arena/web/static/boot.js", b"")
    checks.append(("6.6.0: the startup screen ships as its own page",
                   b"Starting Arena Desktop" in boot_html
                   and b'id="deps"' in boot_html and b'id="accounts"' in boot_html
                   and b'id="continue"' in boot_html and b'id="selftest"' in boot_html
                   and b"Add a test dependency" in boot_html
                   and b"/static/boot.js?v=" in boot_html
                   and b"/boot" in app and b"boot_screen" in app
                   and b"/boot" in desktop_m and b"boot_done" in desktop_m))
    checks.append(("6.6.0: the screen shows dependencies and accounts, nothing else",
                   b"/api/bootstrap/checks" in boot_js and b"/api/bootstrap/checks" in app
                   and b"collect" in bootstrap_m and b"account_checks" in bootstrap_m
                   and b"component_rows" in bootstrap_m
                   and b"accounts_probe" in bootstrap_m and b"reset_probes" in bootstrap_m
                   and b"kind" in boot_js and b"KIND_ACCOUNT" in bootstrap_m
                   and b"blocked" in boot_js))
    checks.append(("6.6.0: the screen installs a component and signs in from its own window",
                   b"/api/bootstrap/install" in boot_js and b"/api/bootstrap/signin" in boot_js
                   and b"/api/bootstrap/selftest" in boot_js
                   and b"api_bootstrap_signin" in app
                   and b"open_login" in app and b"open_sign_in" in app
                   and b"Sign in to Google" in boot_js and b"Sign in to Arena" in boot_js
                   and b"Install (test)" in boot_js
                   and b"BOOT_COMPONENTS" in bootstrap_m
                   and b"start_selftest_install" in bootstrap_m
                   and b"arena-selftest" in bootstrap_m))
    checks.append(("6.6.0: the old startup gate is gone from the app page",
                   b"bootGate" not in index and b"bootSteps" not in index
                   and b"runBootGate" not in app_js and b"BOOT_STEPS" not in app_js
                   and b"/api/readiness" not in app and b".boot-gate" not in style))
    checks.append(("6.11.1: a closed arena.ai window is rebuilt, not refused",
                   b"_engine_ready_for_work" in app
                   and b"Opening the arena.ai window" in app
                   and b"_window_factory" in app))
    checks.append(("6.11.2: no gateway shell limits — silent installs and URL ampersands work",
                   b"SHELL_IDLE_LIMIT" not in agent_m and b"escape_cmd_ampersands" in agent_m
                   and b"SHELL_TOTAL_LIMIT" in agent_m and b"_win_needs_shell" in agent_m
                   and b"_win_direct" in agent_m
                   and b"inline code execution" not in agent_m
                   and b"inline code execution" not in app))
    checks.append(("6.12.0: retry dedup, cursor align, notify inbox, bg runs",
                   b"_native_retry_dedup" in app and b"notify_drain" in app
                   and b"_bg_run" in app
                   and b"seen_msg_ids" in app
                   and b"pollNotifyInbox" in app_js and b"splitPreamble" in app_js))
    checks.append(("6.12.2: agent turns refuse video/stale file parts before the wire",
                   b"_is_arena_cas_url" in app and b"AGENT_MIME_OK" in app_js
                   and b"stale or local" in app_js))
    checks.append(("6.12.8: notes steer the live native turn, inbox only as fallback",
                   b"_NATIVE_LIVE" in app and b"_native_live_steer" in app
                   and b"Sent to the working agent" in app_js))
    checks.append(("6.12.7: metadata.uploads binds the mint key into the append",
                   b"manifestNodeId" in na and b"metadata.uploads" in app
                   and b"item.result.key" in app_js))
    checks.append(("6.12.5: local CAS proxy route serves transcript thumbs",
                   b"/api/chat/workspace/cas/<path:tail>" in app
                   and b"api_cas_proxy" in app))
    checks.append(("6.12.4: evaluation uploads keep the signed-url finalize",
                   b"_storage_put" in app and b"storage_signed_url" in app))
    checks.append(("6.12.3: dead file turns retry text-only; composer carries mint key",
                   b"_agent_upload_payload" in app and b"_log_file_parts" in app
                   and b"retrying once with text only" in app
                   and b"item.result.key" in app_js))
    checks.append(("6.12.1: arena error turns auto-retry once; no composer-paste delivery",
                   b"auto-retry" in app and b"pending_error_event" in app
                   and b"_NATIVE_AGENT_FILL_JS" not in app
                   and b"/api/agent/native" not in app
                   and b"openNativeAgent" not in app_js))
    dcm = modules.get("arena.desktop_connectors", b"")
    checks.append(("6.11.0: connectors expose their services' full public APIs",
                   b"push_kernel" in dcm and b"kernel_status" in dcm
                   and b"_ext_kaggle" in dcm and b"_ext_github" in dcm
                   and b"_ext_google_drive" in dcm and b"_ext_gmail" in dcm
                   and b"_ext_telegram" in dcm and b"_ext_slack" in dcm
                   and b"_ext_discord" in dcm and b"_ext_notion" in dcm
                   and b"_http_multipart" in dcm))
    checks.append(("6.11.0: a connector this network cannot reach turns itself off",
                   b"_health_fail" in dcm and b"health_note" in dcm
                   and b"turned itself OFF" in dcm and b"_REGION_MARKERS" in dcm))
    # ---- v6.10.0: a stopped turn stays stopped; a dead gateway speaks up ----
    checks.append(("6.10.0: stopping a turn survives the next send",
                   b"_chat_stop_rotate" in app and b"_global_stop_rotate" in app
                   and b"_msg_quarantined" in app and b"_quarantine_message_id" in app))
    checks.append(("6.10.0: an unasked-for gateway death raises a restart dialog",
                   b"ack_died" in gateway_m and b"_died" in gateway_m
                   and b"showGatewayDiedDialog" in app_js
                   and b"/api/gateway/died/ack" in app))
    # ---- v6.9.0: MCP servers without a console box, no per-token rebuild,
    #      a silent Google window keeps its last proven session ----
    mcp_m = modules.get("arena.tools.mcp", b"")
    google_ai_m2 = modules.get("arena.google_ai", b"")
    checks.append(("6.9.0: an enabled MCP server spawns no console window",
                   b"_no_window_kwargs" in mcp_m and b"CREATE_NO_WINDOW" in mcp_m
                   and b"STARTF_USESHOWWINDOW" in mcp_m))
    checks.append(("6.9.0: a streaming token patches its lane instead of rebuilding",
                   b"anyLaneStreaming" in app_js and b"streamingNow" in app_js
                   and b"if (streamingNow && _laneNodes.size" in app_js))
    checks.append(("6.9.0: only Google may disprove a Google session",
                   b"ServiceLogin" in google_m and b"inconclusive" in google_m
                   and b"remember_account" in google_ai_m2
                   and b"cached_account" in google_ai_m2
                   and b"window-cached" in google_ai_m2
                   and b"cached_account" in app))
    checks.append(("6.9.0: a rate-limited picture turn retries the uploading session",
                   b"retrying over HTTPS" in app
                   and b"google http retry %d failed: %s" in app))
    checks.append(("6.12.1: no window automation delivers messages (Google composer gone)",
                   b"_google_window_compose" not in app
                   and b"attach_picture" in google_ai_m2
                   and b"__arenaPicker" in google_ai_m2 and b"DataTransfer" in google_ai_m2
                   and b"AI_HOME_URL" in google_ai_m2))
    checks.append(("6.9.0: the agent's shell runs without a console box either",
                   b"_no_window_kwargs" in modules.get("arena.agent", b"")))
    # ---- v6.8.0: request cards reach the person mid-turn, in the app's style ----
    checks.append(("6.8.0: a card the agent raises mid-turn appears during the turn",
                   b"!anyGenerationRunning() && !state.remoteBusy" in app_js
                   and b"void loadPermissions({ quiet: true });" in app_js
                   and b"void loadQuestions();" in app_js))
    checks.append(("6.8.0: question, permission and MCP cards share the app's style",
                   b".question-options .button" in style
                   and b".mcp-proposal-card .permission-icon" in style
                   and b".permission-actions .button-allow" in style
                   and b".permission-card {" in style))
    # ---- v6.7.0: dead accounts get cleaned out, a saved Google session shows,
    #      web_fetch/memory are functions, the agent can propose an MCP server ----
    dc_m = modules.get("arena.desktop_connectors", b"")
    checks.append(("6.7.0: expired accounts are removed behind one warning window",
                   b"/api/accounts/expired" in app and b"expired/purge" in app
                   and b"_google_remove_account" in app
                   and b"expiredAccountsWarning" in app_js
                   and b"expired-accounts-overlay" in app_js
                   and b"purgeExpiredAccounts" in app_js))
    checks.append(("6.7.0: a saved Google session Google has not disproved shows as signed in",
                   b"inconclusive" in google_m and b"inconclusive" in app
                   and b"Google session saved on this device" in app
                   and b"inconclusive" in app))
    checks.append(("6.7.0: web_fetch and memory are built-in functions, not connectors",
                   b"BUILTIN_FUNCTIONS" in dc_m and b"BUILTIN_TOOL_SLUGS" in dc_m
                   and b"builtin_function" in dc_m
                   and b"fetch_page" in dc_m and b"save_note" in dc_m
                   and b"BUILTIN_TOOL_SLUGS" in app and b"builtin_slug" in app))
    checks.append(("6.7.0: the agent can propose an MCP server; the user approves in chat",
                   b"request_mcp_server" in dc_m and b"request_mcp_server" in app
                   and b"add_mcp_server" in app and b"add_mcp_server" in app_js
                   and b"mcp-proposal-card" in app_js
                   and b"Add MCP server" in app_js))
    checks.append(("6.6.0: dependency checks spawn no console window",
                   b"_hidden_popen_kwargs" in components_m
                   and b"CREATE_NO_WINDOW" in components_m
                   and b"STARTF_USESHOWWINDOW" in components_m
                   and b"webview2_installed" in components_m
                   and b"webview2_installed" in desktop_m
                   and b"--no-boot" in desktop_m and b"ARENA_BOOT_SCREEN" in desktop_m))
    checks.append(("6.5.0 google_ai: both Lens calls can run inside the page",
                   b"lens_session" in google_ai_m and b"lens_post" in google_ai_m
                   and b"__arenaLensSess" in google_ai_m and b"__arenaLensUp" in google_ai_m
                   and b"/v1/gsessionid" in google_ai_m and b"/v1/crupload" in google_ai_m
                   and b"credentials" in google_ai_m and b"_poll_js" in google_ai_m))
    checks.append(("6.12.1: the window no longer uploads or answers for Google",
                   b"_google_window_upload" not in app
                   and b"lens_session" in google_ai_m and b"lens_post" in google_ai_m))
    checks.append(("6.5.0 google_http: the expired-file card is never an answer",
                   b"IMAGE_REF_MARKERS" in google_m and b"image_ref_expired" in google_m
                   and b"belongs to another session" in google_m
                   and b"window_sent" not in app))
    checks.append(("6.5.0 orchestrator: the senior Google path reads the stored cookie",
                   b"_google_current_cookie" in orchestrator_m
                   and b"_google_cookies_for_http" not in orchestrator_m))

    return checks


def main(argv) -> int:
    """Check a built EXE, or the working tree with the very same markers.

        python scripts/check_exe.py dist/Arena-Desktop.exe
        python scripts/check_exe.py --source [repo-root]
    """
    args = list(argv)
    if args and args[0] == "--source":
        modules, entries = load_from_source(args[1] if len(args) > 1 else ".")
    elif args:
        modules, entries = load_from_exe(args[0])
    else:
        print(__doc__)
        return 2
    checks = build_checks(modules, entries)
    ok = True
    for label, passed in checks:
        print(("PASS " if passed else "FAIL ") + label)
        ok = ok and passed
    print(f"{'ALL PASS' if ok else 'FAILURES PRESENT'}: {sum(1 for _, p in checks if p)}/{len(checks)}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
