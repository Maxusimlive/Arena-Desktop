## Arena Desktop v6.14.1

### Fixed in 6.14.1 (Config could not test a key it was looking at)

- **Test connection and Load model list tried the STORED settings instead of the form.** A person pasted a key into the panel, pressed a button, and got "No API key is stored for this mode. Open Config and paste one" - while sitting inside Config. Both buttons now send what is in the panel right now (provider, address, key, model) as a dry run: validated exactly like a save, executed against the provider, and stored not at all. A test proves a key; it does not install it. Save remains the only thing that writes.
- **Testing with an empty key field can no longer wipe a stored key.** The form used to send `api_key: ""` on every save, and an empty string means "forget the key", so pressing Test on a chat that had a key quietly removed it and then failed. The field is now omitted when empty (the server reads an absent key as "keep the stored one"); Forget key is the only way to remove a key, and the hint under the field says so.
- **The error now points at the field, not at the panel the person is already in.** `no_key` reads "The API key field above is empty and no key is stored for this provider yet - paste the key into the field, the buttons try the form as it is", and `no_model` points at the model box. The server keeps its original sentence for the same error raised mid-chat, where "open Config" is the right advice.
- **A dry run does not rewrite history.** `last_test` and the remembered model list are only updated when the test or the list refresh used the stored config, so the Config panel's "works / 12 ms" line and the offline model picker always describe what is actually saved.

3 new tests (a dry run installs nothing and caches nothing; a stored-config test still records itself; validation of a partial patch against a completely empty store) and the existing own-mode tests updated where the recording moved to the route. The test double for the client now has to carry the real signature: a fake that accepted an argument the real client had dropped was what let this bug ship green.

## Arena Desktop v6.14.0

### New in 6.14.0 (fewer requests for the same work: the tool loop now has a budget)

- **The model can see what a turn costs.** One round of the tool loop is one request, and a request is the scarce thing in every mode: an Arena round spends the daily balance, an API-mode round spends a provider quota that on a free tier is 20 requests/min and 50/day - and failed attempts count too. The round limit used to be announced only on the second-to-last round, by which point the work was already cut into one-call-per-round pieces. Now every results message carries the budget: `Budget: 3 of 8 tool rounds used, 5 left (11 tool calls so far, 8 of them riding along in batches)`, and on the last two rounds it turns into "finish the step you are on and answer - do not start new tool work".
- **Two new rules in the tool guide, both about spending less.** *Script instead of stepping*: when the next steps are commands, send ONE `run_cmd` whose script runs them all (`set -e; cmd1; cmd2; cmd3`, or a short `python -c`) - ten commands in one script cost one request, ten calls cost ten. *Plan first, then batch*: a multi-step task starts with the plan in the same reply as the first batch of independent calls, so the shape of the work is paid for once.
- **What a turn really cost is now measured, not guessed.** The loop counts requests, tool calls, how many calls rode along in batches, the biggest batch, repeated calls blocked, cache hits and denials, and reports them where both sides can see: an agent line in the chat ("Requests spent: 2 of 8" with the sentence "7 tool calls in 2 requests; 5 of them batched, so they cost no request of their own; biggest batch 6") and a `agent economy:` line in the log. Counting happens from the rounds' own outcomes, so a tool branch added later is counted by its status like any other.
- **The limit notice says what was spent.** "Stopped after 8 tool rounds" now carries the summary of the turn, so it is clear whether eight rounds did eight things or eighty.
- **One module, both tracks.** `arena/economy.py` holds the rules and the counting, and Arena's Direct/Battle/Side-by-Side tool loop reads the same budget constant as the guide (`MAX_ROUNDS` is now `economy.DEFAULT_MAX_ROUNDS`), so the number the model is promised and the number the loop enforces cannot drift apart. API mode will use the same module when its tool loop lands.
- What did NOT change: no request is skipped, hidden or retried around a provider's counter. A quota lives on the provider's side, keyed to the account, so the only honest lever is how much work one request carries - that is what this release pulls.

## Arena Desktop v6.13.0

### New in 6.13.0 (API mode: your own model, your own key)

- **A third mode next to Arena and Google AI: API mode.** Chat with any model behind an OpenAI-compatible endpoint - OpenRouter, OpenAI, Gemini's compatibility layer, Groq, or a server you run yourself (vLLM, LM Studio, Ollama, llama.cpp, a company gateway). The request goes straight from this computer to that provider: arena.ai is not involved, no arena account is needed, and the chat is stored locally with `source: "own"`, so it never mixes with Arena or Google history and is never offered to the arena.ai refresh.
- **The mode switcher is one dropdown instead of a growing row of buttons.** It lists Arena mode, Google AI mode, API mode, and Local model - the last one is visible but disabled and says *coming soon*: running models on this machine is not wired into this build yet. A self-hosted server already works today through the "Custom" provider.
- **Agent Integration becomes Config in API mode**, and its content follows the mode: Arena keeps the gateway/agent panel, API mode shows provider, base URL, key, model, max tokens, temperature, streaming and an optional system prompt.
- **The key is stored on this computer and is never handed back.** The settings endpoint answers with `key_set` and a four-character tail; logs print the tail only, and every provider error is scrubbed of key-shaped strings before it reaches the screen. "Forget key" removes it from the config file. A local address (localhost / 127.0.0.1) needs no key at all.
- **Load model list** asks the provider for `/models`, normalises the answer (id, name, context length) and puts free models first, then remembers it so the picker works before the next request. **Test connection** sends one tiny completion and reports the model and the round-trip in milliseconds - it costs one request, which is why it is a button and not automatic.
- **Provider errors arrive as sentences a person can act on**, not as a stack trace: a rejected key says which provider refused it and to check the address, a 402 says credits are needed (and that a negative balance blocks even free models), a 404 names the model id that was not found, a 429 quotes the provider's `Retry-After` and reminds that free tiers count every request - one agent step is one request. An error sent *inside* a 200 stream ("context length exceeded") stops the turn with the provider's own wording, and a chunk split across TCP reads or a single malformed line no longer ends the answer.
- **Streaming, reasoning and token counts** all come through the SSE stream the app already speaks: `text` deltas, a separate `reasoning` lane (read from `reasoning`, `reasoning_content`, `reasoning_details` or `thinking`, however the provider spells it), and a usage line with prompt/completion tokens. Servers that reject `stream_options` are retried once without it, losing the token count instead of the answer.
- Files are not sent in this build: an attachment stays in the transcript and the stream says so out loud, rather than silently dropping it.

## Arena Desktop v6.12.20

### Fixed in 6.12.20 (the transcript merge rewritten around Arena's own message ids)

- **A refresh no longer doubles the conversation.** 6.12.19 tried to align Arena's snapshot window with the local transcript as one contiguous run of turns; in the field that run was almost never found (one chat went 44 → 50 → 57 turns across three refreshes), so the whole page was appended again every time. The merge is now a rebuild, not an append: each turn of the page is matched against the WHOLE local transcript, the covered turns are rewritten in Arena's order with the desktop-only details grafted onto them (tool cards, media picks, votes, model names, reasoning), older copies of those turns are dropped wherever they sit, and only turns Arena really has and the desktop really lacks are added.
- **Turns are identified by Arena's own message id, not by their text.** The outgoing user message now gets its id pre-assigned before it is sent, the ids of the answer are collected from the stream, and imported turns keep the ids Arena gave them - so the next refresh matches exactly. Comparing question and answer text survives only as a fallback for chats saved before this build, and it prefers the local copy that carries the real tool cards over a bare copy an older refresh appended.
- **A page that starts mid-turn no longer grows the chat by one message per refresh.** Arena's snapshot is the LAST N messages, so it can begin with the tail of a turn whose question is on the previous page - an answer with no question in front of it. That fragment used to match nothing (the merge insisted both sides have a question) and was appended again on every refresh. It is now recognised as the tail of the local turn that precedes the next matched one and grafted into it, keeping that turn's order.
- **Already-doubled chats are repaired.** One global pass folds turns that earlier builds stored twice (the clean local copy and the preamble-laden copy appended from the page), keeping the desktop's own details. A genuine repeat - "continue" three times, answered three different ways - is never folded.
- **Refreshing twice changes nothing.** The merge is a fixed point: the second refresh of the same page adds 0 messages and returns an identical transcript.
- **A running turn no longer replays old records into the new answer.** The replay guard remembered only the last 40 message ids, so on a long session the backlog of the previous cycles re-entered the current turn (field logs: 899, 784, 772 … records on cycle 1). It now holds 600 ids, is seeded from the session snapshot before the turn, includes the id of the message just sent, and logs the cursor it opened at.
- **Diagnostics that can actually find the next problem.** The transcript log prints the head AND the tail (12 + 12 entries with an elision marker) instead of the first 40 - the growth happened at the end, which was exactly the part never logged - and marks every turn that carries Arena's id. A snapshot line records the STRUCTURE of what Arena returned (record counts, key names, pagination keys) and a merge line records the decisions taken (turns matched, how many by id, copies dropped, messages added); neither contains message text or credentials.
- `scripts/repro_transcript_merge.py` now replays a real field log through the merge and checks five invariants (convergence, page order in the tail, nothing invented, no protocol preamble stored, bounded length). It derives the injected prefix of each turn from the log's own numbers - the answer shape is identical on both sides, so the difference between the two question lengths IS that turn's prefix - instead of assuming one global length; the field shows ~4.9 KB with a full gateway manual and ~0.6 KB with a compact card. It passes on every refresh of both logs that showed the doubling, including the one where the desktop grew a 6-message chat to 9 by appending three questions it already had.

