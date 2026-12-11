"""Multi-agent process drivers (claude, codex, agy, pi, dsh, mock) + SSH remote execution + stream parser."""
from __future__ import annotations

import json
import os
import shlex
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from . import channels, hooks, quota
from .state import CrewError, Swarm, is_pid_alive, now, utc, write_atomic

SUPPORTED_AGENTS = ("claude", "codex", "agy", "pi", "dsh", "mock")
REMOTE_PATH_PREFIX = "$HOME/.local/bin:$HOME/.npm-global/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"


def worker_system_context(name: str, swarm_id: str, brief: str, seq: int, home_channel: str | None = None, is_copy: tuple[int, int, str] | None = None) -> str:
    """Build the clean, unbloated first-turn prompt for a worker."""
    ch_line = f"Your default channel is #{home_channel}. " if home_channel and home_channel != "main" else ""
    copy_line = ""
    if is_copy:
        k, total, base = is_copy
        copy_line = (
            f"You are copy {k} of {total} in the @{base} group "
            f"(when sharding unlabeled items, take 0-based index mod {total} == {k - 1}). "
        )
    return (
        f"You are @{name} in a multi-agent crew swarm ({swarm_id}). {copy_line}{ch_line}\n"
        f"Coordination commands (CREW_* env vars are already set):\n"
        f"- Read board updates: `crew read --since <seq>`\n"
        f"- Post updates or call another member: `crew post \"@coordinator ...\"` (or pipe via stdin `crew post - <<'EOF'`)\n"
        f"- Check roster/status: `crew status`\n"
        f"- When done or waiting for someone: post to whoever needs to act next (usually `@coordinator`), "
        f"then run `crew wait` and finish your turn.\n"
        f"- Only `@mention` the member(s) who need to act next (an `@mention` wakes them). "
        f"Refer to earlier posts by `#seq` rather than repeating them.\n\n"
        f"Your assignment (board #{seq}):\n\n{brief}"
    )


def wake_prompt(name: str, head: int, last_read: int, reason: str | None = None) -> str:
    extra = f" ({reason})" if reason else ""
    return (
        f"[swarm wake]{extra} The board head is now #{head} (you have read up to #{last_read}). "
        f"Run `crew read --since {last_read}` to read the new message(s), act on them, "
        f"post your response with `crew post`, and run `crew wait` when finished."
    )


