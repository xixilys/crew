"""Tests for engine lifecycle, real detached mock runner wake/resume, hooks, nesting, and atomic task leases."""
from __future__ import annotations

import time
from pathlib import Path

import pytest

from crew import drivers, engine, hooks
from crew.state import CrewError, Swarm


def _wait_until(pred, timeout=8.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.1)
    return False


def test_real_mock_worker_lifecycle_wake_and_switch(tmp_path: Path):
    res = engine.init_swarm(tmp_path, title="Mock Battle", repo=str(tmp_path))
    sid = res["swarm_id"]

    added = engine.add_worker(
        tmp_path, sid, "coordinator",
        name="coder", agent="mock", model="mock-v1", brief="Build feature A",
    )
    assert added["status"] == "added"
    assert added["runner_pid"] > 0

    # Wait for first turn to complete and park as waiting
    assert _wait_until(lambda: engine.get_status(tmp_path, sid, include_diffs=False)["members"][1]["status"] == "waiting")
    st1 = engine.get_status(tmp_path, sid, include_diffs=False)
    coder = next(m for m in st1["members"] if m["name"] == "coder")
    assert coder["turns"] == 1
    assert coder["session_id"] == "mock-coder"
    assert coder["tokens"]["input"] == 120

    # Post @coder to auto-wake it for turn 2
    posted = engine.post_message(tmp_path, sid, "coordinator", "@coder please check #1")
    assert "coder" in posted["woke"]
    assert _wait_until(lambda: next(m for m in engine.get_status(tmp_path, sid, include_diffs=False)["members"] if m["name"] == "coder")["turns"] >= 2)
    assert _wait_until(lambda: next(m for m in engine.get_status(tmp_path, sid, include_diffs=False)["members"] if m["name"] == "coder")["status"] == "waiting")

    # Switch idle model -> updates model & wakes turn 3
    sw_res = engine.switch_model(tmp_path, sid, "coordinator", "coder", "mock-v2")
    assert sw_res["model"] == "mock-v2"
    assert _wait_until(lambda: next(m for m in engine.get_status(tmp_path, sid, include_diffs=False)["members"] if m["name"] == "coder")["turns"] >= 3)
    assert _wait_until(lambda: next(m for m in engine.get_status(tmp_path, sid, include_diffs=False)["members"] if m["name"] == "coder")["status"] == "waiting")

    # Kill worker
    killed = engine.kill_worker(tmp_path, sid, "coordinator", "coder")
    assert killed["targets"] == ["coder"]
    st_end = engine.get_status(tmp_path, sid, include_diffs=False)
    assert next(m for m in st_end["members"] if m["name"] == "coder")["killed"] is True


def test_hooks_pointer_injection_and_stop_guard_all_hosts(tmp_path: Path):
    sid = engine.init_swarm(tmp_path, title="Hook Test", repo=str(tmp_path))["swarm_id"]
    engine.add_worker(tmp_path, sid, "coordinator", name="w", agent="claude", model="sonnet", brief="Do task", no_launch=True)
    engine.post_message(tmp_path, sid, "coordinator", "@w urgent constraint", no_wake=True)

    # Claude UserPromptSubmit gets inbox + head hook
    out_c = hooks.handle_hook("claude", tmp_path, sid, "w", {"hook_event_name": "UserPromptSubmit"})
    ctx = out_c["hookSpecificOutput"]["additionalContext"]
    assert "[swarm] new board message" in ctx
    assert "[board] the latest message is #2" in ctx

    # Stop blocked because #2 calling on w is unread
    stop_c = hooks.handle_hook("claude", tmp_path, sid, "w", {"hook_event_name": "Stop"})
    assert stop_c["decision"] == "block"

    # AGY Stop uses decision:"continue" and PreInvocation uses injectSteps
    engine.post_message(tmp_path, sid, "coordinator", "@w another message", no_wake=True)
    pre_agy = hooks.handle_hook("agy", tmp_path, sid, "w", {"hookEventName": "PreInvocation"})
    assert "injectSteps" in pre_agy
    stop_agy = hooks.handle_hook("agy", tmp_path, sid, "w", {"hookEventName": "Stop"})
    assert stop_agy["decision"] == "continue"

    # After reading board, Stop passes cleanly
    engine.read_board(tmp_path, sid, "w", since=0)
    assert hooks.handle_hook("claude", tmp_path, sid, "w", {"hook_event_name": "Stop"}) == {}


