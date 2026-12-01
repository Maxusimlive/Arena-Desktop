<p align="center">
  <img src="assets/logo.png" alt="Arena Desktop logo" width="96" />
</p>

<h1 align="center">Arena Desktop</h1>

<p align="center">
  <b>An unofficial desktop app for <a href="https://arena.ai">arena.ai</a> — chat, battles, a real Agent Mode,
  and models that can work on the files on your PC, all in one Windows window.</b>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/version-6.12.8%20%28release%201.1__recode%29-8b5cf6?style=flat-square" alt="Version 6.12.8" />
  <img src="https://img.shields.io/badge/platform-Windows%2010%2F11-blue?style=flat-square" alt="Windows 10/11" />
  <img src="https://img.shields.io/badge/python-3.11%2B-3776ab?style=flat-square" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/models-400%2B%20via%20arena.ai-10b981?style=flat-square" alt="400+ models via arena.ai" />
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-green?style=flat-square" alt="MIT license" /></a>
</p>

<p align="center">
  <img src="docs/screenshots/home.png" alt="Arena Desktop home screen (demo data)" width="900" />
</p>

> [!IMPORTANT]
> Arena Desktop is an **unofficial, community-built client**. It is not affiliated with or endorsed by Arena AI Inc.
> You sign in with your own arena.ai account and are responsible for following arena.ai's terms.
> The app never solves human checks for you — when arena.ai asks for one, you complete it yourself.

---

## What is it?

Arena Desktop brings the full arena.ai experience into a native Windows app and adds a local workspace on top:

- **Every arena mode, in-app**: Battle, Side by Side, Direct and a genuine **Agent Mode** that talks to
  arena.ai's own agentic API over clean HTTPS requests — no browser tab, no typing into the website,
  no window automation delivering your messages.
- **Every modality**: Text, Image, Web Search, Code, Video and Auto, with the same rules as the website
  (Video and Auto are Battle-only; manual model picking appears only where arena.ai allows it).
  Attachments go through Arena's own content-addressed upload with the upload binding its runtime expects,
  so photos and files actually reach the agent.
- **Models that can touch your files**: with **Workspace Sync** on, models in Direct / Side by Side /
  Battle — and the built-in Local Agent — can list, read, write and edit files and run commands in a
  folder you choose, under a permission mode you control. Results loop back to the model automatically.
- **Talk to the agent while it works**: a message you type during a running Agent turn is appended
  straight into the live Arena session — the working agent reads it between its steps. The inbox queue
  remains only as a fallback when no turn is live.
- **MCP servers and official Arena connectors**: local MCP servers (presets, JSON or CLI command) for the
  local tool loop, plus your account's Arena connectors with per-connector on/off switches and
  health-based priority; connectors that refuse from your region disable themselves after repeated refusals.
- **A proper desktop workflow**: multiple arena.ai accounts with one-click switching, several chats
  generating in parallel with live status marks, local + cloud history, attachments, resizable panels.

Arena Desktop is a **harness, not a model**: all generation happens on arena.ai with your account.
The app orchestrates chats, tools, files and permissions around it.

## Features

### Chat & modes
- Battle Mode with anonymous A/B answers and real voting; models are revealed after your vote.
- Side by Side and Direct with arena.ai's live model catalog (400+ models, no hardcoded lists).
- Agent Mode with two backends (default in **Settings → Permissions**):
  **Arena Agent** — arena.ai's own agentic mode streamed natively in-app (research, code, web search,
  files, clarifying questions, image/voice choices); **Local Agent** — an arena model driving tools on your PC.
- A chat's mode, modality and model lock after the first message, exactly like on the website.
- Answers stream token by token; tool calls render as clean activity cards, never as raw markup.
- A stopped turn stays stopped: Stop cancels the generation for real — no ghost text afterwards.
- Dead Arena refusals ("Something went wrong" with zero content) auto-retry once inside the same
  generation; turns that carried files retry text-only, and a failed attempt is replaced by your
  manual resend instead of stacking duplicates.

### Workspace Sync & permissions
- The **Workspace Sync** switch sits next to the permission selector in every mode. On: models get the
  automatic folder-tools loop (`ls`, `read_file`, `search`, `write_file`, `edit_file`, `mkdir`, `delete`,
  `run_cmd`) in the folder you selected, and files the native Arena Agent creates in its cloud workspace
  are downloaded into that folder automatically (hash-deduped, one permission decision per chat).
- Long tool outputs are saved to `.arena-artifacts/` and only a preview travels back; repeated output
  lines collapse; a model that keeps repeating the same tool call is stopped automatically.
- **Undo agent changes**: a checkpoint snapshot precedes every overwrite/delete — one-click Undo per turn.
- **Ask several models at once**: in Direct, fan one prompt out to 2–4 models; every answer lands in its
  own sub-chat and the main chat gets all answers plus a short comparison.