## Arena Desktop v6.12.19

### Fixed in 6.12.19 (the message pipeline itself: doubled transcripts, ancient gateways)

- **Refresh no longer doubles a conversation.** Arena's session snapshot is a sliding window over the LAST turns, while the desktop keeps the whole history — and the merge only ever tried to align them at turn 0, so on any long chat nothing matched and the entire window was appended again as "new" turns. Field evidence: one chat went 44 → 46 → 50 turns across three refreshes while the agent's own transcript stayed correct. The merge now finds the window's real offset inside the local history, merges those turns in place and appends only what is genuinely new.
- **The injected protocol preamble is stripped from imported turns.** The desktop sends `[Arena Desktop memory/gateway/sub-agents …] + your message` but stores only your message; Arena returns the text it received, so the same turn looked like 5397 characters remotely and 546 locally — a constant 4851-character difference — and no comparison could ever match. Both sides are now normalised before merging, imported turns are stored clean, and already-corrupted chats are repaired on the next refresh: the preamble-laden duplicate of a turn collapses into the clean one, keeping the desktop-only tool cards. Genuinely repeated messages ("continue" three times) are never collapsed — only the preamble variant of a turn counts as a duplicate.
- **Agents stop reaching for ancient gateways.** The full gateway manual (~5 KB, with its own tunnel URL and pairing code) rode every single turn, so a long session accumulated dozens of credential sets, most of them revoked — the live one was buried under ~200 KB of stale ones. Every turn still carries the live URL and pairing code, but as a compact card that states outright it revokes every earlier one; the full manual now travels only on a fresh session, when the credentials actually change, and every 8th turn.
- **The frontend marker list matches the backend.** It looked for "batch related calls into one job" while the gateway block ends with "batch related **steps** into one job", so the whole manual stayed visible inside the user's own bubble; blocks are now cut one header at a time with the shared marker set.
- Handoff logs name the form that was sent (`form=full|compact, turn=N`) alongside the chat id.

## Arena Desktop v6.12.18

### Fixed in 6.12.18 (ancient gateways in agent turns + the bearer token button)

- **Every fresh gateway block now explicitly SUPERSEDES older ones.** A long arena.ai session keeps one block per turn in its own history; when a turn went out without a fresh block (gateway down or rate-limit backoff), the newest credentials the agent could see were ancient revoked ones - and it called them. The block now carries a line invalidating every URL/pairing code that appears earlier in the conversation.
- **Copy token button** on the Agent Integrations gateway card, next to Copy URL: one click copies the live bearer pairing code (with a "this is a live secret" toast).
- **Handoff logs carry the chat id** (`handed to continued native chat <chat> (key=…)`) so a cross-chat mix-up, if any, is pinpointable from the next log instead of guessed.

## Arena Desktop v6.12.17

### Fixed in 6.12.17 (stale/missing gateway data in agent turns + the open/close freeze)

