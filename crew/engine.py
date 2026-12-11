"""Core crew swarm engine: init, add, post (with auto-wake), read, wait, status, model, kill, channel, check-stall."""
from __future__ import annotations

import os
import re
import subprocess
import uuid
from pathlib import Path
from typing import Any

from . import channels, drivers, quota, workspace
from .state import (
    CrewError,
    Swarm,
    is_pid_alive,
    member_record,
    now,
    set_current_swarm,
    utc,
    validate_member_name,
)

MAX_LIVE_WORKERS = int(os.environ.get("CREW_MAX_LIVE", "12"))
MAX_NESTING_DEPTH = int(os.environ.get("CREW_MAX_DEPTH", "2"))
DEFAULT_READ_BUDGET = int(os.environ.get("CREW_READ_BUDGET", "180000"))
DEFAULT_STUCK_SEC = int(os.environ.get("CREW_STUCK_SEC", "1800"))


def _default_stuck_sec(root: Path | None = None) -> int:
    if os.environ.get("CREW_STUCK_SEC"):
        return int(os.environ["CREW_STUCK_SEC"])
    pol = quota.load_policy(root)
    if pol.get("stuck_sec"):
        try:
            return max(60, int(pol["stuck_sec"]))
        except (TypeError, ValueError):
            pass
    return DEFAULT_STUCK_SEC


def _require_swarm(root: Path, sid: str) -> Swarm:
    sw = Swarm(root, sid)
    if not sw.exists():
        raise CrewError(f"swarm {sid!r} does not exist; run `crew init \"<title>\"` first")
    return sw


def _derive_status(name: str, member: dict[str, Any], info: dict[str, Any], *, stuck_sec: int = DEFAULT_STUCK_SEC) -> str:
    if member.get("killed"):
        return "killed"
    if member.get("archived"):
        return "archived"
    if name == "coordinator":
        return "waiting" if member.get("wake_mode") in ("mentions", "anything") else "working"
    runner_alive = is_pid_alive(info.get("runner_pid"))
    if runner_alive:
        eff_stuck = int(info.get("stuck_sec") or stuck_sec)
        last_ev = info.get("last_event_at")
        if eff_stuck > 0 and last_ev and now() - float(last_ev) > eff_stuck:
            return "stuck"
        return "working"
    if info.get("quota_out_at") is not None:
        return "quota"
    if info.get("last_error"):
        return "error"
    return "waiting"


def _check_owner(caller: str, target: str, info: dict[str, Any], action: str) -> None:
    if caller in ("coordinator", "human"):
        return
    if action == "model" and target == caller:
        return
    if target == "coordinator":
        raise CrewError(f"cannot {action} @coordinator")
    parent = info.get("parent", "coordinator")
    if parent != caller:
        raise CrewError(f"only @coordinator or @{parent} (who added @{target}) may {action} @{target}")


def _resolve_orca_session(orca_bin: str, target: str) -> str:
    """Resolve `bot:<Name>`, bare UUID, or `orca_session_id:<id>` into `orca_session_id:<id>`."""
    t = target.strip()
    if t.startswith("orca_session_id:"):
        return t
    if t.lower().startswith("bot:"):
        bot_name = t.split(":", 1)[1].strip()
        res = subprocess.run(
            [orca_bin, "bot", "chats", "--bot", bot_name, "--json"],
            capture_output=True, text=True, timeout=10,
        )
        if res.returncode == 0:
            import json as _json
            data = _json.loads(res.stdout)
            chats = (data.get("result") or {}).get("chats") or []
            home = next((c for c in chats if c.get("home") and not c.get("closed")), None)
            chosen = home or next((c for c in chats if not c.get("closed")), None)
            if chosen and chosen.get("id"):
                return f"orca_session_id:{chosen['id']}"
        raise CrewError(f"could not resolve active Home chat for {t}")
    return f"orca_session_id:{t}"


def notify_orca_coordinator(target: str | None, sid: str, subject: str, body: str) -> dict[str, Any] | None:
    """Wake an Orca chat/bot coordinator from any background worker via `orca agent send`."""
    if not target or not target.strip():
        return None
    orca_bin = os.environ.get("CREW_ORCA") or os.environ.get("ORCA_CLI_COMMAND") or "orca"
    try:
        session_ref = _resolve_orca_session(orca_bin, target)
        msg = f"{subject[:140]}\n\n{body[:1200]}"
        argv = [orca_bin, "agent", "send", session_ref, msg, "--json"]
        res = subprocess.run(argv, capture_output=True, text=True, timeout=15)
        return {"ok": res.returncode == 0, "rc": res.returncode, "target": session_ref}
    except Exception as exc:
        return {"ok": False, "error": str(exc), "target": target.strip()}


def init_swarm(
    root: Path,
    title: str = "",
    *,
    repo: str | None = None,
    remote_repo: str | None = None,
    model: str = "coordinator",
    swarm_id: str | None = None,
    notify_orca: str | None = None,
) -> dict[str, Any]:
    sid = swarm_id or str(uuid.uuid4())
    sw = Swarm(root, sid)
    resolved_repo = str(Path(repo or os.getcwd()).resolve())
    with sw.lock():
        if sw.exists():
            raise CrewError(f"swarm {sid!r} already exists")
        sw.create(model=model, title=title, repo=resolved_repo)
        if notify_orca or remote_repo:
            rt = sw.load_runtime()
            if notify_orca:
                rt["notify_orca"] = notify_orca.strip()
            if remote_repo:
                rt["remote_repo"] = remote_repo.strip()
            sw.save_runtime(rt)
    res: dict[str, Any] = {"status": "created", "swarm_id": sid, "title": title, "repo": resolved_repo, "dir": str(sw.dir)}
    if notify_orca:
        res["notify_orca"] = notify_orca.strip()
    if remote_repo:
        res["remote_repo"] = remote_repo.strip()
    return res


