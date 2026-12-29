"""Tests for AGY-isomorphic state, channels/@mentions, git worktrees, and live quotas."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from crew import channels, quota, workspace
from crew.state import CrewError, Swarm, gojson, list_swarms, validate_member_name


def test_state_agy_isomorphic_format(tmp_path: Path):
    sw = Swarm(tmp_path, "11111111-2222-3333-4444-555555555555")
    sw.create(model="gemini-2.5-pro", title="Test Swarm", repo=str(tmp_path))
    meta = json.loads((sw.dir / "swarm.json").read_text())
    assert meta["version"] == 1
    assert meta["backend"] == "local"
    assert meta["swarm_id"] == "11111111-2222-3333-4444-555555555555"

    row = sw.append("coordinator", "a & b <c> > d", kind="brief")
    assert row["seq"] == 1
    raw_line = (sw.dir / "board.jsonl").read_text().strip()
    assert "\\u0026" in raw_line and "\\u003c" in raw_line and "\\u003e" in raw_line
    assert len(list_swarms(tmp_path)) == 1


def test_validate_member_name():
    validate_member_name("worker-1")
    validate_member_name("a_b_c")
    for bad in ("", "all", "coordinator", "coordinator-2", "human", "Upper", "-bad", "a" * 25):
        with pytest.raises(CrewError):
            validate_member_name(bad)


def test_mentions_and_channels():
    assert channels.named("@coder please check", "coder")
    assert channels.named("hi @CODER.", "coder")
    assert not channels.named("email foo@coder.com", "coder")
    assert channels.named("@shard do work", "shard-2")
    assert channels.mentions("@all sync up", "coder")
    assert channels.channel_mentions("ping @#backend and @#frontend") == ["backend", "frontend"]

    rows = [
        {"seq": 1, "agent": "coordinator", "text": "created #backend", "channel": "backend",
         "control": {"op": "create", "channel": "backend", "topic": "API"}},
        {"seq": 2, "agent": "coordinator", "text": "sub", "channel": "backend",
         "control": {"op": "subscribe", "channel": "backend", "members": ["api"], "prev": {"api": None}, "next": {"api": ["backend"]}}},
    ]
    reg = channels.registry(rows)
    assert len(reg) == 1 and reg[0]["name"] == "backend"
    chosen_api = channels.stored_channels("api", None, rows)
    chosen_ui = channels.stored_channels("ui", None, rows)
    assert channels.calls_on("@#backend check", "api", "worker", chosen_api, reg)
    assert not channels.calls_on("@#backend check", "ui", "worker", chosen_ui, reg)
    assert channels.calls_on("@#backend check", "coordinator", "coordinator", None, reg)

    msg_backend = {"seq": 3, "agent": "api", "text": "internal", "channel": "backend"}
    assert channels.sees("api", "worker", chosen_api, msg_backend, reg)
    assert not channels.sees("ui", "worker", chosen_ui, msg_backend, reg)
    assert channels.sees("coordinator", "coordinator", None, msg_backend, reg)

    with pytest.raises(CrewError):
        channels.post_warnings("@#main hi", {"coordinator": {}}, reg)
    warns = channels.post_warnings("@ghost @#nope hi", {"coordinator": {}, "dead": {"killed": True}}, reg)
    assert any("@ghost" in w for w in warns)
    assert any("@#nope" in w for w in warns)


def test_git_worktree_share_branch_and_diff(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t.dev"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
    (repo / "app.py").write_text("x = 1\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)

    # Create uncommitted edit in main repo
    (repo / "app.py").write_text("x = 2\n")

    ws_dir = tmp_path / "ws"
    share_ws = workspace.create_workspace(ws_dir, "abcd1234-0000", "w-share", "share", str(repo))
    assert (Path(share_ws["path"]) / "app.py").read_text() == "x = 2\n"

    branch_ws = workspace.create_workspace(ws_dir, "abcd1234-0000", "w-branch", "branch", str(repo))
    assert (Path(branch_ws["path"]) / "app.py").read_text() == "x = 1\n"

    # Edit inside branch worktree and verify diff_summary
    (Path(branch_ws["path"]) / "app.py").write_text("x = 1\ny = 2\nz = 3\n")
    (Path(branch_ws["path"]) / "new.txt").write_text("hello\n")
    diff = workspace.diff_summary(branch_ws["path"], branch_ws["base_commit"])
    assert diff["total_added"] == 2
    assert diff["total_deleted"] == 0
    assert "new.txt" in diff["untracked"]

    # Remove worktree with keep_branch=True and verify branch remains
    workspace.remove_workspace(branch_ws, keep_branch=True)
    assert not Path(branch_ws["path"]).exists()
    branches = subprocess.run(["git", "-C", str(repo), "branch"], capture_output=True, text=True).stdout
    assert branch_ws["branch"] in branches

    workspace.remove_workspace(share_ws, keep_branch=False)
    branches2 = subprocess.run(["git", "-C", str(repo), "branch"], capture_output=True, text=True).stdout
    assert share_ws["branch"] not in branches2


def test_quota_parsing_and_guardrails(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("CREW_ALLOW_DEEPSEEK_PEAK", raising=False)
    policy_file = tmp_path / "policy.toml"
    policy_file.write_text(
        'exclude_agents = ["blocked-bot"]\n'
        'exclude_model_prefixes = ["legacy/", "restricted/gpt"]\n'
        'exclude_host_models = ["remote:agy:claude"]\n'
        'deepseek_beijing_offpeak = true\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("CREW_POLICY", str(policy_file))

    # Optional policy.toml guardrails
    with pytest.raises(CrewError):
        quota.check_safety("blocked-bot", "v1", root=tmp_path)
    with pytest.raises(CrewError):
        quota.check_safety("codex", "restricted/gpt-5", root=tmp_path)
    with pytest.raises(CrewError):
        quota.check_safety("agy", "claude-sonnet", host="remote", root=tmp_path)
    # Normal models pass freely
    quota.check_safety("codex", "gpt-5-codex", root=tmp_path)

    # Off-peak vs peak check (CST = UTC+8)
    peak_ts = datetime(2026, 12, 11, 10, 30, tzinfo=timezone(timedelta(hours=8))).timestamp()
    assert quota.deepseek_offpeak(peak_ts)["offpeak"] is False
    off_ts = datetime(2026, 12, 11, 20, 0, tzinfo=timezone(timedelta(hours=8))).timestamp()
    assert quota.deepseek_offpeak(off_ts)["offpeak"] is True

    # Live snapshot parsing
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    snap = tmp_path / "snap.json"
    snap.write_text(json.dumps([
        {"provider": "codex", "plan": "plus", "at": now_iso, "windows": [
            {"name": "5 hours", "used": 10}, {"name": "7 days", "used": 25}, {"name": "7 days", "used": 40},
        ]},
        {"provider": "claude", "plan": "MAX", "at": now_iso, "windows": [
            {"name": "Claude 5 hours", "used": 20}, {"name": "Claude 7 days", "used": 30},
        ]},
    ]))
    vg = tmp_path / "vg"
    vg.mkdir()
    (vg / "agy-quota.json").write_text(json.dumps({
        "updated_at": now_iso,
        "pools": {"gemini": {"5h": {"remaining_fraction": 0.9}, "weekly": {"remaining_fraction": 0.8}}},
    }))
    q = quota.read_live_quotas(snapshot_path=snap, vibegauge_dir=vg, root=tmp_path)
    by_id = {p["id"]: p for p in q["pools"]}
    assert by_id["codex:plus"]["windows"]["weekly"]["remaining_pct"] == 60.0
    assert by_id["agy-local:gemini"]["windows"]["weekly"]["remaining_pct"] == 80.0


def test_cli_import_does_not_load_web_server_stack():
    code = (
        "import sys, crew.cli; "
        "print(','.join(m for m in ('crew.server', 'crew.demo', 'http.server', 'urllib.request') if m in sys.modules))"
    )
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, check=True)
    assert res.stdout.strip() == ""