def parse_stream_line(agent: str, line: str) -> dict[str, Any] | None:
    """Parse one stdout line from claude/codex/agy/pi/mock into normalized telemetry."""
    raw = line.strip()
    if not raw or not raw.startswith("{"):
        return None
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(obj, dict):
        return None

    out: dict[str, Any] = {}

    if agent == "claude":
        if obj.get("session_id"):
            out["session_id"] = obj["session_id"]
        t = obj.get("type")
        if t == "assistant":
            msg = obj.get("message") or {}
            usage = msg.get("usage") or {}
            if usage:
                out["usage_delta"] = {
                    "input_tokens": int(usage.get("input_tokens", 0))
                    + int(usage.get("cache_read_input_tokens", 0))
                    + int(usage.get("cache_creation_input_tokens", 0)),
                    "cached_tokens": int(usage.get("cache_read_input_tokens", 0)),
                    "output_tokens": int(usage.get("output_tokens", 0)),
                }
            for blk in msg.get("content") or []:
                if not isinstance(blk, dict):
                    continue
                if blk.get("type") == "tool_use":
                    inp = blk.get("input") or {}
                    summary = inp.get("command") or inp.get("file_path") or inp.get("path") or inp.get("pattern") or ""
                    out.setdefault("events", []).append({
                        "type": "tool",
                        "name": blk.get("name", "tool"),
                        "summary": str(summary)[:160],
                    })
                elif blk.get("type") == "text" and blk.get("text"):
                    out.setdefault("events", []).append({"type": "text", "text": str(blk["text"])[:800]})
        elif t == "result":
            usage = obj.get("usage") or {}
            if usage:
                cached = int(usage.get("cache_read_input_tokens", 0))
                uncached = int(usage.get("input_tokens", 0)) + int(usage.get("cache_creation_input_tokens", 0))
                out_details = usage.get("output_tokens_details") or {}
                out["usage_total"] = {
                    "input_tokens": uncached + cached,
                    "cached_tokens": cached,
                    "output_tokens": int(usage.get("output_tokens", 0)),
                    "thinking_tokens": int(out_details.get("thinking_tokens", 0)),
                }
            if obj.get("total_cost_usd") is not None:
                out["session_cost_usd"] = float(obj["total_cost_usd"])
            if obj.get("is_error"):
                out.setdefault("events", []).append({"type": "error", "text": str(obj.get("result") or "error")[:500]})
            elif obj.get("result"):
                out["final_text"] = str(obj["result"])[:1200]

    elif agent == "codex":
        t = obj.get("type")
        if t == "thread.started" and obj.get("thread_id"):
            out["session_id"] = obj["thread_id"]
        elif t == "item.completed":
            item = obj.get("item") or {}
            it = item.get("type")
            if it == "command_execution":
                out.setdefault("events", []).append({
                    "type": "tool",
                    "name": "bash",
                    "summary": str(item.get("command", ""))[:160],
                    "exit_code": item.get("exit_code"),
                })
            elif it == "file_change":
                out.setdefault("events", []).append({
                    "type": "tool",
                    "name": "edit",
                    "summary": str(item.get("path") or item.get("changes") or "")[:160],
                })
            elif it == "agent_message" and item.get("text"):
                txt = str(item["text"])
                out["final_text"] = txt[:1200]
                out.setdefault("events", []).append({"type": "text", "text": txt[:800]})
        elif t == "turn.completed":
            usage = obj.get("usage") or {}
            if usage:
                # Codex `exec resume --json` reports cumulative thread totals on every turn.completed
                out["session_usage_total"] = {
                    "input_tokens": int(usage.get("input_tokens", 0)),
                    "cached_tokens": int(usage.get("cached_input_tokens", 0)),
                    "output_tokens": int(usage.get("output_tokens", 0)),
                    "thinking_tokens": int(usage.get("reasoning_output_tokens", 0)),
                }
        elif t in ("error", "turn.failed"):
            out.setdefault("events", []).append({"type": "error", "text": str(obj.get("message") or obj.get("error") or obj)[:500]})

    elif agent == "agy":
        su = obj.get("step_update")
        if isinstance(su, dict):
            if su.get("conversation_id"):
                out["session_id"] = su["conversation_id"]
            st_type = su.get("step_type", "")
            state = su.get("state", "")
            if state == "DONE":
                usage = su.get("usage") or {}
                if usage:
                    # AGY's input_tokens is uncached-only; cache hits are in cache_read_tokens
                    cached = int(usage.get("cache_read_tokens", usage.get("cached_input_tokens", 0)))
                    uncached = int(usage.get("input_tokens", 0))
                    out["usage_delta"] = {
                        "input_tokens": uncached + cached,
                        "cached_tokens": cached,
                        "output_tokens": int(usage.get("output_tokens", 0)),
                        "thinking_tokens": int(usage.get("thinking_tokens", 0)),
                    }
                if st_type and st_type not in ("user_input", "system_message", "agent_response", "thinking"):
                    out.setdefault("events", []).append({
                        "type": "tool",
                        "name": st_type,
                        "summary": str(su.get("tool_summary") or su.get("command") or st_type)[:160],
                    })
                if st_type == "error_message" or su.get("error"):
                    out.setdefault("events", []).append({
                        "type": "error",
                        "text": str(su.get("error") or su.get("text_delta") or "agy step error")[:500],
                    })
            if st_type == "agent_response" and su.get("text_delta"):
                out["text_delta"] = str(su["text_delta"])
        elif obj.get("conversation_id"):
            out["session_id"] = obj["conversation_id"]
            if obj.get("result"):
                out["final_text"] = str(obj["result"])[:1200]
            if obj.get("status") == "ERROR" or obj.get("error"):
                out.setdefault("events", []).append({"type": "error", "text": str(obj.get("error") or obj)[:500]})

    elif agent == "pi":
        if obj.get("sessionId") or obj.get("session_id"):
            out["session_id"] = obj.get("sessionId") or obj.get("session_id")
        ev_type = obj.get("type", "")
        if ev_type in ("tool_execution_start", "tool_call"):
            out.setdefault("events", []).append({
                "type": "tool",
                "name": str(obj.get("toolName") or obj.get("name") or "tool"),
                "summary": str(obj.get("args") or "")[:160],
            })
        elif ev_type in ("message_end", "turn_end"):
            msg = obj.get("message") or {}
            usage = msg.get("usage") or obj.get("usage") or {}
            if usage:
                out["usage_delta"] = {
                    "input_tokens": int(usage.get("input", usage.get("input_tokens", 0))),
                    "cached_tokens": int(usage.get("cacheRead", usage.get("cached_tokens", 0))),
                    "output_tokens": int(usage.get("output", usage.get("output_tokens", 0))),
                }
            content = msg.get("content")
            if isinstance(content, str) and content:
                out["final_text"] = content[:1200]
                out.setdefault("events", []).append({"type": "text", "text": content[:800]})
            elif isinstance(content, list):
                txt = "".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
                if txt:
                    out["final_text"] = txt[:1200]
                    out.setdefault("events", []).append({"type": "text", "text": txt[:800]})

    elif agent == "dsh":
        if obj.get("sessionId") or obj.get("session_id"):
            out["session_id"] = obj.get("sessionId") or obj.get("session_id")
        ev_type = obj.get("type", "")
        if ev_type == "text" and obj.get("text"):
            out["text_delta"] = str(obj["text"])
        elif ev_type in ("tool_call", "tool_use", "tool_start", "tool_execution_start"):
            inp = obj.get("input") or obj.get("args") or {}
            summary = (
                inp.get("command") or inp.get("file_path") or inp.get("path") or str(inp)
                if isinstance(inp, dict) else str(inp)
            )
            out.setdefault("events", []).append({
                "type": "tool",
                "name": str(obj.get("toolName") or obj.get("name") or "tool"),
                "summary": str(summary)[:160],
            })
        elif ev_type == "status":
            phase = obj.get("phase")
            if phase == "step_end":
                usage = obj.get("usage") or {}
                if usage:
                    in_tok = int(usage.get("inputTokens", usage.get("input_tokens", 0)))
                    cached = int(usage.get("cachedInputTokens", usage.get("cacheReadTokens", usage.get("cached_tokens", 0))))
                    out["usage_delta"] = {
                        "input_tokens": in_tok,
                        "cached_tokens": cached,
                        "output_tokens": int(usage.get("outputTokens", usage.get("output_tokens", 0))),
                    }
            elif phase == "turn_end":
                reason = obj.get("reason") or {}
                if isinstance(reason, dict) and reason.get("kind") == "error":
                    err = reason.get("error") or reason
                    msg = err.get("message") if isinstance(err, dict) else str(err)
                    out.setdefault("events", []).append({"type": "error", "text": str(msg or "dsh turn error")[:500]})
        elif ev_type == "final":
            if obj.get("text"):
                out["final_text"] = str(obj["text"])[:1200]
            reason = obj.get("reason") or {}
            if isinstance(reason, dict) and reason.get("kind") == "error":
                err = reason.get("error") or reason
                msg = err.get("message") if isinstance(err, dict) else str(err)
                out.setdefault("events", []).append({"type": "error", "text": str(msg or "dsh error")[:500]})

    elif agent == "mock":
        if obj.get("session_id"):
            out["session_id"] = obj["session_id"]
        if obj.get("type") in ("tool", "text", "error"):
            out.setdefault("events", []).append(obj)
            if obj.get("type") == "text" and obj.get("text"):
                out["final_text"] = str(obj["text"])[:1200]
        if obj.get("usage"):
            out["usage_delta"] = obj["usage"]

    return out or None


