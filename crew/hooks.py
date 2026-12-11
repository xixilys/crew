"""Isolated per-worker hook generators and hook event handler (Claude Code, Codex, AGY).

Never modifies global ~/.claude, ~/.codex, or ~/.gemini configurations.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from . import channels
from .state import Swarm, read_json, write_atomic

HEAD_HOOK = (
    "[board] the latest message is #{head} (you have read up to #{read}). "
    "Read anything you have missed with `crew read --since {read}`, "
    "and call `crew wait` when you have nothing left to do."
)
GUARD_WAIT = "[board] new messages arrived; run `crew read` before waiting again"
GUARD_END = "[board] new messages call on you; run `crew read` before ending your turn"

INJECT_EVENTS = {
    "claude": ("UserPromptSubmit", "PostToolUse"),
    "codex": ("UserPromptSubmit", "PostToolUse"),
    "agy": ("PreInvocation",),
}


def _crew_cmd() -> str:
    return os.environ.get("CREW_BIN") or "crew"


def write_claude_hooks(hooks_dir: Path, member: str, crew_bin: str | None = None) -> Path:
    cmd = f'{crew_bin or _crew_cmd()} hook claude'
    cfg = {
        "hooks": {
            "UserPromptSubmit": [{"hooks": [{"type": "command", "command": cmd, "timeout": 10}]}],
            "PostToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": cmd, "timeout": 10}]}],
            "Stop": [{"hooks": [{"type": "command", "command": cmd, "timeout": 10}]}],
        }
    }
    path = hooks_dir / f"{member}-claude.json"
    write_atomic(path, json.dumps(cfg, indent=2))
    return path


def prepare_codex_home(
    hooks_dir: Path,
    member: str,
    model: str | None = None,
    effort: str | None = None,
    crew_bin: str | None = None,
) -> Path:
    """Create an isolated CODEX_HOME with our hooks.json, trimmed config.toml, and symlinked auth/sessions."""
    home_dir = hooks_dir / f"{member}-codex-home"
    home_dir.mkdir(parents=True, exist_ok=True)
    shared_sessions = hooks_dir / "codex-sessions"
    shared_sessions.mkdir(parents=True, exist_ok=True)

    # Symlink shared sessions (enables `codex exec resume` and `codex exec fork` across workers)
    sess_link = home_dir / "sessions"
    if not sess_link.exists() and not sess_link.is_symlink():
        sess_link.symlink_to(shared_sessions)

    # Symlink auth.json from real ~/.codex so authentication works without copying secrets
    real_codex = Path.home() / ".codex"
    for fname in ("auth.json", "models_cache.json", "astra.config.toml"):
        src = real_codex / fname
        dst = home_dir / fname
        if src.exists() and not dst.exists() and not dst.is_symlink():
            try:
                dst.symlink_to(src.resolve())
            except OSError:
                pass

    # Build clean trimmed config.toml preserving top-level keys + [model_providers.*] + hooks=true
    src_cfg = real_codex / "config.toml"
    raw = src_cfg.read_text(encoding="utf-8") if src_cfg.is_file() else ""
    top = raw.split("\n[", 1)[0] if raw else ""
    skip_prefixes = ("model_instructions_file", "notify", "model ", "model=", "model_reasoning_effort")
    top_lines = [line for line in top.splitlines() if not line.strip().startswith(skip_prefixes)]
    providers = "".join(
        "[model_providers." + block
        for block in re.findall(r"^\[model_providers\.(.*?)(?=^\[(?!model_providers)|\Z)", raw, re.S | re.M)
    )
    parts = ["\n".join(top_lines).strip()]
    if model:
        parts.append(f'model = "{model}"')
    if effort:
        parts.append(f'model_reasoning_effort = "{effort}"')
    parts.append("[features]\nhooks = true")
    if providers.strip():
        parts.append(providers.strip())
    write_atomic(home_dir / "config.toml", "\n\n".join(p for p in parts if p) + "\n")

    cmd = f'{crew_bin or _crew_cmd()} hook codex'
    hooks_cfg = {
        "hooks": {
            "UserPromptSubmit": [{"hooks": [{"type": "command", "command": cmd, "timeout": 10}]}],
            "PostToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": cmd, "timeout": 10}]}],
            "Stop": [{"hooks": [{"type": "command", "command": cmd, "timeout": 10}]}],
        }
    }
    write_atomic(home_dir / "hooks.json", json.dumps(hooks_cfg, indent=2))
    return home_dir


def prepare_agy_hooks(workdir: Path, crew_bin: str | None = None) -> Path | None:
    """Place workspace-local .agents/hooks.json if safe, excluding it from git status."""
    agents_dir = workdir / ".agents"
    hooks_file = agents_dir / "hooks.json"
    if hooks_file.exists():
        # Don't clobber an existing user-authored hooks.json unless it is exclusively our crew-swarm group
        existing = read_json(hooks_file, {})
        if not isinstance(existing, dict) or list(existing.keys()) != ["crew-swarm"]:
            return None
    cmd = f'{crew_bin or _crew_cmd()} hook agy'
    cfg = {
        "crew-swarm": {
            "PreInvocation": [{"type": "command", "command": cmd, "timeout": 10}],
            "Stop": [{"type": "command", "command": cmd, "timeout": 10}],
        },
    }
    write_atomic(hooks_file, json.dumps(cfg, indent=2))
    # Keep git status clean via local exclude
    git_dir = workdir / ".git"
    if git_dir.is_file():
        # Worktree pointer file: "gitdir: /path/to/.git/worktrees/<name>"
        txt = git_dir.read_text(encoding="utf-8", errors="replace").strip()
        if txt.startswith("gitdir:"):
            actual = Path(txt.split(":", 1)[1].strip())
            if not actual.is_absolute():
                actual = (workdir / actual).resolve()
            exclude = actual / "info" / "exclude"
            _ensure_git_exclude(exclude, ".agents/hooks.json")
    elif git_dir.is_dir():
        _ensure_git_exclude(git_dir / "info" / "exclude", ".agents/hooks.json")
    return hooks_file


def cleanup_agy_hooks(hooks_file: Path | None) -> None:
    if not hooks_file or not hooks_file.is_file():
        return
    existing = read_json(hooks_file, {})
    if isinstance(existing, dict) and list(existing.keys()) == ["crew-swarm"]:
        try:
            hooks_file.unlink()
        except OSError:
            pass


def _ensure_git_exclude(exclude_path: Path, pattern: str) -> None:
    try:
        exclude_path.parent.mkdir(parents=True, exist_ok=True)
        existing = exclude_path.read_text(encoding="utf-8") if exclude_path.is_file() else ""
        if pattern not in existing.splitlines():
            with exclude_path.open("a", encoding="utf-8") as handle:
                if existing and not existing.endswith("\n"):
                    handle.write("\n")
                handle.write(pattern + "\n")
    except OSError:
        pass


def _wakes_member(
    row: dict[str, Any],
    name: str,
    member: dict[str, Any],
    rows: list[dict[str, Any]],
    reg: list[dict[str, Any]],
    mode: str,
) -> bool:
    if row.get("control") or row.get("agent") == name:
        return False
    chosen = channels.stored_channels(name, member.get("channels"), rows)
    if mode == "anything":
        return channels.sees(name, member.get("role", "worker"), chosen, row, reg)
    return channels.calls_on(row.get("text", ""), name, member.get("role", "worker"), chosen, reg)


def handle_hook(
    host: str,
    root: Path,
    sid: str | None,
    name: str | None,
    payload: dict[str, Any],
    event: str | None = None,
) -> dict[str, Any]:
    """Handle Claude Code / Codex / AGY hook stdin JSON and return stdout JSON dict."""
    if not sid:
        return {}
    ev = event or payload.get("hook_event_name") or payload.get("hookEventName") or payload.get("event") or ""
    sw = Swarm(root, sid)
    if not sw.exists():
        return {}

    with sw.lock():
        title, members = sw.load_members()
        rt = sw.load_runtime()
        m_rt = rt.setdefault("members", {})

        # Resolve identity if not passed via CREW_AS
        who = name
        if not who:
            sess = payload.get("session_id") or payload.get("conversation_id") or payload.get("conversationId")
            for n, m in members.items():
                if m.get("conversation_id") == sess or m_rt.get(n, {}).get("session_id") == sess:
                    who = n
                    break
            who = who or "coordinator"

        if who not in members:
            return {}

        member = members[who]
        info = m_rt.setdefault(who, {})
        rows = sw.rows()
        head = rows[-1]["seq"] if rows else 0
        reg = channels.registry(rows)

        if ev == "Stop":
            wait = info.get("wait")
            mode = wait["mode"] if wait else "mentions"
            since = wait["n"] if wait else member.get("last_read_seq", 0)
            reason = GUARD_WAIT if wait else GUARD_END
            unread = [
                r for r in rows
                if r["seq"] > since and _wakes_member(r, who, member, rows, reg, mode)
            ]
            if unread and member.get("last_park_blocked_seq") != head:
                member["last_park_blocked_seq"] = head
                member["wake_mode"] = "working"
                info["wait"] = None
                sw.save_members(title, members)
                sw.save_runtime(rt)
                if host == "agy":
                    return {"decision": "continue", "reason": reason}
                return {"decision": "block", "reason": reason}

            # Allow stop and park cleanly
            member["wake_mode"] = mode
            member["wait_since"] = since
            member["last_nudged_seq"] = since
            member["last_read_seq"] = max(member.get("last_read_seq", 0), since)
            info["in_run"] = False
            info["wait"] = None
            sw.save_members(title, members)
            sw.save_runtime(rt)
            return {}

        if ev not in INJECT_EVENTS.get(host, ()):
            return {}

        texts: list[str] = []
        first = not info.get("in_run")
        if first:
            info["in_run"] = True
            info["wait"] = None
            member["wake_mode"] = "working"

        pending = sw.pending_inbox(member["conversation_id"])
        if pending:
            texts.extend(m["content"] for m in pending if m.get("content"))
            sw.mark_inbox_read(member["conversation_id"], [m["id"] for m in pending])

        if head > member.get("last_read_seq", 0) and head != info.get("hooked_head"):
            info["hooked_head"] = head
            texts.append(HEAD_HOOK.format(head=head, read=member.get("last_read_seq", 0)))

        sw.save_members(title, members)
        sw.save_runtime(rt)

    if not texts:
        return {}
    joined = "\n".join(texts)
    if host == "agy":
        return {"injectSteps": [{"systemMessage": {"systemMessage": joined}}]}
    return {"hookSpecificOutput": {"hookEventName": ev, "additionalContext": joined}}
