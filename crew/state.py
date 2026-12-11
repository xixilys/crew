"""AGY-isomorphic swarm state: board.jsonl, members.json, swarm.json, messages/, runtime.

Directory layout (compatible with AGY's swarm_board sidecar):
  <data_dir>/brain/<swarm_id>/.system_generated/swarm/
    swarm.json        # {version, backend, swarm_id, created_at}
    members.json      # {title, members: {name: {...}}}
    board.jsonl       # append-only messages {seq, agent, text, time, [kind], [channel], [control], request_id}
    plan.json         # optional {goal: {title, line}, tasks: {...}}
    crew-runtime.json # crew runtime state (driver, pid, session_id, host, stats, hooks, etc.)
    logs/<member>.events.jsonl   # normalized live events (tools, text, tokens, errors)
    logs/<member>.raw.log        # raw CLI stdout/stderr for debugging
  <data_dir>/brain/<member_conv_id>/.system_generated/messages/
    <msg_uuid>.json   # AGY-compatible inbox message
    read.json         # {msg_uuid: true}
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MEMBER_KEYS = (
    "conversation_id", "role", "desired_state", "desired_model", "applied_model",
    "workspace_mode", "phase", "wake_mode", "wait_since", "last_read_seq",
    "last_nudged_seq", "last_park_blocked_seq", "killed", "model", "workspace", "channels",
)
ROW_KEYS = ("seq", "agent", "text", "time", "kind", "channel", "control", "request_id")
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,23}$")
RESERVED_NAMES = {"all", "coordinator", "human", "system"}
_GO_ESC = {"&": "\\u0026", "<": "\\u003c", ">": "\\u003e", "\u2028": "\\u2028", "\u2029": "\\u2029"}


class CrewError(Exception):
    """User-facing error raised by crew operations."""


def gojson(value: Any, indent: int | None = None) -> str:
    """Serialize JSON matching Go's encoding/json escaping (compatible with AGY sidecar)."""
    text = json.dumps(value, ensure_ascii=False, indent=indent, separators=None if indent else (",", ":"))
    return re.sub(r"[&<>\u2028\u2029]", lambda m: _GO_ESC[m[0]], text)


def now() -> float:
    override = os.environ.get("CREW_NOW")
    return float(override) if override else time.time()


def local_time(stamp: float | None = None) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now() if stamp is None else stamp))


def utc(stamp: float | None = None, nanos: bool = False) -> str:
    dt = datetime.fromtimestamp(now() if stamp is None else stamp, timezone.utc)
    if nanos:
        return dt.strftime("%Y-%m-%dT%H:%M:%S") + f".{dt.microsecond:06d}000Z"
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def data_dir() -> Path:
    """Resolve root data directory ($CREW_HOME or ~/.crew)."""
    env = os.environ.get("CREW_HOME") or os.environ.get("CREW_APPDATA")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".crew"


def read_json(path: Path, default: Any) -> Any:
    for attempt in range(2):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return default
        except json.JSONDecodeError:
            if attempt == 0:
                time.sleep(0.01)
                continue
            return default
        except OSError:
            return default
    return default


def write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def member_record(**fields: Any) -> dict[str, Any]:
    rec = {k: fields[k] for k in MEMBER_KEYS if k in fields}
    for k, v in fields.items():
        if k not in rec:
            rec[k] = v
    return rec


def validate_member_name(name: str) -> None:
    if not name:
        raise CrewError("member name is required")
    if name in RESERVED_NAMES or name.startswith("coordinator-"):
        raise CrewError(f"member name {name!r} is reserved")
    if len(name) > 24:
        raise CrewError(f"member name {name!r} exceeds 24 characters")
    if not NAME_RE.match(name):
        raise CrewError(f"member name {name!r} must match [a-z0-9][a-z0-9_-]{{0,23}}")


def is_pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def current_swarm_id(root: Path | None = None) -> str | None:
    if os.environ.get("CREW_SWARM"):
        return os.environ["CREW_SWARM"]
    base = root or data_dir()
    cur = read_json(base / "current.json", {})
    sid = cur.get("swarm_id")
    if sid and Swarm(base, sid).exists():
        return sid
    swarms = list_swarms(base)
    return swarms[0]["swarm_id"] if swarms else None


