"""
Arena Desktop Connectors — lazy Arena-style connector architecture (`desktop_*` tools)
that works identically across Native Agent Mode, Direct, Side-by-Side, and Battle,
without colliding with Arena.ai's cloud connectors (`list_connector_tools`).

Built-in connectors:
  - orchestrator   (Google AI Mode Senior: plan / review / consult — bridged from MCP)
  - github         (gh CLI or PAT: issues, PRs, code search, workflow runs)
  - notion         (Integration Token: search pages, read blocks, create/append notes)
  - google_drive   (OAuth token: search, list, read files)
  - gmail          (OAuth token: list messages, read message, send email)
  - telegram       (Bot Token / Chat ID: get_me, get_updates, send_message)
  - slack          (Bot Token / Webhook: list_channels, read_channel, post_message)
  - discord        (Bot Token / Webhook: read_messages, send_message)
  - roblox_studio  (Official Roblox Studio built-in StudioMCP bridge + Open Cloud)
  - kaggle         (Kaggle API: datasets search/files/download, competitions, notebooks)
  - web_fetch      (Fetch web pages, JSON APIs, links from local network)
  - memory         (Local persistent knowledge base & notes vault)
  + Every configured local MCP server is automatically exposed under its own slug!
"""

from __future__ import annotations

import base64
import html
import io
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple


GATEWAY_SERVER_NAME = "desktop_connectors"
GATEWAY_ALIAS_PREFIX = "__desktop_conn__:"

# These two ship as plain functions of the app: always on, called by their own
# tool names on the desktop_connectors server, with no card in Settings and no
# on/off switch. Everything else in BUILTIN_SPECS is a connector a person can
# turn off.
BUILTIN_FUNCTIONS = ("web_fetch", "memory")


def default_state_path() -> Path:
    return Path.home() / ".arena-personal" / "desktop_connectors.json"


def default_vault_path() -> Path:
    return Path.home() / ".arena-personal" / "memory_vault.json"


def _http_json(
    url: str,
    *,
    method: str = "GET",
    headers: Optional[Dict[str, str]] = None,
    body: Optional[Any] = None,
    timeout: int = 20,
) -> Any:
    hdrs = {"User-Agent": "ArenaDesktop/6.0", "Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json; charset=utf-8")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(512_000).decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip() else {"ok": True}
    except urllib.error.HTTPError as e:
        err_body = e.read(4096).decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {e.code}: {err_body[:400]}") from e


def _strip_html(raw: str) -> str:
    cleaned = re.sub(r"(?is)<(script|style|noscript).*?>.*?</\1>", " ", raw)
    cleaned = re.sub(r"(?s)<[^>]+>", " ", cleaned)
    cleaned = html.unescape(cleaned)
    return re.sub(r"[ \t]+\n", "\n", re.sub(r"\s+", " ", cleaned)).strip()


def find_roblox_studio_mcp(custom_path: str = "") -> Optional[List[str]]:
    """Auto-detect Roblox Studio's built-in StudioMCP launcher or standalone binary."""
    custom = (custom_path or "").strip().strip("\"'")
    if custom:
        expanded = Path(os.path.expandvars(custom)).expanduser()
        if expanded.exists():
            cmd = [str(expanded)]
            if "rbx-studio-mcp" in expanded.name.lower():
                cmd.append("--stdio")
            return cmd
        if shutil.which(custom):
            cmd = [custom]
            if "rbx-studio-mcp" in custom.lower():
                cmd.append("--stdio")
            return cmd

    if os.name == "nt":
        local_app = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        mcp_bat = local_app / "Roblox" / "mcp.bat"
        if mcp_bat.exists():
            return [str(mcp_bat)]
        versions_dir = local_app / "Roblox" / "Versions"
        if versions_dir.is_dir():
            candidates = sorted(
                versions_dir.glob("*/StudioMCP.exe"),
                key=lambda p: p.stat().st_mtime if p.exists() else 0,
                reverse=True,
            )
            if candidates:
                return [str(candidates[0])]
    else:
        for mac_path in (
            Path("/Applications/RobloxStudio.app/Contents/MacOS/StudioMCP"),
            Path.home() / "Applications" / "RobloxStudio.app" / "Contents" / "MacOS" / "StudioMCP",
            Path("/Applications/RobloxStudioMCP.app/Contents/MacOS/rbx-studio-mcp"),
        ):
            if mac_path.exists():
                cmd = [str(mac_path)]
                if "rbx-studio-mcp" in mac_path.name.lower():
                    cmd.append("--stdio")
                return cmd
    return None


def resolve_kaggle_auth(cfg: Dict[str, str]) -> Optional[Dict[str, str]]:
    """Resolve Kaggle credentials from connector config, env vars, or ~/.kaggle/kaggle.json.
    Accepts KGAT_... bearer tokens, {"username":"...","key":"..."} JSON, 'user:key', or separate fields.
    """
    raw_tok = (cfg.get("api_token") or os.environ.get("KAGGLE_API_TOKEN") or "").strip()
    username = (cfg.get("username") or os.environ.get("KAGGLE_USERNAME") or "").strip()

    if raw_tok.startswith("{") and raw_tok.endswith("}"):
        try:
            parsed = json.loads(raw_tok)
            if isinstance(parsed, dict):
                username = str(parsed.get("username") or username).strip()
                raw_tok = str(parsed.get("key") or parsed.get("token") or "").strip()
        except Exception:
            pass
    elif ":" in raw_tok and not raw_tok.startswith("KGAT_") and not username:
        u_part, k_part = raw_tok.split(":", 1)
        if u_part.strip() and k_part.strip():
            username = u_part.strip()
            raw_tok = k_part.strip()

    if raw_tok.startswith("KGAT_"):
        return {"Authorization": f"Bearer {raw_tok}"}
    if username and raw_tok:
        b64 = base64.b64encode(f"{username}:{raw_tok}".encode("utf-8")).decode("ascii")
        return {"Authorization": f"Basic {b64}"}
    if raw_tok and not username:
        # User pasted only key or bearer token
        return {"Authorization": f"Bearer {raw_tok}"}

    # Fallback to ~/.kaggle/kaggle.json
    kjson = Path(os.environ.get("KAGGLE_CONFIG_DIR") or (Path.home() / ".kaggle")) / "kaggle.json"
    if kjson.is_file():
        try:
            data = json.loads(kjson.read_text(encoding="utf-8"))
            u = str(data.get("username") or "").strip()
            k = str(data.get("key") or "").strip()
            if k.startswith("KGAT_"):
                return {"Authorization": f"Bearer {k}"}
            if u and k:
                b64 = base64.b64encode(f"{u}:{k}".encode("utf-8")).decode("ascii")
                return {"Authorization": f"Basic {b64}"}
        except Exception:
            pass
    return None


ROBLOX_FALLBACK_TOOLS: List[Dict[str, Any]] = [
    {
        "name": "execute_luau",
        "read_only": False,
        "description": "Execute Luau code inside the currently open Roblox Studio place and return printed/returned output.",
        "input_schema": {
            "type": "object",
            "properties": {"code": {"type": "string", "description": "Luau source code to execute in Studio."}},
            "required": ["code"],
        },
    },
    {
        "name": "get_studio_status",
        "read_only": True,
        "description": "Check Roblox Studio MCP executable detection, live Studio connection, and discovered tools.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "open_cloud_get_place",
        "read_only": True,
        "description": "Read place metadata via Roblox Open Cloud API (requires Open Cloud API Key).",
        "input_schema": {
            "type": "object",
            "properties": {
                "universe_id": {"type": "string", "description": "Universe ID."},
                "place_id": {"type": "string", "description": "Place ID."},
            },
            "required": ["universe_id", "place_id"],
        },
    },
]