def set_notify_orca(root: Path, sid: str, caller: str, target: str) -> dict[str, Any]:
    if caller not in ("coordinator", "human"):
        raise CrewError("only coordinator or human may configure notify_orca")
    sw = _require_swarm(root, sid)
    with sw.lock():
        rt = sw.load_runtime()
        cleaned = target.strip()
        if cleaned:
            rt["notify_orca"] = cleaned
        else:
            rt.pop("notify_orca", None)
        sw.save_runtime(rt)
    return {"status": "updated", "swarm_id": sid, "notify_orca": cleaned or None}


def set_title(root: Path, sid: str, caller: str, title: str) -> dict[str, Any]:
    if caller not in ("coordinator", "human"):
        raise CrewError("only coordinator or human may set swarm title")
    if not title.strip():
        raise CrewError("title is required")
    sw = _require_swarm(root, sid)
    with sw.lock():
        _, members = sw.load_members()
        sw.save_members(title.strip(), members)
    return {"status": "titled", "swarm_id": sid, "title": title.strip()}


def _build_soft_fork_context(sw: Swarm, src_name: str, src_info: dict[str, Any]) -> str:
    rows = [r for r in sw.rows() if not r.get("control")][-12:]
    src_posts = [r for r in rows if r.get("agent") == src_name][-4:]
    parts = [
        f"[Context handed off / soft-forked from @{src_name} ({src_info.get('agent', '?')}/{src_info.get('model', '?')})]"
    ]
    if src_info.get("last_text"):
        parts.append(f"Latest summary from @{src_name}:\n{src_info['last_text'][:1000]}")
    if src_posts:
        lines = [f"- #{r['seq']}: {r['text'][:300]}" for r in src_posts]
        parts.append("Recent board posts by @" + src_name + ":\n" + "\n".join(lines))
    parts.append("Do not repeat completed work; follow your new assignment below.")
    return "\n\n".join(parts)