def build_local_invocation(
    *,
    sw: Swarm,
    name: str,
    agent: str,
    model: str | None,
    effort: str | None,
    workdir: Path,
    prompt: str,
    session_id: str | None,
    fork_session_id: str | None,
    crew_bin: str,
) -> tuple[list[str], dict[str, str], Path | None]:
    """Build (argv, env_overlay, cleanup_agy_hook_path) for one local CLI turn."""
    env: dict[str, str] = {
        "CREW_HOME": str(sw.root),
        "CREW_SWARM": sw.sid,
        "CREW_AS": name,
        "CREW_BIN": crew_bin,
    }
    agy_hook_cleanup: Path | None = None

    if agent == "claude":
        settings_path = hooks.write_claude_hooks(sw.hooks_dir, name, crew_bin=crew_bin)
        argv = [
            "claude", "-p",
            "--disallowedTools", "Agent",
            "--permission-mode", "bypassPermissions",
            "--settings", str(settings_path),
            "--output-format", "stream-json",
            "--verbose",
        ]
        if model:
            argv += ["--model", model]
        if effort:
            argv += ["--effort", effort]
        if session_id:
            argv += ["--resume", session_id]
        elif fork_session_id:
            argv += ["--resume", fork_session_id, "--fork-session"]
        argv.append(prompt)
        return argv, env, None

    if agent == "codex":
        codex_home = hooks.prepare_codex_home(sw.hooks_dir, name, model=model, effort=effort, crew_bin=crew_bin)
        env["CODEX_HOME"] = str(codex_home)
        common = [
            "--json",
            "--dangerously-bypass-approvals-and-sandbox",
            "--dangerously-bypass-hook-trust",
            "--skip-git-repo-check",
        ]
        if model:
            common += ["-m", model]
        if effort:
            common += ["-c", f'model_reasoning_effort="{effort}"']
        if session_id:
            argv = ["codex", "exec", "resume", *common, session_id, prompt]
        elif fork_session_id:
            argv = ["codex", "exec", "fork", *common, fork_session_id, prompt]
        else:
            argv = ["codex", "exec", *common, prompt]
        return argv, env, None

    if agent == "agy":
        agy_hook_cleanup = hooks.prepare_agy_hooks(workdir, crew_bin=crew_bin)
        argv = [
            "agy",
            "--output-format", "stream-json",
            "--dangerously-skip-permissions",
        ]
        if model:
            argv += ["--model", model]
        if effort:
            argv += ["--effort", effort]
        if session_id:
            argv += ["--resume", session_id]
        argv += ["-p", prompt]
        return argv, env, agy_hook_cleanup

    if agent == "pi":
        argv = ["pi", "-p", "--mode", "json"]
        if model:
            if "/" in model:
                prov, mod = model.split("/", 1)
                argv += ["--provider", prov, "--model", mod]
            else:
                argv += ["--model", model]
        if session_id:
            argv += ["--session-id", session_id]
        elif fork_session_id:
            argv += ["--fork", fork_session_id]
        else:
            new_sid = str(uuid.uuid4())
            argv += ["--session-id", new_sid]
        argv.append(prompt)
        return argv, env, None

    if agent == "dsh":
        policy = quota.load_policy(sw.root)
        patch_arg, patch_yaml = _resolve_dsh_patch(model, effort, policy)
        argv = ["dsh", "--profile", "headless"]
        if patch_arg:
            argv += ["--patch", patch_arg]
        elif patch_yaml:
            patch_path = sw.hooks_dir / f"{name}-dsh.yml"
            write_atomic(patch_path, patch_yaml)
            argv += ["--patch", str(patch_path)]
        argv += ["--json", "--permission-mode", "danger-full-access", "--approval-policy", "never"]
        if session_id:
            argv += ["--session-id", session_id]
        argv.append(prompt)
        return argv, env, None

    if agent == "mock":
        mock_script = os.environ.get("CREW_MOCK_WORKER")
        if mock_script:
            argv = [sys.executable, mock_script, prompt]
        else:
            code = (
                "import json, os, sys; "
                "print(json.dumps({'session_id': os.environ.get('CREW_MOCK_SID', 'mock-' + os.environ['CREW_AS'])}), flush=True); "
                "print(json.dumps({'type':'text','text':'mock ack: ' + sys.argv[1][:80]}), flush=True); "
                "print(json.dumps({'usage':{'input_tokens':120,'output_tokens':40}}), flush=True)"
            )
            argv = [sys.executable, "-c", code, prompt]
        return argv, env, None

    raise CrewError(f"unsupported agent {agent!r}; choose from {', '.join(SUPPORTED_AGENTS)}")


