"""Clean CLI entry point for `crew` (with transparent SSH proxy when CREW_REMOTE_HOST is set)."""
from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

# server and demo are imported by the commands that use them: server pulls in http.server and
# urllib.request, which every `crew read/post/hook` call would otherwise pay for.
from . import drivers, engine, hooks, quota
from .state import CrewError, current_swarm_id, data_dir, list_swarms


def _proxy_to_remote(argv: list[str]) -> int | None:
    """When running inside a remote worker (CREW_REMOTE_HOST=mac), forward board ops over SSH."""
    remote_host = os.environ.get("CREW_REMOTE_HOST")
    if not remote_host:
        return None
    if argv and argv[0] in ("ui", "_run-worker"):
        return None
    remote_bin = os.environ.get("CREW_REMOTE_BIN", "crew")
    remote_home = os.environ.get("CREW_REMOTE_HOME", "")
    sid = os.environ.get("CREW_SWARM", "")
    who = os.environ.get("CREW_AS", "")

    prefix: list[str] = [remote_bin]
    if remote_home:
        prefix += ["--home", remote_home]
    if sid and "--swarm" not in argv:
        prefix += ["--swarm", sid]
    if who and "--as" not in argv:
        prefix += ["--as", who]

    remote_cmd = (
        'export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:$PATH"; '
        + shlex.join(prefix + argv)
    )
    stdin_data = None
    if not sys.stdin.isatty():
        stdin_data = sys.stdin.buffer.read()
    res = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", remote_host, remote_cmd],
        input=stdin_data,
    )
    return res.returncode


def _read_text_arg(value: str | None, file_path: str | None, label: str) -> str:
    if file_path:
        return Path(file_path).read_text(encoding="utf-8")
    if value == "-":
        return sys.stdin.read()
    if value is not None:
        return value
    if not sys.stdin.isatty():
        return sys.stdin.read()
    raise CrewError(f"{label} is required (pass text, `-` for stdin, or --file)")


def _resolve_sid(args: argparse.Namespace, root: Path) -> str:
    sid = args.swarm or current_swarm_id(root)
    if not sid:
        raise CrewError("no active swarm found; run `crew init \"<title>\"` or pass --swarm <id>")
    return sid


def _print(data: Any, as_json: bool) -> None:
    if as_json or isinstance(data, (dict, list)):
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(data)