def add_worker(
    root: Path,
    sid: str,
    caller: str,
    *,
    name: str,
    brief: str,
    agent: str = "claude",
    model: str | None = None,
    effort: str | None = None,
    host: str = "local",
    workspace_mode: str = "inherit",
    channels_list: list[str] | None = None,
    fork_from: str | None = None,
    count: int | None = None,
    tasks: list[str] | None = None,
    no_launch: bool = False,
    parked: bool = False,
    remote_cwd: str | None = None,
    stuck_sec: int | None = None,
) -> dict[str, Any]:
    if agent not in drivers.SUPPORTED_AGENTS:
        raise CrewError(f"unknown agent {agent!r}; supported: {', '.join(drivers.SUPPORTED_AGENTS)}")
    if not brief or not brief.strip():
        raise CrewError("brief is required")
    validate_member_name(name)
    quota.check_safety(agent, model, host=host, root=root)

    if tasks is not None and count is not None and count != len(tasks):
        raise CrewError(f"n ({count}) must match len(tasks) ({len(tasks)}), or omit n")
    n = len(tasks) if tasks is not None else count
    if n is not None and n < 1:
        raise CrewError(f"n must be at least 1, got {n}")
    names = [name] if n is None else [f"{name}-{k}" for k in range(1, n + 1)]
    for item_name in names:
        validate_member_name(item_name)

    sw = _require_swarm(root, sid)
    to_launch: list[str] = []

    with sw.lock():
        title, members = sw.load_members()
        rt = sw.load_runtime()
        m_rt = rt.setdefault("members", {})

        if caller != "human" and caller not in members:
            raise CrewError(f"caller {caller!r} is not a member of this swarm")
        if caller in members and members[caller].get("killed"):
            raise CrewError(f"@{caller} was killed and cannot add workers")

        caller_depth = int(m_rt.get(caller, {}).get("depth", 0)) if caller != "human" else 0
        if caller_depth + 1 > MAX_NESTING_DEPTH:
            raise CrewError(f"nesting depth limit ({MAX_NESTING_DEPTH}) reached; ask @coordinator to add workers")

        live = sum(
            1 for mn, mm in members.items()
            if mn != "coordinator" and not mm.get("killed") and not mm.get("archived")
        )
        if live + len(names) > MAX_LIVE_WORKERS:
            raise CrewError(
                f"cannot add {len(names)} worker(s): swarm already has {live} active worker(s) (limit {MAX_LIVE_WORKERS}); "
                "archive finished workers (`crew archive <name>` or `crew archive --idle`) or kill them first"
            )

        for mn in names:
            if mn in members:
                if members[mn].get("killed"):
                    raise CrewError(f"{mn!r} was killed and cannot be revived; pick a new worker name")
                if members[mn].get("archived"):
                    raise CrewError(
                        f"{mn!r} is archived; pick a new wave name (e.g. {mn}-2) or run `crew unarchive {mn}`"
                    )
                raise CrewError(f"swarm already has a member named {mn!r}")

        # Validate channels if specified
        reg = channels.registry(sw.rows())
        active_chs = {c["name"] for c in reg if not c["archived"]}
        for ch in channels_list or []:
            if ch not in active_chs:
                raise CrewError(f"unknown or archived channel {ch!r}; create it first with `crew channel create {ch}`")
        home_ch = channels_list[0] if channels_list else None

        # Validate fork source
        fork_src_info: dict[str, Any] | None = None
        native_fork_sid: str | None = None
        soft_fork_prefix = ""
        if fork_from:
            if fork_from not in members:
                raise CrewError(f"cannot fork {fork_from!r}: no member with that name")
            fork_src_info = m_rt.get(fork_from, {})
            src_agent = fork_src_info.get("agent")
            src_sid = fork_src_info.get("session_id")
            if host == "local" and src_agent == agent and agent in ("claude", "codex", "pi") and src_sid:
                native_fork_sid = src_sid
            else:
                soft_fork_prefix = _build_soft_fork_context(sw, fork_from, fork_src_info) + "\n\n"

        repo_path = rt.get("repo") or os.getcwd()
        policy = quota.load_policy(root)
        host_cfg = (policy.get("hosts") or {}).get(host, {}) if isinstance(policy.get("hosts"), dict) else {}
        remote_wt_root = host_cfg.get("worktree_root") or os.environ.get("CREW_REMOTE_WORKTREE_ROOT") or None
        eff_remote_repo = (remote_cwd or rt.get("remote_repo") or "").strip()
        ws_map: dict[str, dict[str, Any]] = {}
        for mn in names:
            if host == "local":
                ws_map[mn] = workspace.create_workspace(sw.workspaces_dir, sid, mn, workspace_mode, repo_path)
            else:
                ws_map[mn] = workspace.create_remote_workspace(
                    host, sid, mn, workspace_mode, eff_remote_repo, worktree_root=remote_wt_root,
                )

        # Post public brief on board
        board_text = f"@{name} {brief}"
        if tasks:
            board_text += "\n\nAssigned slices:\n" + "\n".join(f"- @{mn}: {t}" for mn, t in zip(names, tasks))
        row = sw.append(caller, board_text, kind="brief", channel=home_ch)
        if caller in members:
            members[caller]["last_read_seq"] = max(members[caller].get("last_read_seq", 0), row["seq"])

        added_entries: list[dict[str, Any]] = []
        for idx, mn in enumerate(names):
            conv_id = str(uuid.uuid4())
            ws_info = ws_map[mn]
            eff_model = model or agent
            fields: dict[str, Any] = {
                "conversation_id": conv_id,
                "role": "worker",
                "desired_state": "RUNNING",
                "desired_model": eff_model,
                "applied_model": eff_model,
                "workspace_mode": workspace_mode,
                "phase": "RUNNING",
                "wake_mode": "mentions" if (no_launch or parked) else "working",
                "wait_since": row["seq"] if parked else 0,
                "last_read_seq": row["seq"],
                "last_nudged_seq": row["seq"],
                "last_park_blocked_seq": 0,
                "killed": False,
                "model": eff_model,
            }
            if ws_info.get("path"):
                fields["workspace"] = ws_info["path"]
            if channels_list:
                fields["channels"] = list(channels_list)
            members[mn] = member_record(**fields)

            slice_brief = f"Assigned slice: {tasks[idx]}\n\n{brief}" if tasks else brief
            full_brief = soft_fork_prefix + slice_brief
            copy_info = [idx + 1, len(names), name] if n is not None else None

            m_rt[mn] = {
                "agent": agent,
                "model": model,
                "effort": effort,
                "host": host,
                "parent": caller,
                "depth": caller_depth + 1,
                "workdir": ws_info.get("path") or (eff_remote_repo if host != "local" else repo_path),
                "remote_cwd": ws_info.get("path") or eff_remote_repo if host != "local" else "",
                "workspace_info": ws_info,
                "stuck_sec": stuck_sec,
                "brief": full_brief,
                "brief_seq": row["seq"],
                "copy_info": copy_info,
                "fork_from": fork_from,
                "fork_session_id": native_fork_sid,
                "fork_kind": ("native" if native_fork_sid else ("soft" if fork_from else None)),
                "has_started": False,
                "in_run": False,
                "turns": 0,
                "steps": 0,
                "duration_sec": 0.0,
                "tokens": {"input": 0, "cached": 0, "output": 0, "thinking": 0, "cost_usd": 0.0},
                "created_at": utc(),
            }
            sw.send_inbox(conv_id, f"[swarm] new board message #{row['seq']}")
            sw.send_inbox(
                conv_id,
                f"You have just started. Your assignment (recorded on the board as #{row['seq']} for @{mn}):\n\n{full_brief}",
                sender=members[caller]["conversation_id"] if caller in members else "human",
                title=f"Message from @{caller}",
            )
            added_entries.append({
                "name": mn,
                "agent": agent,
                "model": eff_model,
                "host": host,
                "workspace_mode": workspace_mode,
                "workspace": ws_info.get("path"),
                "branch": ws_info.get("branch"),
                "fork_kind": m_rt[mn]["fork_kind"],
                "conversation_id": conv_id,
            })
            if not no_launch and not parked:
                to_launch.append(mn)

        sw.save_members(title, members)
        sw.save_runtime(rt)

    # Spawn detached background runners outside lock
    for mn in to_launch:
        pid = drivers.spawn_worker_runner(root, sid, mn, wake_reason="initial brief")
        with sw.lock():
            rt = sw.load_runtime()
            rt.setdefault("members", {}).setdefault(mn, {})["runner_pid"] = pid
            sw.save_runtime(rt)
        for entry in added_entries:
            if entry["name"] == mn:
                entry["runner_pid"] = pid

    set_current_swarm(root, sid)
    if len(added_entries) == 1:
        return {"status": "added", "seq": row["seq"], **added_entries[0]}
    return {"status": "added", "seq": row["seq"], "group": name, "workers": added_entries}