def build_remote_ssh_invocation(
    *,
    sw: Swarm,
    name: str,
    agent: str,
    model: str | None,
    effort: str | None,
    host: str,
    remote_cwd: str,
    prompt: str,
    session_id: str | None,
    mac_alias: str,
    mac_crew_bin: str,
) -> list[str]:
    """Build SSH argv to run an agent natively on a remote host (e.g. wsl) while proxying board calls back to Mac."""
    remote_env = {
        "CREW_REMOTE_HOST": mac_alias,
        "CREW_REMOTE_HOME": str(sw.root),
        "CREW_REMOTE_BIN": mac_crew_bin,
        "CREW_SWARM": sw.sid,
        "CREW_AS": name,
    }
    if agent == "claude":
        inner = [
            "claude", "-p",
            "--disallowedTools", "Agent",
            "--permission-mode", "bypassPermissions",
            "--output-format", "stream-json",
            "--verbose",
        ]
        if model:
            inner += ["--model", model]
        if effort:
            inner += ["--effort", effort]
        if session_id:
            inner += ["--resume", session_id]
        inner.append(prompt)
    elif agent == "codex":
        common = [
            "--json",
            "--dangerously-bypass-approvals-and-sandbox",
            "--dangerously-bypass-hook-trust",
            "--skip-git-repo-check",
        ]
        if model:
            common += ["-m", model]
        if effort:
            common += ["-c", f'model_reasoning_effort="{effort}"']
        inner = ["codex", "exec", "resume", *common, session_id, prompt] if session_id else ["codex", "exec", *common, prompt]
    elif agent == "agy":
        inner = ["agy", "--output-format", "stream-json", "--dangerously-skip-permissions"]
        if model:
            inner += ["--model", model]
        if effort:
            inner += ["--effort", effort]
        if session_id:
            inner += ["--resume", session_id]
        inner += ["-p", prompt]
    elif agent == "pi":
        inner = ["pi", "-p", "--mode", "json"]
        if model:
            if "/" in model:
                prov, mod = model.split("/", 1)
                inner += ["--provider", prov, "--model", mod]
            else:
                inner += ["--model", model]
        if session_id:
            inner += ["--session-id", session_id]
        inner.append(prompt)
    elif agent == "dsh":
        policy = quota.load_policy(sw.root)
        patch_arg, patch_yaml = _resolve_dsh_patch(model, effort, policy)
        inner = ["dsh", "--profile", "headless"]
        remote_patch_prep = ""
        if patch_arg:
            inner += ["--patch", patch_arg]
        elif patch_yaml:
            rpatch = f"/tmp/crew-dsh-{sw.sid[:8]}-{name}.yml"
            remote_patch_prep = f"printf %s {shlex.quote(patch_yaml)} > {shlex.quote(rpatch)} && "
            inner += ["--patch", rpatch]
        inner += ["--json", "--permission-mode", "danger-full-access", "--approval-policy", "never"]
        if session_id:
            inner += ["--session-id", session_id]
        inner.append(prompt)
    elif agent == "mock":
        code = (
            "import json, os, socket, sys; "
            "print(json.dumps({'session_id': 'remote-' + os.environ['CREW_AS']}), flush=True); "
            "print(json.dumps({'type':'text','text': f'remote({socket.gethostname()}) ack'}), flush=True)"
        )
        inner = ["python3", "-c", code, prompt]
    else:
        raise CrewError(f"unsupported remote agent {agent!r}")

    exports = " ".join(f"{k}={shlex.quote(v)}" for k, v in remote_env.items())
    cd_part = f"cd {shlex.quote(remote_cwd)} && " if remote_cwd else ""
    prep = locals().get("remote_patch_prep", "")
    remote_cmd = f'export PATH="{REMOTE_PATH_PREFIX}:$PATH" {exports}; {cd_part}{prep}exec {shlex.join(inner)}'
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host, remote_cmd]