def _fmt_tok(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def _format_status(st: dict[str, Any]) -> str:
    lines = [
        f"Swarm: {st['title'] or '(untitled)'} ({st['swarm_id']})",
        f"Repo:  {st['repo'] or '-'}  |  Head: #{st['head']}",
    ]
    if st.get("channels"):
        ch_str = ", ".join(f"#{c['name']}{'(archived)' if c['archived'] else ''}" for c in st["channels"])
        lines.append(f"Channels: #main, {ch_str}")
    lines.append("")
    for m in st["members"]:
        tk = m.get("tokens") or {}
        tot_in = int(tk.get("input") or 0)
        cached = int(tk.get("cached") or 0)
        uncached = max(0, tot_in - cached)
        out_t = int(tk.get("output") or 0)
        hit = f" cache={round(cached / tot_in * 100)}%" if tot_in > 0 else ""
        tok_s = f"new={_fmt_tok(uncached)} out={_fmt_tok(out_t)}{hit}" if (tot_in or out_t) else "tok=0"
        d = m.get("diff") or {}
        diff_s = f" diff=+{d.get('total_added', 0)}/-{d.get('total_deleted', 0)}" if (d.get("total_added") or d.get("total_deleted")) else ""
        host_s = f"@{m['host']}" if m.get("host") and m["host"] != "local" else ""
        act_s = f" | {m['activity']}" if m.get("activity") else ""
        err_s = f" | ERR: {m['last_error']}" if m.get("last_error") else ""
        lines.append(
            f"  @{m['name']:<16} {m['status']:<8} {m['agent']}/{m['model']}{host_s} "
            f"read=#{m['last_read_seq']} unread={m['unread']} turns={m['turns']} {tok_s}{diff_s}{act_s}{err_s}"
        )
    if st.get("stall", {}).get("issues"):
        lines.append("\nAlerts:")
        for it in st["stall"]["issues"]:
            lines.append(f"  ! [{it['kind']}] @{it['member']}: {it['detail']}")
    return "\n".join(lines)


def _format_models(data: dict[str, Any]) -> str:
    installed = data.get("installed_backends") or {}
    if installed:
        bins = "  ".join(f"{k}={'ok' if v else 'missing'}" for k, v in installed.items())
        lines = [f"Installed CLIs: {bins}"]
    else:
        lines = []
    if data.get("pools"):
        lines.append(f"\nLive Quotas ({data['updated_at']}):")
        for p in data["pools"]:
            parts = []
            for wk, wv in (p.get("windows") or {}).items():
                extra = f" ({wv['note']})" if wv.get("note") else ""
                parts.append(f"{wk}={wv['remaining_pct']}%{extra}")
            stale = " [STALE]" if p.get("stale") else ""
            lines.append(f"  {p['id']:<34} host={p['host']:<10} {'  '.join(parts)}{stale}")
    lines.append("\nSuggested models (any valid model string is accepted):")
    for ag, mods in (data.get("suggested_models") or {}).items():
        lines.append(f"  {ag:<8} {', '.join(mods)}")
    return "\n".join(lines)


def _format_read(res: dict[str, Any]) -> str:
    if not res.get("messages"):
        return res.get("note") or f"[board] no messages in range (head=#{res['head']})"
    out = []
    for m in res["messages"]:
        ch = f" #{m['channel']}" if m.get("channel") and m["channel"] != "main" else ""
        kind = f" [{m['kind']}]" if m.get("kind") else ""
        out.append(f"#{m['seq']} @{m['agent']}{ch}{kind} ({m['time']}):\n{m['text']}")
    if res.get("note"):
        out.append(f"\n-- {res['note']}")
    return "\n\n".join(out)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="crew", description="Lightweight multi-agent swarm CLI & live board")
    p.add_argument("--home", default=None, help="Override data dir (default $CREW_HOME or ~/.crew)")
    p.add_argument("--swarm", default=os.environ.get("CREW_SWARM"), help="Swarm ID (default $CREW_SWARM or current)")
    p.add_argument("--as", dest="caller", default=os.environ.get("CREW_AS", "coordinator"), help="Caller name")
    p.add_argument("--json", dest="as_json", action="store_true", help="Output machine-readable JSON")

    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("init", help="Create a new swarm")
    sp.add_argument("title", nargs="?", default="", help="Short swarm title")
    sp.add_argument("--repo", default=None, help="Target repo/working dir (default cwd)")
    sp.add_argument("--remote-repo", default=None, help="Default git repo path on SSH remote hosts (used by --host --workspace share|branch)")
    sp.add_argument("--model", default=os.environ.get("CREW_MODEL", "coordinator"))
    sp.add_argument("--id", dest="swarm_id", default=None)
    sp.add_argument("--notify-orca", default=None, help="Orca mailbox to wake when @coordinator is mentioned (e.g. bot:Lead or orca_session_id:<id>)")

    sp = sub.add_parser("notify-orca", help="Set or clear Orca coordinator doorbell mailbox on an existing swarm")
    sp.add_argument("target", nargs="?", default="", help="Orca mailbox (e.g. bot:Lead), or empty string to disable")

    sp = sub.add_parser("list", help="List all swarms")

    sp = sub.add_parser("title", help="Rename swarm title")
    sp.add_argument("title")

    sp = sub.add_parser("models", help="Show installed CLIs, live quotas (if configured), and suggested models")

    sp = sub.add_parser("add", help="Add & spawn a worker (or sharded group)")
    sp.add_argument("name", help="Worker roster name [a-z0-9][a-z0-9_-]{0,23}")
    sp.add_argument("--agent", default="claude", choices=drivers.SUPPORTED_AGENTS)
    sp.add_argument("--model", default=None)
    sp.add_argument("--effort", default=None)
    sp.add_argument("--host", default="local", help="local or SSH host alias (e.g. wsl)")
    sp.add_argument("--remote-cwd", default=None, help="Working directory on remote host")
    sp.add_argument("--workspace", default="inherit", choices=("inherit", "share", "branch"))
    sp.add_argument("--channel", dest="channels", action="append", default=None, help="Subscribe worker to channel (repeatable)")
    sp.add_argument("--fork", dest="fork_from", default=None, help="Fork memory from existing member")
    sp.add_argument("-n", "--count", type=int, default=None, help="Spawn N homogeneous copies (<name>-1..N)")
    sp.add_argument("--task", dest="tasks", action="append", default=None, help="Per-worker shard slice (repeatable)")
    sp.add_argument("--brief", default=None, help="Assignment text, or `-` to read stdin")
    sp.add_argument("--brief-file", default=None, help="Read assignment from file")
    sp.add_argument("--no-launch", action="store_true", help="Register without spawning background process")
    sp.add_argument("--parked", action="store_true", help="Register parked (waiting for first @mention; saves a cold-start wait turn)")
    sp.add_argument("--stuck-sec", type=int, default=None, help="Per-worker silent threshold in seconds before flagging stuck (default 1800)")

    sp = sub.add_parser("post", help="Post a message to the board and auto-wake @mentioned workers")
    sp.add_argument("text", nargs="?", default=None, help="Message text, or `-` for stdin")
    sp.add_argument("--file", dest="text_file", default=None, help="Read message text from file")
    sp.add_argument("--channel", default=None)
    sp.add_argument("--no-wake", action="store_true")

    sp = sub.add_parser("read", help="Read board messages and advance read cursor")
    sp.add_argument("--since", type=int, default=None)
    sp.add_argument("--limit", type=int, default=20)
    sp.add_argument("--seqs", default=None, help="Comma-separated sequence numbers (e.g. 1,3,5)")
    sp.add_argument("--channel", default=None)
    sp.add_argument("--no-advance", action="store_true", help="Read-only inspection without advancing last_read_seq")

    sp = sub.add_parser("wait", help="Park and wait for @mentions (or any post with --any)")
    sp.add_argument("--since", type=int, default=None)
    sp.add_argument("--any", dest="any_post", action="store_true", help="Wake on any visible post, not only @mentions")

    sp = sub.add_parser("status", help="Show swarm roster, live status, tokens, and diffs")
    sp.add_argument("--no-diffs", action="store_true")

    sp = sub.add_parser("model", help="Switch an idle worker's model (and optionally agent/effort) and resume")
    sp.add_argument("target", help="Worker name")
    sp.add_argument("model", help="New model name")
    sp.add_argument("--agent", default=None, choices=drivers.SUPPORTED_AGENTS)
    sp.add_argument("--effort", default=None)
    sp.add_argument("--no-wake", action="store_true")

    sp = sub.add_parser("kill", help="Stop worker(s) and remove temporary worktree")
    sp.add_argument("target", nargs="?", default="")
    sp.add_argument("--all", dest="kill_all", action="store_true", help="Emergency stop all live workers")
    sp.add_argument("--keep-branch", action="store_true", help="Keep the worker's git branch")

    sp = sub.add_parser("archive", help="Archive finished worker(s): preserve git branch, free active slot")
    sp.add_argument("target", nargs="?", default="")
    sp.add_argument("--idle", dest="archive_idle", action="store_true", help="Archive all currently waiting workers")
    sp.add_argument("--keep-worktree", action="store_true", help="Keep the checked-out worktree directory on disk")
    sp.add_argument("--force", action="store_true", help="Remove worktree directory even if uncommitted changes exist")

    sp = sub.add_parser("unarchive", help="Restore an archived worker to waiting status")
    sp.add_argument("target", help="Worker name")

    sp = sub.add_parser("channel", help="Manage optional board channels")
    sp.add_argument("op", choices=("create", "list", "subscribe", "unsubscribe", "archive"))
    sp.add_argument("name", nargs="?", default=None)
    sp.add_argument("--topic", default="")
    sp.add_argument("--member", default=None)

    sp = sub.add_parser("task", help="Optional atomic shared task table with expiring leases")
    sp.add_argument("op", choices=("add", "claim", "done", "fail", "reopen", "list"))
    sp.add_argument("arg", nargs="?", default="", help="Title (for add) or task ID")
    sp.add_argument("--id", dest="task_id", default=None)
    sp.add_argument("--owner", default=None)
    sp.add_argument("--deps", default="", help="Comma-separated dependency task IDs")
    sp.add_argument("--ttl", type=int, default=1800, help="Lease TTL in seconds (default 1800)")
    sp.add_argument("--note", default="")

    sp = sub.add_parser("check-stall", help="Check for errored, stuck, or unanswered idle workers")
    sp.add_argument("--idle-sec", type=int, default=None, help="Silent threshold in seconds (default: policy.toml / CREW_STUCK_SEC / 1800)")

    sp = sub.add_parser("ui", help="Start the local Web Board UI (foreground or --bg daemon)")
    sp.add_argument("--port", type=int, default=8787)
    sp.add_argument("--no-open", action="store_true")
    sp.add_argument("--bg", action="store_true", help="Start in background and print the live URL")
    sp.add_argument("--status", dest="ui_status", action="store_true", help="Show background Web Board status")
    sp.add_argument("--stop", dest="ui_stop", action="store_true", help="Stop background Web Board server")

    sp = sub.add_parser("demo", help="Seed a realistic zero-API-key demo swarm for exploring `crew ui`")
    sp.add_argument("--id", dest="swarm_id", default=None)

    sp = sub.add_parser("hook", help="Host hook handler (claude, codex, agy)")
    sp.add_argument("host", choices=("claude", "codex", "agy"))
    sp.add_argument("event", nargs="?", default=None)

    sp = sub.add_parser("_run-worker", help=argparse.SUPPRESS)
    sp.add_argument("name")
    sp.add_argument("--reason", default=None)

    return p


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    proxied = _proxy_to_remote(raw_argv)
    if proxied is not None:
        return proxied

    parser = build_parser()
    args = parser.parse_args(raw_argv)
    root = Path(args.home).expanduser() if args.home else data_dir()

    try:
        if args.cmd == "_run-worker":
            sid = _resolve_sid(args, root)
            return drivers.run_worker_loop(root, sid, args.name, initial_reason=args.reason)

        if args.cmd == "hook":
            payload = json.loads(sys.stdin.read() or "{}")
            sid = args.swarm or current_swarm_id(root)
            out = hooks.handle_hook(args.host, root, sid, os.environ.get("CREW_AS") or (args.caller if args.caller != "coordinator" else None), payload, event=args.event)
            if out:
                print(json.dumps(out, ensure_ascii=False))
            return 0

        if args.cmd == "init":
            res = engine.init_swarm(
                root, title=args.title, repo=args.repo, remote_repo=args.remote_repo, model=args.model,
                swarm_id=args.swarm_id, notify_orca=args.notify_orca,
            )
            if args.as_json:
                _print(res, True)
            else:
                print(f"Created swarm {res['swarm_id']} ({res['title'] or 'untitled'})")
                if res.get("notify_orca"):
                    print(f"Orca coordinator doorbell: {res['notify_orca']}")
                print(f"export CREW_SWARM={res['swarm_id']}")
            return 0

        if args.cmd == "list":
            swarms = list_swarms(root)
            if args.as_json:
                _print({"swarms": swarms}, True)
            elif not swarms:
                print("No swarms yet. Run `crew init \"<title>\"`.")
            else:
                for s in swarms:
                    print(f"{s['swarm_id']}  #{s['head']:<4} live={s['live_workers']}  {s['title']}")
            return 0

        if args.cmd == "models":
            data = quota.read_live_quotas(root=root)
            _print(data if args.as_json else _format_models(data), args.as_json)
            return 0

        if args.cmd == "demo":
            from . import demo

            res = demo.seed_demo_swarm(root, swarm_id=args.swarm_id)
            if args.as_json:
                _print(res, True)
            else:
                print(f"Seeded demo swarm {res['swarm_id']} ({res['title']})")
                print("Run `crew ui` to explore it in your browser.")
            return 0

        if args.cmd == "ui":
            from . import server

            if args.ui_status:
                st = server.ui_status(root)
                _print(st if args.as_json else (f"crew ui running (pid={st['pid']}): {st['url']}" if st["running"] else "crew ui is not running"), args.as_json)
                return 0
            if args.ui_stop:
                st = server.stop_ui_bg(root)
                _print(st if args.as_json else (f"Stopped crew ui (pid={st['pid']})" if st["stopped"] else st["message"]), args.as_json)
                return 0
            sid = args.swarm or current_swarm_id(root)
            if args.bg:
                st = server.start_ui_bg(root, sid, port=args.port, open_browser=not args.no_open)
                _print(st if args.as_json else f"crew ui running in background (pid={st['pid']}): {st['url']}", args.as_json)
                return 0
            server.serve_ui(root, sid, port=args.port, open_browser=not args.no_open)
            return 0

        sid = _resolve_sid(args, root)

        if args.cmd == "title":
            res = engine.set_title(root, sid, args.caller, args.title)
            _print(res, True)
            return 0

        if args.cmd == "notify-orca":
            res = engine.set_notify_orca(root, sid, args.caller, args.target)
            _print(res, True)
            return 0

        if args.cmd == "add":
            brief = _read_text_arg(args.brief, args.brief_file, "brief")
            res = engine.add_worker(
                root, sid, args.caller,
                name=args.name,
                brief=brief,
                agent=args.agent,
                model=args.model,
                effort=args.effort,
                host=args.host,
                workspace_mode=args.workspace,
                channels_list=args.channels,
                fork_from=args.fork_from,
                count=args.count,
                tasks=args.tasks,
                no_launch=args.no_launch,
                parked=args.parked,
                remote_cwd=args.remote_cwd,
                stuck_sec=args.stuck_sec,
            )
            _print(res, True)
            return 0

        if args.cmd == "post":
            text = _read_text_arg(args.text, args.text_file, "message text")
            res = engine.post_message(root, sid, args.caller, text, channel=args.channel, no_wake=args.no_wake)
            _print(res, True)
            return 0

        if args.cmd == "read":
            seqs = [int(x) for x in args.seqs.split(",") if x.strip()] if args.seqs else None
            res = engine.read_board(
                root, sid, args.caller, since=args.since, limit=args.limit,
                seqs=seqs, channel=args.channel, advance_cursor=not args.no_advance,
            )
            _print(res if args.as_json else _format_read(res), args.as_json)
            return 0

        if args.cmd == "wait":
            res = engine.wait_board(root, sid, args.caller, since=args.since, mentions_only=not args.any_post)
            _print(res if args.as_json else res["message"], args.as_json)
            return 0

        if args.cmd == "status":
            res = engine.get_status(root, sid, include_diffs=not args.no_diffs)
            _print(res if args.as_json else _format_status(res), args.as_json)
            return 0

        if args.cmd == "model":
            res = engine.switch_model(
                root, sid, args.caller, args.target, args.model,
                new_agent=args.agent, new_effort=args.effort,
                no_wake=args.no_wake,
            )
            _print(res, True)
            return 0

        if args.cmd == "kill":
            if not args.kill_all and not args.target:
                raise CrewError("specify a worker name or pass --all")
            res = engine.kill_worker(root, sid, args.caller, args.target, keep_branch=args.keep_branch, kill_all=args.kill_all)
            _print(res, True)
            return 0

        if args.cmd == "archive":
            if not args.archive_idle and not args.target:
                raise CrewError("specify a worker name or pass --idle")
            res = engine.archive_worker(
                root, sid, args.caller, args.target,
                archive_idle=args.archive_idle,
                keep_worktree=args.keep_worktree,
                force=args.force,
            )
            _print(res, True)
            return 0

        if args.cmd == "unarchive":
            res = engine.unarchive_worker(root, sid, args.caller, args.target)
            _print(res, True)
            return 0

        if args.cmd == "channel":
            res = engine.channel_op(root, sid, args.caller, args.op, name=args.name, topic=args.topic, member=args.member)
            _print(res, True)
            return 0

        if args.cmd == "task":
            deps = [d.strip() for d in args.deps.split(",") if d.strip()] if args.deps else None
            if args.op == "add":
                res = engine.task_op(root, sid, args.caller, "add", task_id=args.task_id, title=args.arg, owner=args.owner, deps=deps, ttl_sec=args.ttl, note=args.note)
            elif args.op == "list":
                res = engine.task_op(root, sid, args.caller, "list")
            else:
                res = engine.task_op(root, sid, args.caller, args.op, task_id=args.arg or args.task_id, ttl_sec=args.ttl, note=args.note)
            _print(res, True)
            return 0

        if args.cmd == "check-stall":
            res = engine.check_stall(root, sid, idle_sec=args.idle_sec)
            _print(res, True)
            return 0

    except CrewError as exc:
        print(f"crew: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