def test_claude_driver_always_disallows_agent_and_nesting_cap(tmp_path: Path):
    sid = engine.init_swarm(tmp_path, title="Guard Test", repo=str(tmp_path))["swarm_id"]
    sw = Swarm(tmp_path, sid)
    argv, _, _ = drivers.build_local_invocation(
        sw=sw, name="w", agent="claude", model="sonnet", effort="medium",
        workdir=tmp_path, prompt="hi", session_id=None, fork_session_id=None, crew_bin="crew",
    )
    assert "--disallowedTools" in argv
    assert argv[argv.index("--disallowedTools") + 1] == "Agent"

    # AGY must attach prompt immediately after -p, and hooks.json must have strict keys only
    agy_argv, _, agy_hook = drivers.build_local_invocation(
        sw=sw, name="g", agent="agy", model="gemini-2.5-flash", effort=None,
        workdir=tmp_path, prompt="hello world", session_id=None, fork_session_id=None, crew_bin="crew",
    )
    assert agy_argv[-2:] == ["-p", "hello world"]
    assert agy_hook is not None and agy_hook.is_file()
    import json
    assert list(json.loads(agy_hook.read_text()).keys()) == ["crew-swarm"]
    hooks.cleanup_agy_hooks(agy_hook)
    assert not agy_hook.exists()

    # Depth 1 -> worker adds Depth 2 helper -> Depth 2 cannot add Depth 3
    engine.add_worker(tmp_path, sid, "coordinator", name="lead", agent="mock", brief="lead", no_launch=True)
    engine.add_worker(tmp_path, sid, "lead", name="helper", agent="mock", brief="help", no_launch=True)
    with pytest.raises(CrewError, match="nesting depth limit"):
        engine.add_worker(tmp_path, sid, "helper", name="deep", agent="mock", brief="too deep", no_launch=True)


def test_atomic_task_leases_and_deps(tmp_path: Path, monkeypatch):
    t_now = [1000.0]
    monkeypatch.setenv("CREW_NOW", str(t_now[0]))
    sid = engine.init_swarm(tmp_path, title="Task Leases", repo=str(tmp_path))["swarm_id"]
    t1 = engine.task_op(tmp_path, sid, "coordinator", "add", title="Step 1")["task"]
    t2 = engine.task_op(tmp_path, sid, "coordinator", "add", title="Step 2", deps=[t1["id"]])["task"]

    # Blocked by unfinished dep
    with pytest.raises(CrewError, match="unfinished deps"):
        engine.task_op(tmp_path, sid, "w1", "claim", task_id=t2["id"])

    # w1 claims t1 with 60s lease -> w2 rejected while active
    engine.task_op(tmp_path, sid, "w1", "claim", task_id=t1["id"], ttl_sec=60)
    with pytest.raises(CrewError, match="leased by @w1"):
        engine.task_op(tmp_path, sid, "w2", "claim", task_id=t1["id"], ttl_sec=60)

    # After lease expires -> w2 atomically takes over
    monkeypatch.setenv("CREW_NOW", "1065.0")
    claimed = engine.task_op(tmp_path, sid, "w2", "claim", task_id=t1["id"], ttl_sec=60)["task"]
    assert claimed["owner"] == "w2"

    # Complete t1 -> t2 unblocks
    engine.task_op(tmp_path, sid, "w2", "done", task_id=t1["id"])
    claimed2 = engine.task_op(tmp_path, sid, "w2", "claim", task_id=t2["id"])["task"]
    assert claimed2["status"] == "claimed"


def test_check_stall_and_kill_all(tmp_path: Path):
    sid = engine.init_swarm(tmp_path, title="Stall Test", repo=str(tmp_path))["swarm_id"]
    engine.add_worker(tmp_path, sid, "coordinator", name="a", agent="mock", brief="A", no_launch=True)
    engine.add_worker(tmp_path, sid, "coordinator", name="b", agent="mock", brief="B", no_launch=True)
    engine.post_message(tmp_path, sid, "coordinator", "@a wake up", no_wake=True)
    stall = engine.check_stall(tmp_path, sid)
    assert stall["stalled"] is True
    assert any(i["kind"] == "unanswered_mention" and i["member"] == "a" for i in stall["issues"])

    res = engine.kill_worker(tmp_path, sid, "coordinator", "", kill_all=True)
    assert sorted(res["targets"]) == ["a", "b"]


