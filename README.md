<p align="center">
  <img src="assets/logo.png" alt="Arena Desktop logo" width="96" />
</p>

<h1 align="center">Arena Desktop</h1>

<p align="center">
  <b>arena.ai as a Windows app: every chat mode, the real Agent Mode, and your own files —
  in one window, with your own account.</b>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/release-1.1__recode%20%28build%206.12.8%29-8b5cf6?style=flat-square" alt="Release 1.1_recode" />
  <img src="https://img.shields.io/badge/platform-Windows%2010%2F11%20x64%2Farm64-blue?style=flat-square" alt="Windows 10/11" />
  <img src="https://img.shields.io/badge/python-3.11%2B-3776ab?style=flat-square" alt="Python 3.11+" />
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-green?style=flat-square" alt="MIT license" /></a>
</p>

<p align="center">
  <img src="docs/screenshots/home.png" alt="Arena Desktop home screen (demo data)" width="900" />
</p>

> [!IMPORTANT]
> Unofficial, community-built client. Not affiliated with or endorsed by Arena AI Inc.
> You sign in with your own arena.ai account and follow arena.ai's terms.
> Human checks stay human: the app opens the check, you complete it.

---

## The idea

arena.ai is a website; Arena Desktop is the same service as a desktop tool. Everything the site does —
Battle, Side by Side, Direct, Agent Mode, the live 400+ model catalog, images, web search, code, video —
runs inside one Windows window against your own account. On top of the site's feature set the app adds
what a browser tab cannot: a local workspace your models may work in, background processes, scheduled
runs, several accounts and several parallel chats, and a gateway that lets the genuine Arena Agent use
tools on your PC.

The app is a **harness, not a model**: every generation happens on arena.ai. What the app owns is the
plumbing — sessions, streams, uploads, tools, files, permissions.

## What it does today

**Chat, the site's way.** Battle with real anonymous voting and reveal, Side by Side, Direct with
fan-out to 2–4 models, every modality with the site's rules. Modes, modalities and models lock after
the first message, answers stream token by token, tool calls render as activity cards. A stopped turn
stays stopped; a dead Arena refusal retries once by itself; a failed send is replaced by your resend
instead of stacking duplicates.

**Agent Mode, two backends.** *Arena Agent* is arena.ai's own agentic runtime, driven natively over its
HTTPS API — sessions resume, clarifying questions appear as cards, image and voice choices work in-app,
files you attach reach the model through Arena's content-addressed storage with the upload binding its
runtime requires. *Local Agent* is an arena model driving tools on your computer. You pick the default
backend in Settings → Permissions; each chat keeps the one it was created with.

**Talk to a running agent.** Type while the agent works and your note is appended straight into the
live session — the agent reads it between its steps, in the same turn. When no turn is live, notes fall
back to an inbox that is drained at turn end (capped and coalesced, never a flood).

**Your files, your rules.** Workspace Sync gives models a folder-tools loop (`ls`, `read_file`,
`search`, `write_file`, `edit_file`, `mkdir`, `delete`, `run_cmd`) in a folder you choose, under a
permission mode you control. Long outputs are truncated to previews with full copies in
`.arena-artifacts/`; every overwrite/delete is checkpointed with one-click Undo; files the Arena Agent
creates in its cloud workspace land in your folder automatically.

**Gateway and connectors.** With Workspace Sync, a pairing-protected tunnel exposes your workspace and
chosen local MCP servers to the genuine Arena Agent; it turns on only after a health check and turns
itself off after repeated failures. Arena connectors (GitHub, Drive, Notion, …) are managed in-app with
per-connector switches, health-based priority and auto-disable after regional refusals.

**Desktop-grade workflow.** Multiple accounts with DPAPI-protected sessions and one-click switching;
parallel generating chats with live status; local + cloud history with full-text search, Markdown and
styled-HTML export, fork from any message; Ctrl+K palette; a Workspace Git tab; `arenadesktop://` deep
links; scheduled automations; background shell processes that report into an event inbox; sub-agents
for both agent backends; Compact for near-limit conversations; `MEMORY.md` + `AGENTS.md` project memory;
rich previews (sandboxed HTML, Markdown, images, audio, video, PDF); a demo mode (`?demo=1`) that needs
no account at all.

## Install

**EXE (no Python needed).** With the GitHub CLI signed in, in any empty folder:

```bash
gh release download 1.1_recode
```

or take `Arena-Desktop.exe` from [Releases](../../releases). Double-click it. Needs 64-bit Windows 10/11
with Edge WebView2 Runtime and .NET Framework 4.8 (both ship with Windows 11). Unsigned, so SmartScreen
may warn once. Then profile area → **Sign in** → done.