BUILTIN_SPECS: Dict[str, Dict[str, Any]] = {
    "github": {
        "slug": "github",
        "title": "GitHub",
        "icon": "github",
        "description": "Issues, pull requests, code search, and Actions workflow runs via PAT token or local `gh` CLI.",
        "default_enabled": False,
        "setup_guide": {
            "url": "https://github.com/settings/tokens/new?scopes=repo,workflow&description=Arena+Desktop",
            "url_label": "Open GitHub Token Generator",
            "steps": [
                "Click “Open GitHub Token Generator” (or go to GitHub → Settings → Developer settings → Personal access tokens → Tokens classic).",
                "Keep scopes `repo` and `workflow` checked so the agent can read/create PRs, issues, code search, and Actions runs, then click Generate token.",
                "Copy the generated token (`ghp_...` or `github_pat_...`), paste it into the field below, and press Save & Enable.",
            ],
            "tip": "If GitHub CLI (`gh auth login`) is already signed in on this PC, GitHub works automatically even with an empty token field.",
        },
        "config_fields": [
            {"key": "token", "label": "Personal Access Token (optional if `gh` CLI is authenticated)", "secret": True, "placeholder": "ghp_... or github_pat_..."}
        ],
        "tools": [
            {
                "name": "list_prs",
                "read_only": True,
                "description": "List pull requests in `owner/repo` (or the current workspace repository).",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "repo": {"type": "string", "description": "Repository as 'owner/repo' (optional if workspace is a git repo)."},
                        "state": {"type": "string", "description": "'open', 'closed', or 'all' (default 'open')."},
                        "limit": {"type": "integer", "description": "Max items (default 10)."},
                    },
                },
            },
            {
                "name": "view_pr",
                "read_only": True,
                "description": "Read details and description of a specific pull request by number.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "repo": {"type": "string", "description": "Repository 'owner/repo'."},
                        "number": {"type": "integer", "description": "Pull request number."},
                    },
                    "required": ["number"],
                },
            },
            {
                "name": "list_issues",
                "read_only": True,
                "description": "List issues in `owner/repo`.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "repo": {"type": "string", "description": "Repository 'owner/repo'."},
                        "limit": {"type": "integer", "description": "Max issues (default 10)."},
                    },
                },
            },
            {
                "name": "create_issue",
                "read_only": False,
                "description": "Create a new GitHub issue in `owner/repo`.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "repo": {"type": "string", "description": "Repository 'owner/repo'."},
                        "title": {"type": "string", "description": "Issue title."},
                        "body": {"type": "string", "description": "Issue markdown body."},
                    },
                    "required": ["repo", "title"],
                },
            },
            {
                "name": "search_code",
                "read_only": True,
                "description": "Search code across GitHub or within a specific repository.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Search query (e.g. 'def login repo:owner/name')."},
                        "limit": {"type": "integer", "description": "Max results (default 10)."},
                    },
                    "required": ["query"],
                },
            },
            {
                "name": "workflow_runs",
                "read_only": True,
                "description": "List recent GitHub Actions workflow runs.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "repo": {"type": "string", "description": "Repository 'owner/repo'."},
                        "limit": {"type": "integer", "description": "Max runs (default 8)."},
                    },
                },
            },
        ],
    },
    "notion": {
        "slug": "notion",
        "title": "Notion",
        "icon": "notion",
        "description": "Search Notion pages, read block content, create pages, and append notes via Integration Token.",
        "default_enabled": False,
        "setup_guide": {
            "url": "https://www.notion.so/profile/integrations",
            "url_label": "Open Notion Integrations",
            "steps": [
                "Open notion.so/profile/integrations → click “New integration” → choose your workspace and create an Internal Integration.",
                "Copy the “Internal Integration Secret” (`ntn_...` or `secret_...`) and paste it into the field below.",
                "In Notion, open each page or database you want the AI to access → click `⋯` (top-right) → Connections → connect your integration.",
            ],
            "tip": "Notion integrations can only see pages where you explicitly added them via `⋯ → Connections`.",
        },
        "config_fields": [
            {"key": "token", "label": "Notion Internal Integration Secret", "secret": True, "placeholder": "ntn_... or secret_..."}
        ],
        "tools": [
            {
                "name": "search_pages",
                "read_only": True,
                "description": "Search Notion pages and databases shared with the integration.",
                "input_schema": {
                    "type": "object",
                    "properties": {"query": {"type": "string", "description": "Search query text."}},
                    "required": ["query"],
                },
            },
            {
                "name": "read_page",
                "read_only": True,
                "description": "Read properties and plain-text blocks of a Notion page by `page_id`.",
                "input_schema": {
                    "type": "object",
                    "properties": {"page_id": {"type": "string", "description": "Notion page ID (from search_pages)."}},
                    "required": ["page_id"],
                },
            },
            {
                "name": "create_page",
                "read_only": False,
                "description": "Create a child page under `parent_page_id` with title and text content.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "parent_page_id": {"type": "string", "description": "Parent Notion page ID."},
                        "title": {"type": "string", "description": "New page title."},
                        "content": {"type": "string", "description": "Body text."},
                    },
                    "required": ["parent_page_id", "title"],
                },
            },
            {
                "name": "append_block",
                "read_only": False,
                "description": "Append a paragraph block to an existing Notion page.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "page_id": {"type": "string", "description": "Target Notion page ID."},
                        "text": {"type": "string", "description": "Paragraph text to append."},
                    },
                    "required": ["page_id", "text"],
                },
            },
        ],
    },
    "google_drive": {
        "slug": "google_drive",
        "title": "Google Drive",
        "icon": "google_drive",
        "description": "Search Drive files, list recent documents, and read Google Docs / plain text files.",
        "default_enabled": False,
        "setup_guide": {
            "url": "https://developers.google.com/oauthplayground/",
            "url_label": "Open Google OAuth Playground",
            "steps": [
                "Open Google OAuth 2.0 Playground → under Step 1 expand “Drive API v3” and select `https://www.googleapis.com/auth/drive.readonly`.",
                "Click “Authorize APIs”, sign in to your Google account, and click “Exchange authorization code for tokens” in Step 2.",
                "Copy the `Access token` (`ya29....`), paste it into the field below, and click Save & Enable.",
            ],
        },
        "config_fields": [
            {"key": "access_token", "label": "Google Drive OAuth Access Token", "secret": True, "placeholder": "ya29...."}
        ],
        "tools": [
            {
                "name": "search_files",
                "read_only": True,
                "description": "Search files in Google Drive by name or full-text query.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Keyword to search in file names/contents."},
                        "limit": {"type": "integer", "description": "Max files (default 15)."},
                    },
                    "required": ["query"],
                },
            },
            {
                "name": "list_files",
                "read_only": True,
                "description": "List recent files in Google Drive.",
                "input_schema": {
                    "type": "object",
                    "properties": {"limit": {"type": "integer", "description": "Max files (default 15)."}},
                },
            },
            {
                "name": "read_file_text",
                "read_only": True,
                "description": "Export/read text from a Google Doc or text file in Drive by `file_id`.",
                "input_schema": {
                    "type": "object",
                    "properties": {"file_id": {"type": "string", "description": "Drive file ID from list_files/search_files."}},
                    "required": ["file_id"],
                },
            },
        ],
    },
    "gmail": {
        "slug": "gmail",
        "title": "Gmail",
        "icon": "gmail",
        "description": "Search and read Gmail threads/messages and send emails via Gmail API.",
        "default_enabled": False,
        "setup_guide": {
            "url": "https://developers.google.com/oauthplayground/",
            "url_label": "Open Google OAuth Playground",
            "steps": [
                "Open Google OAuth 2.0 Playground → under Step 1 expand “Gmail API v1” and select `gmail.readonly` and `gmail.send`.",
                "Click “Authorize APIs”, grant access on your Google account, then click “Exchange authorization code for tokens” in Step 2.",
                "Copy the `Access token` (`ya29....`), paste it into the field below, and click Save & Enable.",
            ],
        },
        "config_fields": [
            {"key": "access_token", "label": "Gmail OAuth Access Token", "secret": True, "placeholder": "ya29...."}
        ],
        "tools": [
            {
                "name": "list_messages",
                "read_only": True,
                "description": "Search or list Gmail messages (supports Gmail query syntax like 'from:boss is:unread').",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Gmail search query (optional)."},
                        "limit": {"type": "integer", "description": "Max messages (default 10)."},
                    },
                },
            },
            {
                "name": "read_message",
                "read_only": True,
                "description": "Read headers, snippet, and body of a Gmail message by `message_id`.",
                "input_schema": {
                    "type": "object",
                    "properties": {"message_id": {"type": "string", "description": "Message ID from list_messages."}},
                    "required": ["message_id"],
                },
            },
            {
                "name": "send_email",
                "read_only": False,
                "description": "Send an email from the authenticated Gmail account.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "to": {"type": "string", "description": "Recipient email address."},
                        "subject": {"type": "string", "description": "Email subject."},
                        "body": {"type": "string", "description": "Plain-text email body."},
                    },
                    "required": ["to", "subject", "body"],
                },
            },
        ],
    },
    "telegram": {
        "slug": "telegram",
        "title": "Telegram",
        "icon": "telegram",
        "description": "Read bot updates/messages and send Telegram messages & notifications.",
        "default_enabled": False,
        "setup_guide": {
            "url": "https://t.me/BotFather",
            "url_label": "Open @BotFather",
            "steps": [
                "Open `@BotFather` in Telegram and send `/newbot` (or `/token` for an existing bot).",
                "Copy the HTTP API token (`123456789:ABC-DEF...`) and paste it into “Telegram Bot Token” below.",
                "Send at least one message (`Hi`) to your bot in Telegram. Optionally enter your numeric Chat ID or `@channel` in Default Chat ID.",
            ],
        },
        "config_fields": [
            {"key": "bot_token", "label": "Telegram Bot Token (@BotFather)", "secret": True, "placeholder": "123456789:ABC-DEF..."},
            {"key": "default_chat_id", "label": "Default Chat ID (optional)", "secret": False, "placeholder": "e.g. 123456789 or @my_channel"},
        ],
        "tools": [
            {
                "name": "get_me",
                "read_only": True,
                "description": "Verify Telegram bot identity and status.",
                "input_schema": {"type": "object", "properties": {}},
            },
            {
                "name": "get_updates",
                "read_only": True,
                "description": "Fetch recent incoming messages/updates received by the Telegram bot.",
                "input_schema": {
                    "type": "object",
                    "properties": {"limit": {"type": "integer", "description": "Max updates (default 15)."}},
                },
            },
            {
                "name": "send_message",
                "read_only": False,
                "description": "Send a text message to a Telegram chat or channel.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "chat_id": {"type": "string", "description": "Target chat_id (uses Default Chat ID if omitted)."},
                        "text": {"type": "string", "description": "Message text."},
                    },
                    "required": ["text"],
                },
            },
        ],
    },
    "slack": {
        "slug": "slack",
        "title": "Slack",
        "icon": "slack",
        "description": "List Slack channels, read channel history, and post messages or notifications.",
        "default_enabled": False,
        "setup_guide": {
            "url": "https://api.slack.com/apps",
            "url_label": "Open Slack API Apps",
            "steps": [
                "Open api.slack.com/apps → “Create New App” → “From scratch” → pick your Slack workspace.",
                "Go to “OAuth & Permissions” → under Bot Token Scopes add `channels:read`, `channels:history`, `groups:read`, and `chat:write`.",
                "Click “Install to Workspace” at the top, copy the “Bot User OAuth Token” (`xoxb-...`), and paste it below. (Or paste an Incoming Webhook URL for send-only.)",
            ],
        },
        "config_fields": [
            {"key": "bot_token", "label": "Slack Bot User OAuth Token (xoxb-...)", "secret": True, "placeholder": "xoxb-..."},
            {"key": "webhook_url", "label": "Incoming Webhook URL (optional, send-only)", "secret": True, "placeholder": "https://hooks.slack.com/services/..."},
        ],
        "tools": [
            {
                "name": "list_channels",
                "read_only": True,
                "description": "List public/private channels accessible to the Slack bot.",
                "input_schema": {
                    "type": "object",
                    "properties": {"limit": {"type": "integer", "description": "Max channels (default 25)."}},
                },
            },
            {
                "name": "read_channel",
                "read_only": True,
                "description": "Read recent messages from a Slack channel by `channel_id`.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "channel_id": {"type": "string", "description": "Channel ID (e.g. C01234567)."},
                        "limit": {"type": "integer", "description": "Max messages (default 15)."},
                    },
                    "required": ["channel_id"],
                },
            },
            {
                "name": "post_message",
                "read_only": False,
                "description": "Post a message to a Slack channel (or configured Incoming Webhook).",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "channel_id": {"type": "string", "description": "Channel ID (optional if Webhook URL is configured)."},
                        "text": {"type": "string", "description": "Message text."},
                    },
                    "required": ["text"],
                },
            },
        ],
    },
    "discord": {
        "slug": "discord",
        "title": "Discord",
        "icon": "discord",
        "description": "Read channel messages and send notifications via Discord Bot Token or Webhook.",
        "default_enabled": False,
        "setup_guide": {
            "url": "https://discord.com/developers/applications",
            "url_label": "Open Discord Developer Portal",
            "steps": [
                "Fastest (send messages only): in Discord open Channel Settings → Integrations → Webhooks → New Webhook → Copy Webhook URL and paste into Webhook URL below.",
                "Full access (read + send): open Discord Developer Portal → New Application → Bot → enable “Message Content Intent” → click “Reset Token” and paste into Discord Bot Token.",
                "Invite your bot via OAuth2 → URL Generator (scope `bot`, permissions `View Channels`, `Read Message History`, `Send Messages`).",
            ],
        },
        "config_fields": [
            {"key": "bot_token", "label": "Discord Bot Token (optional if using Webhook)", "secret": True, "placeholder": "MTk..."},
            {"key": "webhook_url", "label": "Discord Webhook URL (optional, send-only)", "secret": True, "placeholder": "https://discord.com/api/webhooks/..."},
        ],
        "tools": [
            {
                "name": "read_messages",
                "read_only": True,
                "description": "Read recent messages from a Discord channel by `channel_id` (requires Bot Token).",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "channel_id": {"type": "string", "description": "Discord channel snowflake ID."},
                        "limit": {"type": "integer", "description": "Max messages (default 15)."},
                    },
                    "required": ["channel_id"],
                },
            },
            {
                "name": "send_message",
                "read_only": False,
                "description": "Send a message to a Discord channel (by `channel_id` via Bot, or via configured Webhook URL).",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "channel_id": {"type": "string", "description": "Channel ID (optional when Webhook URL is set)."},
                        "content": {"type": "string", "description": "Message text."},
                    },
                    "required": ["content"],
                },
            },
        ],
    },
    "roblox_studio": {
        "slug": "roblox_studio",
        "title": "Roblox Studio",
        "icon": "roblox_studio",
        "description": "Bridges Roblox Studio's official built-in `StudioMCP` server (Luau execution, script editing, playtests, scene capture, 3D generation) + optional Open Cloud API.",
        "default_enabled": False,
        "setup_guide": {
            "url": "https://create.roblox.com/docs/studio/mcp",
            "url_label": "Roblox Studio MCP Docs",
            "steps": [
                "Open Roblox Studio (2026+) with your place loaded → open the Assistant panel → click `⋯` → Manage MCP Servers → turn ON “Enable Studio as MCP server”.",
                "Leave “Custom StudioMCP Path” empty on standard installs — Arena Desktop automatically detects `%LOCALAPPDATA%\\Roblox\\mcp.bat` and `StudioMCP.exe`.",
                "(Optional) Paste a Roblox Open Cloud API Key from Creator Hub → Open Cloud → API Keys if you also want cloud place metadata tools.",
            ],
            "tip": "Keep a place open in Roblox Studio while chatting so `StudioMCP` can attach to the active Studio session.",
        },
        "config_fields": [
            {"key": "mcp_path", "label": "Custom StudioMCP / rbx-studio-mcp Path (optional — auto-detected by default)", "secret": False, "placeholder": r"%LOCALAPPDATA%\Roblox\mcp.bat"},
            {"key": "open_cloud_api_key", "label": "Roblox Open Cloud API Key (optional)", "secret": True, "placeholder": "Enter Open Cloud API key (optional)..."},
        ],
        "tools": ROBLOX_FALLBACK_TOOLS,
    },
    "kaggle": {
        "slug": "kaggle",
        "title": "Kaggle",
        "icon": "kaggle",
        "description": "Search & download Kaggle datasets into your workspace, inspect dataset files, explore competitions & leaderboards, and search notebooks.",
        "default_enabled": False,
        "setup_guide": {
            "url": "https://www.kaggle.com/settings",
            "url_label": "Open Kaggle API Settings",
            "steps": [
                "Open kaggle.com/settings and scroll down to the “API” section.",
                "Click “Create New Token” (downloads `kaggle.json` with `{\"username\":\"...\",\"key\":\"...\"}`) or generate a `KGAT_...` API token.",
                "Paste either the `KGAT_...` token, the entire contents of `kaggle.json`, or fill in your Kaggle Username + Key below, then click Save & Enable.",
            ],
            "tip": "If `~/.kaggle/kaggle.json` already exists on your computer, Arena Desktop detects and uses it automatically!",
        },
        "config_fields": [
            {"key": "api_token", "label": "Kaggle API Key / `KGAT_...` Token / `kaggle.json` content", "secret": True, "placeholder": "KGAT_... or {\"username\":\"...\",\"key\":\"...\"}"},
            {"key": "username", "label": "Kaggle Username (only needed if pasting legacy 32-char hex key alone)", "secret": False, "placeholder": "your_kaggle_username"},
        ],
        "tools": [
            {
                "name": "search_datasets",
                "read_only": True,
                "description": "Search Kaggle datasets by keyword.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Search keywords (e.g. 'titanic', 'llm benchmarks')."},
                        "sort_by": {"type": "string", "description": "'hottest', 'votes', 'updated', or 'active' (default 'hottest')."},
                        "page": {"type": "integer", "description": "Page number starting at 1."},
                    },
                    "required": ["query"],
                },
            },
            {
                "name": "list_dataset_files",
                "read_only": True,
                "description": "List files and sizes inside a Kaggle dataset (`owner/dataset-slug`).",
                "input_schema": {
                    "type": "object",
                    "properties": {"dataset": {"type": "string", "description": "Dataset ref 'owner/dataset-slug'."}},
                    "required": ["dataset"],
                },
            },
            {
                "name": "download_dataset",
                "read_only": False,
                "description": "Download and unzip a Kaggle dataset (`owner/dataset-slug`) into the active Workspace folder.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "dataset": {"type": "string", "description": "Dataset ref 'owner/dataset-slug'."},
                        "subdir": {"type": "string", "description": "Target subfolder inside workspace (default 'datasets/<slug>')."},
                    },
                    "required": ["dataset"],
                },
            },
            {
                "name": "list_competitions",
                "read_only": True,
                "description": "Search or list active Kaggle competitions.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Optional search keyword."},
                        "category": {"type": "string", "description": "Optional category ('featured', 'research', 'playground', 'gettingStarted')."},
                    },
                },
            },
            {
                "name": "competition_leaderboard",
                "read_only": True,
                "description": "View top public leaderboard entries for a Kaggle competition slug.",
                "input_schema": {
                    "type": "object",
                    "properties": {"competition": {"type": "string", "description": "Competition slug (e.g. 'titanic')."}},
                    "required": ["competition"],
                },
            },
            {
                "name": "search_notebooks",
                "read_only": True,
                "description": "Search public Kaggle notebooks/kernels by keyword.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Search keyword."},
                        "language": {"type": "string", "description": "Optional language ('python', 'r')."},
                    },
                    "required": ["query"],
                },
            },
        ],
    },
    "web_fetch": {
        "slug": "web_fetch",
        "title": "Web Fetch",
        "icon": "web_fetch",
        "description": "Fetch web pages, articles, JSON APIs, and extract links directly from your local network.",
        "default_enabled": True,
        "config_fields": [],
        "tools": [
            {
                "name": "fetch_page",
                "read_only": True,
                "description": "Fetch an http/https URL and return clean readable text or JSON.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "url": {"type": "string", "description": "Full http:// or https:// URL."},
                        "max_chars": {"type": "integer", "description": "Max characters to return (default 14000)."},
                    },
                    "required": ["url"],
                },
            },
            {
                "name": "extract_links",
                "read_only": True,
                "description": "Fetch a web page and extract up to 50 anchor links (`text` + `href`).",
                "input_schema": {
                    "type": "object",
                    "properties": {"url": {"type": "string", "description": "Full http:// or https:// URL."}},
                    "required": ["url"],
                },
            },
        ],
    },
    "memory": {
        "slug": "memory",
        "title": "Memory & Knowledge",
        "icon": "memory",
        "description": "Persistent local knowledge base and notes shared across Agent, Direct, Side-by-Side, and Battle.",
        "default_enabled": True,
        "config_fields": [],
        "tools": [
            {
                "name": "save_note",
                "read_only": False,
                "description": "Create or update a persistent note in the local knowledge base.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "key": {"type": "string", "description": "Unique note slug/key."},
                        "title": {"type": "string", "description": "Note title."},
                        "content": {"type": "string", "description": "Note text."},
                        "tags": {"type": "string", "description": "Optional comma-separated tags."},
                    },
                    "required": ["key", "content"],
                },
            },
            {
                "name": "list_notes",
                "read_only": True,
                "description": "List all saved notes (keys, titles, tags, timestamps).",
                "input_schema": {"type": "object", "properties": {}},
            },
            {
                "name": "search_notes",
                "read_only": True,
                "description": "Search notes in the knowledge base by keyword.",
                "input_schema": {
                    "type": "object",
                    "properties": {"query": {"type": "string", "description": "Keyword query."}},
                    "required": ["query"],
                },
            },
            {
                "name": "delete_note",
                "read_only": False,
                "description": "Delete a note by key.",
                "input_schema": {
                    "type": "object",
                    "properties": {"key": {"type": "string", "description": "Key of the note to delete."}},
                    "required": ["key"],
                },
            },
        ],
    },
}