def post_message(
    root: Path,
    sid: str,
    caller: str,
    text: str,
    *,
    channel: str | None = None,
    no_wake: bool = False,
) -> dict[str, Any]:
    if not text or not text.strip():
        raise CrewError("message text is required")
    sw = _require_swarm(root, sid)
    to_wake: list[str] = []

    with sw.lock():
        title, members = sw.load_members()
        rt = sw.load_runtime()
        m_rt = rt.setdefault("members", {})
        if caller != "human" and caller not in members:
            raise CrewError(f"caller {caller!r} is not a member of this swarm")
        if caller in members and (members[caller].get("killed") or members[caller].get("archived")):
            st_lbl = "killed" if members[caller].get("killed") else "archived"
            raise CrewError(f"@{caller} is {st_lbl} and cannot post")

        rows = sw.rows()
        reg = channels.registry(rows)
        chosen_ch = channel
        if not chosen_ch and caller in members:
            cset = channels.stored_channels(caller, members[caller].get("channels"), rows) or []
            chosen_ch = next((c for c in cset if c != "*"), "main")
        chosen_ch = chosen_ch or "main"

        live_chs = {c["name"] for c in reg if not c["archived"]}
        if chosen_ch != "main" and chosen_ch not in live_chs:
            raise CrewError(f"cannot post to unknown or archived channel #{chosen_ch}")

        warnings = channels.post_warnings(text, members, reg)
        row = sw.append(caller, text, channel=chosen_ch)
        if caller in members:
            members[caller]["last_read_seq"] = max(members[caller].get("last_read_seq", 0), row["seq"])

        # Ring doorbell for matching non-killed members (including coordinator inbox notification)
        updated_rows = rows + [row]
        rung: list[str] = []
        for mn, mm in members.items():
            if mn == caller or mm.get("killed") or mm.get("archived"):
                continue
            info = m_rt.setdefault(mn, {})
            mode = mm.get("wake_mode", "mentions")
            if mn == "coordinator":
                cset = channels.stored_channels(mn, mm.get("channels"), updated_rows)
                should_notify = (
                    channels.sees(mn, mm.get("role", "coordinator"), cset, row, reg)
                    if mode == "anything"
                    else channels.calls_on(text, mn, mm.get("role", "coordinator"), cset, reg)
                )
                if should_notify:
                    sw.send_inbox(mm["conversation_id"], f"[swarm] new board message #{row['seq']}")
                    mm["last_nudged_seq"] = row["seq"]
                    rung.append(mn)
                continue
            if mode == "working":
                # Still deliver inbox notification if mentioned; hook will pick it up mid-turn
                cset = channels.stored_channels(mn, mm.get("channels"), updated_rows)
                if channels.calls_on(text, mn, mm.get("role", "worker"), cset, reg):
                    sw.send_inbox(mm["conversation_id"], f"[swarm] new board message #{row['seq']}")
                    mm["last_nudged_seq"] = row["seq"]
                    rung.append(mn)
                    # If runner actually died unexpectedly, re-launch it
                    if not no_wake and not is_pid_alive(info.get("runner_pid")):
                        to_wake.append(mn)
                continue

            # Parked worker (mentions or anything)
            cset = channels.stored_channels(mn, mm.get("channels"), updated_rows)
            should_wake = (
                channels.sees(mn, mm.get("role", "worker"), cset, row, reg)
                if mode == "anything"
                else channels.calls_on(text, mn, mm.get("role", "worker"), cset, reg)
            )
            if not should_wake:
                continue
            out_at = info.get("quota_out_at")
            if out_at is not None and row["seq"] <= out_at:
                continue
            info.pop("quota_out_at", None)
            sw.send_inbox(mm["conversation_id"], f"[swarm] new board message #{row['seq']}")
            mm["wake_mode"] = "working"
            mm["last_nudged_seq"] = row["seq"]
            info["in_run"] = False
            rung.append(mn)
            if not no_wake and not is_pid_alive(info.get("runner_pid")):
                to_wake.append(mn)

        notify_target = rt.get("notify_orca") if "coordinator" in rung and not no_wake else None
        coord_read = int(members.get("coordinator", {}).get("last_read_seq", 0))
        sw.save_members(title, members)
        sw.save_runtime(rt)

    for mn in to_wake:
        pid = drivers.spawn_worker_runner(root, sid, mn, wake_reason=f"board #{row['seq']} from @{caller}")
        with sw.lock():
            rt = sw.load_runtime()
            rt.setdefault("members", {}).setdefault(mn, {})["runner_pid"] = pid
            sw.save_runtime(rt)

    orca_ping = None
    if notify_target:
        preview = " ".join(text.strip().splitlines())[:220]
        subj = f"[crew] #{row['seq']} from @{caller}" + (f" ({title})" if title else "")
        body = (
            f"Board #{row['seq']} in swarm {sid} calls on @coordinator (you read up to #{coord_read}).\n"
            f"From @{caller}: {preview}\n\n"
            f"Read updates: crew --swarm {sid} read --since {coord_read}\n"
            f"Check status: crew --swarm {sid} status"
        )
        orca_ping = notify_orca_coordinator(notify_target, sid, subj, body)

    res: dict[str, Any] = {"status": "posted", "seq": row["seq"], "channel": chosen_ch, "woke": to_wake, "notified": rung}
    if orca_ping:
        res["orca_notify"] = orca_ping
    if warnings:
        res["warnings"] = warnings
    return res


def read_board(
    root: Path,
    sid: str,
    caller: str,
    *,
    since: int | None = None,
    limit: int = 20,
    seqs: list[int] | None = None,
    channel: str | None = None,
    advance_cursor: bool = True,
) -> dict[str, Any]:
    """Read board messages locklessly; persist last_read_seq only when writable and needed."""
    sw = _require_swarm(root, sid)
    title, members = sw.load_members()
    rows = sw.rows()
    head = rows[-1]["seq"] if rows else 0
    reg = channels.registry(rows)
    if channel and channel not in ("*", "main") and channel not in {c["name"] for c in reg}:
        raise CrewError(f"unknown channel #{channel}")

    non_ctrl = [r for r in rows if not r.get("control")]
    if channel == "*":
        visible = non_ctrl
    elif channel:
        visible = [r for r in non_ctrl if (r.get("channel") or "main") == channel]
    elif caller in members:
        cset = channels.stored_channels(caller, members[caller].get("channels"), rows)
        visible = [r for r in non_ctrl if channels.sees(caller, members[caller].get("role", "worker"), cset, r, reg)]
    else:
        visible = non_ctrl

    if seqs:
        wanted = {int(s) for s in seqs}
        page = [r for r in visible if r["seq"] in wanted]
    elif since is not None:
        page = [r for r in visible if r["seq"] > since][:limit]
    else:
        page = visible[-limit:]

    # Respect byte budget
    newest = not seqs and since is None
    fit = list(page)
    while fit and sum(len(r.get("text", "").encode("utf-8")) + 120 for r in fit) > DEFAULT_READ_BUDGET:
        fit = fit[1:] if newest else fit[:-1]

    cursor_persisted = True
    if advance_cursor and fit and caller in members:
        max_seq = max(r["seq"] for r in fit)
        if max_seq > int(members[caller].get("last_read_seq", 0)):
            try:
                with sw.lock():
                    t2, m2 = sw.load_members()
                    if caller in m2:
                        m2[caller]["last_read_seq"] = max(int(m2[caller].get("last_read_seq", 0)), max_seq)
                        sw.save_members(t2, m2)
            except OSError:
                cursor_persisted = False

    res: dict[str, Any] = {"messages": fit, "head": head}
    if not cursor_persisted:
        res["cursor_persisted"] = False
    if head == 0:
        res["note"] = "[board] nothing has been posted yet. Wait for messages rather than looping."
    elif len(fit) < len(page):
        res["note"] = f"Showing {len(fit)} of {len(page)} messages due to size budget; continue with --since {fit[-1]['seq'] if fit else (since or 0)}."
    elif fit and fit[-1]["seq"] < head and not seqs:
        res["note"] = f"More posts exist up to #{head}; read on with --since {fit[-1]['seq']}."
    return res