- **No more stale gateway credentials in agent turns.** When anything OBSERVES the published edge misbehave (the agent's own 502ing call, an unconfirmed start-time verification), the session is flagged suspect; the next turn handoff spends exactly ONE on-demand public probe and, if the edge is confirmed dead, recreates the session BEFORE handing out the block. Timer probes stay gone - this is demand-driven, at most one request per suspicious turn.
- **No more silent turns without gateway data.** While the gateway is enabled but down (rate-limit backoff included), the agent now receives an explicit down-note ("gateway DOWN this turn, earlier URLs are revoked, a fresh block arrives later") instead of an empty injection that made it reuse dead addresses.
- **The hard freeze after opening/closing the arena.ai window is dead.** The window-rebuild factory is a blocking Invoke onto the GUI thread; a GUI-thread caller (pywebview JS bridge) queueing behind a worker mid-Invoke deadlocked the whole app. Rebuilds now wait on a bounded lock (0.25 s on the GUI thread, 10 s on workers), GUI callers bail instead of freezing, and a 0.6 s dispose grace separates a destroyed window from its replacement.

## Arena Desktop v6.12.16

### Rewritten in 6.12.16 (gateway liveness after the original ArenaAgentGateway supervisor)

The lifecycle logic was rewritten around the design the original personal-relay supervisor used: **verify once at start, then trust process liveness; heal on observed failure, never on a timer.**

- **No periodic public health probes at all.** The 30-second public-url heartbeat, the double-probe self-heal and the per-turn silent-death probe are gone. Every one of them turned a flaky local resolver verdict into a tunnel recreation - and every recreation is a quick-tunnel provisioning request, i.e. fuel for the Cloudflare rate-limit storm from the field logs.
- **What the watchdog still checks (all local, zero rate-limit exposure):** session expiry, idle timeout, the tunnel **process** being alive (`poll()`), and the loopback origin answering `/v1/health` (3 misses = death). Public reachability is verified exactly once at start and recorded in `public_check`.
- **Healing is demand-driven, like the original contract ("stop using a dead URL"):** the pre-turn handoff now recreates only when `local_alive()` fails (loopback/process/expiry - no public request), and a dead public edge is caught by the agent's own failing call, which triggers the mid-turn recreate.
- **The mid-turn recreate detector learned the agent's probe format:** `gw=502/503/504` in a bash stdout now counts as an observed gateway failure (previously the `gw=502` line slipped past every pattern and the agent kept a dead address for the rest of the turn).
- Death of any kind still raises the one-click restart dialog, and the 6.12.15 rate-limit backoff still guards every automatic spawn.

## Arena Desktop v6.12.15

### Fixed in 6.12.15 (the quick-tunnel rate-limit storm, straight from the field logs)

- **Cloudflare rate-limit detection:** when `api.trycloudflare.com` refuses to create a quick tunnel (`provisioning failed with status 429/530`, `Tunnelstore request failed`, `failed to request quick Tunnel`), the gateway now recognises the class instead of treating it as a generic crash.
- **Exponential backoff for automatic retries:** 30 s → 1 min → 2 min … capped at 15 min. Every automatic path obeys it - auto-start, silent-death recreation, watchdog self-heal. Public reports confirm immediate retries make the Cloudflare window longer, which is exactly the storm the logs showed.
- **Manual restart always works:** "Start tunnel now", the enable toggle and the death dialog's **Start a new gateway** button bypass and clear the backoff - the person is never locked out of their own gateway.
- **The warning window on death:** when the gateway drops (rate limit included), the existing dialog now carries a human reason: what happened, how long automatic retries are paused, and the one-click restart. No more silent "Standby" while the agent has no tools.
- **Self-heal throttled to once per 10 minutes** - a flaky local resolver can no longer machine-gun tunnel recreations.
- **The pointless http2 retry is skipped for provisioning failures** (the protocol never came into play when creation itself was refused) - one less duplicate request into the rate-limit window.
- A successful address or registration resets the failure counter and the backoff.

## Arena Desktop v6.12.12

### Added in 6.12.12 (the gateway is finally observable - and heals itself)

- **Health heartbeat:** while the gateway reads "on", a watchdog probes the published url every 30 s. Every failed probe is logged (`gateway watch: health probe FAILED (n in a row)`), and after two consecutive failures the session recreates itself without waiting for the next message - the old "the app says on, the agent gets nothing" window is now self-healing and fully logged.
- **Every agent attempt at the gateway is logged:** each tool call aimed at the tunnel url logs `gateway watch: agent call <id> -> <host> (tool ...)`, and its outcome logs `gateway watch: agent call <id> finished ok=... output=...` - the next desktop log will show exactly what the agent saw.
- **Rejected calls are logged with a credential hint:** a bad or stale pairing now logs `gateway: rejected call: bad or stale token (got xxx..., want yyy...)` instead of failing silently, so stale-credential cases are distinguishable from dead-tunnel cases.
- **180-second grace window:** after a recreation the previous session's pairing keeps working for three minutes, so an agent that is mid-turn with the old block is not locked out until the fresh block arrives with the next message.
- The per-turn handoff log now carries the session key prefix, and a successful pre-handoff probe logs `gateway: health probe ok before handoff (url=...)`.

## Arena Desktop v6.12.11

### Fixed in 6.12.11 (Stop actually stops; mid-turn sign-in loss no longer desyncs)

- **Stop now reaches a runner that is inside a long tool step.** The Arena runner reads stop markers only BETWEEN steps, so a nine-minute bash command used to swallow Stop entirely. On Stop the app now: sends the stop marker immediately with fresh session coordinates, kills every shell process this chat started on this computer (gateway `run_cmd` steps and background commands), and repeats the marker once - the step ends at once and the runner winds down.
- **Mid-turn sign-in loss heals instead of desyncing:** when the event stream answers 401/403 because the session cookie expired mid-turn, the client re-syncs its cookies from the live arena.ai window once and resumes the stream, instead of burning the retry budget and dropping the turn while the agent keeps working on Arena.

## Arena Desktop v6.12.10

### Fixed in 6.12.10 (the gateway no longer gets forgotten or dies silently)

- **Gateway data is handed to the agent on EVERY turn**, not only when a session starts or the tunnel key changes: long Arena sessions compact their context and the model was "forgetting" the tunnel address and pairing mid-conversation.
- **Silent deaths are caught before the handoff:** if the manager still reads "on" but the published url fails a `/v1/health` probe, the session is stopped and recreated during turn composition, so the agent never receives credentials for a dead tunnel.
- **Mid-turn failures recreate the gateway:** when a tool call aimed at the gateway url comes back failed (connection refused, 502/503/504, tunnel down, pairing rejected, ...), the gateway is rebuilt in the background right away, the chat shows a notice, and the next turn's instructions carry the fresh session block.

## Arena Desktop v6.12.9

### Fixed in 6.12.9 (instructions and the gateway key travel as text again)

- Protocol blocks - Agent Gateway pairing with its session key, persistent memory, the compaction digest and the sub-agent guide - are sent to the Arena agent inside the message text again, exactly as before v6.12. The workspace guide file (`.arena-desktop/guide-<chat>.md`) and its one-line "Session guide file" pointer are gone.
- This fixes a catch-22 seen in the wild: the gateway key lived inside the guide file, while reading that file required the gateway-backed workspace tools the very same block was supposed to announce - so a fresh agent could start a session without ever learning its credentials.
- The chat UI is unchanged: preambles stay folded into a collapsed card (or stripped from the bubble), and the saved transcript keeps only the clean user text, so no protocol walls appear in the history.

## Arena Desktop v6.12.8

### Changed in 6.12.8 (the inbox became a fallback, not the delivery)

- **A message you type while the agent is working is appended straight into the running Arena session** (`/api/chats/<id>/notify` now tries a live steer first): the working agent reads it between its steps, in the same turn - no queue, no waiting for the round to end. The composer confirms it with "Sent to the working agent".
- The notify inbox keeps its old role only as a FALLBACK: when no native turn of the chat is live right now, or when the live append is refused (anything but HTTP 200), the note is queued and drained at turn end exactly as before (cap 8, 60 s coalescing).
- Live registration is tied to the generation lifecycle: the chat registers its session coordinates when the native turn starts (or when a stored session is continued) and unregisters in the generation's finally-block, so a stopped or finished turn never receives a "live" note by mistake.

## Arena Desktop v6.12.7

### Fixed in 6.12.7 (the upload binding the agent runtime actually needs)

- **The append body now carries `message.metadata.uploads`** - `{"manifestNodeId": null, "uploads": [{"key": <mint key verbatim>, "filename", "mediaType"}]}` - exactly as arena.ai's current composer builds it (reverse-engineered from the live frontend JS). Without that binding the runtime cannot resolve a file part and kills the turn with zero content; every earlier shape died for this reason.
- **The file part is bare again**: `{"type","url","mediaType","filename"}` with `url = /api/chat/workspace/cas/user/<sha256>`; `size`/`hash`/metadata extras and the readUrl/CAS-path experiments are gone. Non-image files get an uploads entry but no file part, like the website.
- The mint key survives the whole chain: `/api/uploads` result -> composer attachment -> turn attachments -> sanitizer -> `user_message()`; `build_append_body` copies `message.metadata` into the wire payload. The get-signed-url finalize and the read probes are removed from the agent path (the website's agent flow calls neither); the evaluation flow keeps its signed-url finalize.
- Diagnostics: the append log line now also reports `metadata.uploads count=N keys_present=True/False`.

## Arena Desktop v6.12.6

### Fixed in 6.12.6

- **The file part rides the mint's signed read URL.** A cookie GET of the CAS path answers 403 even for the owning session (desktop-21.log), and get-signed-url answers 401 for agent keys - the only observed read path that answers 200 is the `readUrl` the agent mint returns. The upload now plain-probes the readUrl right after the PUT and, when readable, puts it into the file part (the CAS path travels alongside as `casPath` for diagnostics). Fallbacks stay in order: CAS key path probe, then get-signed-url, then the CAS path.

## Arena Desktop v6.12.5

### Fixed in 6.12.5

- **The file part finally points at the object Arena can read.** The agent upload mint returns an object key shaped `cas/users/<account>/<digest>` - that key IS the read path below `/api/chat/workspace/`. Every earlier build sent `/api/chat/workspace/cas/user/<digest>` (a guessed shape the runtime cannot resolve), so the agent runtime killed each turn that carried a photo, and the transcript thumbnails 404'd. The part url is now built from the mint key verbatim.
- **A local same-origin proxy serves CAS objects** (`/api/chat/workspace/cas/...`): transcript and composer images stopped being "Resource failed IMG" 404s on the local server.
- **The read probe runs right after the upload; the get-signed-url finalize is only called when the probe is not 200**, and the signed read URL becomes the part url only if the CAS path stays unreadable. Probe status, finalize outcome and the mint key are logged.

## Arena Desktop v6.12.4

### Fixed in 6.12.4

- **Agent uploads are now finalized the way Arena's own composer finalizes them.** After the presigned PUT the app calls `/api/storage/get-signed-url` with the minted object key - the call that registers the blob in Arena's read registry. Without it the CAS object stayed invisible: the transcript thumbnail 404'd and the agent runtime killed the turn that carried the file part with zero content (the generic "Something went wrong"). The 6.12.3 metadata forwarding turned out to be a dead end: the agent mint returns only key/readUrl/uploadUrl.
- **The file part points at the object Arena registered.** When the mint's object key differs from our local SHA-256 digest, the key wins in the CAS path.
- **A read probe verifies the blob before the turn goes out.** The app reads the CAS object back with the user's session; if it is still not readable (registry lag), the file part falls back to the signed read URL from the finalize call instead of dying inside the turn. Probe status and finalize outcome are logged.
- Agent-mode attachment links now also accept https read URLs (the signed fallback); plain local links are still refused before the wire.

## Arena Desktop v6.12.3

### Fixed in 6.12.3

- **A photo in an Agent message no longer ends the turn in silence.** Arena's agent runtime rejects file parts that lack the validated upload metadata its own composer attaches, and answers only with the generic dead turn. The app now forwards every extra field Arena's CAS upload mint returns (metadata/validated/hash/size/...) from the composer straight into the file part, so the part matches the website's shape as closely as it can be observed.
- **If a turn that carried files still dies with zero content, the one auto-retry now goes out text-only** ("Arena refused the attachments - retrying once with text only...") instead of being skipped: your text gets answered in the same generation, and the error card is dropped when the retry succeeds.
- Diagnostics: the append body's file parts and Arena's error chunk text are written to the log, and the upload mint response keys are logged - the next log shows exactly which metadata Arena expects if it ever changes again.

## Arena Desktop v6.12.2

### Fixed in 6.12.2

- **"Something went wrong" no longer survives a turn that carried a file.** The 6.12.1 auto-retry re-sent the same message, but when the dead turn contained file parts the retry died exactly the same way: Arena's agent runtime refuses file parts it cannot read (video/audio, or an upload link that is not Arena's own content-addressed storage path) with its generic error and zero content, and the retry's turn-complete arrived ~1 second after the append with no new records. Agent turns now validate attachments before they reach the wire: an unsupported media type or a stale/local upload link is refused in the composer with a clear message ("remove the attachment, or send it in a Battle/Video chat") instead of producing a dead turn.
- **The auto-retry no longer fires for turns that carried files.** Retrying an unreadable file part cannot succeed, so the error card is shown once and the saved empty reply is still replaced by a manual resend (the 6.12.0 dedup path).
- The composer no longer resurrects attachments whose upload link the agent could not read when a generation is restored.

## Arena Desktop v6.12.1

### Fixed in 6.12.1

- **Arena's transient "Something went wrong. Please try again." no longer ends the turn.** When a native turn dies at the start with zero content (Arena's generic refusal, usually 2 records: the error chunk and the turn boundary), the app now waits three seconds, re-aligns the stream cursor and re-appends the same message exactly once inside the same generation. The error card is held back until the turn truly ends, so a successful retry shows no error at all; a failed retry shows the card once, and the saved empty reply is replaced by your manual resend instead of stacking.

