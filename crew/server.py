"""On-demand local HTTP + SSE server for the interactive crew Web Board UI.

Binds strictly to 127.0.0.1. Zero third-party dependencies (Python stdlib only).
"""
from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import engine, quota
from .state import CrewError, Swarm, current_swarm_id, is_pid_alive, list_swarms, read_json, write_atomic

UI_DIR = Path(__file__).resolve().parent.parent / "ui"
MIME_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".json": "application/json; charset=utf-8",
}


def _swarm_fingerprint(sw: Swarm) -> str:
    parts = []
    for rel in ("board.jsonl", "members.json", "crew-runtime.json", "plan.json", "tasks.json"):
        p = sw.dir / rel
        if p.exists():
            st = p.stat()
            parts.append(f"{rel}:{st.st_mtime_ns}:{st.st_size}")
    if sw.logs_dir.is_dir():
        for p in sorted(sw.logs_dir.glob("*.events.jsonl")):
            st = p.stat()
            parts.append(f"{p.name}:{st.st_mtime_ns}:{st.st_size}")
    return "|".join(parts)


class CrewHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], root: Path, default_sid: str | None = None):
        super().__init__(server_address, CrewHandler)
        self.crew_root = Path(root)
        self.default_sid = default_sid


class CrewHandler(BaseHTTPRequestHandler):
    server: CrewHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        if os.environ.get("CREW_UI_DEBUG"):
            super().log_message(format, *args)

    def _send_json(self, data: Any, status: int = 200) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path: Path) -> None:
        if not path.is_file():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        body = path.read_bytes()
        mime = MIME_TYPES.get(path.suffix, "application/octet-stream")
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(min(length, 2 * 1024 * 1024))
        try:
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except json.JSONDecodeError as exc:
            raise CrewError(f"invalid JSON body: {exc}") from exc

    def _resolve_sid(self, query: dict[str, list[str]], body: dict[str, Any] | None = None) -> str | None:
        if body and body.get("swarm_id"):
            return str(body["swarm_id"])
        if query.get("id"):
            return query["id"][0]
        if self.server.default_sid and Swarm(self.server.crew_root, self.server.default_sid).exists():
            return self.server.default_sid
        return current_swarm_id(self.server.crew_root)

    def do_GET(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        try:
            if path in ("/", "/index.html"):
                self._send_file(UI_DIR / "index.html")
                return
            if path in ("/styles.css", "/app.js"):
                self._send_file(UI_DIR / path.lstrip("/"))
                return
            if path == "/api/health":
                self._send_json({"ok": True, "root": str(self.server.crew_root)})
                return
            if path == "/api/swarms":
                swarms = list_swarms(self.server.crew_root)
                self._send_json({"swarms": swarms, "current": self._resolve_sid(query)})
                return
            if path == "/api/quotas":
                self._send_json(quota.read_live_quotas())
                return
            if path == "/api/swarm":
                sid = self._resolve_sid(query)
                if not sid:
                    self._send_json({"swarm": None, "swarms": []})
                    return
                include_diffs = query.get("diffs", ["1"])[0] != "0"
                data = engine.get_status(self.server.crew_root, sid, include_diffs=include_diffs)
                self._send_json({"swarm": data})
                return
            if path == "/api/member/events":
                sid = self._resolve_sid(query)
                name = (query.get("name") or [""])[0]
                limit = int((query.get("limit") or ["200"])[0])
                if not sid or not name:
                    raise CrewError("id and name are required")
                sw = Swarm(self.server.crew_root, sid)
                events = sw.read_events(name, limit=limit)
                raw_path = sw.raw_log(name)
                raw_tail = ""
                if raw_path.is_file():
                    lines = raw_path.read_text(encoding="utf-8", errors="replace").splitlines()
                    raw_tail = "\n".join(lines[-80:])
                self._send_json({"name": name, "events": events, "raw_tail": raw_tail})
                return
            if path == "/api/events":
                self._serve_sse(query)
                return
            self.send_error(HTTPStatus.NOT_FOUND)
        except CrewError as exc:
            self._send_json({"error": str(exc)}, status=400)
        except Exception as exc:
            self._send_json({"error": f"internal error: {exc}"}, status=500)

    def _serve_sse(self, query: dict[str, list[str]]) -> None:
        sid = self._resolve_sid(query)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        last_fp = ""
        last_ping = time.time()
        try:
            while True:
                active_sid = sid or current_swarm_id(self.server.crew_root)
                if active_sid:
                    sw = Swarm(self.server.crew_root, active_sid)
                    fp = _swarm_fingerprint(sw)
                    if fp != last_fp:
                        last_fp = fp
                        payload = json.dumps({"swarm_id": active_sid, "ts": time.time()})
                        self.wfile.write(f"event: update\ndata: {payload}\n\n".encode("utf-8"))
                        self.wfile.flush()
                if time.time() - last_ping >= 15:
                    last_ping = time.time()
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                time.sleep(0.8)
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    def do_POST(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        try:
            body = self._read_body()
            if path == "/api/swarm/init":
                res = engine.init_swarm(
                    self.server.crew_root,
                    title=str(body.get("title") or "New Swarm"),
                    repo=body.get("repo") or None,
                )
                self.server.default_sid = res["swarm_id"]
                self._send_json(res)
                return
            sid = self._resolve_sid(query, body)
            if not sid:
                raise CrewError("no active swarm")

            if path == "/api/swarm/title":
                res = engine.set_title(self.server.crew_root, sid, "human", str(body.get("title") or ""))
                self._send_json(res)
                return
            if path == "/api/post":
                res = engine.post_message(
                    self.server.crew_root,
                    sid,
                    str(body.get("as") or "human"),
                    str(body.get("text") or ""),
                    channel=body.get("channel") or None,
                    no_wake=bool(body.get("no_wake", False)),
                )
                self._send_json(res)
                return
            if path == "/api/member/add":
                res = engine.add_worker(
                    self.server.crew_root,
                    sid,
                    "human",
                    name=str(body.get("name") or ""),
                    brief=str(body.get("brief") or ""),
                    agent=str(body.get("agent") or "claude"),
                    model=body.get("model") or None,
                    effort=body.get("effort") or None,
                    host=str(body.get("host") or "local"),
                    workspace_mode=str(body.get("workspace") or "inherit"),
                    channels_list=body.get("channels") or None,
                    fork_from=body.get("fork") or None,
                    no_launch=bool(body.get("no_launch", False)),
                    remote_cwd=body.get("remote_cwd") or None,
                )
                self._send_json(res)
                return
            if path == "/api/member/model":
                res = engine.switch_model(
                    self.server.crew_root,
                    sid,
                    "human",
                    str(body.get("name") or ""),
                    str(body.get("model") or ""),
                    new_agent=body.get("agent") or None,
                    new_effort=body.get("effort") or None,
                    no_wake=bool(body.get("no_wake", False)),
                )
                self._send_json(res)
                return
            if path == "/api/member/kill":
                res = engine.kill_worker(
                    self.server.crew_root,
                    sid,
                    "human",
                    str(body.get("name") or ""),
                    keep_branch=bool(body.get("keep_branch", False)),
                    kill_all=bool(body.get("all", False)),
                )
                self._send_json(res)
                return
            if path == "/api/member/archive":
                res = engine.archive_worker(
                    self.server.crew_root,
                    sid,
                    "human",
                    str(body.get("name") or ""),
                    archive_idle=bool(body.get("idle", False)),
                    keep_worktree=bool(body.get("keep_worktree", False)),
                    force=bool(body.get("force", False)),
                )
                self._send_json(res)
                return
            if path == "/api/member/unarchive":
                res = engine.unarchive_worker(
                    self.server.crew_root,
                    sid,
                    "human",
                    str(body.get("name") or ""),
                )
                self._send_json(res)
                return
            if path == "/api/task":
                res = engine.task_op(
                    self.server.crew_root,
                    sid,
                    str(body.get("as") or "human"),
                    str(body.get("op") or "list"),
                    task_id=body.get("id") or None,
                    title=str(body.get("title") or ""),
                    owner=body.get("owner") or None,
                    deps=body.get("deps") or None,
                    ttl_sec=int(body.get("ttl") or 1800),
                    note=str(body.get("note") or ""),
                )
                self._send_json(res)
                return
            if path == "/api/channel":
                res = engine.channel_op(
                    self.server.crew_root,
                    sid,
                    "human",
                    str(body.get("op") or "list"),
                    name=body.get("channel") or None,
                    topic=str(body.get("topic") or ""),
                    member=body.get("member") or None,
                )
                self._send_json(res)
                return
            if path == "/api/check-stall":
                res = engine.check_stall(self.server.crew_root, sid)
                self._send_json(res)
                return
            self.send_error(HTTPStatus.NOT_FOUND)
        except CrewError as exc:
            self._send_json({"error": str(exc)}, status=400)
        except Exception as exc:
            self._send_json({"error": f"internal error: {exc}"}, status=500)


def find_free_port(preferred: int = 8787) -> int:
    for port in (preferred, *range(preferred + 1, preferred + 20), 0):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return int(s.getsockname()[1])
            except OSError:
                continue
    return 0


def _ui_state_path(root: Path) -> Path:
    return Path(root) / "ui-server.json"


def ui_status(root: Path) -> dict[str, Any]:
    info = read_json(_ui_state_path(root), {})
    pid = info.get("pid")
    url = info.get("url")
    if pid and is_pid_alive(pid) and url:
        return {"running": True, "pid": pid, "port": info.get("port"), "url": url}
    return {"running": False, "pid": None, "port": None, "url": None}


def stop_ui_bg(root: Path) -> dict[str, Any]:
    st = ui_status(root)
    if not st["running"]:
        _ui_state_path(root).unlink(missing_ok=True)
        return {"stopped": False, "message": "crew ui background server is not running"}
    try:
        os.kill(int(st["pid"]), signal.SIGTERM)
    except OSError:
        pass
    deadline = time.time() + 2.5
    while time.time() < deadline and is_pid_alive(int(st["pid"])):
        time.sleep(0.05)
    _ui_state_path(root).unlink(missing_ok=True)
    return {"stopped": True, "pid": st["pid"], "url": st["url"]}


def start_ui_bg(root: Path, sid: str | None = None, *, port: int = 8787, open_browser: bool = False) -> dict[str, Any]:
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    existing = ui_status(root)
    if existing["running"]:
        base = existing["url"].split("?", 1)[0]
        url = base + (f"?id={urllib.parse.quote(sid)}" if sid else "")
        if open_browser:
            webbrowser.open(url)
        return {"started": False, "already_running": True, "pid": existing["pid"], "port": existing["port"], "url": url}

    actual_port = find_free_port(port)
    base_url = f"http://127.0.0.1:{actual_port}/"
    log_path = root / "ui-server.log"
    cmd = [sys.executable, "-m", "crew.cli", "--home", str(root), "ui", "--port", str(actual_port), "--no-open"]
    env = os.environ.copy()
    pkg_parent = str(Path(__file__).resolve().parent.parent)
    env["PYTHONPATH"] = f"{pkg_parent}:{env['PYTHONPATH']}" if env.get("PYTHONPATH") else pkg_parent
    with open(log_path, "ab") as log_f:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_f,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env=env,
        )

    # Wait briefly until HTTP endpoint responds
    deadline = time.time() + 5.0
    ready = False
    while time.time() < deadline:
        if proc.poll() is not None:
            break
        try:
            with urllib.request.urlopen(f"{base_url}api/swarms", timeout=0.4) as resp:
                if resp.status == 200:
                    ready = True
                    break
        except Exception:
            time.sleep(0.1)

    if not ready:
        raise CrewError(f"failed to start background crew ui on port {actual_port} (check {log_path})")

    write_atomic(_ui_state_path(root), json.dumps({"pid": proc.pid, "port": actual_port, "url": base_url}, indent=2))
    url = base_url + (f"?id={urllib.parse.quote(sid)}" if sid else "")
    if open_browser:
        webbrowser.open(url)
    return {"started": True, "already_running": False, "pid": proc.pid, "port": actual_port, "url": url}


def serve_ui(root: Path, sid: str | None = None, *, port: int = 8787, open_browser: bool = True) -> None:
    actual_port = find_free_port(port)
    srv = CrewHTTPServer(("127.0.0.1", actual_port), root, default_sid=sid)
    url = f"http://127.0.0.1:{actual_port}/" + (f"?id={urllib.parse.quote(sid)}" if sid else "")
    print(f"crew ui listening at {url} (Ctrl+C to stop)", flush=True)
    if open_browser:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
