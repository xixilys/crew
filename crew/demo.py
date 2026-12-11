"""Zero-API-key demo seeder (`crew demo`) for instant Web Board UI exploration & screenshots."""
from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from . import engine
from .state import Swarm, utc


def seed_demo_swarm(root: Path, swarm_id: str | None = None) -> dict[str, Any]:
    """Populate a realistic multi-agent demo swarm (Claude + Codex + AGY + pi@gpu-box) with zero API calls."""
    sid = swarm_id or f"demo-{uuid.uuid4().hex[:8]}"
    res = engine.init_swarm(root, title="KV-Cache Engine Refactor", repo="/workspace/kv-engine", swarm_id=sid)
    engine.channel_op(root, sid, "coordinator", "create", name="verify", topic="Cross-family diff & benchmark verification")
    engine.task_op(root, sid, "coordinator", "add", task_id="t1", title="Implement block-aligned paged eviction in cache/paged.py")
    engine.task_op(root, sid, "coordinator", "add", task_id="t2", title="Add lock-free radix prefix lookup in cache/radix.py")
    engine.task_op(root, sid, "coordinator", "add", task_id="t3", title="Run 32K stress benchmark on remote gpu-box", deps=["t1", "t2"])
    engine.task_op(root, sid, "coordinator", "add", task_id="t4", title="Cross-family diff & invariant audit", deps=["t1", "t2", "t3"])

    engine.add_worker(
        root, sid, "coordinator", name="paged-dev", agent="codex", model="gpt-5-codex",
        workspace_mode="inherit", no_launch=True,
        brief="Claim t1. Implement O(1) block-aligned paged eviction in cache/paged.py with unit tests, then ping @auditor.",
    )
    engine.add_worker(
        root, sid, "coordinator", name="radix-dev", agent="agy", model="gemini-2.5-pro",
        workspace_mode="inherit", no_launch=True,
        brief="Claim t2. Implement radix prefix tree sharing in cache/radix.py without mutating frozen blocks, then ping @auditor.",
    )
    engine.add_worker(
        root, sid, "coordinator", name="gpu-bench", agent="pi", model="deepseek/deepseek-chat",
        host="gpu-box", remote_cwd="/srv/kv-engine", no_launch=True,
        brief="Wait for t1 & t2, then claim t3 and run the 32K throughput & memory regression suite on gpu-box.",
    )
    engine.add_worker(
        root, sid, "coordinator", name="auditor", agent="claude", model="sonnet",
        channels_list=["verify"], no_launch=True,
        brief="Read-only cross-family auditor. Inspect diffs from @paged-dev and @radix-dev, verify @gpu-bench numbers, and report verdict to @coordinator in #verify.",
    )

    engine.task_op(root, sid, "paged-dev", "claim", task_id="t1")
    engine.task_op(root, sid, "radix-dev", "claim", task_id="t2")

    engine.post_message(
        root, sid, "paged-dev",
        "@auditor @gpu-bench t1 complete on branch `crew/demo-paged-dev`: implemented O(1) free-list eviction in `cache/paged.py` (+148/-22) and added 9 edge-case tests (`pytest`: 24 passed, 0 failed).",
        no_wake=True,
    )
    engine.task_op(root, sid, "paged-dev", "done", task_id="t1")

    engine.post_message(
        root, sid, "radix-dev",
        "@auditor @gpu-bench t2 complete on branch `crew/demo-radix-dev`: lock-free prefix trie in `cache/radix.py` (+184/-15), zero copy-on-read allocations (`pytest`: 19 passed, 0 failed).",
        no_wake=True,
    )
    engine.task_op(root, sid, "radix-dev", "done", task_id="t2")

    engine.task_op(root, sid, "gpu-bench", "claim", task_id="t3")
    engine.post_message(
        root, sid, "gpu-bench",
        "@auditor t3 benchmark on `gpu-box` (A100 80GB): merged #6 + #7 — 32K context prefill latency 412ms -> 168ms (-59.2%), peak VRAM 19.4 GiB -> 11.8 GiB, bit-exact logits diff max=0.0.",
        no_wake=True,
    )
    engine.task_op(root, sid, "gpu-bench", "done", task_id="t3")

    engine.task_op(root, sid, "auditor", "claim", task_id="t4")
    engine.post_message(
        root, sid, "auditor",
        "@paged-dev Catch in #6 (`cache/paged.py:114`): when `refcount` hits 0 during an in-flight prefix pin from @radix-dev, eviction can race if `pin_count` isn't checked first. Please guard `pin_count == 0`.",
        channel="verify", no_wake=True,
    )
    engine.post_message(
        root, sid, "paged-dev",
        "@auditor Good catch on #9 — added `pin_count == 0` guard + regression test `test_pinned_block_not_evicted` (`pytest`: 25 passed, 0 failed).",
        no_wake=True,
    )
    engine.post_message(
        root, sid, "auditor",
        "@coordinator Cross-family audit PASSED for #6, #7, #8, #10. Combined suite: 44 passed, 0 failed. Zero race on pinned eviction, clean diffs, ready to merge.",
        channel="verify", no_wake=True,
    )
    engine.task_op(root, sid, "auditor", "done", task_id="t4")

    engine.post_message(
        root, sid, "human",
        "@auditor Great catch on the pin_count race in #9. Ship the merged branch to staging once ready.",
        no_wake=True,
    )

    # Enrich realistic telemetry, diffs, and tool timelines for UI showcase
    sw = Swarm(root, sid)
    with sw.lock():
        title, members = sw.load_members()
        rt = sw.load_runtime()
        m_rt = rt["members"]
        stats_map = {
            "paged-dev": {
                "turns": 2, "steps": 9, "duration_sec": 44.2, "session_id": "codex-019c8e11",
                "workspace_mode": "share", "branch": "crew/demo-paged-dev",
                "tokens": {"input": 298400, "cached": 269100, "output": 4120, "thinking": 1840, "cost_usd": 0.0},
                "last_read_seq": 10,
                "diff": {"files": [{"path": "cache/paged.py", "added": 102, "deleted": 22}, {"path": "tests/test_paged.py", "added": 64, "deleted": 0}], "total_added": 166, "total_deleted": 22, "untracked": []},
            },
            "radix-dev": {
                "turns": 2, "steps": 11, "duration_sec": 38.6, "session_id": "agy-7741a9c2",
                "workspace_mode": "share", "branch": "crew/demo-radix-dev",
                "tokens": {"input": 342900, "cached": 308200, "output": 6210, "thinking": 3100, "cost_usd": 0.0},
                "last_read_seq": 8,
                "diff": {"files": [{"path": "cache/radix.py", "added": 134, "deleted": 15}, {"path": "tests/test_radix.py", "added": 50, "deleted": 0}], "total_added": 184, "total_deleted": 15, "untracked": []},
            },
            "gpu-bench": {
                "turns": 1, "steps": 6, "duration_sec": 62.5, "session_id": "pi-4490d2fe",
                "workspace_mode": "inherit", "branch": None,
                "tokens": {"input": 118200, "cached": 96400, "output": 1950, "thinking": 620, "cost_usd": 0.04},
                "last_read_seq": 8,
                "diff": {"files": [], "total_added": 0, "total_deleted": 0, "untracked": []},
            },
            "auditor": {
                "turns": 3, "steps": 14, "duration_sec": 51.8, "session_id": "claude-8a3f92d1",
                "workspace_mode": "inherit", "branch": None,
                "tokens": {"input": 412600, "cached": 374100, "output": 3890, "thinking": 910, "cost_usd": 0.19},
                "last_read_seq": 12,
                "diff": {"files": [], "total_added": 0, "total_deleted": 0, "untracked": []},
            },
        }
        for mn, cfg in stats_map.items():
            members[mn]["workspace_mode"] = cfg["workspace_mode"]
            members[mn]["last_read_seq"] = cfg["last_read_seq"]
            members[mn]["wake_mode"] = "mentions"
            m_rt[mn].update({
                "turns": cfg["turns"],
                "steps": cfg["steps"],
                "duration_sec": cfg["duration_sec"],
                "session_id": cfg["session_id"],
                "tokens": cfg["tokens"],
                "demo_diff": cfg["diff"],
                "has_started": True,
                "workspace_info": {"mode": cfg["workspace_mode"], "branch": cfg["branch"], "path": f"/workspace/kv-engine/.worktrees/{mn}" if cfg["branch"] else "/workspace/kv-engine"},
            })
        members["coordinator"]["last_read_seq"] = 12
        members["coordinator"]["wake_mode"] = "mentions"
        sw.save_members(title, members)
        sw.save_runtime(rt)

    # Seed crisp tool timelines for member drawers
    demo_events = {
        "paged-dev": [
            {"type": "turn_start", "turn": 1, "agent": "codex", "model": "gpt-5-codex", "host": "local", "reason": "initial brief"},
            {"type": "tool", "name": "bash", "summary": "crew task claim t1", "exit_code": 0},
            {"type": "tool", "name": "edit", "summary": "cache/paged.py (+102/-22)"},
            {"type": "tool", "name": "bash", "summary": "pytest -q tests/test_paged.py -> 24 passed", "exit_code": 0},
            {"type": "tool", "name": "bash", "summary": "crew post '@auditor @gpu-bench t1 complete...'", "exit_code": 0},
            {"type": "turn_end", "exit_code": 0, "duration_sec": 29.4, "input_tokens": 184200, "cached_tokens": 162000, "output_tokens": 2740},
            {"type": "turn_start", "turn": 2, "agent": "codex", "model": "gpt-5-codex", "host": "local", "reason": "board #9 from @auditor"},
            {"type": "tool", "name": "bash", "summary": "crew read --since 6", "exit_code": 0},
            {"type": "tool", "name": "edit", "summary": "cache/paged.py (add pin_count == 0 guard) + test"},
            {"type": "tool", "name": "bash", "summary": "pytest -q tests/test_paged.py -> 25 passed", "exit_code": 0},
            {"type": "turn_end", "exit_code": 0, "duration_sec": 14.8, "input_tokens": 114200, "cached_tokens": 107100, "output_tokens": 1380},
        ],
        "auditor": [
            {"type": "turn_start", "turn": 1, "agent": "claude", "model": "sonnet", "host": "local", "reason": "board #6 from @paged-dev"},
            {"type": "tool", "name": "Bash", "summary": "git diff HEAD..crew/demo-paged-dev", "exit_code": 0},
            {"type": "tool", "name": "Bash", "summary": "git diff HEAD..crew/demo-radix-dev", "exit_code": 0},
            {"type": "text", "text": "Spotted eviction race on pinned radix blocks when refcount hits 0 before pin_count check; requesting targeted guard from @paged-dev."},
            {"type": "turn_end", "exit_code": 0, "duration_sec": 28.2, "input_tokens": 238100, "cached_tokens": 211000, "output_tokens": 2410},
            {"type": "turn_start", "turn": 2, "agent": "claude", "model": "sonnet", "host": "local", "reason": "board #10 from @paged-dev"},
            {"type": "tool", "name": "Bash", "summary": "pytest -v tests/ -> 44 passed, 0 failed", "exit_code": 0},
            {"type": "text", "text": "Cross-family audit PASSED across paged + radix + gpu-bench. Notifying @coordinator in #verify."},
            {"type": "turn_end", "exit_code": 0, "duration_sec": 23.6, "input_tokens": 174500, "cached_tokens": 163100, "output_tokens": 1480},
        ],
    }
    for mn, evs in demo_events.items():
        for ev in evs:
            sw.append_event(mn, ev)

    return {"status": "demo_ready", "swarm_id": sid, "title": res["title"]}