def test_notify_orca_coordinator_doorbell(tmp_path: Path, monkeypatch):
    log_file = tmp_path / "orca_calls.log"
    fake_orca = tmp_path / "fake_orca.py"
    fake_orca.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        f"with open({str(log_file)!r}, 'a') as f: f.write(json.dumps(args) + '\\n')\n"
        "if args[:2] == ['bot', 'chats']:\n"
        "    print(json.dumps({'ok': True, 'result': {'chats': [{'id': '00000000-test', 'home': True, 'closed': False}]}}))\n"
        "else:\n"
        "    print(json.dumps({'ok': True}))\n"
    )
    fake_orca.chmod(0o755)
    monkeypatch.setenv("CREW_ORCA", str(fake_orca))

    sid = engine.init_swarm(tmp_path, title="Coordinator Pilot", repo=str(tmp_path), notify_orca="bot:Lead")["swarm_id"]
    engine.add_worker(tmp_path, sid, "coordinator", name="w1", agent="mock", brief="work", no_launch=True)
    engine.add_worker(tmp_path, sid, "coordinator", name="w2", agent="mock", brief="review", no_launch=True)

    # Worker-to-worker post should NOT wake Orca coordinator
    engine.post_message(tmp_path, sid, "w1", "@w2 please check my diff", no_wake=False)
    assert not log_file.exists()

    # Worker posting @coordinator MUST resolve bot:Lead Home chat and call `orca agent send`
    res = engine.post_message(tmp_path, sid, "w2", "@coordinator all checks passed", no_wake=False)
    assert res["orca_notify"]["ok"] is True
    assert res["orca_notify"]["target"] == "orca_session_id:00000000-test"
    calls = log_file.read_text().strip().splitlines()
    assert len(calls) == 2
    assert '"bot", "chats"' in calls[0]
    assert '"agent", "send", "orca_session_id:00000000-test"' in calls[1]


def test_demo_seeder(tmp_path: Path):
    from crew import demo
    res = demo.seed_demo_swarm(tmp_path, swarm_id="demo-unit")
    assert res["status"] == "demo_ready"
    st = engine.get_status(tmp_path, "demo-unit")
    assert st["head"] >= 10
    assert len(st["members"]) == 5
    assert len(st["tasks"]) == 4


def test_codex_cumulative_and_agy_cache_read_token_accounting(tmp_path: Path):
    # 1. AGY: input_tokens is uncached, cache_read_tokens is cached -> normalized input = uncached + cached
    agy_line = '{"event":"step_update","step_update":{"conversation_id":"c1","state":"DONE","step_type":"agent_response","usage":{"input_tokens":3000,"cache_read_tokens":27000,"output_tokens":500,"thinking_tokens":200}}}'
    parsed_agy = drivers.parse_stream_line("agy", agy_line)
    assert parsed_agy["usage_delta"] == {"input_tokens": 30000, "cached_tokens": 27000, "output_tokens": 500, "thinking_tokens": 200}

    # 2. Codex: turn.completed emits session-cumulative totals -> must NOT triangularly sum across turns
    codex_t1 = '{"type":"turn.completed","usage":{"input_tokens":40000,"cached_input_tokens":20000,"output_tokens":400,"reasoning_output_tokens":300}}'
    p1 = drivers.parse_stream_line("codex", codex_t1)
    assert p1["session_usage_total"] == {"input_tokens": 40000, "cached_tokens": 20000, "output_tokens": 400, "thinking_tokens": 300}

    # 3. End-to-end --parked worker: stays at 0 turns until @mentioned, then wakes on first mention
    sid = engine.init_swarm(tmp_path, title="Parked Test", repo=str(tmp_path))["swarm_id"]
    engine.add_worker(tmp_path, sid, "coordinator", name="rev", agent="mock", brief="Review on demand", parked=True)
    st0 = engine.get_status(tmp_path, sid, include_diffs=False)
    rev0 = next(m for m in st0["members"] if m["name"] == "rev")
    assert rev0["status"] == "waiting" and rev0["turns"] == 0

    posted = engine.post_message(tmp_path, sid, "coordinator", "@rev please inspect #1")
    assert "rev" in posted["woke"]
    assert _wait_until(lambda: next(m for m in engine.get_status(tmp_path, sid, include_diffs=False)["members"] if m["name"] == "rev")["turns"] >= 1)
    assert _wait_until(lambda: next(m for m in engine.get_status(tmp_path, sid, include_diffs=False)["members"] if m["name"] == "rev")["status"] == "waiting")


