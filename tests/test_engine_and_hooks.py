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