BUILTIN_TOOL_SLUGS: Dict[str, str] = {
    str(tool["name"]): slug
    for slug in BUILTIN_FUNCTIONS
    for tool in (BUILTIN_SPECS.get(slug, {}).get("tools") or [])
    if isinstance(tool, dict) and tool.get("name")
}


META_TOOLS_SCHEMA: Dict[str, Tuple[bool, str, Dict[str, Any]]] = {
    "desktop_list_connector_tools": (
        True,
        "List the status and available tools (with JSON input_schema) for one Arena Desktop connector by slug "
        "(e.g. 'orchestrator', 'github', 'notion', 'google_drive', 'gmail', 'telegram', 'slack', 'discord', 'roblox_studio', 'kaggle', 'web_fetch', 'memory', or any MCP slug). "
        "If the result status is 'disabled', you MUST immediately call `request_desktop_connector` so the user gets an inline Enable button!",
        {
            "type": "object",
            "properties": {"connector": {"type": "string", "description": "Desktop connector slug."}},
            "required": ["connector"],
        },
    ),
    "request_desktop_connector": (
        True,
        "Show an interactive Enable Connector banner right inside the chat asking the user for permission to turn ON a disabled Desktop connector. "
        "ALWAYS call this tool whenever a task needs a Desktop connector that is currently disabled — NEVER just tell the user to open settings manually!",
        {
            "type": "object",
            "properties": {
                "connector": {"type": "string", "description": "Exact slug of the disabled Desktop connector."},
                "reason": {"type": "string", "description": "Short 1-sentence reason shown to the user."},
            },
            "required": ["connector", "reason"],
        },
    ),
    "request_mcp_server": (
        False,
        "Propose adding a local MCP server to Arena Desktop for the user. The user gets an approval card "
        "right in the chat; on approve the server is written into the MCP config and started, and its tools "
        "appear under its own slug. Use it when the task needs a capability no enabled connector provides "
        "and the user would otherwise have to configure MCP by hand. Provide either `command` (a CLI line "
        "for a stdio server, e.g. 'npx -y @modelcontextprotocol/server-filesystem D:\\work') or `url` "
        "(a streamable-http server). Never invent servers the task does not need.",
        {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Short slug for the server (e.g. 'filesystem')."},
                "command": {"type": "string", "description": "CLI command line for a stdio server. Mutually exclusive with url."},
                "url": {"type": "string", "description": "http(s) URL of a streamable-http MCP server. Mutually exclusive with command."},
                "env": {"type": "object", "description": "Optional environment variables for a stdio server."},
                "reason": {"type": "string", "description": "One sentence for the user: why this server helps right now."},
            },
            "required": ["name"],
        },
    ),
    "desktop_call_connector_tool": (
        False,
        "Execute one tool of an enabled Arena Desktop connector. Call `desktop_list_connector_tools` (or `request_desktop_connector` if disabled) first.",
        {
            "type": "object",
            "properties": {
                "connector": {"type": "string", "description": "Desktop connector slug."},
                "tool": {"type": "string", "description": "Exact tool name."},
                "arguments": {"type": "object", "description": "Tool arguments matching `input_schema`."},
            },
            "required": ["connector", "tool"],
        },
    ),
}