def test_archive_frees_capacity_preserves_branch_and_guards_dirty(tmp_path: Path, monkeypatch):
    import subprocess
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t.dev"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
    (repo / "a.txt").write_text("v1\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)

    monkeypatch.setattr(engine, "MAX_LIVE_WORKERS", 2)
    root = tmp_path / "crew"
    sid = engine.init_swarm(root, title="Archive Cap Test", repo=str(repo))["swarm_id"]

    w1 = engine.add_worker(root, sid, "coordinator", name="w1", agent="mock", workspace_mode="branch", brief="t1", no_launch=True)
    w2 = engine.add_worker(root, sid, "coordinator", name="w2", agent="mock", workspace_mode="branch", brief="t2", no_launch=True)
    # 3rd worker blocked by cap
    with pytest.raises(CrewError, match="archive"):
        engine.add_worker(root, sid, "coordinator", name="w3", agent="mock", brief="t3", no_launch=True)

    # Commit inside w1 worktree (clean), leave uncommitted edit inside w2 (dirty)
    p1, p2 = Path(w1["workspace"]), Path(w2["workspace"])
    (p1 / "a.txt").write_text("v2-committed\n")
    subprocess.run(["git", "-C", str(p1), "commit", "-qam", "w1 commit"], check=True)
    (p2 / "dirty.txt").write_text("uncommitted\n")

    # Archive clean w1: removes worktree dir, preserves branch, frees capacity
    ar1 = engine.archive_worker(root, sid, "coordinator", "w1")
    assert ar1["targets"] == ["w1"] and ar1["branches_preserved"] is True
    assert not p1.exists()
    branches = subprocess.run(["git", "-C", str(repo), "branch", "--list", w1["branch"]], capture_output=True, text=True).stdout
    assert w1["branch"] in branches

    # Archived worker must NOT wake on @all
    p_all = engine.post_message(root, sid, "coordinator", "@all ping", no_wake=True)
    assert "w1" not in p_all["notified"] and "w2" in p_all["notified"]

    # Now wave-2 worker w3 succeeds because w1 freed its slot!
    engine.add_worker(root, sid, "coordinator", name="w3", agent="mock", brief="t3", no_launch=True)

    # Archive dirty w2 without --force: preserves dirty checkout directory!
    ar2 = engine.archive_worker(root, sid, "coordinator", "w2")
    assert "w2" in ar2.get("worktree_kept_dirty", [])
    assert p2.exists()

    # Unarchive w1 brings it back to waiting
    engine.unarchive_worker(root, sid, "coordinator", "w1")
    st = engine.get_status(root, sid, include_diffs=False)
    m_w1 = next(m for m in st["members"] if m["name"] == "w1")
    assert m_w1["status"] == "waiting" and m_w1["archived"] is False


def test_readonly_sandbox_lockless_status_read_and_check_stall(tmp_path: Path):
    import os
    root = tmp_path / "crew"
    sid = engine.init_swarm(root, title="RO Sandbox", repo=str(tmp_path))["swarm_id"]
    engine.add_worker(root, sid, "coordinator", name="dev", agent="mock", brief="work", no_launch=True)
    engine.post_message(root, sid, "coordinator", "@dev hello", no_wake=True)
    engine.task_op(root, sid, "coordinator", "add", task_id="t1", title="verify ro")

    sw = Swarm(root, sid)
    lock_file = sw.dir / ".crew.lock"
    # Make lock file and swarm dir strictly read-only (0555 / 0444)
    if lock_file.exists():
        os.chmod(lock_file, 0o444)
    os.chmod(sw.dir, 0o555)
    try:
        st = engine.get_status(root, sid, include_diffs=False)
        assert st["head"] == 2
        stall = engine.check_stall(root, sid)
        assert isinstance(stall["issues"], list)
        rd = engine.read_board(root, sid, "dev", since=0)
        assert len(rd["messages"]) >= 2
        assert rd.get("cursor_persisted") is False
        tasks = engine.task_op(root, sid, "dev", "list")
        assert len(tasks["tasks"]) == 1
        chs = engine.channel_op(root, sid, "dev", "list")
        assert chs["channels"][0]["name"] == "main"
    finally:
        os.chmod(sw.dir, 0o755)
        if lock_file.exists():
            os.chmod(lock_file, 0o644)


def test_dsh_driver_parser_invocation_and_offpeak_guard(tmp_path: Path, monkeypatch):
    from crew import quota
    # Stream JSON parser
    p_sid = drivers.parse_stream_line("dsh", '{"type":"session","sessionId":"session-abc"}')
    assert p_sid["session_id"] == "session-abc"
    p_u = drivers.parse_stream_line("dsh", '{"type":"status","phase":"step_end","usage":{"inputTokens":1200,"cachedInputTokens":900,"outputTokens":80}}')
    assert p_u["usage_delta"] == {"input_tokens": 1200, "cached_tokens": 900, "output_tokens": 80}
    p_err = drivers.parse_stream_line("dsh", '{"type":"final","sessionId":"session-abc","reason":{"kind":"error","error":{"message":"boom"}},"text":""}')
    assert p_err["events"][0]["type"] == "error" and "boom" in p_err["events"][0]["text"]

    # Local + remote invocation with policy.toml dsh_provider
    pol = tmp_path / "policy.toml"
    pol.write_text('dsh_provider = "custom-gw"\ndsh_default_model = "deepseek/deepseek-flash"\ndeepseek_beijing_offpeak = true\n')
    sw = Swarm(tmp_path, "dsh-test")
    sw.create(title="DSH", repo=str(tmp_path))
    argv, _, _ = drivers.build_local_invocation(
        sw=sw, name="ds1", agent="dsh", model=None, effort="high",
        workdir=tmp_path, prompt="hi", session_id="session-1", fork_session_id=None, crew_bin="crew",
    )
    assert argv[:3] == ["dsh", "--profile", "headless"]
    assert "--patch" in argv and "--session-id" in argv and "session-1" in argv
    patch_file = Path(argv[argv.index("--patch") + 1])
    patch_txt = patch_file.read_text()
    assert "provider: custom-gw" in patch_txt and "model: deepseek/deepseek-flash" in patch_txt and "reasoningEffort: high" in patch_txt

    r_argv = drivers.build_remote_ssh_invocation(
        sw=sw, name="ds1", agent="dsh", model="deepseek/deepseek-flash", effort="low",
        host="gpu-box", remote_cwd="/srv/repo", prompt="hi", session_id=None, mac_alias="mac", mac_crew_bin="crew",
    )
    assert r_argv[0] == "ssh" and "dsh --profile headless --patch" in r_argv[-1]

    # Off-peak guard fires on dsh during peak hours
    monkeypatch.setattr(quota, "deepseek_offpeak", lambda stamp=None: {"offpeak": False, "beijing_time": "10:00 CST", "reason": "peak"})
    monkeypatch.delenv("CREW_ALLOW_DEEPSEEK_PEAK", raising=False)
    with pytest.raises(CrewError, match="off-peak"):
        quota.check_safety("dsh", None, host="wsl", root=tmp_path)


def test_configurable_stuck_sec_and_per_worker_override(tmp_path: Path):
    import os
    from crew.state import now
    root = tmp_path / "crew"
    sid = engine.init_swarm(root, title="Stuck Test", repo=str(tmp_path))["swarm_id"]
    engine.add_worker(root, sid, "coordinator", name="sim", agent="mock", brief="run sim", no_launch=True, stuck_sec=3600)
    engine.add_worker(root, sid, "coordinator", name="std", agent="mock", brief="std", no_launch=True)

    sw = Swarm(root, sid)
    with sw.lock():
        rt = sw.load_runtime()
        # Simulate live runner (own PID) silent for 750s (> old 600s, < new 1800s)
        for mn in ("sim", "std"):
            rt["members"][mn]["runner_pid"] = os.getpid()
            rt["members"][mn]["last_event_at"] = now() - 750
        sw.save_runtime(rt)

    # Under new 1800s default, neither is falsely flagged stuck at 750s
    c1 = engine.check_stall(root, sid)
    assert c1["states"]["std"] == "working" and c1["states"]["sim"] == "working"

    # Explicit idle_sec=600 flags std, while sim (per-worker stuck_sec=3600) stays working!
    c2 = engine.check_stall(root, sid, idle_sec=600)
    assert c2["states"]["std"] == "stuck"
    assert c2["states"]["sim"] == "working"


def test_remote_worktree_requires_remote_cwd_for_share(tmp_path: Path):
    from crew import workspace
    with pytest.raises(CrewError, match="remote-cwd"):
        workspace.create_remote_workspace("gpu-box", "abcd1234", "w1", "share", "")



