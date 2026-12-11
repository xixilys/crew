"""Git worktree workspace isolation (local + SSH remote: inherit / share / branch) and live diff stats."""
from __future__ import annotations

import json
import shlex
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
        "host": "local",
    }


_REMOTE_CREATE_PY = r"""
import json, os, shutil, subprocess, sys
from pathlib import Path

mode, sid, name, repo_path, wt_root = sys.argv[1:6]
if not repo_path:
    print(json.dumps({"error": f"workspace={mode!r} on remote host requires --remote-cwd (or swarm --remote-repo) pointing to a git repo"}))
    sys.exit(2)

res = subprocess.run(["git", "-C", repo_path, "rev-parse", "--show-toplevel"], capture_output=True, text=True)
if res.returncode != 0:
    print(json.dumps({"error": f"workspace={mode!r} requires a git repo on remote host (not found at {repo_path})"}))
    sys.exit(2)
root = res.stdout.strip()
sha_res = subprocess.run(["git", "-C", root, "rev-parse", "--short", "HEAD"], capture_output=True, text=True)
base_sha = sha_res.stdout.strip() if sha_res.returncode == 0 else None

base_dir = Path(os.path.expanduser(wt_root)) if wt_root else (Path.home() / ".crew" / "worktrees")
target = base_dir / sid[:8] / name
target.parent.mkdir(parents=True, exist_ok=True)
if target.exists():
    subprocess.run(["git", "-C", root, "worktree", "remove", "--force", str(target)], capture_output=True)
    shutil.rmtree(target, ignore_errors=True)

branch = f"crew/{sid[:8]}-{name}"
subprocess.run(["git", "-C", root, "branch", "-D", branch], capture_output=True)
add = subprocess.run(["git", "-C", root, "worktree", "add", "-q", "-b", branch, str(target), "HEAD"], capture_output=True, text=True)
if add.returncode != 0:
    print(json.dumps({"error": f"failed to create remote {mode} worktree for {name}: {add.stderr.strip()}"}))
    sys.exit(2)

copied_dirty = True
if mode == "share":
    diff = subprocess.run(["git", "-C", root, "diff", "HEAD", "--binary"], capture_output=True).stdout
    if diff:
        applied = subprocess.run(["git", "-C", str(target), "apply"], input=diff, capture_output=True)
        copied_dirty = applied.returncode == 0

print(json.dumps({
    "path": str(target),
    "mode": mode,
    "branch": branch,
    "repo_root": root,
    "base_commit": base_sha,
    "copied_dirty": copied_dirty,
}))
"""

_REMOTE_REMOVE_PY = r"""
import json, shutil, subprocess, sys
from pathlib import Path

path, root, branch, keep_branch_s, keep_wt_s, preserve_dirty_s = sys.argv[1:7]
keep_branch = keep_branch_s == "1"
keep_wt = keep_wt_s == "1"
preserve_dirty = preserve_dirty_s == "1"
p = Path(path) if path else None
kept_dirty = False

if not keep_wt and p and p.exists():
    if preserve_dirty:
        st = subprocess.run(["git", "-C", str(p), "status", "--porcelain"], capture_output=True, text=True)
        if st.returncode == 0 and st.stdout.strip():
            kept_dirty = True
    if not kept_dirty:
        if root and Path(root).exists():
            subprocess.run(["git", "-C", root, "worktree", "remove", "--force", str(p)], capture_output=True)
        if p.exists():
            shutil.rmtree(p, ignore_errors=True)

if branch and not keep_branch and root and Path(root).exists():
    subprocess.run(["git", "-C", root, "branch", "-D", branch], capture_output=True)

print(json.dumps({"worktree_kept_dirty": kept_dirty}))
"""


def create_remote_workspace(
    host: str,
    swarm_id: str,
    member_name: str,
    mode: str,
    remote_repo_path: str,
    *,
    worktree_root: str | None = None,
) -> dict[str, Any]:
    """Create an isolated git worktree on an SSH remote host (or inherit remote_repo_path)."""
    if mode not in ("inherit", "share", "branch"):
        raise CrewError(f"workspace must be inherit, share, or branch, got {mode!r}")
    if mode == "inherit":
        return {"path": remote_repo_path or "", "mode": "inherit", "branch": None, "host": host}
    if not remote_repo_path:
        raise CrewError(
            f"workspace={mode!r} on remote host {host!r} requires --remote-cwd (or swarm --remote-repo) pointing to a git repo"
        )
    remote_cmd = shlex.join(["python3", "-", mode, swarm_id, member_name, remote_repo_path, worktree_root or ""])
    res = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", host, remote_cmd],
        input=_REMOTE_CREATE_PY,
        capture_output=True,
        text=True,
        timeout=60,
    )
    out = (res.stdout or "").strip()
    data: dict[str, Any] = {}
    if out:
        try:
            data = json.loads(out.splitlines()[-1])
        except json.JSONDecodeError:
            data = {}
    if res.returncode != 0 or data.get("error"):
        err = data.get("error") or (res.stderr or out or f"ssh exited {res.returncode}").strip()
        raise CrewError(f"remote workspace setup on {host!r} failed: {err}")
    data["host"] = host
    return data


def remove_workspace(
    ws_info: dict[str, Any] | None,
    *,
    keep_branch: bool = False,
    keep_worktree: bool = False,
    preserve_dirty: bool = False,
) -> dict[str, Any]:
    """Remove temporary local or remote worktree; preserve dirty worktrees when preserve_dirty=True."""
    result = {"worktree_kept_dirty": False}
    if not ws_info:
        return result
    mode = ws_info.get("mode")
    path = ws_info.get("path")
    if mode not in ("share", "branch") or not path:
        return result
    host = ws_info.get("host") or "local"
    root = ws_info.get("repo_root") or ""
    branch = ws_info.get("branch") or ""

    if host != "local":
        remote_cmd = shlex.join([
            "python3", "-", path, root, branch,
            "1" if keep_branch else "0",
            "1" if keep_worktree else "0",
            "1" if preserve_dirty else "0",
        ])
        try:
            res = subprocess.run(
                ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host, remote_cmd],
                input=_REMOTE_REMOVE_PY,
                capture_output=True,
                text=True,
                timeout=30,
            )
            if res.returncode == 0 and res.stdout.strip():
                parsed = json.loads(res.stdout.strip().splitlines()[-1])
                if isinstance(parsed, dict):
                    result.update(parsed)
        except Exception:
            pass
        return result

    p = Path(path)
    if not keep_worktree and p.exists():
        if preserve_dirty:
            st = subprocess.run(["git", "-C", str(p), "status", "--porcelain"], capture_output=True, text=True)
            if st.returncode == 0 and st.stdout.strip():
                result["worktree_kept_dirty"] = True
        if not result["worktree_kept_dirty"]:
            if root and Path(root).exists():
                subprocess.run(["git", "-C", root, "worktree", "remove", "--force", str(p)], capture_output=True)
            if p.exists():
                shutil.rmtree(p, ignore_errors=True)
    if branch and not keep_branch and root and Path(root).exists():
        subprocess.run(["git", "-C", root, "branch", "-D", branch], capture_output=True)
    return result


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
