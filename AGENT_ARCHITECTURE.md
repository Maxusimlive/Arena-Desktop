# Agent Logic Architecture in Arena Desktop

This document maps out the core files, functions, and code snippets responsible for **Native Agent Mode**, **Direct Local Agent**, **Local Tools Gateway**, **MCP Servers (including the built-in `orchestrator`)**, and **Agent UI Rendering**.

---

## 1. Native Agent Mode (`arena/native_agent.py` & `arena/web/app.py`)

Handles communication with Arena.ai's cloud Agent runner (session creation, message input, SSE event stream parsing, tool calls, and HITL widgets).

### 1.1 Session URLs & Stream Headers (`arena/native_agent.py`)
- **`_bare_session_uuid`, `chat_events_url`, `chat_input_url`, `chat_session_path`** (~lines 448–476):
  Strips the `agent-runner:` prefix so clean UUIDs are sent to `/api/chat/:id/input` and `/api/chat/:id/events`.
  ```python
  def _bare_session_uuid(session_id) -> str:
      sid = str(session_id or "").strip()
      if ":" in sid:
          sid = sid.split(":", 1)[1].strip()
      return sid

  def stream_headers(referer: str = "") -> Dict[str, str]:
      headers = {
          "Accept": "text/event-stream",
          "Cache-Control": "no-cache",
          "X-Peek-Settled": "1",
      }
      if referer:
          headers["Referer"] = referer
      return headers
  ```

### 1.2 Tool Call & Output Event Parsing (`arena/native_agent.py`)
- **`parse_stream_chunk`** (~lines 755–805):
  Converts raw SSE chunks from Arena's agent runner into normalized frontend events (`tool_call`, `tool_result`, `hitl_wait`):
  ```python
  if kind == "tool-input-available":
      call_id = str(chunk.get("toolCallId") or "")
      raw_name = str(chunk.get("toolName") or "tool")
      name = normalize_tool_name(raw_name)
      tool_names[call_id] = name
      tool_input = chunk.get("input")
      ...
      return [{
          "type": "tool_call", "id": call_id, "tool": name, "name": title,
          "model": "a", "title": title, "summary": title, "rel": title,
          "path": detail, "inside": False, "status": "running",
      }]

  if kind in ("tool-output-available", "tool-output-error"):
      call_id = str(chunk.get("toolCallId") or "")
      name = normalize_tool_name(tool_names.get(call_id, "tool"))
      ok = kind == "tool-output-available"
      output = chunk.get("output") if ok else (chunk.get("errorText") or chunk.get("error") or "")
      if ok and output_status(output) == AWAITING_USER_RESPONSE:
          return [{"type": "hitl_wait", "id": call_id, "tool_call_id": call_id, ...}]
      return [{"type": "tool_result", "id": call_id, "tool": name, "ok": ok, "output": output, ...}]
  ```

### 1.3 Backend Route & SSE Bridge (`arena/web/app.py`)
- **`_native_append`** (~line 5824): Sends follow-up user prompts or HITL responses to `POST /api/chat/:id/input`.
- **`_native_create_session`** (~line 5856): Creates a new Native Agent session on Arena.ai (acquiring `cx` and solving reCAPTCHA when needed).
- **`_native_agent_run`**: Streams SSE chunks from `/api/chat/:id/events`, updates `lane["activities"]`, and forwards live SSE updates to the desktop WebView UI.

---

## 2. Direct Mode Local Agent (`arena/agent.py` & `arena/permissions.py`)

Provides an autonomous tool-calling loop for Direct / Side-by-Side models using XML tool tags executed against a local workspace folder.

### 2.1 XML Tool Call Parser (`arena/agent.py`)
- **`parse_tool_calls(text)`** (~line 128):
  Extracts `<tool name="..."><param name="...">...</param></tool>` blocks emitted by the model:
  ```python
  TOOL_RE = re.compile(r"<tool\s+name=[\"']([^\"']+)[\"']\s*>(.*?)</tool>", re.DOTALL)
  PARAM_RE = re.compile(r"<param\s+name=[\"']([^\"']+)[\"']\s*>(.*?)</param>", re.DOTALL)

  def parse_tool_calls(text: str) -> List[Dict[str, Any]]:
      calls = []
      for match in TOOL_RE.finditer(text or ""):
          name = match.group(1).strip()
          body = match.group(2)
          params = {pm.group(1).strip(): pm.group(2) for pm in PARAM_RE.finditer(body)}
          calls.append({"name": name, "params": params})
      return calls
  ```
- **Workspace Tools (`LocalTools`)**: Executes `read_file`, `write_file`, `edit_file`, `list_dir`, `search`, and `run_cmd` inside the configured workspace root, gated by `arena/permissions.py`.

---

## 3. Local Tools Gateway (`arena/gateway.py` & `arena/web/app.py`)

Exposes local tools (`workspace`, `subagents`, and MCP servers) to the cloud Native Agent over a temporary authenticated Cloudflare tunnel (`trycloudflare.com`).