def _resolve_dsh_patch(model: str | None, effort: str | None, policy: dict[str, Any]) -> tuple[str | None, str | None]:
    """Return (existing_patch_path, generated_patch_yaml) for dsh headless model/effort overrides."""
    raw_model = (model or "").strip()
    if raw_model and raw_model.endswith((".yml", ".yaml")):
        return raw_model, None
    provider = (policy.get("dsh_provider") or os.environ.get("CREW_DSH_PROVIDER") or "").strip()
    eff_model = raw_model or (policy.get("dsh_default_model") or os.environ.get("CREW_DSH_MODEL") or "").strip()
    if eff_model == "dsh":
        eff_model = (policy.get("dsh_default_model") or os.environ.get("CREW_DSH_MODEL") or "").strip()
    if "::" in eff_model:
        provider, eff_model = [x.strip() for x in eff_model.split("::", 1)]
    elif ":" in eff_model:
        provider, eff_model = [x.strip() for x in eff_model.split(":", 1)]
    if not provider and not eff_model and not effort:
        return None, None
    lines = ["- id: agent-default-model", "  config:"]
    if provider:
        lines.append(f"    provider: {provider}")
    if eff_model:
        lines.append(f"    model: {eff_model}")
    if effort:
        lines.append(f"    reasoningEffort: {effort}")
    return None, "\n".join(lines) + "\n"


def spawn_worker_runner(root: Path, sid: str, name: str, *, wake_reason: str | None = None) -> int:
    """Spawn detached background runner `python3 -m crew.cli _run-worker` and return its PID."""
    repo_root = str(Path(__file__).resolve().parent.parent)
    argv = [sys.executable, "-m", "crew.cli", "--home", str(root), "--swarm", sid, "_run-worker", name]
    if wake_reason:
        argv += ["--reason", wake_reason]
    env = dict(os.environ)
    env["PYTHONPATH"] = repo_root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    sw = Swarm(root, sid)
    sw.logs_dir.mkdir(parents=True, exist_ok=True)
    runner_err = sw.logs_dir / f"{name}.runner.err"
    with runner_err.open("a", encoding="utf-8") as err_f:
        proc = subprocess.Popen(
            argv,
            cwd=repo_root,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=err_f,
            start_new_session=True,
        )
    return proc.pid


