# Known issues

Things that are broken or unfinished in Arena Desktop. Fixes and pull requests are welcome.

## Code mode (arena.ai's sandbox)

- **Your local files are not in arena's sandbox.** The model builds in arena.ai's own sandbox, so it only sees files it made there. Arena Desktop copies what it creates and edits into your folder, and sends back the files *it* wrote that you changed. Files it never wrote (for example an old `kimi-k3.txt`) are not sent, so asking it to edit one makes it create a new file instead.
- **No file tree, editor or "Building..." view yet.** arena.ai shows a file tree, a code editor and a live preview while it builds. The app only shows the activity rows ("Created src/App.tsx") and the preview link.
- **Commands and media stay in the sandbox.** `bash` steps (like `npm install`) and `fetch_media` images run only in arena's sandbox. Run `npm install` in your folder yourself.
- **Preview link:** the `<id>.arena.site` link is picked up when arena.ai sends it in the stream; when arena finishes building after the stream ends, the link may not appear yet.
- **Battle in Code mode** writes each model's files to `option-a` and `option-b`. Not tested live yet.

## Google AI mode

- **Documents are not sent to Google — pictures are.** Since 6.4.0 a picture travels through Google's own Lens channel (`/v1/gsessionid` → `/v1/crupload` → `/async/folif?…&vsrid=…&vit=img`), reconstructed from a browser capture. A PDF or any other document has no such channel in that capture, so the composer and the server refuse it with "Google AI mode takes pictures, not documents" and keep the file in the chat; Arena modes still send both.
- **One picture per Google turn.** The recorded image query carries a single `vsrid`; with several attachments the first is sent and the card says how many stayed behind. Multi-image queries are not reverse-engineered yet.
- **Google rate-limits this session often.** The field log shows `google http turn failed: throttled` on nearly every turn: Google answers the plain HTTPS request with its JavaScript interstitial. The turn then falls back to the Google window (which renders AI mode for real) and opens the image query there when a picture was attached. Nothing to fix in the app — it is Google's pacing of the account/network.
- **A picture answered by the window is uploaded twice.** Because a blob belongs to the session that uploaded it (the 11:52 turn in `desktop-13.log` proved the other way round: *"The uploaded file expired or you don't have access to it"*), a throttled turn with a picture uploads it once over HTTPS and once inside the window. Since 6.5.0 both uploads use Google's own Lens channel, so the second one is the one that is quoted; the cost is a few hundred milliseconds and one extra request to Google per affected turn.
- **No conversation memory on Google's side.** Each turn is composed locally from the last couple of messages (`_google_compose_query`), so Google sees one query, not a thread.

## Accounts

- **The Google badge can lag a real sign-out by one window visit.** A silent window's last proven session now outranks the jar probe, so a session that died while the window was closed shows as signed in until the window answers again or Settings ▸ Google ▸ verify re-asks Google. Proven-dead sessions still get the expired mark and the purge dialog.
- **The expired-accounts dialog returns on every launch while anything is expired.** "Keep them" is a decision for this launch only; the accounts stay in the menus (marked) until you remove them or sign in to them again. Purging the *current* Arena account leaves the app with no current account until you pick or sign in to another one.
- **A stored Google session shows as signed in without a fresh live proof.** When Google rate-limits the probe and no window is open, the badge trusts the saved session (`source: "stored"`). Settings ▸ Google ▸ verify re-asks Google and will mark the account expired if Google rejects it.

## MCP servers proposed by the agent

- **Mid-turn cards appear within one poll tick (2 s).** Not instantly: the pending-decision poll runs on a timer while a generation is live. If the app window is in the background, the OS notification still fires at `BROKER.ask` time.

- **The approval card waits up to 180 s.** If you never answer, the agent is told the request timed out as a decline and proceeds without the server. The proposal is not queued anywhere: ask again and the card comes back.
- **Approving starts the server immediately.** A server that crashes on start shows its error in Settings ▸ Connectors like any other MCP server; the proposal flow does not retry.

## Startup screen

- **The account rows need the network.** The probe asks arena.ai `/api/me` and Google; with no connection the rows say "Could not check this session: …" and offer no sign-in button (an unknown session is not a dead one). The screen only blocks when the probe *finished* and neither account works — otherwise **Continue anyway** is there.
- **Component versions are cached per launch.** A component installed while the app is running shows up on the next detection, not instantly — the same behaviour as Settings ▸ Components. The account probe refreshes after 10 s or straight after a sign-in window closes.
- **The demo dependency writes one small file** (`boot-selftest.json` in `%USERPROFILE%\.arena-cli`) and downloads nothing. It exists only so the screen can be verified; it stops being listed as soon as it is switched off again.
- **Skipping the screen** (`--no-boot`, `ARENA_BOOT_SCREEN=0`, demo mode) also skips the checks: the app starts straight away, and a missing component then shows up only where the feature that needs it is used.
- **Installer windows are still visible.** Detection is windowless, but an actual install (the WebView2 bootstrapper, a winget package) opens its own window on purpose — you have to see it and click through it.

## Chats

- Switching models inside a chat now keeps the same arena.ai conversation, like arena's own follow-up box. Not tested live yet; if arena.ai refuses it, the app starts a new conversation.
- Some models (seen with glm-5.3-flash and in Battle) use arena.ai's built-in tools instead of the app's file tools. Their file writes are copied from the stream into your folder; reads of your local files still need the app's tools.

## Testing

- The live test scripts close `arena-ai.exe` and change the shared folder setting while they run. Close the app before running them.

## Logs

- `%USERPROFILE%\.arena-cli\desktop.log`: every send, its HTTP status, human checks and each sandbox step.
- Start the app with `ARENA_STREAM_DUMP=1` to save every raw stream line to `%USERPROFILE%\.arena-cli\streams\`.