def wait_board(
    root: Path,
    sid: str,
    caller: str,
    *,
    since: int | None = None,
    mentions_only: bool = True,
) -> dict[str, Any]:
    sw = _require_swarm(root, sid)
    with sw.lock():
        title, members = sw.load_members()
        rt = sw.load_runtime()
        m_rt = rt.setdefault("members", {})
        if caller not in members:
            raise CrewError(f"caller {caller!r} is not a member of this swarm")
        member = members[caller]
        info = m_rt.setdefault(caller, {})
        rows = sw.rows()
        reg = channels.registry(rows)
        mode = "mentions" if mentions_only else "anything"
        cursor = member.get("last_read_seq", 0) if since is None else int(since)
        by_seq = {r["seq"]: r for r in rows}
        cset = channels.stored_channels(caller, member.get("channels"), rows)
        while cursor + 1 in by_seq:
            nxt = by_seq[cursor + 1]
            if nxt.get("control") or nxt.get("agent") == caller:
                cursor += 1
                continue
            wakes = (
                channels.sees(caller, member.get("role", "worker"), cset, nxt, reg)
                if mode == "anything"
                else channels.calls_on(nxt.get("text", ""), caller, member.get("role", "worker"), cset, reg)
            )
            if wakes:
                break
            cursor += 1
        info["wait"] = {"n": cursor, "mode": mode}
        member["wake_mode"] = mode
        member["wait_since"] = cursor
        member["last_nudged_seq"] = cursor
        member["last_read_seq"] = max(member.get("last_read_seq", 0), cursor)
        sw.save_members(title, members)
        sw.save_runtime(rt)
    what = "a message that calls on you by name, or on @all" if mentions_only else "any message"
    return {"status": "waiting", "mode": mode, "since": cursor, "message": f"Waiting for {what} posted after #{cursor}."}


def switch_model(
    root: Path,
    sid: str,
    caller: str,
    target: str,
    new_model: str,
    *,
    new_agent: str | None = None,
    new_effort: str | None = None,
    no_wake: bool = False,
) -> dict[str, Any]:
    sw = _require_swarm(root, sid)
    with sw.lock():
        title, members = sw.load_members()
        rt = sw.load_runtime()
        m_rt = rt.setdefault("members", {})
        if target not in members:
            raise CrewError(f"no member named {target!r}")
        member = members[target]
        info = m_rt.setdefault(target, {})
        _check_owner(caller, target, info, "model")
        if member.get("killed") or member.get("archived"):
            raise CrewError(f"{target!r} is {'killed' if member.get('killed') else 'archived'} and cannot switch models")
        if target != "coordinator" and is_pid_alive(info.get("runner_pid")):
            raise CrewError(f"worker {target!r} is mid-turn; switch its model once status shows waiting/error/quota")

        agent = new_agent or info.get("agent", "claude")
        if agent not in drivers.SUPPORTED_AGENTS:
            raise CrewError(f"unknown agent {agent!r}")
        quota.check_safety(agent, new_model, host=info.get("host", "local"), root=root)

        agent_changed = agent != info.get("agent")
        info["agent"] = agent
        info["model"] = new_model
        if new_effort is not None:
            info["effort"] = new_effort
        if agent_changed:
            # Switching across CLI families cannot reuse the old native session_id
            info["session_id"] = None
            info["has_started"] = False
            info["brief"] = _build_soft_fork_context(sw, target, info) + "\n\n" + info.get("brief", "")
        info.pop("quota_out_at", None)
        info["last_error"] = None
        member.update(desired_model=new_model, applied_model=new_model, model=new_model)

        notice = (
            f"@{caller} switched you to {agent}/{new_model}. "
            "Continue your assignment from where you left off, or run `crew wait` if finished."
        )
        sw.send_inbox(member["conversation_id"], notice)
        sw.save_members(title, members)
        sw.save_runtime(rt)

    pid = None
    if target != "coordinator" and not no_wake:
        pid = drivers.spawn_worker_runner(root, sid, target, wake_reason=f"model switched to {agent}/{new_model}")
        with sw.lock():
            rt = sw.load_runtime()
            rt.setdefault("members", {}).setdefault(target, {})["runner_pid"] = pid
            sw.save_runtime(rt)
    return {"status": "switched", "name": target, "agent": agent, "model": new_model, "runner_pid": pid}