def run_worker_loop(root: Path, sid: str, name: str, initial_reason: str | None = None) -> int:
    """Execute one or more turns for a worker until caught up, then park cleanly and exit."""
    sw = Swarm(root, sid)
    if not sw.exists():
        return 1

    crew_bin = os.environ.get("CREW_BIN") or str(Path(__file__).resolve().parent.parent / "bin" / "crew")
    mac_alias = os.environ.get("CREW_MAC_SSH_ALIAS", "mac")
    max_auto_loops = int(os.environ.get("CREW_MAX_AUTO_LOOPS", "5"))
    reason = initial_reason

    for loop_idx in range(max_auto_loops):
        with sw.lock():
            title, members = sw.load_members()
            rt = sw.load_runtime()
            m_rt = rt.setdefault("members", {})
            if name not in members or members[name].get("killed") or members[name].get("archived"):
                return 0
            member = members[name]
            info = m_rt.setdefault(name, {})

            # Guard against duplicate runner for the same worker
            other_pid = info.get("runner_pid")
            if other_pid and other_pid != os.getpid() and is_pid_alive(other_pid):
                return 0

            info["runner_pid"] = os.getpid()
            info["in_run"] = True
            info["last_error"] = None
            info["started_at"] = info.get("started_at") or utc()
            info["turn_started_at"] = utc()
            info["last_event_at"] = now()
            member["wake_mode"] = "working"

            agent = info.get("agent", "claude")
            model = member.get("model") or info.get("model")
            effort = info.get("effort")
            host = info.get("host", "local")
            workdir = Path(member.get("workspace") or info.get("workdir") or rt.get("repo") or os.getcwd())
            session_id = info.get("session_id")
            fork_session_id = info.get("fork_session_id") if not session_id else None
            first_turn = not info.get("has_started")
            head = sw.head()

            if first_turn:
                brief = info.get("brief", "")
                brief_seq = info.get("brief_seq", 1)
                copy_info = tuple(info["copy_info"]) if info.get("copy_info") else None
                ch_list = member.get("channels") or []
                home_ch = ch_list[0] if ch_list else None
                prompt = worker_system_context(name, sid, brief, brief_seq, home_ch, copy_info)
                # Mark initial inbox messages read if backend doesn't have PreInvocation hooks (pi/dsh/mock/remote)
                if agent in ("pi", "dsh", "mock") or host != "local":
                    pend = sw.pending_inbox(member["conversation_id"])
                    if pend:
                        sw.mark_inbox_read(member["conversation_id"], [m["id"] for m in pend])
            else:
                prompt = wake_prompt(name, head, member.get("last_read_seq", 0), reason=reason)
                if agent in ("pi", "dsh", "mock") or host != "local":
                    pend = sw.pending_inbox(member["conversation_id"])
                    if pend:
                        sw.mark_inbox_read(member["conversation_id"], [m["id"] for m in pend])

            sw.save_members(title, members)
            sw.save_runtime(rt)

        sw.append_event(name, {
            "type": "turn_start",
            "turn": int(info.get("turns", 0)) + 1,
            "agent": agent,
            "model": model,
            "host": host,
            "resumed": bool(session_id),
            "reason": reason or ("initial brief" if first_turn else "board mention"),
        })

        agy_hook_cleanup: Path | None = None
        if host == "local":
            argv, env_overlay, agy_hook_cleanup = build_local_invocation(
                sw=sw,
                name=name,
                agent=agent,
                model=model,
                effort=effort,
                workdir=workdir,
                prompt=prompt,
                session_id=session_id,
                fork_session_id=fork_session_id,
                crew_bin=crew_bin,
            )
            proc_env = dict(os.environ, **env_overlay)
            # Ensure crew bin directory is on PATH
            bin_dir = str(Path(crew_bin).resolve().parent)
            if bin_dir not in proc_env.get("PATH", "").split(os.pathsep):
                proc_env["PATH"] = bin_dir + os.pathsep + proc_env.get("PATH", "")
            proc_cwd = str(workdir) if workdir.is_dir() else None
        else:
            argv = build_remote_ssh_invocation(
                sw=sw,
                name=name,
                agent=agent,
                model=model,
                effort=effort,
                host=host,
                remote_cwd=str(info.get("remote_cwd") or ""),
                prompt=prompt,
                session_id=session_id,
                mac_alias=mac_alias,
                mac_crew_bin=crew_bin,
            )
            proc_env = dict(os.environ)
            proc_cwd = None

        t0 = time.time()
        rc = -1
        captured_sid = session_id
        if agent == "pi" and not captured_sid and "--session-id" in argv:
            captured_sid = argv[argv.index("--session-id") + 1]
        turn_in = 0
        turn_cached = 0
        turn_out = 0
        turn_think = 0
        turn_cost = 0.0
        session_usage_total: dict[str, int] | None = None
        session_cost_total: float | None = None
        steps_added = 0
        last_activity = ""
        last_text = ""
        agy_text_buf: list[str] = []
        last_error: str | None = None

        try:
            proc = subprocess.Popen(
                argv,
                cwd=proc_cwd,
                env=proc_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                start_new_session=True,
            )
            with sw.lock():
                rt = sw.load_runtime()
                rt.setdefault("members", {}).setdefault(name, {})["child_pid"] = proc.pid
                sw.save_runtime(rt)

            sw.logs_dir.mkdir(parents=True, exist_ok=True)
            last_flush = time.time()
            last_raw_hb = time.time()
            with sw.raw_log(name).open("a", encoding="utf-8") as raw_f:
                assert proc.stdout is not None
                for line in proc.stdout:
                    raw_f.write(line)
                    raw_f.flush()
                    parsed = parse_stream_line(agent, line)
                    if not parsed:
                        if time.time() - last_raw_hb >= 10.0:
                            last_raw_hb = time.time()
                            with sw.lock():
                                rt = sw.load_runtime()
                                rt.setdefault("members", {}).setdefault(name, {})["last_event_at"] = now()
                                sw.save_runtime(rt)
                        continue
                    if parsed.get("session_id"):
                        captured_sid = parsed["session_id"]
                    if parsed.get("text_delta"):
                        agy_text_buf.append(parsed["text_delta"])
                    if parsed.get("final_text"):
                        last_text = parsed["final_text"]
                    if parsed.get("cost_usd") is not None:
                        turn_cost = float(parsed["cost_usd"])
                    if parsed.get("session_cost_usd") is not None:
                        session_cost_total = float(parsed["session_cost_usd"])
                    if parsed.get("session_usage_total"):
                        session_usage_total = parsed["session_usage_total"]
                    elif parsed.get("usage_total"):
                        u = parsed["usage_total"]
                        turn_in = int(u.get("input_tokens", turn_in))
                        turn_cached = int(u.get("cached_tokens", turn_cached))
                        turn_out = int(u.get("output_tokens", turn_out))
                        turn_think = int(u.get("thinking_tokens", turn_think))
                    elif parsed.get("usage_delta"):
                        u = parsed["usage_delta"]
                        turn_in += int(u.get("input_tokens", 0))
                        turn_cached += int(u.get("cached_tokens", 0))
                        turn_out += int(u.get("output_tokens", 0))
                        turn_think += int(u.get("thinking_tokens", 0))
                    for ev in parsed.get("events") or []:
                        sw.append_event(name, ev)
                        if ev.get("type") == "tool":
                            steps_added += 1
                            last_activity = f"{ev.get('name', 'tool')}: {ev.get('summary', '')}"[:140]
                        elif ev.get("type") == "error":
                            last_error = str(ev.get("text", "error"))[:400]

                    if time.time() - last_flush >= 1.0:
                        last_flush = time.time()
                        with sw.lock():
                            rt = sw.load_runtime()
                            mi = rt.setdefault("members", {}).setdefault(name, {})
                            if captured_sid:
                                mi["session_id"] = captured_sid
                            if last_activity:
                                mi["activity"] = last_activity
                            mi["last_event_at"] = now()
                            sw.save_runtime(rt)

            rc = proc.wait()
        except Exception as exc:
            last_error = f"runner exception: {exc}"
            sw.append_event(name, {"type": "error", "text": last_error})
        finally:
            hooks.cleanup_agy_hooks(agy_hook_cleanup)

        if agy_text_buf and not last_text:
            last_text = "".join(agy_text_buf).strip()[:1200]
            if last_text:
                sw.append_event(name, {"type": "text", "text": last_text[:800]})

        duration = round(time.time() - t0, 2)

        # Update runtime stats and check for race-window unread messages before parking
        should_continue = False
        with sw.lock():
            title, members = sw.load_members()
            rt = sw.load_runtime()
            m_rt = rt.setdefault("members", {})
            if name not in members:
                return 0
            member = members[name]
            info = m_rt.setdefault(name, {})
            if rc == 0 or captured_sid:
                info["has_started"] = True
            info["child_pid"] = None
            if captured_sid:
                info["session_id"] = captured_sid

            # Convert session-cumulative totals (e.g. Codex turn.completed, Claude total_cost_usd) into exact turn deltas
            hwm_key = captured_sid or "_default"
            hwm_map = info.setdefault("session_tokens_hwm", {})
            if session_usage_total is not None:
                prev = hwm_map.get(hwm_key) or {}
                turn_in = max(0, int(session_usage_total.get("input_tokens", 0)) - int(prev.get("input", 0)))
                turn_cached = max(0, int(session_usage_total.get("cached_tokens", 0)) - int(prev.get("cached", 0)))
                turn_out = max(0, int(session_usage_total.get("output_tokens", 0)) - int(prev.get("output", 0)))
                turn_think = max(0, int(session_usage_total.get("thinking_tokens", 0)) - int(prev.get("thinking", 0)))
                hwm_map[hwm_key] = {
                    "input": max(int(prev.get("input", 0)), int(session_usage_total.get("input_tokens", 0))),
                    "cached": max(int(prev.get("cached", 0)), int(session_usage_total.get("cached_tokens", 0))),
                    "output": max(int(prev.get("output", 0)), int(session_usage_total.get("output_tokens", 0))),
                    "thinking": max(int(prev.get("thinking", 0)), int(session_usage_total.get("thinking_tokens", 0))),
                    "cost_usd": float(prev.get("cost_usd", 0.0)),
                }
            if session_cost_total is not None:
                prev = hwm_map.setdefault(hwm_key, {})
                prev_cost = float(prev.get("cost_usd", 0.0))
                turn_cost = max(0.0, session_cost_total - prev_cost)
                prev["cost_usd"] = max(prev_cost, session_cost_total)

            info["turns"] = int(info.get("turns", 0)) + 1
            info["steps"] = int(info.get("steps", 0)) + steps_added
            info["duration_sec"] = round(float(info.get("duration_sec", 0.0)) + duration, 2)
            info["last_exit_code"] = rc
            info["last_event_at"] = now()
            info["activity"] = ""
            if last_text:
                info["last_text"] = last_text
            tokens = info.setdefault("tokens", {"input": 0, "cached": 0, "output": 0, "thinking": 0, "cost_usd": 0.0})
            tokens["input"] = int(tokens.get("input", 0)) + turn_in
            tokens["cached"] = int(tokens.get("cached", 0)) + turn_cached
            tokens["output"] = int(tokens.get("output", 0)) + turn_out
            tokens["thinking"] = int(tokens.get("thinking", 0)) + turn_think
            tokens["cost_usd"] = round(float(tokens.get("cost_usd", 0.0)) + turn_cost, 6)

            sw.append_event(name, {
                "type": "turn_end",
                "exit_code": rc,
                "duration_sec": duration,
                "input_tokens": turn_in,
                "cached_tokens": turn_cached,
                "uncached_tokens": max(0, turn_in - turn_cached),
                "output_tokens": turn_out,
                "thinking_tokens": turn_think,
                "cost_usd": round(turn_cost, 6),
            })

            if rc != 0 and not last_error:
                last_error = f"{agent} exited with code {rc}"
            if last_error:
                info["last_error"] = last_error
                info["error_at"] = now()
                if any(k in last_error.lower() for k in ("resource_exhausted", "429", "quota", "rate limit")):
                    info["quota_out_at"] = sw.head()

            if member.get("killed") or member.get("archived") or rc != 0:
                stopped = bool(member.get("killed") or member.get("archived"))
                notify_target = rt.get("notify_orca") if (rc != 0 and not stopped) else None
                info["in_run"] = False
                info["runner_pid"] = None
                if not stopped:
                    member["wake_mode"] = "mentions"
                    member["wait_since"] = member.get("last_read_seq", 0)
                sw.save_members(title, members)
                sw.save_runtime(rt)
                if notify_target:
                    from . import engine as _eng
                    _eng.notify_orca_coordinator(
                        notify_target,
                        sid,
                        f"[crew] @{name} failed (rc={rc})",
                        f"Worker @{name} ({agent}/{model}) exited with rc={rc}: {last_error or 'unknown error'}\n"
                        f"Inspect: crew --swarm {sid} status",
                    )
                return rc

            # Check whether unread waking messages arrived while this turn was finishing
            rows = sw.rows()
            reg = channels.registry(rows)
            wait = info.get("wait")
            mode = wait["mode"] if wait else "mentions"
            since = wait["n"] if wait else member.get("last_read_seq", 0)
            unread = [
                r for r in rows
                if r["seq"] > since and hooks._wakes_member(r, name, member, rows, reg, mode)
            ]
            if unread and loop_idx + 1 < max_auto_loops:
                should_continue = True
                reason = f"unread board #{unread[-1]['seq']} arrived during turn"
                member["last_nudged_seq"] = unread[-1]["seq"]
            else:
                info["in_run"] = False
                info["runner_pid"] = None
                info["wait"] = None
                member["wake_mode"] = mode
                member["wait_since"] = since
                member["last_nudged_seq"] = max(member.get("last_nudged_seq", 0), since)
                member["last_read_seq"] = max(member.get("last_read_seq", 0), since)

            sw.save_members(title, members)
            sw.save_runtime(rt)

        if not should_continue:
            return 0

    return 0


def terminate_worker_process(info: dict[str, Any]) -> None:
    """Gracefully stop child CLI and runner process groups."""
    for key in ("child_pid", "runner_pid"):
        pid = info.get(key)
        if not pid or not is_pid_alive(pid):
            continue
        try:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
        except OSError:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
    time.sleep(0.2)
    for key in ("child_pid", "runner_pid"):
        pid = info.get(key)
        if not pid or not is_pid_alive(pid):
            continue
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except OSError:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
