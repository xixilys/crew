"""Tests for the on-demand local HTTP/SSE Web Board UI server."""
from __future__ import annotations

import json
import threading
import time
import urllib.request
from pathlib import Path

from crew import server


def _req(url: str, method: str = "GET", body: dict | None = None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=5) as resp:
        raw = resp.read()
        ct = resp.headers.get("Content-Type", "")
        return resp.status, ct, json.loads(raw.decode("utf-8")) if "json" in ct else raw.decode("utf-8")


def test_web_board_api_and_static_assets(tmp_path: Path):
    srv = server.CrewHTTPServer(("127.0.0.1", 0), tmp_path)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    try:
        # Static assets
        code, ct, html = _req(f"{base}/")
        assert code == 200 and "text/html" in ct and "crew" in html
        assert _req(f"{base}/styles.css")[0] == 200
        assert _req(f"{base}/app.js")[0] == 200

        # Init swarm via POST
        code, _, init_res = _req(f"{base}/api/swarm/init", "POST", {"title": "UI Test", "repo": str(tmp_path)})
        assert code == 200
        sid = init_res["swarm_id"]

        # Add mock worker via UI POST
        code, _, add_res = _req(f"{base}/api/member/add", "POST", {
            "swarm_id": sid, "name": "bot1", "agent": "mock", "model": "mock-m", "brief": "Say hi",
        })
        assert code == 200 and add_res["name"] == "bot1"

        # Wait briefly for mock turn to finish
        for _ in range(40):
            _, _, snap = _req(f"{base}/api/swarm?id={sid}")
            m = next(x for x in snap["swarm"]["members"] if x["name"] == "bot1")
            if m["status"] == "waiting":
                break
            time.sleep(0.1)
        assert m["turns"] >= 1

        # Human post via composer wakes bot1
        code, _, post_res = _req(f"{base}/api/post", "POST", {
            "swarm_id": sid, "as": "human", "text": "@bot1 follow-up from browser",
        })
        assert code == 200 and "bot1" in post_res["woke"]

        # Events & quotas & tasks endpoints
        code, _, ev_res = _req(f"{base}/api/member/events?id={sid}&name=bot1")
        assert code == 200 and len(ev_res["events"]) >= 2
        assert _req(f"{base}/api/quotas")[0] == 200
        assert _req(f"{base}/api/task", "POST", {"swarm_id": sid, "op": "add", "title": "Check UI"})[0] == 200

        # Kill via UI
        code, _, kill_res = _req(f"{base}/api/member/kill", "POST", {"swarm_id": sid, "name": "bot1"})
        assert code == 200 and kill_res["targets"] == ["bot1"]
    finally:
        srv.shutdown()
        srv.server_close()