def set_current_swarm(root: Path, sid: str) -> None:
    write_atomic(root / "current.json", json.dumps({"swarm_id": sid, "updated_at": utc()}, indent=2))


def list_swarms(root: Path | None = None) -> list[dict[str, Any]]:
    """List all swarms under <root>/brain sorted newest first."""
    base = root or data_dir()
    brain_root = base / "brain"
    if not brain_root.is_dir():
        return []
    found: list[dict[str, Any]] = []
    for entry in brain_root.iterdir():
        if not entry.is_dir():
            continue
        sdir = entry / ".system_generated" / "swarm"
        mfile = sdir / "members.json"
        if not mfile.is_file():
            continue
        meta = read_json(sdir / "swarm.json", {})
        mdoc = read_json(mfile, {})
        bfile = sdir / "board.jsonl"
        head = 0
        last_time = ""
        if bfile.is_file():
            try:
                for line in bfile.read_text(encoding="utf-8").splitlines():
                    if not line.strip():
                        continue
                    row = json.loads(line)
                    if isinstance(row.get("seq"), int):
                        head = row["seq"]
                        last_time = row.get("time", last_time)
            except (OSError, json.JSONDecodeError):
                pass
        members = mdoc.get("members", {})
        live = sum(
            1 for n, m in members.items()
            if n != "coordinator" and not m.get("killed") and not m.get("archived")
        )
        mtime = max(
            mfile.stat().st_mtime,
            bfile.stat().st_mtime if bfile.is_file() else 0.0,
        )
        found.append({
            "swarm_id": meta.get("swarm_id") or entry.name,
            "title": mdoc.get("title") or "(untitled)",
            "created_at": meta.get("created_at") or "",
            "repo": meta.get("repo") or "",
            "head": head,
            "last_time": last_time,
            "member_count": len(members),
            "live_workers": live,
            "mtime": mtime,
        })
    found.sort(key=lambda item: item["mtime"], reverse=True)
    return found