class DesktopConnectorManager:
    """Manages Arena Desktop's built-in connectors + bridges all configured MCP servers."""

    def __init__(
        self,
        mcp_manager: Any = None,
        workspace_provider: Optional[Callable[[], Optional[Path]]] = None,
        state_path: Optional[Path] = None,
        vault_path: Optional[Path] = None,
    ):
        self._mcp = mcp_manager
        self._workspace_provider = workspace_provider or (lambda: None)
        self._state_path = state_path or default_state_path()
        self._vault_path = vault_path or default_vault_path()
        self._lock = threading.RLock()
        self._roblox_client: Any = None
        self._roblox_cmd_sig: Optional[Tuple[str, ...]] = None

    def _load_state(self) -> Dict[str, Any]:
        if not self._state_path.exists():
            return {}
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_state(self, data: Dict[str, Any]) -> None:
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        self._state_path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    def _load_vault(self) -> Dict[str, Dict[str, Any]]:
        if not self._vault_path.exists():
            return {}
        try:
            data = json.loads(self._vault_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_vault(self, vault: Dict[str, Dict[str, Any]]) -> None:
        self._vault_path.parent.mkdir(parents=True, exist_ok=True)
        self._vault_path.write_text(json.dumps(vault, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    def _connector_cfg(self, slug: str) -> Dict[str, str]:
        st = self._load_state()
        entry = st.get(slug)
        if isinstance(entry, dict) and isinstance(entry.get("config"), dict):
            return {str(k): str(v) for k, v in entry["config"].items() if v is not None and str(v).strip()}
        return {}

    def _is_configured(self, slug: str, cfg: Dict[str, str], fields: List[Dict[str, Any]]) -> bool:
        if not fields:
            return True
        if slug == "github":
            return bool(cfg.get("token") or os.environ.get("GITHUB_TOKEN") or shutil.which("gh"))
        if slug == "roblox_studio":
            return bool(find_roblox_studio_mcp(cfg.get("mcp_path") or "") or cfg.get("open_cloud_api_key"))
        if slug == "kaggle":
            return resolve_kaggle_auth(cfg) is not None
        return bool(cfg)

    def _ensure_roblox_client(self) -> Tuple[Any, Optional[str]]:
        cfg = self._connector_cfg("roblox_studio")
        cmd = find_roblox_studio_mcp(cfg.get("mcp_path") or "")
        if not cmd:
            return None, (
                "Roblox Studio MCP binary (`StudioMCP.exe` / `mcp.bat`) was not found on this machine. "
                "Install Roblox Studio (2026+), enable Assistant → ⋯ → Manage MCP Servers → Enable Studio as MCP server, "
                "or specify a custom binary path in Settings → Connectors → Roblox Studio."
            )
        sig = tuple(cmd)
        with self._lock:
            if self._roblox_client is not None and self._roblox_cmd_sig == sig:
                proc = getattr(self._roblox_client, "process", None)
                if proc is not None and proc.poll() is None:
                    return self._roblox_client, None
                try:
                    self._roblox_client.stop()
                except Exception:
                    pass
                self._roblox_client = None
            try:
                from arena.tools.mcp import McpStdioClient
                client = McpStdioClient(list(cmd))
                if client.start(timeout=12.0):
                    self._roblox_client = client
                    self._roblox_cmd_sig = sig
                    return client, None
                return None, client.last_error or "StudioMCP failed to initialize (make sure Roblox Studio is open with 'Enable Studio as MCP server' turned ON)."
            except Exception as e:
                return None, str(e)

    def is_builtin_enabled(self, slug: str) -> bool:
        if slug in BUILTIN_FUNCTIONS:
            return True          # a built-in function has no off switch
        spec = BUILTIN_SPECS.get(slug)
        if not spec:
            return False
        st = self._load_state()
        entry = st.get(slug)
        if isinstance(entry, dict) and "enabled" in entry:
            return bool(entry["enabled"])
        return bool(spec.get("default_enabled", False))

    def set_enabled(self, slug: str, enabled: bool) -> Dict[str, Any]:
        slug = str(slug or "").strip()
        if slug in BUILTIN_FUNCTIONS and not enabled:
            return self.list_all()   # built-in functions stay on
        with self._lock:
            if slug in BUILTIN_SPECS:
                st = self._load_state()
                cur = st.get(slug) if isinstance(st.get(slug), dict) else {}
                cur["enabled"] = bool(enabled)
                st[slug] = cur
                self._save_state(st)
                if slug == "roblox_studio" and not enabled and self._roblox_client is not None:
                    try:
                        self._roblox_client.stop()
                    except Exception:
                        pass
                    self._roblox_client = None
                return self.list_all()
            if self._mcp is not None:
                self._mcp.set_enabled(slug, bool(enabled))
                return self.list_all()
        raise KeyError(f"Unknown desktop connector: {slug}")

    def set_config(self, slug: str, values: Dict[str, Any]) -> Dict[str, Any]:
        slug = str(slug or "").strip()
        if slug not in BUILTIN_SPECS:
            raise KeyError(f"Unknown configurable connector: {slug}")
        with self._lock:
            st = self._load_state()
            cur = st.get(slug) if isinstance(st.get(slug), dict) else {}
            cfg = cur.get("config") if isinstance(cur.get("config"), dict) else {}
            for field in BUILTIN_SPECS[slug].get("config_fields") or []:
                k = field["key"]
                if k in values:
                    val = str(values[k] or "").strip()
                    if val:
                        cfg[k] = val
                    else:
                        cfg.pop(k, None)
            cur["config"] = cfg
            st[slug] = cur
            self._save_state(st)
            if slug == "roblox_studio" and self._roblox_client is not None:
                try:
                    self._roblox_client.stop()
                except Exception:
                    pass
                self._roblox_client = None
            return self.list_all()

    def list_all(self) -> Dict[str, Any]:
        items: List[Dict[str, Any]] = []
        # 1. Orchestrator first (if MCP manager present)
        if self._mcp is not None:
            try:
                mcp_info = self._mcp.list() or {}
                for srv in mcp_info.get("servers") or []:
                    sname = str(srv.get("name") or srv.get("id") or "")
                    if sname == "orchestrator":
                        items.append({
                            "slug": "orchestrator",
                            "name": "orchestrator",
                            "title": "Orchestrator (Google AI)",
                            "icon": "orchestrator",
                            "description": "Google AI Mode (Senior Architect: plan / review / consult) → Active Model (Junior Executor).",
                            "enabled": bool(srv.get("enabled")),
                            "configured": True,
                            "config_fields": [],
                            "setup_guide": None,
                            "kind": "desktop_builtin",
                            "tools_count": int(srv.get("tools_count") or 3),
                        })
            except Exception:
                pass
        # 2. Built-in connectors in canonical order (built-in functions are
        #    plain tools of the app, so they get no card here)
        for slug, spec in BUILTIN_SPECS.items():
            if slug in BUILTIN_FUNCTIONS:
                continue
            enabled = self.is_builtin_enabled(slug)
            cfg = self._connector_cfg(slug)
            fields = spec.get("config_fields") or []
            configured = self._is_configured(slug, cfg, fields)
            t_count = len(spec.get("tools") or [])
            if slug == "roblox_studio" and self._roblox_client is not None and getattr(self._roblox_client, "tools", None):
                t_count = len(self._roblox_client.tools) + 1
            items.append({
                "slug": slug,
                "name": slug,
                "title": spec["title"],
                "icon": spec.get("icon") or slug,
                "description": spec["description"],
                "enabled": enabled,
                "configured": configured,
                "setup_guide": spec.get("setup_guide"),
                "config_fields": [
                    {**f, "has_value": bool(cfg.get(f["key"]))}
                    for f in fields
                ],
                "kind": "desktop_builtin",
                "tools_count": t_count,
            })
        # 3. Any connected/configured MCP servers automatically visible under their own slug
        if self._mcp is not None:
            try:
                mcp_info = self._mcp.list() or {}
                for srv in mcp_info.get("servers") or []:
                    sname = str(srv.get("name") or srv.get("id") or "")
                    if not sname or sname == "orchestrator" or sname in BUILTIN_SPECS:
                        continue
                    items.append({
                        "slug": sname,
                        "name": sname,
                        "title": sname,
                        "icon": "mcp",
                        "description": srv.get("description") or srv.get("command_display") or f"Local MCP server '{sname}'",
                        "enabled": bool(srv.get("enabled")),
                        "running": bool(srv.get("running")),
                        "error": srv.get("error"),
                        "configured": True,
                        "setup_guide": None,
                        "config_fields": [],
                        "kind": "mcp",
                        "tools_count": int(srv.get("tools_count") or 0),
                    })
            except Exception:
                pass
        return {"ok": True, "connectors": items}

    def get_connector_info(self, slug: str) -> Optional[Dict[str, Any]]:
        slug = str(slug or "").strip()
        for item in self.list_all().get("connectors") or []:
            if item["slug"] == slug:
                return item
        if slug in BUILTIN_FUNCTIONS:
            spec = BUILTIN_SPECS[slug]
            return {
                "slug": slug, "name": slug, "title": spec["title"],
                "icon": spec.get("icon") or slug,
                "description": spec["description"],
                "enabled": True, "configured": True, "running": True,
                "setup_guide": None, "config_fields": [],
                "kind": "builtin_function",
                "tools_count": len(spec.get("tools") or []),
            }
        return None

    def list_connector_tools(self, slug: str) -> Dict[str, Any]:
        slug = str(slug or "").strip()
        if slug in BUILTIN_SPECS:
            spec = BUILTIN_SPECS[slug]
            if not self.is_builtin_enabled(slug):
                return {
                    "connector": slug,
                    "title": spec["title"],
                    "status": "disabled",
                    "message": (
                        f"Desktop connector '{slug}' ({spec['title']}) is currently turned OFF. "
                        f"Do NOT ask the user to open settings manually — IMMEDIATELY call "
                        f"`request_desktop_connector` with connector='{slug}' and a short `reason` "
                        f"so an interactive Enable button appears right in the chat!"
                    ),
                }
            if slug == "roblox_studio":
                client, err = self._ensure_roblox_client()
                tools_out: List[Dict[str, Any]] = [
                    {
                        "name": "get_studio_status",
                        "description": "Inspect StudioMCP binary detection, connection state, and Open Cloud status.",
                        "read_only": True,
                        "input_schema": {"type": "object", "properties": {}},
                    }
                ]
                if client is not None and getattr(client, "tools", None):
                    for rt in client.tools:
                        tools_out.append({
                            "name": rt.get("name", ""),
                            "description": rt.get("description") or "",
                            "read_only": bool((rt.get("annotations") or {}).get("readOnlyHint")),
                            "input_schema": rt.get("inputSchema") or {"type": "object", "properties": {}},
                        })
                cfg = self._connector_cfg("roblox_studio")
                if cfg.get("open_cloud_api_key"):
                    tools_out.append({
                        "name": "open_cloud_get_place",
                        "description": "Read place metadata via Roblox Open Cloud API.",
                        "read_only": True,
                        "input_schema": {
                            "type": "object",
                            "properties": {
                                "universe_id": {"type": "string"},
                                "place_id": {"type": "string"},
                            },
                            "required": ["universe_id", "place_id"],
                        },
                    })
                resp: Dict[str, Any] = {
                    "connector": slug,
                    "title": spec["title"],
                    "status": "enabled",
                    "description": spec["description"],
                    "tools": tools_out,
                }
                if err:
                    resp["studio_bridge_note"] = err
                return resp

            return {
                "connector": slug,
                "title": spec["title"],
                "status": "enabled",
                "description": spec["description"],
                "tools": [
                    {
                        "name": t["name"],
                        "description": t["description"],
                        "read_only": bool(t.get("read_only")),
                        "input_schema": t["input_schema"],
                    }
                    for t in spec.get("tools") or []
                ],
            }

        if self._mcp is not None:
            info = self.get_connector_info(slug)
            if info is not None:
                if not info.get("enabled"):
                    return {
                        "connector": slug,
                        "title": info["title"],
                        "status": "disabled",
                        "message": (
                            f"Desktop connector '{slug}' is currently turned OFF. "
                            f"IMMEDIATELY call `request_desktop_connector` with connector='{slug}' and a short `reason`!"
                        ),
                    }
                tmap = self._mcp.ensure_started(timeout=15) or {}
                tools = [
                    {
                        "name": entry["tool"],
                        "description": entry.get("description") or "",
                        "read_only": bool((entry.get("annotations") or {}).get("readOnlyHint")),
                        "input_schema": entry.get("input_schema") or {},
                    }
                    for entry in tmap.values()
                    if entry.get("server") == slug
                ]
                return {
                    "connector": slug,
                    "title": info["title"],
                    "status": "enabled",
                    "description": info.get("description") or "",
                    "tools": tools,
                }

        available = [c["slug"] for c in self.list_all().get("connectors") or []]
        return {
            "connector": slug,
            "status": "unsupported",
            "message": f"Unknown Desktop connector '{slug}'. Available slugs: {', '.join(available) or 'none'}.",
        }

    def is_tool_read_only(self, slug: str, tool: str) -> bool:
        if slug == "roblox_studio":
            if tool in ("get_studio_status", "open_cloud_get_place"):
                return True
            if self._roblox_client is not None:
                for rt in getattr(self._roblox_client, "tools", None) or []:
                    if rt.get("name") == tool:
                        return bool((rt.get("annotations") or {}).get("readOnlyHint"))
            return False
        if slug in BUILTIN_SPECS:
            for t in BUILTIN_SPECS[slug].get("tools") or []:
                if t["name"] == tool:
                    return bool(t.get("read_only"))
            return False
        if self._mcp is not None:
            tmap = self._mcp.tool_map() or {}
            for entry in tmap.values():
                if entry.get("server") == slug and entry.get("tool") == tool:
                    return bool((entry.get("annotations") or {}).get("readOnlyHint"))
        return False

    def call_connector_tool(self, slug: str, tool: str, arguments: Optional[Dict[str, Any]] = None) -> str:
        slug = str(slug or "").strip()
        tool = str(tool or "").strip()
        args = arguments if isinstance(arguments, dict) else {}

        info = self.get_connector_info(slug)
        if info is None:
            return json.dumps({
                "status": "error",
                "error": f"Unknown Desktop connector '{slug}'. Call desktop_list_connector_tools first.",
            }, ensure_ascii=False)
        if not info.get("enabled"):
            return json.dumps({
                "status": "disabled",
                "error": (
                    f"Desktop connector '{slug}' is currently turned OFF. "
                    f"Call `request_desktop_connector(connector='{slug}', reason='...')` right now to ask the user to enable it!"
                ),
            }, ensure_ascii=False)

        try:
            if slug in BUILTIN_SPECS:
                res = self._exec_builtin(slug, tool, args)
                return json.dumps({"status": "success", "connector": slug, "tool": tool, "result": res}, ensure_ascii=False)
            if self._mcp is not None:
                tmap = self._mcp.ensure_started(timeout=20) or {}
                for alias, entry in tmap.items():
                    if entry.get("server") == slug and entry.get("tool") == tool:
                        out = self._mcp.call(alias, args)
                        return json.dumps({"status": "success", "connector": slug, "tool": tool, "result": out}, ensure_ascii=False)
                return json.dumps({"status": "error", "error": f"Tool '{tool}' not found on connector '{slug}'."}, ensure_ascii=False)
        except Exception as e:
            return json.dumps({"status": "error", "connector": slug, "tool": tool, "error": f"{type(e).__name__}: {e}"}, ensure_ascii=False)
        return json.dumps({"status": "error", "error": f"Connector '{slug}' unavailable."}, ensure_ascii=False)

    # ---------- built-in execution ----------

    def _exec_builtin(self, slug: str, tool: str, args: Dict[str, Any]) -> Any:
        cfg = self._connector_cfg(slug)

        if slug == "roblox_studio":
            detected_cmd = find_roblox_studio_mcp(cfg.get("mcp_path") or "")
            if tool == "get_studio_status":
                client, err = self._ensure_roblox_client()
                return {
                    "detected_command": detected_cmd,
                    "connected": client is not None,
                    "tools": [t.get("name") for t in (getattr(client, "tools", None) or [])] if client else [],
                    "open_cloud_configured": bool(cfg.get("open_cloud_api_key")),
                    "error": err,
                }
            if tool == "open_cloud_get_place":
                api_key = cfg.get("open_cloud_api_key")
                if not api_key:
                    raise RuntimeError("Configure Roblox Open Cloud API Key in Settings → Connectors → Roblox Studio.")
                uid = urllib.parse.quote(str(args["universe_id"]).strip())
                pid = urllib.parse.quote(str(args["place_id"]).strip())
                return _http_json(
                    f"https://apis.roblox.com/cloud/v2/universes/{uid}/places/{pid}",
                    headers={"x-api-key": api_key},
                )
            client, err = self._ensure_roblox_client()
            if client is None:
                raise RuntimeError(err or "Roblox Studio MCP server is not reachable.")
            return client.call_tool(tool, args, timeout=60.0)

        if slug == "kaggle":
            auth_hdr = resolve_kaggle_auth(cfg)
            if not auth_hdr:
                raise RuntimeError(
                    "Kaggle API credentials are not set. Open Settings → Connectors → Kaggle → Configure and paste your `KGAT_...` token or `kaggle.json`."
                )
            base = "https://www.kaggle.com/api/v1"
            if tool == "search_datasets":
                q = urllib.parse.quote(str(args.get("query") or ""))
                sort_by = urllib.parse.quote(str(args.get("sort_by") or "hottest"))
                page = max(1, int(args.get("page") or 1))
                items = _http_json(f"{base}/datasets/list?search={q}&sortBy={sort_by}&page={page}", headers=auth_hdr)
                return [
                    {
                        "ref": d.get("ref"),
                        "title": d.get("title"),
                        "size": d.get("totalBytes"),
                        "usabilityRating": d.get("usabilityRating"),
                        "downloadCount": d.get("downloadCount"),
                        "url": d.get("url") or (f"https://www.kaggle.com/datasets/{d.get('ref')}" if d.get("ref") else None),
                    }
                    for d in (items if isinstance(items, list) else [])[:20]
                ]
            if tool == "list_dataset_files":
                ds = str(args["dataset"]).strip().strip("/")
                if "/" not in ds:
                    raise ValueError("dataset must be 'owner/dataset-slug'")
                owner, dslug = ds.split("/", 1)
                res = _http_json(f"{base}/datasets/list/{urllib.parse.quote(owner)}/{urllib.parse.quote(dslug)}", headers=auth_hdr)
                files = res.get("datasetFiles") if isinstance(res, dict) else []
                return [{"name": f.get("name"), "totalBytes": f.get("totalBytes"), "creationDate": f.get("creationDate")} for f in (files or [])]
            if tool == "download_dataset":
                ds = str(args["dataset"]).strip().strip("/")
                if "/" not in ds:
                    raise ValueError("dataset must be 'owner/dataset-slug'")
                owner, dslug = ds.split("/", 1)
                ws = self._workspace_provider()
                if not ws or not Path(ws).is_dir():
                    raise RuntimeError("Select a Workspace folder first so Kaggle datasets have a destination folder.")
                subdir = str(args.get("subdir") or f"datasets/{dslug}").strip().lstrip("/\\")
                ws_root = Path(ws).resolve()
                dest = (ws_root / subdir).resolve()
                if ws_root not in dest.parents and dest != ws_root:
                    raise ValueError("subdir must stay inside the workspace folder")
                dest.mkdir(parents=True, exist_ok=True)
                url = f"{base}/datasets/download/{urllib.parse.quote(owner)}/{urllib.parse.quote(dslug)}"
                req = urllib.request.Request(url, headers={"User-Agent": "ArenaDesktop/6.0", **auth_hdr})
                with urllib.request.urlopen(req, timeout=120) as resp:
                    blob = resp.read(200 * 1024 * 1024)  # cap at 200 MB in-memory safety
                extracted: List[str] = []
                if zipfile.is_zipfile(io.BytesIO(blob)):
                    with zipfile.ZipFile(io.BytesIO(blob)) as zf:
                        for member in zf.infolist():
                            target = (dest / member.filename).resolve()
                            if dest not in target.parents and target != dest:
                                continue
                            zf.extract(member, dest)
                            if not member.is_dir():
                                extracted.append(str(target.relative_to(ws_root)))
                else:
                    out_file = dest / f"{dslug}.bin"
                    out_file.write_bytes(blob)
                    extracted.append(str(out_file.relative_to(ws_root)))
                return {"dataset": ds, "saved_to": str(dest.relative_to(ws_root)), "files": extracted[:50]}
            if tool == "list_competitions":
                q = urllib.parse.quote(str(args.get("query") or ""))
                cat = urllib.parse.quote(str(args.get("category") or ""))
                url = f"{base}/competitions/list?search={q}" + (f"&category={cat}" if cat else "")
                items = _http_json(url, headers=auth_hdr)
                return [
                    {
                        "ref": c.get("ref"),
                        "title": c.get("title"),
                        "reward": c.get("reward"),
                        "deadline": c.get("deadline"),
                        "teamCount": c.get("teamCount"),
                    }
                    for c in (items if isinstance(items, list) else [])[:20]
                ]
            if tool == "competition_leaderboard":
                comp = urllib.parse.quote(str(args["competition"]).strip())
                res = _http_json(f"{base}/competitions/{comp}/leaderboard/view", headers=auth_hdr)
                subs = res.get("submissions") if isinstance(res, dict) else []
                return [
                    {"teamName": s.get("teamName"), "score": s.get("score"), "submissionDate": s.get("submissionDate")}
                    for s in (subs or [])[:25]
                ]
            if tool == "search_notebooks":
                q = urllib.parse.quote(str(args.get("query") or ""))
                lang = urllib.parse.quote(str(args.get("language") or ""))
                url = f"{base}/kernels/list?search={q}" + (f"&language={lang}" if lang else "")
                items = _http_json(url, headers=auth_hdr)
                return [
                    {"ref": k.get("ref"), "title": k.get("title"), "author": k.get("author"), "totalVotes": k.get("totalVotes")}
                    for k in (items if isinstance(items, list) else [])[:20]
                ]
            raise ValueError(f"Unknown kaggle tool: {tool}")

        if slug == "github":
            token = cfg.get("token") or os.environ.get("GITHUB_TOKEN") or ""
            repo = str(args.get("repo") or "").strip()
            limit = max(1, min(int(args.get("limit") or 10), 30))
            if token and repo:
                gh_hdr = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
                if tool == "list_prs":
                    state = str(args.get("state") or "open")
                    items = _http_json(f"https://api.github.com/repos/{repo}/pulls?state={state}&per_page={limit}", headers=gh_hdr)
                    return [{"number": x.get("number"), "title": x.get("title"), "state": x.get("state"), "url": x.get("html_url")} for x in items]
                if tool == "view_pr":
                    num = int(args["number"])
                    pr = _http_json(f"https://api.github.com/repos/{repo}/pulls/{num}", headers=gh_hdr)
                    return {"number": pr.get("number"), "title": pr.get("title"), "state": pr.get("state"), "body": (pr.get("body") or "")[:6000], "url": pr.get("html_url")}
                if tool == "list_issues":
                    items = _http_json(f"https://api.github.com/repos/{repo}/issues?per_page={limit}", headers=gh_hdr)
                    return [{"number": x.get("number"), "title": x.get("title"), "state": x.get("state"), "url": x.get("html_url")} for x in items if "pull_request" not in x]
                if tool == "create_issue":
                    created = _http_json(f"https://api.github.com/repos/{repo}/issues", method="POST", headers=gh_hdr, body={"title": args["title"], "body": args.get("body") or ""})
                    return {"number": created.get("number"), "url": created.get("html_url")}
                if tool == "workflow_runs":
                    runs = _http_json(f"https://api.github.com/repos/{repo}/actions/runs?per_page={limit}", headers=gh_hdr)
                    return [{"id": r.get("id"), "name": r.get("name"), "status": r.get("status"), "conclusion": r.get("conclusion"), "url": r.get("html_url")} for r in (runs.get("workflow_runs") or [])]
            if token and tool == "search_code":
                gh_hdr = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
                q = urllib.parse.quote(str(args.get("query") or ""))
                res = _http_json(f"https://api.github.com/search/code?q={q}&per_page={limit}", headers=gh_hdr)
                return [{"path": i.get("path"), "repo": (i.get("repository") or {}).get("full_name"), "url": i.get("html_url")} for i in (res.get("items") or [])]
            # Fallback to local `gh` CLI
            gh = shutil.which("gh")
            if not gh:
                raise RuntimeError("Configure a GitHub PAT token in Settings → Connectors → GitHub, or install `gh` CLI.")
            ws = self._workspace_provider()
            cwd = str(ws) if ws and Path(ws).is_dir() else None
            repo_args = ["--repo", repo] if repo else []
            if tool == "list_prs":
                cmd = [gh, "pr", "list", "--limit", str(limit), *repo_args]
            elif tool == "view_pr":
                cmd = [gh, "pr", "view", str(int(args["number"])), *repo_args]
            elif tool == "list_issues":
                cmd = [gh, "issue", "list", "--limit", str(limit), *repo_args]
            elif tool == "create_issue":
                cmd = [gh, "issue", "create", "--title", str(args["title"]), "--body", str(args.get("body") or ""), *repo_args]
            elif tool == "search_code":
                cmd = [gh, "search", "code", str(args["query"]), "--limit", str(limit)]
            elif tool == "workflow_runs":
                cmd = [gh, "run", "list", "--limit", str(limit), *repo_args]
            else:
                raise ValueError(f"Unknown github tool: {tool}")
            p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=25)
            if p.returncode != 0:
                raise RuntimeError(p.stderr.strip() or p.stdout.strip() or "gh command failed")
            return p.stdout.strip() or "No results."

        if slug == "notion":
            token = cfg.get("token")
            if not token:
                raise RuntimeError("Notion Integration Token is not set. Configure it in Settings → Connectors → Notion.")
            nhdr = {"Authorization": f"Bearer {token}", "Notion-Version": "2022-06-28"}
            if tool == "search_pages":
                res = _http_json("https://api.notion.com/v1/search", method="POST", headers=nhdr, body={"query": str(args.get("query") or ""), "page_size": 15})
                out = []
                for r in res.get("results") or []:
                    out.append({"id": r.get("id"), "object": r.get("object"), "url": r.get("url")})
                return out
            if tool == "read_page":
                pid = str(args["page_id"]).strip()
                blocks = _http_json(f"https://api.notion.com/v1/blocks/{pid}/children?page_size=50", headers=nhdr)
                texts = []
                for b in blocks.get("results") or []:
                    btype = b.get("type") or ""
                    rich = (b.get(btype) or {}).get("rich_text") or []
                    line = "".join(rt.get("plain_text") or "" for rt in rich)
                    if line:
                        texts.append(line)
                return {"page_id": pid, "text": "\n".join(texts)}
            if tool == "create_page":
                parent_id = str(args["parent_page_id"]).strip()
                title = str(args["title"])
                content = str(args.get("content") or "")
                payload: Dict[str, Any] = {
                    "parent": {"page_id": parent_id},
                    "properties": {"title": {"title": [{"text": {"content": title}}]}},
                }
                if content:
                    payload["children"] = [{"object": "block", "type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "text": {"content": content[:1900]}}]}}]
                created = _http_json("https://api.notion.com/v1/pages", method="POST", headers=nhdr, body=payload)
                return {"id": created.get("id"), "url": created.get("url")}
            if tool == "append_block":
                pid = str(args["page_id"]).strip()
                txt = str(args["text"])[:1900]
                res = _http_json(
                    f"https://api.notion.com/v1/blocks/{pid}/children",
                    method="PATCH",
                    headers=nhdr,
                    body={"children": [{"object": "block", "type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "text": {"content": txt}}]}}]},
                )
                return {"appended": True, "results": len(res.get("results") or [])}
            raise ValueError(f"Unknown notion tool: {tool}")

        if slug == "google_drive":
            token = cfg.get("access_token")
            if not token:
                raise RuntimeError("Google Drive OAuth Access Token is not set. Configure it in Settings → Connectors → Google Drive.")
            dhdr = {"Authorization": f"Bearer {token}"}
            limit = max(1, min(int(args.get("limit") or 15), 50))
            if tool == "list_files":
                res = _http_json(f"https://www.googleapis.com/drive/v3/files?pageSize={limit}&fields=files(id,name,mimeType,modifiedTime,webViewLink)", headers=dhdr)
                return res.get("files") or []
            if tool == "search_files":
                q_esc = str(args.get("query") or "").replace("'", "\\'")
                q_param = urllib.parse.quote(f"name contains '{q_esc}' and trashed = false")
                res = _http_json(f"https://www.googleapis.com/drive/v3/files?pageSize={limit}&q={q_param}&fields=files(id,name,mimeType,modifiedTime,webViewLink)", headers=dhdr)
                return res.get("files") or []
            if tool == "read_file_text":
                fid = urllib.parse.quote(str(args["file_id"]).strip())
                meta = _http_json(f"https://www.googleapis.com/drive/v3/files/{fid}?fields=id,name,mimeType", headers=dhdr)
                mime = str(meta.get("mimeType") or "")
                if mime.startswith("application/vnd.google-apps."):
                    url = f"https://www.googleapis.com/drive/v3/files/{fid}/export?mimeType=text/plain"
                else:
                    url = f"https://www.googleapis.com/drive/v3/files/{fid}?alt=media"
                req = urllib.request.Request(url, headers=dhdr)
                with urllib.request.urlopen(req, timeout=20) as resp:
                    txt = resp.read(256_000).decode("utf-8", errors="replace")
                return {"id": meta.get("id"), "name": meta.get("name"), "text": txt[:20000]}
            raise ValueError(f"Unknown google_drive tool: {tool}")

        if slug == "gmail":
            token = cfg.get("access_token")
            if not token:
                raise RuntimeError("Gmail OAuth Access Token is not set. Configure it in Settings → Connectors → Gmail.")
            mhdr = {"Authorization": f"Bearer {token}"}
            if tool == "list_messages":
                limit = max(1, min(int(args.get("limit") or 10), 30))
                q = urllib.parse.quote(str(args.get("query") or ""))
                res = _http_json(f"https://gmail.googleapis.com/gmail/v1/users/me/messages?maxResults={limit}&q={q}", headers=mhdr)
                return res.get("messages") or []
            if tool == "read_message":
                mid = urllib.parse.quote(str(args["message_id"]).strip())
                msg = _http_json(f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{mid}?format=full", headers=mhdr)
                headers_list = {h.get("name"): h.get("value") for h in ((msg.get("payload") or {}).get("headers") or []) if h.get("name") in ("From", "To", "Subject", "Date")}
                return {"id": msg.get("id"), "headers": headers_list, "snippet": msg.get("snippet")}
            if tool == "send_email":
                em = EmailMessage()
                em["To"] = str(args["to"])
                em["Subject"] = str(args["subject"])
                em.set_content(str(args["body"]))
                raw_b64 = base64.urlsafe_b64encode(em.as_bytes()).decode("ascii")
                sent = _http_json("https://gmail.googleapis.com/gmail/v1/users/me/messages/send", method="POST", headers=mhdr, body={"raw": raw_b64})
                return {"sent_id": sent.get("id")}
            raise ValueError(f"Unknown gmail tool: {tool}")

        if slug == "telegram":
            btok = cfg.get("bot_token")
            if not btok:
                raise RuntimeError("Telegram Bot Token is not set. Configure it in Settings → Connectors → Telegram.")
            base = f"https://api.telegram.org/bot{btok}"
            if tool == "get_me":
                return _http_json(f"{base}/getMe")
            if tool == "get_updates":
                limit = max(1, min(int(args.get("limit") or 15), 50))
                return _http_json(f"{base}/getUpdates?limit={limit}")
            if tool == "send_message":
                cid = str(args.get("chat_id") or cfg.get("default_chat_id") or "").strip()
                if not cid:
                    raise ValueError("Provide `chat_id` or configure Default Chat ID in Settings → Connectors → Telegram.")
                return _http_json(f"{base}/sendMessage", method="POST", body={"chat_id": cid, "text": str(args["text"])})
            raise ValueError(f"Unknown telegram tool: {tool}")

        if slug == "slack":
            btok = cfg.get("bot_token")
            wh = cfg.get("webhook_url")
            if tool == "post_message" and wh and not args.get("channel_id"):
                req = urllib.request.Request(wh, data=json.dumps({"text": str(args["text"])}).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
                with urllib.request.urlopen(req, timeout=15) as resp:
                    return {"ok": resp.status == 200}
            if not btok:
                raise RuntimeError("Slack Bot Token is not set. Configure it in Settings → Connectors → Slack.")
            shdr = {"Authorization": f"Bearer {btok}"}
            if tool == "list_channels":
                limit = max(1, min(int(args.get("limit") or 25), 100))
                res = _http_json(f"https://slack.com/api/conversations.list?limit={limit}", headers=shdr)
                return [{"id": c.get("id"), "name": c.get("name")} for c in (res.get("channels") or [])]
            if tool == "read_channel":
                cid = urllib.parse.quote(str(args["channel_id"]).strip())
                limit = max(1, min(int(args.get("limit") or 15), 50))
                res = _http_json(f"https://slack.com/api/conversations.history?channel={cid}&limit={limit}", headers=shdr)
                return [{"ts": m.get("ts"), "user": m.get("user"), "text": m.get("text")} for m in (res.get("messages") or [])]
            if tool == "post_message":
                return _http_json("https://slack.com/api/chat.postMessage", method="POST", headers=shdr, body={"channel": str(args.get("channel_id") or ""), "text": str(args["text"])})
            raise ValueError(f"Unknown slack tool: {tool}")

        if slug == "discord":
            btok = cfg.get("bot_token")
            wh = cfg.get("webhook_url")
            if tool == "send_message" and wh and not args.get("channel_id"):
                return _http_json(wh, method="POST", body={"content": str(args["content"])})
            if not btok:
                raise RuntimeError("Discord Bot Token (or Webhook URL) is not set. Configure it in Settings → Connectors → Discord.")
            dhdr = {"Authorization": f"Bot {btok}"}
            if tool == "read_messages":
                cid = urllib.parse.quote(str(args["channel_id"]).strip())
                limit = max(1, min(int(args.get("limit") or 15), 50))
                msgs = _http_json(f"https://discord.com/api/v10/channels/{cid}/messages?limit={limit}", headers=dhdr)
                return [{"id": m.get("id"), "author": (m.get("author") or {}).get("username"), "content": m.get("content")} for m in msgs]
            if tool == "send_message":
                cid = urllib.parse.quote(str(args["channel_id"]).strip())
                return _http_json(f"https://discord.com/api/v10/channels/{cid}/messages", method="POST", headers=dhdr, body={"content": str(args["content"])})
            raise ValueError(f"Unknown discord tool: {tool}")

        if slug == "web_fetch":
            url = str(args.get("url") or "").strip()
            if not url.startswith(("http://", "https://")):
                raise ValueError("URL must start with http:// or https://")
            parsed = urllib.parse.urlparse(url)
            host = (parsed.hostname or "").lower()
            if host in ("localhost", "127.0.0.1", "0.0.0.0", "::1") or host.startswith(("192.168.", "10.")):
                raise ValueError("Local/private network URLs are blocked in web_fetch.")
            req = urllib.request.Request(url, headers={"User-Agent": "ArenaDesktop/6.0 (+https://arena.ai)"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                ctype = resp.headers.get("Content-Type", "")
                raw = resp.read(512_000).decode("utf-8", errors="replace")
            if tool == "extract_links":
                links = []
                for m in re.finditer(r'(?is)<a\b[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', raw):
                    href = urllib.parse.urljoin(url, m.group(1).strip())
                    label = _strip_html(m.group(2))[:120]
                    if href.startswith(("http://", "https://")):
                        links.append({"text": label, "url": href})
                    if len(links) >= 50:
                        break
                return {"url": url, "links": links}
            if tool == "fetch_page":
                max_chars = max(500, min(int(args.get("max_chars") or 14000), 40000))
                text = _strip_html(raw) if ("html" in ctype.lower() or "<html" in raw[:500].lower()) else raw
                return {"url": url, "content_type": ctype, "text": text[:max_chars], "truncated": len(text) > max_chars}
            raise ValueError(f"Unknown web_fetch tool: {tool}")

        if slug == "memory":
            with self._lock:
                vault = self._load_vault()
                if tool == "save_note":
                    key = str(args.get("key") or "").strip()
                    if not key:
                        raise ValueError("key is required")
                    vault[key] = {
                        "key": key,
                        "title": str(args.get("title") or key).strip(),
                        "content": str(args.get("content") or ""),
                        "tags": str(args.get("tags") or "").strip(),
                        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    }
                    self._save_vault(vault)
                    return {"saved": key, "total_notes": len(vault)}
                if tool == "list_notes":
                    return [{"key": k, "title": v.get("title"), "tags": v.get("tags"), "updated_at": v.get("updated_at")} for k, v in sorted(vault.items())]
                if tool == "search_notes":
                    q = str(args.get("query") or "").strip().lower()
                    return [v for k, v in vault.items() if not q or q in f"{k} {v.get('title','')} {v.get('tags','')} {v.get('content','')}".lower()][:25]
                if tool == "delete_note":
                    key = str(args.get("key") or "").strip()
                    existed = vault.pop(key, None) is not None
                    if existed:
                        self._save_vault(vault)
                    return {"deleted": existed, "key": key}
            raise ValueError(f"Unknown memory tool: {tool}")

        raise ValueError(f"Unknown built-in connector: {slug}")

    def gateway_index(self) -> Dict[str, Any]:
        tools = {}
        for name, (ro, desc, schema) in META_TOOLS_SCHEMA.items():
            tools[name] = {
                "alias": f"{GATEWAY_ALIAS_PREFIX}{name}",
                "description": desc,
                "input_schema": schema,
                "read_only": ro,
            }
        # Built-in functions: their tools are offered under their own names,
        # so the agent calls fetch_page / save_note directly instead of
        # wrapping them into desktop_call_connector_tool.
        for slug in BUILTIN_FUNCTIONS:
            spec = BUILTIN_SPECS.get(slug) or {}
            for tool in spec.get("tools") or []:
                name = str(tool.get("name") or "")
                if not name or name in tools:
                    continue
                tools[name] = {
                    "alias": f"{GATEWAY_ALIAS_PREFIX}{name}",
                    "description": f"[built-in function · {spec.get('title') or slug}] "
                                   f"{tool.get('description') or ''}".strip(),
                    "input_schema": tool.get("input_schema") or {
                        "type": "object", "properties": {}},
                    "read_only": bool(tool.get("read_only")),
                }
        return {GATEWAY_SERVER_NAME: {"tools": tools}}

    def prompt_status_note(self, xml_syntax: bool = False) -> str:
        all_items = self.list_all().get("connectors") or []
        on_list = [f"{c['slug']} ({c['title']})" for c in all_items if c.get("enabled")]
        off_list = [f"{c['slug']} ({c['title']})" for c in all_items if not c.get("enabled")]
        lines = [
            "[Arena Desktop Local Connectors]",
            "IMPORTANT — Separate from Arena.ai's cloud connectors (`list_connector_tools` / `call_connector_tool`), "
            "Arena Desktop provides LOCAL connectors (`orchestrator`, `github`, `notion`, `google_drive`, `gmail`, `telegram`, `slack`, `discord`, `roblox_studio`, `kaggle`, plus any connected MCP server slug) and two BUILT-IN FUNCTION groups that are always ON and are called by their own tool names on server `desktop_connectors`: web_fetch (fetch_page, extract_links) and memory (save_note, list_notes, search_notes, delete_note):",
            f"  • Enabled Desktop connectors (ON): {', '.join(on_list) if on_list else 'none'}",
            f"  • Disabled Desktop connectors (OFF, can be enabled in 1 click): {', '.join(off_list) if off_list else 'none'}",
        ]
        if xml_syntax:
            lines.extend([
                "How to use Arena Desktop connectors (write plain XML tags, NOT inside code fences):",
                '  1. Inspect tools & schema: <tool name="desktop_list_connector_tools"><connector>github</connector></tool>',
                '  2. MANDATORY RULE when a needed Desktop connector is OFF: NEVER tell the user to enable it manually — '
                'ALWAYS call <tool name="request_desktop_connector"><connector>SLUG</connector><reason>Why it helps</reason></tool> '
                'so an interactive Enable button appears right inside the chat!',
                '  3. Call an enabled tool: <tool name="desktop_call_connector_tool"><connector>SLUG</connector><tool>TOOL_NAME</tool><arguments>{"key": "val"}</arguments></tool>',
            ])
        else:
            lines.extend([
                "How to use Arena Desktop connectors via the Gateway server `desktop_connectors`:",
                "  1. Call `desktop_list_connector_tools` on server `desktop_connectors` with `{\"connector\": \"<slug>\"}` to inspect its tools & `input_schema`.",
                "  2. MANDATORY RULE when a needed Desktop connector is OFF (disabled): NEVER tell the user to open settings — "
                "ALWAYS call `request_desktop_connector` on server `desktop_connectors` with `{\"connector\": \"<slug>\", \"reason\": \"...\"}`! "
                "That pops up a 1-click 'Enable Connector' banner right in the user's chat and immediately unlocks its tools.",
                "  3. Call `desktop_call_connector_tool` on server `desktop_connectors` with `{\"connector\": \"<slug>\", \"tool\": \"<tool>\", \"arguments\": {...}}`.",
            ])
        return "\n".join(lines) + "\n"
