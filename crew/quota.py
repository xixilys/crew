"""Live quota & provider inspector with optional local ~/.crew/policy.toml guardrails."""
from __future__ import annotations

import json
import os
import shutil
import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .state import CrewError, data_dir, now

CST = timezone(timedelta(hours=8))


def _parse_ts(value: Any) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return 0.0
    return 0.0


def load_policy(root: Path | None = None) -> dict[str, Any]:
    """Load optional user policy from $CREW_POLICY or <crew_home>/policy.toml."""
    override = os.environ.get("CREW_POLICY")
    path = Path(override).expanduser() if override else ((root or data_dir()) / "policy.toml")
    if not path.is_file():
        return {}
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def deepseek_offpeak(stamp: float | None = None) -> dict[str, Any]:
    """Check whether Beijing time is inside standard off-peak API hours (optional guardrail)."""
    ts = now() if stamp is None else stamp
    dt = datetime.fromtimestamp(ts, CST)
    weekday = dt.weekday()
    hour = dt.hour
    is_weekend = weekday >= 5
    is_offpeak = is_weekend or hour < 9 or (12 <= hour < 14) or hour >= 18
    return {
        "offpeak": is_offpeak,
        "beijing_time": dt.strftime("%Y-%m-%d %H:%M CST"),
        "reason": "weekend" if is_weekend else ("off-peak window" if is_offpeak else "peak hours (workday 09-12 / 14-18 CST)"),
    }


def check_safety(
    agent: str,
    model: str | None,
    host: str = "local",
    *,
    root: Path | None = None,
) -> None:
    """Enforce optional policy.toml exclusions; otherwise leave model selection completely free."""
    policy = load_policy(root)
    if not policy:
        return
    ag = (agent or "").lower()
    mod = (model or "").lower()
    host_l = (host or "local").lower()

    for blocked in policy.get("exclude_agents") or []:
        if ag == str(blocked).lower():
            raise CrewError(f"agent {agent!r} is excluded by policy.toml")

    for pref in policy.get("exclude_model_prefixes") or []:
        if mod.startswith(str(pref).lower()):
            raise CrewError(f"model {model!r} is excluded by policy.toml (prefix {pref!r})")

    for rule in policy.get("exclude_host_models") or []:
        parts = str(rule).lower().split(":")
        if len(parts) == 3:
            r_host, r_agent, r_sub = parts
            if (r_host in ("*", host_l)) and (r_agent in ("*", ag)) and r_sub in mod:
                raise CrewError(f"model {model!r} on {host}/{agent} is excluded by policy.toml ({rule})")

    if policy.get("deepseek_beijing_offpeak"):
        if ag == "dsh" or mod.startswith("deepseek/") or "deepseek" in mod:
            op = deepseek_offpeak()
            if not op["offpeak"] and not os.environ.get("CREW_ALLOW_DEEPSEEK_PEAK"):
                raise CrewError(
                    f"DeepSeek API is restricted to off-peak hours by policy.toml (now {op['beijing_time']}, {op['reason']})"
                )


def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return default


def detect_installed_backends() -> dict[str, bool]:
    return {cmd: bool(shutil.which(cmd)) for cmd in ("claude", "codex", "agy", "pi", "dsh", "ssh")}