class Swarm:
    """Low-level file manager for one swarm directory."""

    def __init__(self, root: Path, sid: str):
        self.root = Path(root)
        self.sid = sid
        self.dir = self.brain(sid) / "swarm"
        self.logs_dir = self.dir / "logs"
        self.hooks_dir = self.dir / "hooks"
        self.workspaces_dir = self.dir / "workspaces"

    def brain(self, conv_id: str) -> Path:
        return self.root / "brain" / conv_id / ".system_generated"

    def inbox(self, conv_id: str) -> Path:
        return self.brain(conv_id) / "messages"

    def events_log(self, name: str) -> Path:
        return self.logs_dir / f"{name}.events.jsonl"

    def raw_log(self, name: str) -> Path:
        return self.logs_dir / f"{name}.raw.log"

    def exists(self) -> bool:
        return (self.dir / "members.json").is_file()

    @contextmanager
    def lock(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        with (self.dir / ".crew.lock").open("a", encoding="utf-8") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    def create(self, model: str = "coordinator", title: str = "", repo: str = "") -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(exist_ok=True)
        self.hooks_dir.mkdir(exist_ok=True)
        meta = {
            "version": 1,
            "backend": "local",
            "swarm_id": self.sid,
            "created_at": utc(),
        }
        if repo:
            meta["repo"] = repo
        write_atomic(self.dir / "swarm.json", gojson(meta))
        (self.dir / "board.jsonl").touch()
        self.save_members(title, {
            "coordinator": member_record(
                conversation_id=self.sid,
                role="coordinator",
                desired_state="RUNNING",
                desired_model=model,
                applied_model=model,
                workspace_mode="inherit",
                phase="RUNNING",
                wake_mode="working",
                wait_since=0,
                last_read_seq=0,
                last_nudged_seq=0,
                last_park_blocked_seq=0,
                killed=False,
                model=model,
            )
        })
        self.save_runtime({
            "repo": repo,
            "members": {
                "coordinator": {
                    "agent": "coordinator",
                    "host": "local",
                    "depth": 0,
                    "parent": None,
                    "in_run": True,
                }
            },
        })
        set_current_swarm(self.root, self.sid)

    def load_meta(self) -> dict[str, Any]:
        return read_json(self.dir / "swarm.json", {})

    def load_members(self) -> tuple[str, dict[str, dict[str, Any]]]:
        doc = read_json(self.dir / "members.json", {})
        return doc.get("title", ""), doc.get("members", {})

    def save_members(self, title: str, members: dict[str, dict[str, Any]]) -> None:
        ordered = {name: member_record(**members[name]) for name in sorted(members)}
        write_atomic(self.dir / "members.json", gojson({"title": title, "members": ordered}, indent=2))

    def load_runtime(self) -> dict[str, Any]:
        rt = read_json(self.dir / "crew-runtime.json", {})
        rt.setdefault("members", {})
        return rt

    def save_runtime(self, runtime: dict[str, Any]) -> None:
        write_atomic(self.dir / "crew-runtime.json", json.dumps(runtime, ensure_ascii=False, indent=2))

    def load_plan(self) -> dict[str, Any]:
        return read_json(self.dir / "plan.json", {})

    def save_plan(self, plan: dict[str, Any]) -> None:
        write_atomic(self.dir / "plan.json", gojson(plan, indent=2))

    def load_tasks(self) -> list[dict[str, Any]]:
        data = read_json(self.dir / "tasks.json", [])
        return data if isinstance(data, list) else []

    def save_tasks(self, tasks: list[dict[str, Any]]) -> None:
        write_atomic(self.dir / "tasks.json", json.dumps(tasks, ensure_ascii=False, indent=2))

    def rows(self) -> list[dict[str, Any]]:
        bfile = self.dir / "board.jsonl"
        if not bfile.is_file():
            return []
        result: list[dict[str, Any]] = []
        for line in bfile.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict) and isinstance(row.get("seq"), int):
                result.append(row)
        return result

    def head(self) -> int:
        rows = self.rows()
        return rows[-1]["seq"] if rows else 0

    def append(
        self,
        agent: str,
        text: str,
        *,
        kind: str | None = None,
        channel: str | None = None,
        control: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        row: dict[str, Any] = {
            "seq": self.head() + 1,
            "agent": agent,
            "text": text,
            "time": local_time(),
        }
        if kind:
            row["kind"] = kind
        if channel and channel != "main":
            row["channel"] = channel
        if control:
            row["control"] = control
        row["request_id"] = str(uuid.uuid4())
        ordered = {k: row[k] for k in ROW_KEYS if k in row}
        with (self.dir / "board.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(gojson(ordered) + "\n")
        return ordered

    def send_inbox(
        self,
        conv_id: str,
        content: str,
        *,
        sender: str = "system",
        title: str | None = None,
    ) -> str:
        folder = self.inbox(conv_id)
        folder.mkdir(parents=True, exist_ok=True)
        ident = str(uuid.uuid4())
        fields: dict[str, Any] = {
            "id": ident,
            "recipient": conv_id,
            "sender": sender,
            "priority": "MESSAGE_PRIORITY_HIGH",
            "timestamp": utc(nanos=True),
        }
        if title:
            fields["renderDetails"] = {"messageTitle": title}
        else:
            fields["hideFromUser"] = True
        fields["content"] = content
        if sender == "system":
            fields["deliveryStrategy"] = "MESSAGE_DELIVERY_STRATEGY_NEXT_INVOCATION"
        write_atomic(folder / f"{ident}.json", gojson(fields))
        return ident

    def pending_inbox(self, conv_id: str) -> list[dict[str, Any]]:
        folder = self.inbox(conv_id)
        if not folder.is_dir():
            return []
        done = read_json(folder / "read.json", {})
        found = [
            read_json(p, {})
            for p in folder.glob("*.json")
            if p.name != "read.json"
        ]
        return sorted(
            (m for m in found if m.get("id") and m["id"] not in done),
            key=lambda m: m.get("timestamp", ""),
        )

    def mark_inbox_read(self, conv_id: str, ids: list[str]) -> None:
        if not ids:
            return
        folder = self.inbox(conv_id)
        done = read_json(folder / "read.json", {})
        for ident in ids:
            done[ident] = True
        write_atomic(folder / "read.json", gojson(done))

    def append_event(self, name: str, event: dict[str, Any]) -> None:
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        payload = {"ts": utc(), **event}
        with self.events_log(name).open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False) + "\n")

    def read_events(self, name: str, limit: int = 200) -> list[dict[str, Any]]:
        path = self.events_log(name)
        if not path.is_file():
            return []
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        out: list[dict[str, Any]] = []
        for line in lines[-limit:]:
            if not line.strip():
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return out