### 3.1 Aggregating All Tools (`arena/web/app.py`)
- **`_gateway_tool_index()`** (~line 5386):
  Combines active MCP servers, local workspace tools, and sub-agent tools into a unified tool index:
  ```python
  def _gateway_tool_index() -> Dict[str, Dict[str, Any]]:
      CONNECTORS.ensure_started()
      tool_map = CONNECTORS.tool_map()
      servers: Dict[str, Dict[str, Any]] = {}
      for alias, entry in tool_map.items():
          server = entry["server"]
          ...
      if _agent_workspace_path() is not None:
          servers["workspace"] = _gateway_workspace_index()
      sub_idx = _subagent_index()
      if sub_idx:
          servers["subagents"] = sub_idx
      return servers
  ```

### 3.2 Gateway HTTP Endpoints & Live Filtering (`arena/gateway.py`)
- **`_GatewayHandler`** (~lines 81–125):
  - `GET /v1/servers` → Returns `self.mgr._public_index()` (all enabled servers and tool schemas).
  - `POST /v1/jobs?wait=60` → Executes `{"server": "...", "steps": [{"tool": "...", "arguments": {...}}]}` and returns step outputs.
- **`_filtered_index` & `_public_index`** (~lines 594–615):
  Refreshes the index dynamically on every `/v1/servers` request and ensures the built-in `orchestrator` server is included whenever enabled:
  ```python
  def _filtered_index(self) -> Dict[str, Any]:
      index = self._tool_index() or {}
      if self._servers:
          index = {
              name: data for name, data in index.items()
              if name in self._servers or name == "orchestrator"
          }
      return index
  ```

---

## 4. MCP Manager & Built-in Orchestrator (`arena/connectors.py` & `arena/orchestrator_mcp.py`)

### 4.1 MCP Server Lifecycle (`arena/connectors.py`)
- **`ConnectorManager._servers()`** (~line 320): Loads external `stdio` MCP servers from `mcp.json` and registers the built-in `orchestrator` server (`transport: "builtin"`).
- **`set_enabled(name, enabled)`** (~line 485): Persists `disabled` state in `mcp.json` and starts/stops the server.
- **`tool_map()` & `call(alias, arguments)`** (~lines 560–615): Maps `mcp__<server>__<tool>` aliases to either `McpStdioClient` or `_BuiltinOrchestratorClient`.

### 4.2 Senior-to-Junior Orchestrator (`arena/orchestrator_mcp.py`)
Uses Google AI Mode (Gemini) as a senior architect/reviewer while the active chat/agent model acts as the executor:
```python
def call_tool(tool_name: str, arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    # Tools:
    # - plan(task, context?)   -> numbered implementation plan & edge cases
    # - review(task, result)   -> code review with APPROVED / CHANGES_REQUESTED verdict
    # - consult(question)      -> architectural / debugging guidance
```
`_ask_senior_google()` queries `google_http.GoogleHTTP` first and seamlessly falls back to the authenticated WebView (`google_ai.ENGINE`) if Google serves a rate-limit interstitial.

---

## 5. Sub-Agents (`arena/native_subagents.py`)

Allows a parent Native Agent session to spawn, message, and collect results from isolated child agent sessions (`spawn_subagent`, `ask_subagent`, `list_subagents`).

---

## 6. Frontend Agent & Tool Rendering (`arena/web/static/app.js`)

Controls how tool calls, bash commands, MCP invocations, HITL prompts, and live previews render in the chat UI.

- **`mcpToolsUsed(activity)`** (~line 4690):
  Unescapes JSON inside `activity.command` / `activity.path` and detects Gateway MCP calls (`/v1/jobs` with `"tool": "..."`) even when invoked via `curl` inside `bash`.
  ```javascript
  const rawText = [activity.command, activity.detail, activity.path].filter(Boolean).join('\n');
  const text = rawText.replace(/\\"/g, '"').replace(/\\'/g, "'");
  ```
- **`parseActivityIO(activity)`** (~line 4715):
  Extracts clean `$ <command>` inputs, `stdout`/`stderr` outputs, `exit_code`, and `duration_ms` from raw JSON tool payloads.
- **`renderSingleActivityCard(activity, ...)`** (~line 4825):
  - Renders `Generating image options…` with spinner and prompt preview when `generate_image` is running.
  - Renders MCP/Gateway calls with a `wrench` icon and the exact tool name (stripping `mcp__<server>__`).
  - Renders bash commands as `Used Bash` with `✓` (or `✗` on non-zero exit), duration badge (`ms`/`s`), and copyable `COMMAND` / `STDOUT` boxes.
- **`renderActivities(lane, baseKey)`** (~line 4895):
  Groups 2+ consecutive finished bash commands into a collapsible `Ran commands N` block using a stable state key (`${baseKey}:cmdgroup:${start}`) so open groups stay open during streaming.
- **`openArenaPreview({ title, url, isImage, text })`** (~line 4780):
  Opens the right-side `#arenaPreviewPanel` with expand, filename badge, download, and close controls.
