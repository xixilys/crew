"""@mention and #channel parsing & visibility rules (AGY-compatible, invisible when unused)."""
from __future__ import annotations

import re
import unicodedata
from typing import Any

from .state import CrewError

MAIN = "main"
ALL = "*"
CHANNEL_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,23}$")
RESERVED_CHANNELS = {"main", "all", "here"}


def is_name_rune(ch: str) -> bool:
    return unicodedata.category(ch) in ("Nd", "Ll", "Lu", "Lt", "Lm", "Lo") or ch in "_-"


def _has_token(text: str, token: str) -> bool:
    if not token:
        return False
    pos = text.find("@")
    while pos >= 0:
        end = pos + 1 + len(token)
        before_ok = pos == 0 or not is_name_rune(text[pos - 1])
        after_ok = end >= len(text) or not is_name_rune(text[end])
        if before_ok and text.startswith(token, pos + 1) and after_ok:
            return True
        pos = text.find("@", pos + 1)
    return False


def named(text: str, member_name: str) -> bool:
    low_text = (text or "").lower()
    low_name = member_name.lower()
    if _has_token(low_text, low_name):
        return True
    m = re.fullmatch(r"(.+)-\d+", low_name)
    return bool(m) and _has_token(low_text, m[1])


def mentions(text: str, member_name: str) -> bool:
    """True if text addresses member_name directly, by shard prefix, or via @all."""
    return named(text, member_name) or named(text, "all")


def extract_mentions(text: str, member_names: list[str]) -> tuple[list[str], bool]:
    """Return (direct_targets, has_at_all) for graph & feed highlighting."""
    has_all = named(text, "all")
    targets = [n for n in member_names if named(text, n)]
    return targets, has_all


def channel_mentions(text: str) -> list[str]:
    low = (text or "").lower()
    found: list[str] = []
    pos = 0
    while (pos := low.find("@#", pos)) >= 0:
        start = pos
        pos += 2
        if start > 0 and is_name_rune(low[start - 1]):
            continue
        end = pos
        while end < len(low) and is_name_rune(low[end]):
            end += 1
        ch = low[pos:end]
        if (ch == MAIN or (CHANNEL_NAME_RE.match(ch) and ch not in RESERVED_CHANNELS)) and ch not in found:
            found.append(ch)
    return found


def validate_channel_name(name: str) -> None:
    if not name:
        raise CrewError("channel name is required")
    if name in RESERVED_CHANNELS:
        raise CrewError(f"channel {name!r} is reserved")
    if not CHANNEL_NAME_RE.match(name):
        raise CrewError(f"channel {name!r} must match [a-z][a-z0-9-]{{0,23}}")


def registry(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rebuild channel registry [{name, topic, created_by, archived}] from control rows."""
    found: dict[str, dict[str, Any]] = {}
    for row in rows:
        ctrl = row.get("control") or {}
        ch = ctrl.get("channel")
        if ctrl.get("op") == "create" and ch and ch not in found:
            found[ch] = {
                "name": ch,
                "topic": ctrl.get("topic", ""),
                "created_by": row.get("agent", "coordinator"),
                "archived": False,
            }
        elif ctrl.get("op") == "archive" and ch:
            found.setdefault(ch, {"name": ch, "topic": "", "created_by": "", "archived": True})["archived"] = True
    return list(found.values())


def stored_channels(name: str, stored: Any, rows: list[dict[str, Any]]) -> list[str] | None:
    for row in reversed(rows):
        ctrl = row.get("control") or {}
        if ctrl.get("op") in ("subscribe", "unsubscribe") and name in (ctrl.get("members") or []):
            return (ctrl.get("next") or {}).get(name)
    return stored if isinstance(stored, list) else None


def effective_channels(role: str, chosen: list[str] | None, name: str) -> list[str]:
    if isinstance(chosen, list):
        return chosen
    if role in ("coordinator", "narrator", "monitor") or re.fullmatch(r"(narrator|monitor)(-\d+)?", name):
        return [ALL]
    return []


def calls_on(
    text: str,
    name: str,
    role: str,
    chosen: list[str] | None,
    channels: list[dict[str, Any]],
) -> bool:
    """True when text mentions member directly, via @all, or via @#<subscribed active channel>."""
    if mentions(text, name):
        return True
    live = {c["name"] for c in channels if not c["archived"]}
    group = effective_channels(role, chosen, name)
    return any(c != MAIN and (ALL in group or c in group) and c in live for c in channel_mentions(text))


def sees(
    name: str,
    role: str,
    chosen: list[str] | None,
    row: dict[str, Any],
    channels: list[dict[str, Any]],
) -> bool:
    ch = row.get("channel") or MAIN
    group = effective_channels(role, chosen, name)
    return (
        ch == MAIN
        or row.get("agent") == name
        or ALL in group
        or ch in group
        or calls_on(row.get("text", ""), name, role, chosen, channels)
    )


def post_warnings(
    text: str,
    members: dict[str, dict[str, Any]],
    channels: list[dict[str, Any]],
) -> list[str]:
    """Return helpful warnings for @mentions/@#channels that reach nobody."""
    warnings: list[str] = []
    live = {c["name"]: c for c in channels}
    for ch in channel_mentions(text):
        if ch == MAIN:
            raise CrewError("use @all instead of @#main to address everyone")
        if ch not in live:
            warnings.append(f"`@#{ch}` addressed nobody (unknown channel)")
        elif live[ch]["archived"]:
            warnings.append(f"`@#{ch}` addressed nobody (archived channel)")

    low = (text or "").lower()
    pos = 0
    while (pos := low.find("@", pos)) >= 0:
        start = pos
        pos += 1
        if start > 0 and is_name_rune(low[start - 1]):
            continue
        end = pos
        while end < len(low) and is_name_rune(low[end]):
            end += 1
        tok = low[pos:end]
        if not tok or tok in ("all", "human") or low.startswith("#", pos):
            continue
        hits = [n for n in members if named("@" + tok, n)]
        if not hits:
            warnings.append(f"`@{tok}` addressed nobody (unknown member)")
        elif all(members[n].get("killed") for n in hits):
            warnings.append(f"`@{tok}` addressed nobody (killed member)")
    return warnings
