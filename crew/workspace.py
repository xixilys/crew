"""Git worktree workspace isolation (inherit / share / branch) and live diff stats."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

from .state import CrewError


def is_git_repo(path: str | Path) -> bool:
    res = subprocess.run(
        ["git", "-C", str(path), "rev-parse", "--git-dir"],
        capture_output=True,
        text=True,
    )
    return res.returncode == 0


def git_root(path: str | Path) -> str | None:
    res = subprocess.run(
        ["git", "-C", str(path), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
    )
    return res.stdout.strip() if res.returncode == 0 else None


def git_head(path: str | Path) -> str | None:
    res = subprocess.run(
        ["git", "-C", str(path), "rev-parse", "--short", "HEAD"],
        capture_output=True,
        text=True,
    )
    return res.stdout.strip() if res.returncode == 0 else None


def create_workspace(
    workspaces_dir: Path,
    swarm_id: str,
    member_name: str,
    mode: str,
    repo_path: str,
) -> dict[str, Any]:
    """Prepare worker workspace.

    Modes:
      - inherit: work directly in repo_path
      - share:   new git worktree on branch crew/<sid8>-<name>, plus uncommitted changes copied
      - branch:  new clean git worktree on branch crew/<sid8>-<name> at HEAD (no uncommitted changes)
    """
    if mode not in ("inherit", "share", "branch"):
        raise CrewError(f"workspace must be inherit, share, or branch, got {mode!r}")
    if mode == "inherit":
        return {"path": repo_path, "mode": "inherit", "branch": None, "base_commit": git_head(repo_path), "copied_dirty": True}

    root = git_root(repo_path)
    if not root:
        raise CrewError(f"workspace={mode!r} requires a git repository (not found at {repo_path}); use inherit instead")

    base_sha = git_head(root)
    target = workspaces_dir / member_name
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        shutil.rmtree(target, ignore_errors=True)

    branch = f"crew/{swarm_id[:8]}-{member_name}"
    # Delete stale branch name if it exists without a checked-out worktree
    subprocess.run(["git", "-C", root, "branch", "-D", branch], capture_output=True)
    res = subprocess.run(
        ["git", "-C", root, "worktree", "add", "-q", "-b", branch, str(target), "HEAD"],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        raise CrewError(f"failed to create {mode} worktree for {member_name}: {res.stderr.strip()}")

    copied_dirty = True
    if mode == "share":
        diff = subprocess.run(["git", "-C", root, "diff", "HEAD", "--binary"], capture_output=True).stdout
        if diff:
            applied = subprocess.run(["git", "-C", str(target), "apply"], input=diff, capture_output=True)
            copied_dirty = applied.returncode == 0
        # Also copy untracked non-ignored files? Keep lightweight: tracked diffs only so huge artifacts aren't copied.

    return {
        "path": str(target),
        "mode": mode,
        "branch": branch,
        "repo_root": root,
        "base_commit": base_sha,
        "copied_dirty": copied_dirty,
    }


def remove_workspace(ws_info: dict[str, Any] | None, *, keep_branch: bool = False) -> None:
    if not ws_info:
        return
    mode = ws_info.get("mode")
    path = ws_info.get("path")
    if mode not in ("share", "branch") or not path:
        return
    p = Path(path)
    root = ws_info.get("repo_root")
    if p.exists() and root and Path(root).exists():
        subprocess.run(["git", "-C", root, "worktree", "remove", "--force", str(p)], capture_output=True)
    if p.exists():
        shutil.rmtree(p, ignore_errors=True)
    branch = ws_info.get("branch")
    if branch and not keep_branch and root and Path(root).exists():
        subprocess.run(["git", "-C", root, "branch", "-D", branch], capture_output=True)


def diff_summary(work_path: str | None, base_commit: str | None = None) -> dict[str, Any]:
    """Return {files: [{path, added, deleted}], total_added, total_deleted, untracked: [...]}."""
    empty = {"files": [], "total_added": 0, "total_deleted": 0, "untracked": []}
    if not work_path or not Path(work_path).is_dir():
        return empty
    if not is_git_repo(work_path):
        return empty
    ref = base_commit or "HEAD"
    res = subprocess.run(
        ["git", "-C", work_path, "diff", "--numstat", ref],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        res = subprocess.run(["git", "-C", work_path, "diff", "--numstat"], capture_output=True, text=True)
    files: list[dict[str, Any]] = []
    total_add = 0
    total_del = 0
    for line in res.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        add = int(parts[0]) if parts[0].isdigit() else 0
        rem = int(parts[1]) if parts[1].isdigit() else 0
        files.append({"path": parts[2], "added": add, "deleted": rem})
        total_add += add
        total_del += rem
    untracked_res = subprocess.run(
        ["git", "-C", work_path, "ls-files", "--others", "--exclude-standard"],
        capture_output=True,
        text=True,
    )
    untracked = [l for l in untracked_res.stdout.splitlines() if l.strip()] if untracked_res.returncode == 0 else []
    return {
        "files": files,
        "total_added": total_add,
        "total_deleted": total_del,
        "untracked": untracked[:50],
    }