### Removed in 6.12.1 (no window automation for message delivery)

- **The legacy "/api/agent/native" composer-paste route is gone**: it opened the arena.ai window and typed the prompt into the website's composer through injected JS. Native agent messages travel only as clean HTTPS POST appends to Arena's session endpoint.
- **Google AI mode no longer answers through the hidden WebView.** The throttled/interstitial fallback that loaded the search URL into the window, uploaded pictures inside the page and read the rendered answer is removed; plain HTTPS (google_http) is the only transport. When Google throttles, the window opens for a HUMAN to clear the check and the chat says so - it never grinds on the question silently. The orchestrator's senior-Google path lost its WebView fallback the same way.
- Kept by design (not message delivery): the hidden window still mints the reCAPTCHA token that Arena requires in turn metadata (without it Arena answers 429 "prompt failed"), and it still opens for human login checks and deep-link pairing.


### Fixed in 6.12.0

- **A resent message no longer duplicates the failed attempt.** Retrying a send that ended in an error-only reply (Arena's "Something went wrong") replaced nothing before: the transcript stacked a second copy of the same user message on top of the failed pair. The retry now drops the failed attempt first, so the chat shows one user message and the final outcome.
- **A lagging stream cursor can no longer replay the previous answer into a new turn.** Before appending, the subscribe cursor is aligned with the session head, and records whose assistant message id belongs to an earlier turn are skipped (the id set travels in the chat state), so a rewound server-side cursor shows as nothing instead of a duplicated reply.

### New in 6.12.0

- **Agent notification inbox.** Messages you type while the agent is still thinking no longer wait for you to babysit the tab: they land in a per-chat inbox and are delivered as one consolidated turn the moment the agent frees up (also after an errored turn). Background-process events join the same inbox. Equal events inside a minute collapse into a counter and the inbox is capped, so the agent is notified promptly but never flooded. The pending inbox is visible as a bar above the composer and can be cancelled.
- **`run_cmd` gained `background=true`** in the workspace gateway: the call returns the pid at once, the process keeps running detached, and the chat receives a notification with the exit code and an output tail when it finishes — long renders, builds and servers no longer block the agent's round.
- **The "[Arena Desktop …]" protocol preamble moved into a workspace guide file.** A fresh session's first message carries only a one-line pointer to `.arena-desktop/guide-<chat>.md`, which the agent reads with its workspace tools; loading or reloading old chats folds any legacy preamble into a collapsed "System preamble" card instead of showing walls of instruction text.


### Fixed in 6.11.2

- **The gateway no longer kills quiet commands.** Any command silent for 30 seconds was killed as "waiting for input or hung" — but that is exactly what `npm ci`, `pip install`, a big copy or a build looks like, so installs died half-finished. The idle watchdog is gone; a command now runs to completion under a single generous 30-minute total cap, and genuinely interactive programs (a bare `bash`, `vim`, a REPL) are still refused up front with a one-shot alternative.
- **Inline-code flags are no longer blocked.** `-c` / `-e` / `--eval` / `-enc` were rejected as "blocked for safety"; `python -c "..."`, `node -e "..."` and friends now just run, like any other command on your own machine.
- **Ampersands in URLs survive cmd.exe.** A lone `&` with no spaces around it is a URL query separator, but cmd.exe read it as a command splitter, cutting download links in half even inside quotes (`?id=1&export=download` became two commands). A command that uses no shell feature at all now skips cmd.exe entirely and is handed to CreateProcess verbatim, quotes included; when a shell feature is genuinely used (`&&`, `|`, `>`, `%VAR%`), URL-style ampersands are escaped (`^&`) first and intentional chaining passes through untouched. The same fix applies to the app's own shell box.
- **Windows paths with spaces no longer need quotes.** `C:\Program Files\Git\bin\git.exe status` used to split into a program named `C:\Program`; unquoted program paths are now re-joined until the executable resolves, and a PowerShell `-Command "…"` body is passed to PowerShell as one intact argument.


### Fixed in 6.11.1

- **A closed or half-open arena.ai window no longer kills the turn.** Native Agent sends, Arena session creation and Battle votes used to answer "works in the desktop app: sending needs the arena.ai window" the moment the window was closed or still being (re)opened — which is exactly the state you are in while opening it. The app now rebuilds the window on demand and waits for it (with an "Opening the arena.ai window…" stage line), and only a genuinely windowless build fails — immediately, without a pointless wait.

## Arena Desktop v6.11.0

Built from your connector notes: read the services' own API documentation and
give every connector everything its API allows; make the agent's connector
priority follow what actually works from this network; and stop letting a
connector that this network cannot reach keep failing in silence.

### New in 6.11.0

- **Connectors now carry their services' full public API — 100 tools instead of 39.** Kaggle can finally *run* notebooks: `push_kernel` uploads metadata plus the code files from your Workspace the way the official CLI's `kernels push` does, and `kernel_status` / `kernel_output` follow the run; plus kernel and model lists and dataset-version uploads. GitHub gained file read/write, commits, issue comments and state, pull creation and merge, workflow list and dispatch, releases. Google Drive gained text upload, content replace, delete, copy, move, folders, sharing/permissions and comments. Gmail gained labels, label changes, trash, threads, drafts and attachment download into the Workspace. Telegram gained photo/document sends, edit, delete, forward, chat action, chat info and file download. Slack gained threads, threaded replies, reactions, members, search and file upload. Discord gained guilds, channels, message edit/delete and reactions. Notion gained database list/query, page property updates, block list/delete and comments. Every tool ships with a JSON input schema, and unknown tool names still fail loudly.
- **A connector this network cannot reach turns itself off and says why.** Region/auth refusals (401/403/407/451, "unavailable in your country", resets) are counted per connector; the third in a row switches the connector OFF, and the failing call returns a notice: not broken — *this network* cannot reach it, re-enable when the network changes. The agent's connector status note lists every unreachable connector and tells it to prefer the enabled local connectors and built-in functions instead of retrying the wall. A successful call resets the counter; half an hour of silence gives a connector one more try.
- **The agent's connector priority now follows health.** The same status note that lists enabled/disabled connectors now carries the unreachable ones, so a model that used to reach for an Arena-side connector that silently fails from your region is told, up front, which connectors answer here and which do not.

## Arena Desktop v6.10.0

Built from your stop-button report and the gateway that dies quietly.

### Fixed in 6.10.0

- **A stopped turn stays stopped.** You stopped "continue", waited for everything to settle, typed something else — and the old continuation kept writing next to the new turn, whatever you typed. The send cleared the shared stop event, which revived the generation thread that was half-way through stopping: it woke up and kept writing its old task in parallel with the new one. A send now *rotates* the stop events (per-chat and global) instead of clearing them: the winding-down thread keeps its own set event and stays stopped, the new turn captures fresh ones. For the Arena Agent backend there is a second net: the message id of an answer you stopped is quarantined, so a tail the service finishes or replays into the next turn of the same session is skipped instead of being typed into your new reply.
- **A dead gateway now says so.** The gateway used to die quietly — idle timeout, tunnel death, origin death, expiry — and the agent simply lost its local tools with no explanation. An unasked-for death now carries a notice (`reason`, time, server set) and the app raises one dialog: **Start a new gateway** (one click, starts a fresh session) or **Dismiss**. A stop you asked for in Settings raises nothing; a new session or an acknowledgement clears the notice. The app checks every 12 s while it is open.

## Arena Desktop v6.9.0

Built from `desktop-14.log` (14:28 picture turn) and your four notes: the empty
command window an enabled MCP server opens, the answer panel rebuilding on
every token, Google reading as "not signed in" while you are, and pictures
dying in Google AI mode.

### Fixed in 6.9.0

- **An enabled MCP server no longer opens an empty command window.** A stdio server (`node`, `npx`, `python …`) is a console program; spawned from a GUI process on Windows it got its own visible cmd box that stayed open for the whole session. `McpStdioClient.start()` now spawns with `CREATE_NO_WINDOW` plus a `STARTUPINFO` carrying `STARTF_USESHOWWINDOW`/`SW_HIDE` — the JSON-RPC pipes are untouched, the box is gone. Installers and the tunnel were already windowless; this was the last always-on console child.
- **A streaming answer no longer rebuilds the window per character — in any mode.** The token fast path from 6.4.0 (patch the streaming lane's body, keep the card and cursor in the DOM) was gated on `state.streaming`, a flag nothing ever assigned, so every token fell through to a full message-list rebuild: scroll jumps, restarted animations, the flicker you kept seeing. The flag is now derived from the lanes themselves (`anyLaneStreaming()`), so Direct, Side-by-Side, Battle, Agent and Google tracks all take the fast path; the 2 s/20 s safety valves stay for structural changes.
- **Google shows signed in when you are signed in.** Three voices could say "not signed in" without being Google: a rate-limit interstitial, a consent wall, and a silent window. Now only Google itself may disprove a session — its signed-out home (the `ServiceLogin` link) or a 401/403; every other page without `SignOutOptions` is *no answer*, and the saved session stands. And the Google window remembers the last session it proved (`remember_account`/`cached_account`): while it is hidden, navigating or rate-limited and cannot answer JS, that proven verdict — not the jar probe of a different session — is what the badge and the startup check show.
- **Pictures are now sent the way a person sends them.** Your 14:28 turn: the jar upload succeeded in 1.3 s, the HTTPS question hit the interstitial (`throttled`), and the handover to the window quoted "The uploaded file expired…" twice — the blob belonged to the jar, and the window is another session. Two changes: (1) when the only failure is the rate limit and a picture was uploaded, the HTTPS question is retried twice (3.5 s apart) *in the session that uploaded it* before any window handover — most throttled turns end there, picture and all; (2) if the window does take the turn, the file is handed to the page's own composer input (`DataTransfer` + `File`, with the picture button's hidden `input[type=file]` click captured so no native file dialog can pop up) and Google's own JS uploads and asks — one gesture, one session, no blob reference to hand over. The Lens wire stays as the fallback, and the dead-reference card is still never shown as an answer.
- **The agent's shell no longer flashes a console box either.** Every `bash` tool call spawned `cmd.exe /d /s /c` visibly on Windows; its output is piped into the chat anyway, so it now runs with the same `CREATE_NO_WINDOW`/`SW_HIDE` flags as MCP servers and dependency checks.

## Arena Desktop v6.8.0

Built from your three notes about the moments the app stops and asks: the
approval card arrived too late, and the three cards that ask you something did
not look like this app.

### New in 6.8.0

- **A request the agent makes mid-turn reaches you mid-turn.** The MCP-proposal card (and any action-permission card) used to become visible only when the turn finished — by then the broker had usually timed out and the agent had proceeded without an answer. While anything is generating, the pending decisions are now polled every 2 s; the lane-render signature counts pending permissions and questions, so the streaming lane rebuilds and the card appears the moment `BROKER.ask` registers it. You answer inside the same turn, the agent unblocks at once, and a server added this way is callable immediately: the gateway refreshes its tool index when a call names a server it does not know yet.
- **One visual language for everything that asks you something.** The `ask_user` card ("The model asks"), the action-permission card and the MCP-proposal card are the same kind of object — the app pausing for your decision — and now wear the chat's own surfaces: `#16181a` plates on `#333938` borders, 12 px radius, tinted 26 px icon wells (teal for questions and MCP proposals, violet for connector enables, amber only for a raw action permission), 12.5 px titles in the chat's text colour. The model's choices are full-width rows inside the card instead of white pills floating on it; the free-answer input and the Allow/Deny buttons wear the same dark surfaces with green/red tints. Done cards dim instead of changing colour family.

## Arena Desktop v6.7.0

Built from your four requests: dead accounts should clean themselves out, a
Google sign-in that exists has to show, Web Fetch and Memory & Knowledge are
not connectors, and the agent needs a way to ask for an MCP server without you
touching MCP config.

### New in 6.7.0

- **Expired accounts are removed behind one warning window.** Right after the startup screen the app asks `/api/accounts/expired` for every saved Arena and Google session this device already knows to be dead (the ones the menus mark "Session expired: sign in"). If there are any, a warning dialog lists them — avatar, e-mail, why — with two buttons: **Remove N expired accounts** and **Keep them**. Removing calls `/api/accounts/expired/purge`, which deletes them from both stores in one go and re-points the current Google session at a survivor. The dialog comes back on the next launch only while something is still expired.
- **Web Fetch and Memory & Knowledge are built-in functions now.** They left the connector list: no card in Settings, no on/off switch, no "disabled → enable it" dance. Their six tools (`fetch_page`, `extract_links`, `save_note`, `list_notes`, `search_notes`, `delete_note`) are offered to the agent under their own names on the `desktop_connectors` server, always on, and a call goes straight to the implementation. Writes to the note vault grade like file writes, `delete_note` like a delete, reads need no approval. Everything else in the connector list is still a connector you can turn off.
- **The agent can propose an MCP server; you approve it in chat.** New built-in tool `request_mcp_server` (name + `command` or `url`, optional `env`, one-sentence `reason`). It raises an approval card in the chat lane — server name, the reason, the exact command or URL, env variable names — with **Add server** / **Don't add**. On approve the server is written into the MCP config (`CONNECTORS.add_cli` / `add_entry`), started, and its tools appear under its own slug; on decline the agent is told to proceed without it. A server that already exists is reported as configured instead of being proposed twice, and the card never appears for a nameless or double-targeted request.

### Fixed in 6.7.0

- **A Google sign-in that exists now shows as signed in.** The badge and the accounts menu said "Google: not signed in" while you were signed in, because the only accepted proof was a live answer from Google — and Google answers its rate-limit interstitial far more often than it answers this session. A rate-limited probe (or a window that is not open yet) is now what it is: *no answer*. When the probe cannot answer and the device holds a saved session that Google has not rejected, the status reports signed in with `source: "stored"`, and the startup account check counts it too ("Google session saved on this device"). A clean signed-out page from Google still wins, and a session Google disproved stays marked expired — which is exactly the set the new purge dialog then offers to remove.

## Arena Desktop v6.6.0

Built from your two requests about the startup screen: it should be **yours** —
only dependencies and accounts, nothing else — and the console windows that
flashed before the app appeared should be gone.

### New in 6.6.0

- **A startup screen of its own: `/boot`.** The screen is now a separate page (`arena/web/static/boot.html` + `boot.js`), and the desktop window opens on it before the app: `arena.desktop.main()` starts the local server, then loads `http://127.0.0.1:<port>/boot`; when you press **Continue** (or everything is green, which continues by itself after ~2.5 s) the bridge method `boot_done()` navigates **the same window** to the app. Being its own page is the point: it renders even if the 16 000-line `app.js` cannot, and it never waits for the app behind it. `--no-boot` or `ARENA_BOOT_SCREEN=0` skips it, which is what a tray/background start wants.
- **The old screen is deleted, not hidden.** The in-app gate is gone completely: the `#bootGate` markup, all `.boot-*` CSS, `runBootGate()`/`BOOT_STEPS`/`dismissBootGate()`/`reloadSingleBootStep()` (777 lines of `app.js`), and the whole `/api/readiness` backend with its six steps (`_check_dependencies`, `_check_integrity`, `_check_arena_chats`, `_check_google_chats`, `_check_models`, `_build_readiness`). `/api/readiness` answers 404 now. `boot()` in `app.js` is a single `await startApp();`.
- **Two groups on the screen, and only two.** `/api/bootstrap/checks` (one endpoint, one payload from `bootstrap.collect()`) returns rows tagged `kind: "dependency"` or `kind: "account"` — WebView2, cloudflared, Node.js, Python, and arena.ai / Google. No integrity step, no chat step, no model step: those were checks about the app, and the screen is about what the app needs to run.
- **Dependency checks no longer open console windows.** Detection asks console programs for their version (`node --version`, `python --version`, `cloudflared --version`), and a GUI process that spawns one on Windows gets a visible console for the whole call — that was the cmd.exe flashing before the first pixel. `components._hidden_popen_kwargs()` now passes `CREATE_NO_WINDOW` plus a `STARTUPINFO` with `STARTF_USESHOWWINDOW`/`SW_HIDE` and `stdin=DEVNULL` to every version check. The WebView2 pre-flight reads the registry only (`components.webview2_installed()`), so nothing is spawned before a window exists. **Installers stay visible on purpose** — `_spawn_detached` and the winget path are unchanged, because you have to see and finish an installer.
- **Install from the screen, with live progress.** Each row that can be installed carries an **Install** button (`/api/bootstrap/install` → the same `arena.components` flow as Settings ▸ Components); while it runs the row shows a progress bar and the button goes away, and the screen polls every 1.5 s so a finished install turns green by itself. The demo dependency is still here: **Add a test dependency** registers `arena-selftest`, which is *missing* until you install it from that very screen (8 steps × 0.18 s, one small JSON file in `%USERPROFILE%\.arena-cli`, nothing downloaded) — so the whole flow can be verified without uninstalling anything real.
- **Sign-in happens in its own window.** `/api/bootstrap/signin` opens arena.ai's sign-in window (`ENGINE.open_login()`, session cookies cleared first) or the Google sign-in window (`open_sign_in()`, watched so the account is stored the moment Google reports a session and the window closes itself). You are never thrown into Settings, and your settings are untouched. A button appears only where a session was **proven dead**: while the probe runs, or when it failed, the row says "Checking the session…" / "Could not check this session: …" instead of guessing.
- **Only "no working account" walls the app off.** A missing optional component is a warning you can continue past; a component with no automatic install on this platform is always a warning, never a block. `blocked` is true only when the probe finished and neither account works — then **Continue** is disabled and reads "Sign in to continue". The account probe runs in a background thread and is cached for 10 s, so polling the screen never hammers arena.ai or Google.

### Fixed in 6.6.0

- **The origin guard no longer rejects a page served through a development proxy.** It compared the whole `Origin` URL with `request.host_url`, so an https page proxying to this http server was refused as cross-origin even though it is the same authority; it now compares host and port. Loopback is still required, and a non-loopback host is only accepted when it is named in `ARENA_ALLOW_HOSTS` (used by the generated preview here, never by the shipped app).

## Arena Desktop v6.5.0

Built from `desktop-13.log` and its screenshot (`image-78.png`) of 2026-11-30 11:52,
plus your request for a startup screen. The log caught the one case 6.4.0 did not
cover — a picture uploaded over plain HTTPS but answered by the Google *window* —
and the startup screen is new.

### New in 6.5.0

- **The startup screen actually appears now — and it can fix what it finds.** The app already carried a startup gate (`.boot-gate` styles, `runBootGate()`, the `/api/readiness` steps), but its markup was never in `index.html` and nothing called it, so it never rendered: the checks existed and nobody saw them. 6.5.0 puts the card in the page and runs it **before** the app starts, walking the six steps in order (Dependencies · File integrity · Accounts · Arena chats · Google chats · Models) with a progress bar, a per-step ↻ reload, and the app behind it unreachable until the blocking ones pass. A check that cannot run at all dismisses the gate instead of trapping you, and `?boot=0` (or `--no-boot`) skips the screen — what a tray/background start wants.
- **Missing dependencies can be installed from that screen.** The Dependencies step now lists the external components the app can use (WebView2 Runtime, cloudflared, Node.js, Python) as their own rows, each with its state, a plain sentence about what it is for, and — where an automatic install exists on this platform — an **Install** button. The install runs in the background through the same `arena.components` flow as Settings ▸ Components, the row shows a live progress bar, and when it finishes the step is re-checked so the gate reflects reality. A component that has no automatic install here says so rather than offering a button that does nothing. A missing *required* component (WebView2) fails the step; a missing optional one (cloudflared, Node, Python) is listed as a gap you can continue past.
- **A test dependency, on purpose.** The card has an **"Add a test dependency"** button: it registers a demo component (`arena-selftest`) that is *missing* until you install it from that very screen, so the whole flow — detection, Install button, progress bar, green tick — can be verified without uninstalling anything real. It writes one small JSON file in `%USERPROFILE%\.arena-cli` and downloads nothing; the button disappears once the row is listed.
- **No working account → sign-in in a dedicated window.** When neither arena.ai nor Google answers with a session, the Accounts step fails, the hint reads "Sign in to Arena or Google to continue.", and **Continue anyway stays hidden** — the only way forward is a sign-in button. "Sign in to Arena" opens arena.ai's own sign-in window (`/api/login` with `method: "window"` → `ENGINE.open_login()`) and polls `/api/login/poll` until it finishes; "Sign in to Google" opens the Google window on Google's sign-in page (`/api/google/sign-in`, watched so the account is stored the moment Google reports a session, then closed by itself). Neither is a jump into Settings, and your settings are not touched. When one account works, the other's button is still offered — as a warning, not a wall.

### Fixed in 6.5.0

- **A picture is now uploaded by the session that answers.** Your 11:52 turn shows the whole failure: the picture was uploaded over plain HTTPS with the saved cookie jar (`google image uploaded: 47027 bytes as image/png in 1.6s`), the question then hit Google's interstitial (`throttled`), the **Google window** answered instead — and Google replied *"The uploaded file expired or you don't have access to it."* The blob belonged to the jar's session, which the window is not. Since 6.5.0, when the window answers a turn with a picture, the window does the upload itself: both Lens calls run inside the page (`GET /v1/gsessionid` and `POST /v1/crupload` as an in-page `fetch` with `credentials: 'include'`), so the `vsrid`/`gsessionid` the question quotes come from the very session that renders it.
- **The expired-file card is never an answer.** That text is recognised in both languages it was seen in (`IMAGE_REF_MARKERS`), is filtered out of the stream instead of being typed into the bubble, triggers one re-upload inside the window, and — if the window still cannot read the picture — becomes an error that says what to do (sign in to Google again inside the Google window, then send the picture once more) with the window left open on that page. Over plain HTTPS the same card raises `image_ref_expired` instead of being returned as Google's reply.
- **The senior-Google subagent path works again.** `orchestrator_mcp._ask_senior_google` asked for a cookie helper that does not exist (`_google_cookies_for_http`), so every call died with `AttributeError` (11:55:39 and 11:55:49 in your log) and fell through to the webview. It now calls `_google_current_cookie()`.

## Arena Desktop v6.4.0

Built from the two artefacts you sent: a browser capture of a **real Google AI mode
turn with a picture attached** (`www.google.com` HAR of 2026-11-30 11:24) and
`desktop-12.log`. The capture turned out to contain the whole upload channel, so
pictures now really go to Google — and the log confirmed the 6.2.1 vote fix works.

### New in 6.4.0

- **Pictures are sent to Google AI mode.** The capture shows AI mode attaching an image through Google's Lens front end, in three calls: `GET lensfrontend-pa.clients6.google.com/v1/gsessionid` (routing for the upload, signed with `SAPISIDHASH`/`SAPISID1PHASH`/`SAPISID3PHASH` over the `SAPISID` cookie and the public Lens API key), `POST /v1/crupload` with an `application/x-protobuf` body carrying the picture, and then the question itself on `GET www.google.com/async/folif?…&q=<text>&vsrid=<descriptor>&gsessionid=<session>&vit=img`. All three are implemented from the capture: the protobuf request body is built field by field and was verified **byte for byte** against the recorded one, the `vsrid` is the unpadded base64url of that same descriptor (which is what the recording proves — decoding the captured `vsrid` gives exactly the descriptor Google was sent), and the `gsessionid` the question quotes is the one from the *upload* reply, not from the first call. In the recording Google answered "Да, я вижу это изображение" and described the screenshot, so this is the channel that works. In the app: attach a picture in Google AI mode, and the turn shows "Sending the picture to Google…", then asks with it. A second picture in the same turn is reported as not sent (the recorded query carries one `vsrid`), and if the upload is refused the turn says so in the card and still asks the question as text instead of failing. When HTTPS is rate-limited (your log shows `google http turn failed: throttled` on every turn), the Google window now opens the *image* query URL, so the picture is on the page it renders.
- **Documents are refused, not dropped.** Google's image channel takes pictures; a PDF or other file has no equivalent in the capture, so the composer and the server say "Google AI mode takes pictures, not documents" and keep the file in the chat. Arena modes still send both.

### Fixed in 6.4.0

- **The chat no longer flickers while an answer streams.** Every token used to rebuild the entire message list: the text blinked, the three "wave" dots next to `Generating…` lost most of their frames because their animation restarted on each rebuild, and the cursor stuttered. A token now rewrites only the body of the lane that is streaming — the card, its header, the dots and the blinking cursor stay in the DOM — and a full rebuild happens only when something structural changes (a source arrived, a tool card updated, the vote came in, a lane collapsed…) or, for Agent turns with live tool cards, at most every 2 s as a safety valve. Plain text turns can stay on the fast path indefinitely.
- **Battle voting: confirmed in the field.** `desktop-12.log` records three successful votes through the 6.2.1 path — `vote: ok=True success=True` for `tie` (10:33), `model_a` (11:15) and `both_bad` (11:16), each returning the revealed model ids. No change was needed; the earlier failures in the same log (08:54, 09:41) are from the build before it.
- **Photos in Battle reach arena.ai.** The log shows two battle turns with an image attachment returning `HTTP 200` — the 6.2.1 "a file needs a text" rule holds and the attachment shape is accepted.

## Arena Desktop v6.3.0

Two things from your report of 2026-11-30: pictures never reached **Google AI mode**,
and the chat panels of **Battle / Side by side / Direct** did not look like the site.
Both are addressed here — the Google one honestly (the transport really has no file
channel), the visual one by rebuilding the lane card.

### Fixed in 6.3.0

- **Google AI mode no longer pretends it received a picture.** Your screenshot showed Google answering "there are no images in your message" — because the file never left the app. Google AI mode is driven here over its `/async/folwr` HTTPS protocol (a text query plus page tokens); `google_http.py` has no upload channel, and the hidden-window fallback loads a search URL, so the attachment was silently dropped while the composer still showed it as attached. Now the composer refuses the send up front ("Google AI mode does not receive files: remove them (×) or switch to Arena", the file stays attached so you can switch modes with it), the local server refuses it too with the same explanation as an in-chat error instead of asking Google a question that cannot contain the picture, and the turn keeps the file chip in the transcript so nothing looks lost. Arena modes still send attachments normally.

### Redesigned in 6.3.0

- **Every answer is a card again — Battle, Side by side and Direct alike.** Lane surfaces were flattened to transparent in an earlier pass; they are now bordered rounded cards on a slightly lighter surface, with a hover edge, a stronger edge while generating, and a hairline under the identity row. Battle/Side by side get a wider reading column (1180px) so two lanes are readable next to each other; Direct stays at 860px.
- **Identity row like the site.** An anonymous Battle lane reads `ASSISTANT A` / `ASSISTANT B` in small caps; once the models are revealed (or in Direct/Side by side) the header shows the real model id in **monospace** next to the org mark, and the redundant `A`/`B` chip disappears.
- **Lane toolbar: regenerate · copy · collapse · wide.** Four icon buttons on the right of each card, dimmed until you hover the card: ↻ resends that exchange (it warns when the original message had a file, since the file is not re-uploaded), ⧉ copies the answer, ⌄ collapses the answer to a two-line preview you can click to reopen, ⤢ widens the lane to the full row for comfortable reading (the other lane drops below).
- **"Thought for N seconds".** The reasoning block is now folded behind the site's own wording, with the thinking window measured while the answer streams (chevron rotates when open), instead of a plain "Thinking" label.
- **The lane you voted for keeps a green edge** with a soft glow and a `best` chip, matching the site's revealed Battle result.
- **Streaming reads better**: `Generating…` sits in the toolbar of the lane that is working, and an empty lane shows the spinner line "Waiting for response text…" inside the card.

## Arena Desktop v6.2.1

Evidence-driven release: both Arena-side failures from 6.2.0 were reproduced from
your `desktop-11.log` and from a browser capture (HAR) of a real arena.ai session,
so the fixes below follow the website's own wire format instead of guessing at it.

### Fixed in 6.2.1

- **Battle voting is submitted the way the website submits it.** The capture shows the vote is a Next.js Server Action posted to the *chat route* — `POST /c/<evaluationSessionId>` with `next-action`, `next-router-state-tree`, `accept: text/x-component` and a JSON **array** of arguments — while the app was posting it to whatever page the hidden window happened to sit on. That page answered `{}`, which is exactly what React turns into "An unexpected response was received from the server". The probe now: skips the page's own `callServer` when the window is not on the chat route and posts straight to `/c/<session>` with the router state tree; repeats the post with the deployment headers (`x-arena-web-deployment` / `x-deployment-id`, discovered from an RSC prefetch) when the first answer is empty; and, if that still is not accepted, opens the chat page in the hidden arena.ai window and casts the vote once more through the page's own action. The argument list also carries `modelAId`/`modelBId` now (read from the evaluation session, remembered on the chat after the reveal), and revealed model names are taken from `publicName`/`displayName` as the reply actually spells them.
- **A photo without a text no longer dies with "User message is invalid".** The rejected request in the log had `userMessage.content: ""` next to a correct R2 attachment (`name`/`contentType`/`url`) — arena.ai refuses that combination in every mode, and its own model says the same in the capture: at least one word is required even with a file. The composer now says so before sending (button tooltip + a toast, the file stays attached), and the local server refuses the doomed request with the same explanation instead of forwarding it.
- **Add MCP closes on any click outside it — Settings still open.** The click-outside handler exempted everything inside `.modal-backdrop`, which is precisely where the menu lives when it is raised from Settings → Connectors, so the menu survived until Settings itself was closed. Any click outside the menu now dismisses it, and pressing `Add MCP` again toggles it.
- **The `Invalid uuid` appends in the older part of the log are explained.** They came from the `agent-runner:<session>` prefix reaching the `/api/chat/<id>/input` route, whose path parameter Arena validates as a bare uuid (`ZodError: Invalid uuid`, path `["id"]`). The current code strips that prefix before building the address, and the Agent appends later in the same log return HTTP 200; a test now pins the stripping so it cannot regress.

## Arena Desktop v6.2.0

### Fixed in 6.2.0

- **Closing the arena.ai window no longer freezes the app.** The verification window's close handler used to cancel the close and hide the window from a timer — both are blocking calls onto the one GUI thread that was waiting for the handler, which is why both windows hung (and the app sometimes died with them). The window is now allowed to close, all follow-up work happens on a worker thread, and the engine rebuilds a fresh arena.ai window on the next vote, send, cookie read or human check. Nothing has to be restarted after closing it.
- **Refresh and import no longer duplicate the tail of a chat.** Merging an Arena transcript into the local one required an exact turn-by-turn prefix; any difference (a tool card the desktop had and the snapshot lost, a name revealed in the browser) made the whole remote transcript land at the end again. Turns are now aligned by role plus text with a tolerant comparison, shared turns keep their local details (tools, votes, saved picks) and only genuinely new turns are appended.
- **Tool commands survive a reload.** Imported Agent transcripts dropped every tool call except settled image/voice picks, and the live stream never stored the tool input, so after a refresh all command cards rendered as empty shells. Both now carry the exact input (`command`, `path`, query, prompt) plus the output, and a tool-only turn is imported as its own assistant turn instead of being skipped.
- **A pending image/voice choice on arena.ai is visible in the app.** Re-entering a chat that Arena was still waiting on showed an empty conversation; the open pick is now imported as a waiting card that says the choice lives on arena.ai, instead of disappearing.
- **Edit mcp.json works again.** The Settings → Connectors button called a function name that no longer existed after the popover refactor (`ReferenceError: openConnectorConfigAction`), so it silently did nothing. It now opens `~/.arena-personal/mcp.json` in the system editor and says so.
- **Add MCP popover sits where you clicked and above the Settings window.** The menu is anchored to its button (flipping to the right edge when there is no room), re-measured after the first layout, raised above the modal backdrop instead of hiding behind it, and closes when its button is re-rendered or the dialog scrolls — previously it could float in a corner of the screen.
- **Official presets removed.** The button and its preset-gallery dialog are gone from Settings → Connectors; Add MCP keeps the two direct routes (CLI command, mcp.json).
- **A locked chat file no longer loses the turn.** `chat.json.tmp → chat.json` failed with `PermissionError [WinError 5]` whenever antivirus or an indexer held the file; the save now retries, falls back to a second temp file and then to a direct write, and logs what happened.
- **Static assets can never be served stale again.** The WebView2 profile survives updates and had been serving `app.js?v=6.0.0` inside a 6.1.0 build, which made fixes look "not applied". The cache-bust query is now stamped with the running version when the page is served.
- **Much more logging for the two Arena-side failures.** Battle voting and photo sends still fail against arena.ai in the field, so both paths now write the evidence needed to diagnose them: the vote logs the action id, Turbopack module, chunk, submitted ids and the raw flight reply (status, content type, body head) — and replays the same submission by hand when the page's own Server Action raises "An unexpected response was received from the server". Sends log the attachment parts going out (media type, size, URL host/path) and, on rejection, the full outbound body plus Arena's reply. Send `desktop.log` after reproducing it.

## Arena Desktop v6.1.0

### New in 6.1.0

- **Add MCP is a popover, not a modal.** The old "Add MCP server" window is gone: `Add MCP` now opens the same compact dropdown as the composer `+` menu with `Add with CLI command` and `Add with mcp.json`; both child dialogs (and the preset installer) are redesigned in the modern `#20201e` dark style with numbered steps, mono path boxes and clean field groups. Official presets moved to their own `Official presets` button in Settings → Connectors.
- **Photos send again.** Image-only messages (no text) are accepted end to end; Agent uploads that hit Arena's content-addressed dedupe (`alreadyExists`, no PUT URL) now succeed instead of erroring; when Python's HTTP stack cannot reach Arena storage, the same presigned PUT is retried through the arena.ai WebView2 window; native Agent file parts normalise absolute `https://arena.ai/…` CAS URLs to the relative form the website sends.
- **Battle voting works again.** Three compounding bugs fixed: unrevealed Battle replies no longer persist an "Arena model" placeholder (the UI read it as "already revealed" and hid the vote bar), a fresh reveal overwrites stale placeholder names on every pair of the session, and the injected vote probe now discovers the Turbopack module that exports `createServerReference` from the live chunks (with a Next.js Server-Action `Next-Action` flight-POST fallback) instead of trusting one hard-coded module id that Arena rotates on redeploy. The same discovery now backs the cx module and the archive action.
- **Model reveal after picking an Agent image.** Attribution is parsed from both snake_case and camelCase Arena shapes, reveal chunks match by `requestNodeId` as well as tool-call id, and when the stream carries no reveal chunk the app backfills it from the session snapshot (`GET /api/chat/:id`) and pushes the updated card live. The image/voice choice card is redesigned: modern dark surface, status chip, per-option model chips with reveal-pending state.
- **Tool cards show real durations and separate COMMAND / STDOUT.** A finished tool result no longer overwrites the recorded command: cards keep the input box (`COMMAND`, `FILE`, `EDIT`, `QUERY`, `URL`…) and a separate `STDOUT`/`OUTPUT` box, with the execution time (`228ms`) right of the green ✓ and a red `exit N` badge on failures. Durations are taken from the backend when present and measured client-side otherwise.
- **Agent tools are no longer "all bash".** Connector/Gateway/MCP calls executed through bash are titled by the connector tool (plug icon), and read/write/edit/search/web/image/voice/plan/sub-agent calls get their own names and icons in both the native Arena Agent stream and local Agent loop; the POSIX shell now prefers bash so distro profiles stop polluting stderr.

Arena Desktop is an unofficial MIT-licensed fork; Arena controls model availability, quotas and the behaviour of its online services.

## Arena Desktop v6.0.0

Major release rolling up everything since 5.0 (full changelog below). Arena Desktop is an unofficial MIT-licensed fork; Arena controls model availability, quotas and the behaviour of its online services.

### New in 6.0.0

- **MCP signature on agent tool cards.** When the Arena Agent uses an MCP tool through the Gateway from inside a bash call, the card now says so — e.g. `MCP: agent-desktop · desktop_launch, desktop_screenshot` — so you can see at a glance which local tools a given step used. Cards that use no MCP stay unlabelled.
- **Sub-agent chats can be deleted.** The delete button on a nested sub-agent chat silently did nothing: the confirmation dialog only searched the top-level chat list. It now finds chats nested under their parent, removes them immediately from the sidebar, deletes locally and archives on Arena like any chat — and if that sub-agent is still running, deleting its chat stops it first so it cannot keep writing into a deleted conversation.
- Carries all 5.8.x Gateway hardening (below), confirmed working in the field with native sub-agents.

### Everything added since 5.0

**v5.0.0 — speed, safety, chats, models, desktop**
- Agent file checkpoints with Undo, diffs in permission cards, parallel research sub-agents with time budgets, batched/deduplicated file reads, 90 s stream watchdog, idle-timeout shell with interactive commands blocked, MCP call timeouts, soft anti-loop.
- Full-text search across local chats, chat export to Markdown, fork a chat from any message, workspace folder/file snapshot as an attachment for tool-less modes, anti-autoscroll while streaming, previous/next message jumps.
- Favorite/hidden models with Vision/PDF capability badges, manual account-switch hint on 429, "Ask 3 models" parallel fan-out with summary, optional Elo badges (daily-cached), beta update channel.
- Windows completion toasts, Ctrl+Alt+A quick-ask window, scheduled automations.

**v5.1.x — resilience and rate-limit programme**
- Automatic continuation of a turn after network/5xx/empty failures (max 2 retries, 429-aware), soft anti-loop warnings instead of hard aborts, a prominent scroll-to-bottom button, a `delete_subagent` tool for the parent model, the cookie form available while signed in, and no send lockout during rate limits (hint only).
- Adaptive send pacing per account (token bucket; 429 waits in-queue), usage telemetry in Settings → Usage, agent context diet (read caching, earlier Compact warnings), light-model defaults for research sub-agents, opt-in daily-limit account failover.
- QoL: human-check window raises immediately, message queueing while generating, per-chat composer drafts, context-weight indicator (click = Compact), recent models group, Ctrl+F in-chat search, drag files from Workspace into the composer, completion toast/sound toggle.

**v5.5.x — Agent Gateway and components**
- Agent Gateway: selected local MCP servers exposed to the genuine Arena Agent through a temporary Cloudflare Quick Tunnel with pairing code, per-call approvals, session TTL/revoke, Settings → Gateway; Workspace Sync auto-start.
- Settings → Components: guided, checksum-verified installs (cloudflared, Node.js, Python, WebView2 detection).
- Rich Workspace file previews (sandboxed HTML/SVG, rendered Markdown, inline media/PDF).

**v5.6.x — native Agent protocol**
- Refresh of imported chats continued on arena.ai, native `ask_user` questions rendered as interactive cards, Agent image choices with full-size view and both-model reveal after picking.
- Fixes: stream cursor never moves backwards, continued Agent chats receive a fresh gateway block when the tunnel session changes, the built-in `workspace` MCP server (list/read/search/write/edit/run inside the picked folder) over the Gateway.

**v5.7.0 — voice, rendering, uploads, desktop integration**
- Native voice choice for Agent `add_voice` with previews and statistics.
- Streaming render keeps Reflections/tool cards/scroll state intact across tokens; Summary moved to the very end of a turn.
- Screenshot/upload pipeline: format by content (not extension), safe normalization, capability gating, upload diagnostics without private data, Retry/Remove without losing the draft.
- Ctrl+K command palette, Workspace Git panel (status/diff/stage/commit), styled HTML chat export, heavy-send badge, opt-in multi-account distribution for child chats, `arenadesktop://` deep links (no auto-send), DPAPI migration of stored credentials, Windows ARM64 CI builds.

**v5.8.x — native sub-agents and the Gateway hardening series**
- Up to six native Arena Agent sub-agents in parallel, each with its own Gateway, coordinating only through Workspace files; parent keeps working; children inherit permissions and can be stopped.
- Gateway shows `on` only when verified; component detection finds system-wide installs and "Check again" truly re-detects; cloudflared output is captured into Settings → Gateway and Copy diagnostics; QUIC tunnels that die fall back to HTTP/2 and the working protocol is remembered; tunnel verification depends on cloudflared's registration plus the loopback origin, not the local DNS resolver; synchronous `?wait=` jobs (one request = finished result), up to 40 steps per job.
- Per-instance local API token, scriptless Workspace HTML previews, plan-only unattended automations, code-mode deployment links verified against Arena's webdev metadata endpoint, input-only native `ask_user` events.

### Limits and verification

- Local validation at 6.0.0: non-browser and browser test suites pass on Linux (see the repository history for exact counts per patch), the x64 EXE passes PE architecture and embedded-content checks, and a real cloudflared tunnel was verified end-to-end. The maintainer's Windows machine confirms Gateway + sub-agents live against Arena; other live Arena behaviours can still change server-side.
- Windows builds are unsigned and can trigger SmartScreen. ARM64 is configured in CI but not locally tested. cloudflared's Windows x64 build requires emulation on Windows ARM64.
- The app does not solve human checks. Complete them in the Arena sign-in window.

### Download

Extract the source ZIP and run `Arena-Desktop.exe` from its top-level folder. The EXE is a GitHub release asset, not a committed source file.

- Windows x64 EXE: `Arena-Desktop.exe` — 30,168,056 bytes; SHA-256 `37a03077069989965e97b8f5929db37c1462fdb601ca2a9ecd7fe07ee8487266`.

Arena Desktop is not affiliated with or endorsed by Arena AI Inc. Original upstream: [PlayzAe/arena.ai-desktop](https://github.com/PlayzAe/arena.ai-desktop). License: MIT.
