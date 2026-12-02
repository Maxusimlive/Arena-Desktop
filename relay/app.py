"""Arena Desktop gateway relay for Hugging Face Spaces (v6.12.14).

Deploy once (free): create a Space with SDK "Docker" (Basic CPU, free tier),
upload the four files of this folder, then paste the Space URL into
Settings -> Gateway -> "Hugging Face Spaces relay" in Arena Desktop.

How it works: the desktop dials OUT to GET /_relay/ws and keeps the socket
open (the heartbeat also keeps a free Space awake). The agent talks to
https://<space>.hf.space/_relay/gw/<key>/... ; every request is forwarded to
the connected desktop over that socket and the answer is carried back.
No inbound ports on the user's machine, no tunnel binary, stable address.

The key is the shared secret from Settings: whoever presents it owns the
channel, so it doubles as the address suffix and as the only credential.
The gateway itself still enforces its own bearer pairing code on top.
"""
import asyncio
import base64
import json
import os
import time

from aiohttp import WSMsgType, web

MAX_BODY = 262144  # same ceiling as the gateway itself
FORWARD_TIMEOUT = 95  # seconds; below Cloudflare/agent HTTP client limits

# key -> {"ws": WebSocketResponse, "pending": {request_id: Future}, "next_id": int}
CONNS: dict = {}


async def index(_request: web.Request) -> web.Response:
    return web.json_response({
        "ok": True,
        "service": "arena-desktop-relay",
        "version": "6.12.14",
        "desktops": len(CONNS),
    })


async def ws_endpoint(request: web.Request) -> web.WebSocketResponse:
    # heartbeat=25: aiohttp pings the desktop every 25 s - it keeps the free
    # Space from sleeping and lets the client notice a dead socket in <60 s.
    ws = web.WebSocketResponse(heartbeat=25, max_msg_size=4 * MAX_BODY)
    await ws.prepare(request)
    key = ""
    slot = None
    try:
        msg = await asyncio.wait_for(ws.receive(), timeout=20)
        if msg.type == WSMsgType.TEXT:
            try:
                key = str(json.loads(msg.data).get("key") or "").strip()
            except Exception:
                key = ""
        if not key:
            await ws.send_str(json.dumps({"ok": False, "error": "missing key"}))
            return ws
        old = CONNS.pop(key, None)
        if old is not None:  # a reconnect replaces the previous socket
            try:
                await old["ws"].close()
            except Exception:
                pass
        slot = {"ws": ws, "pending": {}, "next_id": 0}
        CONNS[key] = slot
        await ws.send_str(json.dumps({"ok": True}))
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            try:
                frame = json.loads(msg.data)
            except Exception:
                continue
            fut = slot["pending"].pop(frame.get("id"), None)
            if fut is not None and not fut.done():
                fut.set_result(frame)
    except Exception:
        pass
    finally:
        if key and CONNS.get(key) is slot:
            CONNS.pop(key, None)
            for fut in slot["pending"].values():
                if not fut.done():
                    fut.set_exception(asyncio.TimeoutError())
    return ws


async def gateway_proxy(request: web.Request) -> web.Response:
    key = request.match_info["key"]
    slot = CONNS.get(key)
    if slot is None:
        return web.json_response(
            {"error": "no Arena Desktop is connected for this key"}, status=502)
    body = await request.read()
    if len(body) > MAX_BODY:
        return web.json_response({"error": "body too large"}, status=413)
    slot["next_id"] += 1
    rid = f"{int(time.time() * 1000)}-{slot['next_id']}"
    fut: asyncio.Future = asyncio.get_event_loop().create_future()
    slot["pending"][rid] = fut
    headers = {k: v for k, v in request.headers.items()
               if k.lower() not in ("host", "connection", "content-length")}
    try:
        await slot["ws"].send_str(json.dumps({"id": rid, "req": {
            "method": request.method,
            "path": "/" + request.match_info.get("path", ""),
            "query": request.query_string,
            "headers": headers,
            "body": base64.b64encode(body).decode() if body else "",
        }}))
        frame = await asyncio.wait_for(fut, timeout=FORWARD_TIMEOUT)
    except asyncio.TimeoutError:
        slot["pending"].pop(rid, None)
        return web.json_response(
            {"error": "the desktop did not answer in time"}, status=504)
    except Exception as e:
        slot["pending"].pop(rid, None)
        return web.json_response(
            {"error": f"relay failure: {type(e).__name__}: {e}"}, status=502)
    try:
        resp_body = base64.b64decode(frame.get("body") or "")
    except Exception:
        resp_body = b""
    resp_headers = {k: v for k, v in (frame.get("headers") or {}).items()
                    if k.lower() not in ("content-length", "transfer-encoding",
                                         "connection")}
    return web.Response(status=int(frame.get("status") or 200),
                        headers=resp_headers, body=resp_body)


app = web.Application(client_max_size=MAX_BODY + 65536)
app.router.add_get("/", index)
app.router.add_get("/_relay/ws", ws_endpoint)
app.router.add_route("*", "/_relay/gw/{key}", gateway_proxy)
app.router.add_route("*", "/_relay/gw/{key}/{path:.*}", gateway_proxy)

if __name__ == "__main__":
    web.run_app(app, host="0.0.0.0", port=int(os.environ.get("PORT", 7860)))