**From source.**

```powershell
git clone https://github.com/Maxusimlive/Arena-Desktop.git
cd Arena-Desktop
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m arena.desktop
```

or double-click `START_ARENA_DESKTOP.bat`, which does the venv for you on first launch.
A terminal CLI survives from the project's origins: `python arena-cli.py`.
App data (config, chats, accounts, logs) lives in `%USERPROFILE%\.arena-personal\`.

## Using it

- Workspace chip left of the composer picks the folder; the selector next to it picks the permission
  mode; **Workspace Sync** decides whether models may touch the folder at all.
- Mode menu: Battle / Agent / Side by Side / Direct. Work-type menu: Text / Image / Web Search / Code /
  Video / Auto (Video and Auto are Battle-only, as on the site).
- Agent Mode picks no model — Arena routes it, like on the site. Typing during a run steers the live turn.
- Profile menu (bottom-left): accounts, **+ Add account**, Settings, Sign out.
- Right panel: workspace file tree above **Connectors** (Arena connectors + your MCP servers).

## Develop

```powershell
# single-file EXE
.\.venv\Scripts\python.exe -m pip install pyinstaller
.\.venv\Scripts\python.exe -m PyInstaller arena-cli.spec --noconfirm

# verify a built EXE (or the working tree with --source)
.\.venv\Scripts\python.exe scripts/check_exe.py dist\Arena-Desktop.exe

# tests
.\.venv\Scripts\python.exe -m pip install pytest playwright
.\.venv\Scripts\python.exe scripts/run_test_groups.py
$env:RUN_BROWSER_TESTS=1; .\.venv\Scripts\python.exe -m pytest tests/test_ui_browser.py
```

CI (`.github/workflows/build-windows.yml`) builds x64 and arm64 artifacts on every push.

## Architecture in one picture

```
        single-page UI (arena/web/static, no build step)
                        │  HTTP + SSE, per-process token
        local Flask API (arena/web/app.py)
           │                 │                    │
   arena.ai session     native Arena Agent    local tool loop
   sign-in, reCAPTCHA   create / append /     arena/agent.py + MCP
   token, human checks  stream over HTTPS     connectors, gateway tunnel
```

| Module | Role |
| --- | --- |
| `arena/desktop.py` | window shell (pywebview + Edge WebView2) |
| `arena/web/app.py` | Flask API, SSE streaming, chats, accounts, uploads |
| `arena/web/static/` | the whole UI |
| `arena/engine.py` | arena.ai window: sign-in, reCAPTCHA token, human checks — never message delivery |
| `arena/contracts.py` | arena.ai wire formats: bodies, streams, uploads |
| `arena/native_agent.py` | Arena Agent protocol: sessions, appends, file bindings |
| `arena/gateway.py` | local tool gateway + pairing-protected tunnel |
| `arena/orchestrator_mcp.py` | senior-model orchestration (HTTPS transports only) |
| `arena/agent.py`, `arena/connectors.py` | local folder-tools loop and MCP manager |
| `arena/desktop_connectors.py` | built-in desktop connectors for the Arena Agent |
| `arena/permissions.py` | permission modes, per-chat approval broker |
| `arena/models.py` | live model catalog from arena.ai |
| `arena/google_http.py`, `arena/google_ai.py` | Google AI mode: HTTPS first, window for humans |
| `arena/history_sync.py` | cloud history → local chats |

## Honest limits

- Windows only (WebView2); macOS/Linux would need another shell.
- Arena's caps are Arena's: daily spend, per-modality and per-model limits, the new-account video gate.
  The app explains each refusal and paces around short throttles; it cannot lift any of them.
- Code mode runs in arena's sandbox, not on your PC; the app mirrors what the sandbox created.
- The EXE is unsigned; SmartScreen warns on first run.
- arena.ai redesigns its frontend from time to time; a large overhaul can require an app update.
  Per-version history: [`RELEASE_NOTES.md`](RELEASE_NOTES.md). Open bugs: [`KNOWN_ISSUES.md`](KNOWN_ISSUES.md).

## Roots

Arena Desktop grew out of the open-source arena.ai desktop/CLI work by
[PlayzAe](https://github.com/PlayzAe) and contributors; everything above the CLI origins — native Agent
Mode, Workspace Sync, MCP, gateway, multi-account, the current interface — was rebuilt since.
MIT license; “Arena” names the service this client connects to, nothing more.

Questions or ideas: Discord `@.max_power._`
([profile](https://discord.com/users/877543689428287489)), or [GitHub Issues](../../issues) for bugs.