- **Sub-agents**: the Local Agent (and the native Arena Agent, up to six children) can delegate
  self-contained sub-tasks to child chats with their own session and tool loop; only the summary returns.
- **Plan approval & live checklist**: substantial changes start with an Approve/Cancel card and a visible
  `set_todos` checklist; `AGENTS.md` and `MEMORY.md` in the workspace root travel with new conversations.
- **The model can ask you**: `ask_user` pauses mid-task with 2–4 options plus free text; Arena's own
  structured questions work the same way and stay in the transcript.
- **Automations**: scheduled Local Agent runs (daily / hourly / every N minutes), each run its own chat.
- **Compact** next to Workspace Sync: one click continues a near-limit chat in a fresh Arena session
  seeded with a summary; the full transcript stays in the app.
- **Memory across chats**: a general memory plus a per-project `MEMORY.md`, editable in Settings → Memory.
- Full-text chat search, Markdown and styled-HTML export, fork-from-any-message, Ctrl+K command palette,
  Workspace Git tab (status, diff, stage/unstage, local commits), `arenadesktop://` deep links.
- Background workspace processes the agent can start (`run_cmd background=true`) report into an event
  inbox with anti-flood coalescing — the agent is never buried in notifications.

### Accounts, gateway, safety
- Multiple arena.ai accounts; saved cookies and sessions are protected with Windows DPAPI for the
  current user (older plaintext files migrate on load).
- **Agent Gateway**: with Workspace Sync, a pairing-protected tunnel exposes your chosen MCP servers and
  the workspace folder to the genuine Arena Agent; it reports on only after its health endpoint responds,
  repeated failed checks turn it off, sessions expire and are revocable with one click. The one external
  helper (cloudflared, official build, checksum-verified) installs only when you ask.
- Local API requests use a per-process token; HTML workspace previews are scriptless and network-restricted.
- Friendly errors: rate limits explain which limit hit and when it resets; built-in pacing queues a
  resend until Arena's reset instead of killing tasks.
- Rich previews: HTML in a sandbox, Markdown as a document, images/audio/video/PDF inline.

<p align="center">
  <img src="docs/screenshots/agent-mode.png" alt="Agent Mode with Workspace Sync (demo data)" width="900" />
</p>

## Quick start

### Get the EXE (easiest)

With the GitHub CLI signed in, in any empty folder:

```bash
gh release download 1.1_recode
```

—or take `Arena-Desktop.exe` from the [latest release](../../releases). Save it in a normal folder and
double-click. No Python needed. Requires 64-bit Windows 10/11 with the Microsoft Edge **WebView2 Runtime**
and .NET Framework 4.8 (Windows 11 includes both). The one-file EXE unpacks slowly the first time and —
being unsigned — may trigger a SmartScreen warning. Click the profile area → **Sign in**, finish sign-in
in the Arena window, and you're ready.

### Run from source