def read_live_quotas(
    snapshot_path: Path | None = None,
    vibegauge_dir: Path | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Read optional local quota snapshots (zero API calls) and list installed backends."""
    home = Path.home()
    snap_file = snapshot_path or Path(os.environ.get("CREW_SNAPSHOT", home / ".cache/sched-quota/quota-snapshot.json"))
    vg_dir = vibegauge_dir or Path(os.environ.get("CREW_VIBEGAUGE", home / ".config/vibegauge"))
    policy = load_policy(root)
    ts_now = now()
    pools: list[dict[str, Any]] = []

    if vg_dir.is_dir():
        for qfile in sorted(vg_dir.glob("agy-quota*.json")):
            if qfile.name.endswith(".decommissioned"):
                continue
            stem = qfile.stem.replace("agy-quota", "").lstrip("-") or "local"
            label = f"agy-{stem}"
            data = _read_json(qfile, {})
            if not data:
                continue
            top_updated = _parse_ts(data.get("updated_at"))
            for pool_name, entries in (data.get("pools") or {}).items():
                if not isinstance(entries, dict):
                    continue
                if f"{stem}:agy:{pool_name}".lower() in {str(x).lower() for x in (policy.get("exclude_host_models") or [])}:
                    continue
                windows = {}
                newest_ts = top_updated
                for wk in ("5h", "weekly"):
                    if wk in entries and isinstance(entries[wk], dict):
                        frac = entries[wk].get("remaining_fraction")
                        rec_ts = _parse_ts(entries[wk].get("recorded_at"))
                        if rec_ts > newest_ts:
                            newest_ts = rec_ts
                        if frac is not None:
                            windows[wk] = {
                                "remaining_pct": round(float(frac) * 100, 1),
                                "resets_at": entries[wk].get("reset_at"),
                            }
                age_min = round((ts_now - newest_ts) / 60, 1) if newest_ts else None
                if windows:
                    pools.append({
                        "id": f"{label}:{pool_name}",
                        "agent": "agy",
                        "host": stem,
                        "windows": windows,
                        "age_min": age_min,
                        "stale": bool(age_min is not None and age_min > 30),
                    })

    rows = _read_json(snap_file, [])
    if isinstance(rows, list):
        claude_accounts = []
        for r in rows:
            prov = str(r.get("provider") or "")
            plan = str(r.get("plan") or "")
            at = _parse_ts(r.get("at"))
            age_min = round((ts_now - at) / 60, 1) if at else None
            if prov == "codex" and "plus" in plan.lower():
                wins = {}
                for w in r.get("windows", []):
                    wn = w.get("name", "")
                    if wn in ("5 hours", "7 days"):
                        key = "5h" if "5" in wn else "weekly"
                        rem = round(max(0.0, 100.0 - float(w.get("used", 100))), 1)
                        if key not in wins or rem < wins[key]["remaining_pct"]:
                            wins[key] = {"remaining_pct": rem, "resets_at": w.get("resetsAt")}
                if wins:
                    pools.append({
                        "id": "codex:plus",
                        "agent": "codex",
                        "host": "local",
                        "windows": wins,
                        "age_min": age_min,
                        "stale": bool(age_min is not None and age_min > 30),
                    })
            elif "claude" in prov.lower() or any(k in plan.upper() for k in ("MAX", "PRO")):
                wins = {}
                for w in r.get("windows", []):
                    wn = w.get("name", "")
                    if "Claude 5 hours" in wn or wn == "5 hours":
                        wins["5h"] = {"remaining_pct": round(max(0.0, 100.0 - float(w.get("used", 100))), 1), "resets_at": w.get("resetsAt")}
                    elif "Claude 7 days" in wn or wn == "7 days":
                        wins["weekly"] = {"remaining_pct": round(max(0.0, 100.0 - float(w.get("used", 100))), 1), "resets_at": w.get("resetsAt")}
                if wins and ("claude" in prov.lower() or any("Claude" in w.get("name", "") for w in r.get("windows", []))):
                    claude_accounts.append((wins, age_min, plan or prov))

        if claude_accounts:
            fresh = [c for c in claude_accounts if c[1] is not None and c[1] <= 30]
            src = fresh or claude_accounts
            best_wins, best_age, best_plan = max(
                src,
                key=lambda item: item[0].get("weekly", {}).get("remaining_pct", 0),
            )
            pools.append({
                "id": f"claude:{best_plan.lower().replace(' ', '-')} ({len(src)}/{len(claude_accounts)} fresh)",
                "agent": "claude",
                "host": "local",
                "windows": best_wins,
                "age_min": best_age,
                "stale": bool(best_age is not None and best_age > 30),
            })

    if policy.get("deepseek_beijing_offpeak"):
        ds = deepseek_offpeak(ts_now)
        pools.append({
            "id": "deepseek:offpeak-window",
            "agent": "pi",
            "host": "local",
            "windows": {"offpeak": {"remaining_pct": 100.0 if ds["offpeak"] else 0.0, "note": ds["reason"]}},
            "age_min": 0.0,
            "stale": False,
        })

    guardrails = ["claude workers automatically pass --disallowedTools Agent (nested-agent safety)"]
    if policy.get("exclude_agents"):
        guardrails.append(f"policy.toml excluded agents: {', '.join(policy['exclude_agents'])}")
    if policy.get("exclude_model_prefixes"):
        guardrails.append(f"policy.toml excluded prefixes: {', '.join(policy['exclude_model_prefixes'])}")
    if policy.get("deepseek_beijing_offpeak"):
        guardrails.append("policy.toml: DeepSeek API restricted to off-peak hours")

    suggested = {
        "claude": ["sonnet", "opus", "haiku"],
        "codex": ["o3", "gpt-5-codex"],
        "agy": ["gemini-2.5-pro", "gemini-2.5-flash"],
        "pi": ["deepseek/deepseek-chat", "openai/gpt-4.1", "anthropic/claude-sonnet-4-5"],
        "dsh": ["deepseek/deepseek-flash"],
    }
    return {
        "updated_at": datetime.fromtimestamp(ts_now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "installed_backends": detect_installed_backends(),
        "pools": pools,
        "suggested_models": suggested,
        "guardrails": guardrails,
    }