def kill_worker(
    root: Path,
    sid: str,
    caller: str,
    target: str,
    *,
    keep_branch: bool = False,
    kill_all: bool = False,
) -> dict[str, Any]:
    sw = _require_swarm(root, sid)
    with sw.lock():
        title, members = sw.load_members()
        rt = sw.load_runtime()
        m_rt = rt.setdefault("members", {})
        if kill_all:
            if caller not in ("coordinator", "human"):
                raise CrewError("only coordinator or human may kill all workers")
            group = [n for n, m in members.items() if n != "coordinator" and not m.get("killed")]
        else:
            group = [n for n in members if n == target or re.fullmatch(re.escape(target) + r"-\d+", n)]
            if not group:
                raise CrewError(f"no member named {target!r}")
        for mn in group:
            _check_owner(caller, mn, m_rt.get(mn, {}), "kill")
        for mn in group:
            info = m_rt.setdefault(mn, {})
            drivers.terminate_worker_process(info)
            workspace.remove_workspace(info.get("workspace_info"), keep_branch=keep_branch)
            members[mn].update(desired_state="KILLED", phase="KILLED", wake_mode="working", killed=True)
            info.update(in_run=False, runner_pid=None, child_pid=None, wait=None)
            sw.append_event(mn, {"type": "killed", "by": caller, "keep_branch": keep_branch})
        sw.save_members(title, members)
        sw.save_runtime(rt)
    return {"status": "killed", "targets": group, "keep_branch": keep_branch}