1. Extract the source tree to a normal folder (don't run it inside a ZIP).
2. Install **Python 3.11+** and the Edge WebView2 Runtime.
3. Double-click **`START_ARENA_DESKTOP.bat`** — first launch creates `.venv` and installs
   `requirements.txt` (internet required), then opens the app.

Manual launch:

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m arena.desktop
```

A terminal CLI (`python arena-cli.py`) is kept from the project's origins.
App data (config, chats, accounts, logs) lives in `%USERPROFILE%\.arena-personal\`.

## Using the app

- **Pick a folder** with the workspace chip left of the composer, choose a permission mode, and turn
  **Workspace Sync** on if models may work in that folder.
- **Mode menu**: Battle / Agent / Side by Side / Direct. **Work type**: Video / Image / Web Search /
  Code / Text / Auto (hidden in Agent Mode).
- **Agent Mode** never asks you to pick a model — Arena routes automatically, like on the website.
  Type while it works and the note reaches the running turn; the composer confirms the delivery.
- **Accounts menu** (profile, bottom-left): switch accounts, **+ Add account**, Settings, Sign out.
- **Right panel**: workspace file tree on top, **Connectors** below (Arena connectors + local MCP servers).
- The UI has a built-in demo mode (`?demo=1`) with simulated data — handy without an account.

## Build the EXE yourself

```powershell
.\.venv\Scripts\python.exe -m pip install pyinstaller
.\.venv\Scripts\python.exe -m PyInstaller arena-cli.spec --noconfirm
# → dist\Arena-Desktop.exe  (single file, windowed)
```

`scripts/check_exe.py <path-to-exe>` sanity-checks a built binary (bundled modules, assets, version);
`--source` runs the same markers against the working tree. CI (`.github/workflows/build-windows.yml`)
builds x64 and arm64 artifacts on every push.

## Tests

```powershell
.\.venv\Scripts\python.exe -m pip install pytest playwright
.\.venv\Scripts\python.exe scripts/run_test_groups.py   # timed unit/API groups
$env:RUN_BROWSER_TESTS=1; .\.venv\Scripts\python.exe -m pytest tests/test_ui_browser.py  # UI suite (demo mode)
```

## How it works

```
┌──────────────────────────── Arena Desktop (pywebview / WebView2) ───────────────────────────┐
│  Single-page UI  ──►  local Flask API + SSE streaming  (arena/web/)                          │
│                              │                                                               │
│        ┌─────────────────────┼──────────────────────────┐                                    │
│        ▼                     ▼                          ▼                                    │
│  arena.ai session      native Arena Agent         local tool loop                           │
│  (sign-in, reCAPTCHA    (create/append/stream       (arena/agent.py + MCP via                 │
│   token, human checks)   over HTTPS, resumable)      arena/connectors.py, gateway)           │
└──────────────────────────────────────────────────────────────────────────────────────────────┘
```

| Module | Role |
| --- | --- |
| `arena/desktop.py` | Native window shell (pywebview + Edge WebView2) |
| `arena/web/app.py` | Flask API, SSE streaming, chat orchestration, accounts, uploads |
| `arena/web/static/` | The whole UI (HTML/CSS/JS, no build step) |
| `arena/engine.py` | arena.ai window: sign-in, reCAPTCHA token, human checks (never message delivery) |
| `arena/contracts.py` | arena.ai wire formats: chat bodies, stream parsing, uploads |
| `arena/native_agent.py` | Native Arena Agent protocol (session create/append/stream, file bindings) |
| `arena/gateway.py` | Local tool gateway + pairing-protected tunnel for the Arena Agent |
| `arena/orchestrator_mcp.py` | Senior-model orchestration (HTTPS-only transports) |
| `arena/agent.py` | Local folder-tools loop: tool guide, parsing, execution |
| `arena/connectors.py` | Local MCP server manager (config, runtime, tool calls) |
| `arena/desktop_connectors.py` | Built-in desktop connectors exposed to the Arena Agent |
| `arena/permissions.py` | Permission modes and per-chat approval broker |
| `arena/models.py` | Dynamic model catalog from arena.ai |
| `arena/google_http.py` / `arena/google_ai.py` | Google AI mode over HTTPS / window fallback for humans |
| `arena/history_sync.py` | Converts arena.ai cloud history to local chats |
| `arena/cli.py`, `arena/ui/`, `arena/tools/` | Terminal CLI from the project's origins |

## Honest limitations

- **Windows only** (WebView2). macOS/Linux would need a different shell.
- **Arena's own limits apply** and cannot be bypassed from any client: daily spend caps, per-modality
  and per-model rate limits, and the new-account gate for Video. The app explains them; it can't lift them.
- **Human checks stay manual** by design: the app opens the check, you tick it.
- **Code mode is arena's sandbox**, not your PC: the app mirrors files the model created/edited, but the
  sandbox can't see arbitrary local files. See [`KNOWN_ISSUES.md`](KNOWN_ISSUES.md) for the current list.
- The EXE is **not code-signed**, so SmartScreen may warn on first run.
- arena.ai changes its frontend regularly; a bigger overhaul could still require an app update.
  Per-version history lives in [`RELEASE_NOTES.md`](RELEASE_NOTES.md).

## Project layout

```
Arena-Desktop/
├── arena/                  # application package (see module table above)
│   ├── web/                # Flask backend + static UI
│   └── tools/  ui/         # CLI-era tools and terminal UI
├── assets/                 # icon and logos
├── docs/screenshots/       # README images
├── scripts/check_exe.py    # built-EXE verification
├── tests/                  # pytest suites (unit/API + browser UI)
├── arena-cli.py            # CLI entry point (also the PyInstaller entry)
├── arena-cli.spec          # PyInstaller spec → single-file Arena-Desktop.exe
├── requirements.txt
├── START_ARENA_DESKTOP.bat # one-double-click source launcher
├── RELEASE_NOTES.md        # per-version changelog
├── START_HERE.md           # short user guide
└── KNOWN_ISSUES.md
```

## Credits & license

Arena Desktop grew out of the open-source arena.ai desktop/CLI work by
[PlayzAe](https://github.com/PlayzAe) and contributors, and has since been heavily reworked
(full in-app Arena Agent Mode, Workspace Sync tool loop, MCP support, multi-account auth,
parallel chats, and a redesigned interface). Thanks to everyone whose code and research it builds on.

Released under the [MIT License](LICENSE). Not affiliated with Arena AI Inc.; “Arena” is used
descriptively to name the service this client connects to.

## Contact

Questions, ideas or feedback? Reach the maintainer on Discord:

[![Discord](https://img.shields.io/static/v1?label=Discord&message=%40.max_power._&color=5865F2?style=flat-square&logo=discord&logoColor=white)](https://discord.com/users/877543689428287489)

DMs are open — `@.max_power._`. For bugs and feature requests, [GitHub Issues](../../issues) still work best.
