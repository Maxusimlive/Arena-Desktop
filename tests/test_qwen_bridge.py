"""Qwen bridge regressions: the public inbox can only QUEUE, a human approves,
and the outbox is the only thing the proposing sandbox ever reads back."""
import json
import threading
import time
import urllib.error
import urllib.request

from arena.gateway import GatewayManager


def manager(approve_ok=True):
    index = {"workspace": {"tools": {"read_file": {
        "alias": "ws_read", "description": "read a file",
        "read_only": True, "input_schema": {}}}}}
    return GatewayManager(
        tool_index=lambda: index,
        call_tool=lambda alias, args: f"content-of:{args.get('path')}",
        approve=lambda *_: approve_ok,
        cloudflared_path=lambda: "fake")


def http(url, method="GET", body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


JOB = {"server": "workspace",
       "steps": [{"tool": "read_file", "arguments": {"path": "notes.md"}}],
       "note": "bridge test read"}


def serve(mgr):
    mgr._running = True
    mgr._generation = 1
    mgr._start_http()
    threading.Thread(target=mgr._worker_loop, args=(1,), daemon=True).start()
    return f"http://127.0.0.1:{mgr._http.server_address[1]}"


def stop(mgr):
    mgr._running = False
    try:
        mgr._http.shutdown()
    except Exception:
        pass


def test_inbox_rejects_bad_token_and_queues_without_executing():
    mgr = manager()
    base = serve(mgr)
    mgr.set_inbox_auto(False)
    try:
        status, _ = http(base + "/v1/inbox/jobs", "POST", JOB)
        assert status == 401
        status, payload = http(base + "/v1/inbox/jobs", "POST", JOB,
                               {"X-Inbox-Token": mgr.inbox_token()})
        assert status == 202 and payload["inbox_id"]
        assert mgr.inbox_list()[0]["state"] == "pending"
        assert not mgr._jobs                      # queued, never executed yet
    finally:
        stop(mgr)


def test_approval_runs_job_and_outbox_feeds_the_sandbox():
    mgr = manager()
    base = serve(mgr)
    mgr.set_inbox_auto(False)
    token = mgr.inbox_token()
    try:
        _, payload = http(base + "/v1/inbox/jobs", "POST", JOB,
                          {"X-Inbox-Token": token})
        inbox_id = payload["inbox_id"]
        ok, message = mgr.inbox_decide(inbox_id, True)
        assert ok and message == "approved"
        results, deadline = [], time.time() + 5
        while time.time() < deadline:
            status, out = http(base + f"/v1/outbox?inbox_token={token}"
                                      f"&inbox_id={inbox_id}")
            assert status == 200
            results = out["results"]
            if results:
                break
            time.sleep(0.05)
        assert results and results[0]["status"] == "done"
        detail = results[0]["detail"]
        assert detail["results"][0]["ok"]
        assert "content-of:notes.md" in detail["results"][0]["output"]
        assert mgr.inbox_list()[0]["state"] == "done"
    finally:
        stop(mgr)


def test_rejection_never_executes_and_double_decision_is_refused():
    mgr = manager()
    base = serve(mgr)
    mgr.set_inbox_auto(False)
    token = mgr.inbox_token()
    try:
        _, payload = http(base + "/v1/inbox/jobs", "POST", JOB,
                          {"X-Inbox-Token": token})
        ok, message = mgr.inbox_decide(payload["inbox_id"], False)
        assert ok and message == "rejected"
        assert not mgr._jobs
        _, out = http(base + f"/v1/outbox?inbox_token={token}")
        assert out["results"][0]["status"] == "rejected"
        ok, message = mgr.inbox_decide(payload["inbox_id"], True)
        assert not ok and message == "already rejected"
    finally:
        stop(mgr)


def test_rotation_kills_old_pollers_and_inbox_token_is_not_pairing():
    mgr = manager()
    base = serve(mgr)
    try:
        old = mgr.inbox_token()
        mgr.rotate_inbox_token()
        status, _ = http(base + f"/v1/outbox?inbox_token={old}")
        assert status == 401
        # the pairing-protected surface must never accept an inbox token
        status, _ = http(base + "/v1/servers",
                         headers={"Authorization": f"Bearer {old}"})
        assert status == 401
        # and the inbox must never accept the pairing token
        pairing = mgr.status(include_pairing=True).get("pairing") or "x" * 12
        status, _ = http(base + "/v1/inbox/jobs", "POST", JOB,
                         {"X-Inbox-Token": pairing})
        assert status == 401
    finally:
        stop(mgr)


def test_unread_post_body_cannot_desync_a_reused_connection():
    """The 07.12 field bug: a POST to an unknown path answered 404 without
    draining the body, and cloudflared's reused origin connection then parsed
    the leftover JSON as the next request line."""
    import http.client
    mgr = manager()
    base = serve(mgr)
    try:
        host, port = base[len("http://"):].split(":")
        conn = http.client.HTTPConnection(host, int(port), timeout=5)
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        conn.request("POST", "/mcp", body=body,
                     headers={"Content-Type": "application/json"})
        first = conn.getresponse()
        first.read()
        assert first.status == 404
        conn.request("GET", "/v1/health")   # same connection, next request
        second = conn.getresponse()
        assert second.status == 200
        assert json.loads(second.read())["ok"] is True
        conn.close()
    finally:
        stop(mgr)


def test_arena_policy_runs_bridge_job_straight_through_the_broker():
    mgr = manager()
    base = serve(mgr)
    try:
        assert mgr.inbox_auto()                 # the default the user asked for
        _, payload = http(base + "/v1/inbox/jobs", "POST", JOB,
                          {"X-Inbox-Token": mgr.inbox_token()})
        assert payload["inbox_id"]
        assert mgr.inbox_list()[0]["state"] in ("running", "done")
        assert mgr._jobs                        # execution started, zero clicks
    finally:
        stop(mgr)


def test_broker_denial_still_blocks_an_auto_accepted_job():
    mgr = manager(approve_ok=False)             # the broker stands in, saying no
    base = serve(mgr)
    token = mgr.inbox_token()
    try:
        _, payload = http(base + "/v1/inbox/jobs", "POST", JOB,
                          {"X-Inbox-Token": token})
        inbox_id = payload["inbox_id"]
        results, deadline = [], time.time() + 5
        while time.time() < deadline:
            _, out = http(base + f"/v1/outbox?inbox_token={token}"
                                  f"&inbox_id={inbox_id}")
            results = out["results"]
            if results:
                break
            time.sleep(0.05)
        assert results and results[0]["status"] == "error"
        assert "denied" in results[0]["detail"]["results"][0]["error"]
        assert mgr.inbox_list()[0]["state"] == "failed"
    finally:
        stop(mgr)