def archive_worker(
    root: Path,
    sid: str,
    caller: str,
    target: str = "",
    *,
    archive_idle: bool = False,
    keep_worktree: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Archive finished worker(s): free active slot, preserve git branch & commits, remove clean worktree."""
    sw = _require_swarm(root, sid)
    kept_dirty: list[str] = []
    with sw.lock():
        title, members = sw.load_members()
        rt = sw.load_runtime()
        m_rt = rt.setdefault("members", {})
        if archive_idle:
            if caller not in ("coordinator", "human"):
                raise CrewError("only coordinator or human may archive all idle workers")
            group = [
                n for n, m in members.items()
                if n != "coordinator"
                and not m.get("killed")
                and not m.get("archived")
                and _derive_status(n, m, m_rt.get(n, {}), stuck_sec=_default_stuck_sec(root)) == "waiting"
            ]
        else:
            group = [
                n for n in members
                if (n == target or re.fullmatch(re.escape(target) + r"-\d+", n))
                and not members[n].get("killed")
            ]
            if not group:
                raise CrewError(f"no active member named {target!r}")
        for mn in group:
            _check_owner(caller, mn, m_rt.get(mn, {}), "archive")
        for mn in group:
            info = m_rt.setdefault(mn, {})
            drivers.terminate_worker_process(info)
            rm = workspace.remove_workspace(
                info.get("workspace_info"),
                keep_branch=True,
                keep_worktree=keep_worktree,
                preserve_dirty=not force,
            )
            if rm.get("worktree_kept_dirty"):
                kept_dirty.append(mn)
            members[mn].update(
                desired_state="ARCHIVED",
                phase="ARCHIVED",
                wake_mode="archived",
                archived=True,
            )
            info.update(in_run=False, runner_pid=None, child_pid=None, wait=None, archived_at=utc())
            sw.append_event(mn, {"type": "archived", "by": caller, "keep_worktree": keep_worktree, "kept_dirty": mn in kept_dirty})
        sw.save_members(title, members)
        sw.save_runtime(rt)
    res: dict[str, Any] = {"status": "archived", "targets": group, "branches_preserved": True}
    if kept_dirty:
        res["worktree_kept_dirty"] = kept_dirty
    return res


def unarchive_worker(root: Path, sid: str, caller: str, target: str) -> dict[str, Any]:
    """Restore an archived worker back to parked waiting status if active capacity allows."""
    sw = _require_swarm(root, sid)
    with sw.lock():
        title, members = sw.load_members()
        rt = sw.load_runtime()
        m_rt = rt.setdefault("members", {})
        if target not in members:
            raise CrewError(f"no member named {target!r}")
        if members[target].get("killed"):
            raise CrewError(f"{target!r} was killed and cannot be unarchived")
        if not members[target].get("archived"):
            return {"status": "unchanged", "target": target}
        _check_owner(caller, target, m_rt.get(target, {}), "unarchive")
        live = sum(
            1 for mn, mm in members.items()
            if mn != "coordinator" and not mm.get("killed") and not mm.get("archived")
        )
        if live + 1 > MAX_LIVE_WORKERS:
            raise CrewError(f"cannot unarchive {target!r}: swarm already has {live}/{MAX_LIVE_WORKERS} active workers")
        members[target].update(
            desired_state="RUNNING",
            phase="RUNNING",
            wake_mode="mentions",
            archived=False,
        )
        sw.append_event(target, {"type": "unarchived", "by": caller})
        sw.save_members(title, members)
        sw.save_runtime(rt)
    return {"status": "unarchived", "target": target}


def task_op(
    root: Path,
    sid: str,
    caller: str,
    op: str,
    *,
    task_id: str | None = None,
    title: str = "",
    owner: str | None = None,
    deps: list[str] | None = None,
    ttl_sec: int = 1800,
    note: str = "",
) -> dict[str, Any]:
    """Optional atomic shared task table with expiring leases (invisible when unused)."""
    sw = _require_swarm(root, sid)
    ts = now()
    if op == "list":
        tasks = sw.load_tasks()
        out = []
        for t in tasks:
            item = dict(t)
            exp = float(t.get("lease_expires_at") or 0)
            if t.get("status") == "claimed" and exp and exp < ts:
                item["lease_expired"] = True
            out.append(item)
        return {"tasks": out}
    with sw.lock():
        tasks = sw.load_tasks()
        by_id = {t["id"]: t for t in tasks}

        if op == "add":
            if not title.strip():
                raise CrewError("task title is required")
            tid = task_id or f"t{len(tasks) + 1}"
            if tid in by_id:
                raise CrewError(f"task {tid!r} already exists")
            item = {
                "id": tid,
                "title": title.strip(),
                "status": "claimed" if owner else "open",
                "owner": owner,
                "deps": deps or [],
                "lease_expires_at": (ts + ttl_sec) if owner else None,
                "created_by": caller,
                "created_at": utc(),
                "note": note,
            }
            tasks.append(item)
            sw.save_tasks(tasks)
            return {"status": "added", "task": item}

        if not task_id or task_id not in by_id:
            raise CrewError(f"unknown task id {task_id!r}")
        item = by_id[task_id]

        if op == "claim":
            unmet = [d for d in (item.get("deps") or []) if by_id.get(d, {}).get("status") != "done"]
            if unmet:
                raise CrewError(f"task {task_id!r} blocked by unfinished deps: {', '.join(unmet)}")
            if item["status"] in ("done", "failed"):
                raise CrewError(f"task {task_id!r} is already {item['status']}")
            exp = float(item.get("lease_expires_at") or 0)
            if item["status"] == "claimed" and item.get("owner") != caller and exp > ts:
                rem = int(exp - ts)
                raise CrewError(f"task {task_id!r} is leased by @{item['owner']} ({rem}s remaining)")
            item["status"] = "claimed"
            item["owner"] = caller
            item["lease_expires_at"] = ts + ttl_sec
            item["claimed_at"] = utc()
            sw.save_tasks(tasks)
            return {"status": "claimed", "task": item}

        if op in ("done", "fail", "reopen"):
            item["status"] = "done" if op == "done" else ("failed" if op == "fail" else "open")
            if op == "reopen":
                item["owner"] = None
                item["lease_expires_at"] = None
            else:
                item["finished_by"] = caller
                item["finished_at"] = utc()
            if note:
                item["note"] = note
            sw.save_tasks(tasks)
            return {"status": item["status"], "task": item}

        raise CrewError(f"unknown task op {op!r}; choose add, claim, done, fail, reopen, list")


def channel_op(
    root: Path,
    sid: str,
    caller: str,
    op: str,
    *,
    name: str | None = None,
    topic: str = "",
    member: str | None = None,
) -> dict[str, Any]:
    sw = _require_swarm(root, sid)
    if op == "list":
        _, members = sw.load_members()
        rows = sw.rows()
        reg = channels.registry(rows)
        out = [{"name": "main", "topic": "everyone", "created_by": "system", "archived": False, "members": len(members)}]
        for c in reg:
            cnt = sum(
                1 for mn in members
                if c["name"] in (channels.stored_channels(mn, members[mn].get("channels"), rows) or [])
            )
            out.append({**c, "members": cnt})
        return {"channels": out}
    with sw.lock():
        title, members = sw.load_members()
        rows = sw.rows()
        reg = channels.registry(rows)
        by_name = {c["name"]: c for c in reg}

        if not name:
            raise CrewError(f"channel name is required for {op}")

        if op == "create":
            channels.validate_channel_name(name)
            if name in by_name:
                raise CrewError(f"channel #{name} already exists")
            sw.append(caller, f"@{caller} created #{name}", channel=name, control={"op": "create", "channel": name, "topic": topic})
            return {"status": "created", "channel": name, "topic": topic}

        if name not in by_name:
            raise CrewError(f"unknown channel #{name}")

        if op == "archive":
            if by_name[name]["archived"]:
                return {"status": "unchanged", "channel": name}
            if caller not in ("coordinator", "human") and by_name[name]["created_by"] != caller:
                raise CrewError(f"only coordinator or creator may archive #{name}")
            sw.append(caller, f"@{caller} archived #{name}", channel=name, control={"op": "archive", "channel": name})
            return {"status": "archived", "channel": name}

        if op in ("subscribe", "unsubscribe"):
            who = member or caller
            if who not in members:
                raise CrewError(f"no member named {who!r}")
            before = channels.stored_channels(who, members[who].get("channels"), rows) or []
            if "*" in before:
                raise CrewError(f"@{who} already sees every channel")
            after = sorted(set(before) | {name}) if op == "subscribe" else sorted(set(before) - {name})
            if sorted(before) == after:
                return {"status": "unchanged", "channel": name, "member": who}
            sw.append(
                caller,
                f"@{caller} {op}d @{who} {'to' if op == 'subscribe' else 'from'} #{name}",
                channel=name,
                control={"op": op, "channel": name, "members": [who], "prev": {who: before}, "next": {who: after}},
            )
            members[who]["channels"] = after
            sw.save_members(title, members)
            return {"status": op + "d", "channel": name, "member": who, "channels": after}

        raise CrewError(f"unknown channel op {op!r}; choose create, list, subscribe, unsubscribe, archive")


def check_stall(root: Path, sid: str, *, idle_sec: int | None = None) -> dict[str, Any]:
    """On-demand lockless health & stall check (safe inside read-only sandboxes)."""
    sw = _require_swarm(root, sid)
    _, members = sw.load_members()
    rt = sw.load_runtime()
    m_rt = rt.get("members", {})
    rows = sw.rows()
    reg = channels.registry(rows)

    eff_idle = int(idle_sec) if idle_sec is not None else _default_stuck_sec(root)
    ts = now()
    issues: list[dict[str, Any]] = []
    states: dict[str, str] = {}
    for mn, mm in members.items():
        info = m_rt.get(mn, {})
        st = _derive_status(mn, mm, info, stuck_sec=eff_idle)
        states[mn] = st
        if st == "error":
            issues.append({"kind": "error", "member": mn, "detail": info.get("last_error", "unknown error")})
        elif st == "quota":
            issues.append({"kind": "quota", "member": mn, "detail": info.get("last_error", "quota exhausted")})
        elif st == "stuck":
            silent = int(ts - float(info.get("last_event_at") or ts))
            m_lim = int(info.get("stuck_sec") or eff_idle)
            act = f" (during {info['activity']})" if info.get("activity") else ""
            issues.append({"kind": "stuck", "member": mn, "detail": f"no events for {silent}s (>{m_lim}s){act}"})

    # Detect unanswered @mentions when every active worker is idle
    live_workers = [
        n for n, m in members.items()
        if n != "coordinator" and not m.get("killed") and not m.get("archived")
    ]
    all_idle = bool(live_workers) and all(states.get(n) != "working" for n in live_workers)
    if all_idle:
        non_ctrl = [r for r in rows if not r.get("control")]
        for mn in live_workers:
            mm = members[mn]
            cset = channels.stored_channels(mn, mm.get("channels"), rows)
            unread_calls = [
                r for r in non_ctrl
                if r["seq"] > mm.get("last_read_seq", 0)
                and r.get("agent") != mn
                and channels.calls_on(r.get("text", ""), mn, mm.get("role", "worker"), cset, reg)
            ]
            if unread_calls:
                issues.append({
                    "kind": "unanswered_mention",
                    "member": mn,
                    "seq": unread_calls[-1]["seq"],
                    "detail": f"@{mn} is {states[mn]} with unread mention #{unread_calls[-1]['seq']}",
                })

    return {
        "stalled": bool(issues),
        "all_workers_idle": all_idle,
        "issues": issues,
        "states": states,
    }


def get_status(root: Path, sid: str, *, include_diffs: bool = True, idle_sec: int | None = None) -> dict[str, Any]:
    """Lockless atomic status snapshot (safe inside read-only sandboxes)."""
    sw = _require_swarm(root, sid)
    meta = sw.load_meta()
    title, members = sw.load_members()
    rt = sw.load_runtime()
    m_rt = rt.get("members", {})
    rows = sw.rows()
    head = rows[-1]["seq"] if rows else 0
    reg = channels.registry(rows)
    eff_idle = int(idle_sec) if idle_sec is not None else _default_stuck_sec(root)

    post_counts: dict[str, int] = {}
    last_post: dict[str, dict[str, Any]] = {}
    for r in rows:
        if r.get("control"):
            continue
        ag = r.get("agent", "")
        post_counts[ag] = post_counts.get(ag, 0) + 1
        last_post[ag] = r

    member_list: list[dict[str, Any]] = []
    for mn in sorted(members, key=lambda k: (0 if k == "coordinator" else 1, k)):
        mm = members[mn]
        info = m_rt.get(mn, {})
        st = _derive_status(mn, mm, info, stuck_sec=eff_idle)
        ws_info = info.get("workspace_info") or {}
        if info.get("demo_diff"):
            diff = info["demo_diff"]
        elif include_diffs and info.get("host", "local") == "local" and mn != "coordinator":
            diff = workspace.diff_summary(ws_info.get("path"), ws_info.get("base_commit"))
        else:
            diff = {"files": [], "total_added": 0, "total_deleted": 0, "untracked": []}
        member_list.append({
            "name": mn,
            "role": mm.get("role", "worker"),
            "agent": info.get("agent", "coordinator" if mn == "coordinator" else "unknown"),
            "model": mm.get("model", ""),
            "effort": info.get("effort"),
            "host": info.get("host", "local"),
            "status": st,
            "killed": bool(mm.get("killed")),
            "archived": bool(mm.get("archived")),
            "wake_mode": mm.get("wake_mode"),
            "wait_since": mm.get("wait_since", 0),
            "last_read_seq": mm.get("last_read_seq", 0),
            "unread": max(0, head - int(mm.get("last_read_seq", 0))),
            "posts": post_counts.get(mn, 0),
            "last_post_seq": last_post[mn]["seq"] if mn in last_post else None,
            "last_post_time": last_post[mn]["time"] if mn in last_post else None,
            "workspace_mode": mm.get("workspace_mode", "inherit"),
            "workspace": mm.get("workspace"),
            "branch": ws_info.get("branch"),
            "channels": channels.stored_channels(mn, mm.get("channels"), rows) or [],
            "parent": info.get("parent"),
            "depth": info.get("depth", 0),
            "fork_from": info.get("fork_from"),
            "fork_kind": info.get("fork_kind"),
            "session_id": info.get("session_id"),
            "turns": info.get("turns", 0),
            "steps": info.get("steps", 0),
            "duration_sec": info.get("duration_sec", 0.0),
            "tokens": info.get("tokens") or {"input": 0, "cached": 0, "output": 0, "thinking": 0, "cost_usd": 0.0},
            "activity": info.get("activity", ""),
            "last_text": info.get("last_text", ""),
            "last_error": info.get("last_error"),
            "diff": diff,
            "conversation_id": mm.get("conversation_id"),
        })

    # Build mention graph edges
    member_names = list(members.keys())
    edges_map: dict[tuple[str, str], dict[str, Any]] = {}
    enriched_msgs: list[dict[str, Any]] = []
    for r in rows:
        if r.get("control"):
            enriched_msgs.append({**r, "mentions": [], "all": False})
            continue
        direct, has_all = channels.extract_mentions(r.get("text", ""), member_names)
        src = r.get("agent", "")
        direct = [t for t in direct if t != src]
        enriched_msgs.append({**r, "mentions": direct, "all": has_all})
        for dst in direct:
            key = (src, dst)
            e = edges_map.setdefault(key, {"from": src, "to": dst, "count": 0, "direct": 0, "via_all": 0, "seqs": []})
            e["count"] += 1
            e["direct"] += 1
            e["seqs"].append(r["seq"])
        if has_all:
            for dst in member_names:
                if dst != src and dst not in direct:
                    key = (src, dst)
                    e = edges_map.setdefault(key, {"from": src, "to": dst, "count": 0, "direct": 0, "via_all": 0, "seqs": []})
                    e["count"] += 1
                    e["via_all"] += 1
                    e["seqs"].append(r["seq"])

    stall = check_stall(root, sid, idle_sec=eff_idle)
    tasks_list = task_op(root, sid, "coordinator", "list")["tasks"]
    return {
        "swarm_id": sid,
        "title": title,
        "repo": meta.get("repo") or rt.get("repo") or "",
        "created_at": meta.get("created_at") or "",
        "head": head,
        "channels": reg,
        "members": member_list,
        "messages": enriched_msgs,
        "edges": list(edges_map.values()),
        "tasks": tasks_list,
        "stall": stall,
    }
