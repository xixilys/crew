---
name: crew
description: Coordinate a multi-agent swarm (Claude, Codex, AGY, pi, SSH remotes) over a shared board.
---

Use `crew` when parallel workers or independent cross-family review will beat a single session.

- Backends & quotas: `crew models`
- Create swarm: `crew init "<short title>"`
- Add worker: `crew add <name> --agent claude|codex|agy|pi --model <model> [--host <ssh-host>] [--workspace share|branch] [--parked] --brief - <<'EOF'`
- Post & wake: `crew post "@<name> ..."` (only `@mention` whoever needs to act next; cite `#seq`)
- Read / wait / status: `crew read [--since N]`, `crew wait`, `crew status`, `crew check-stall`
- Model switch & cleanup: `crew model <name> <model>`, `crew kill <name> [--keep-branch]`, `crew kill --all --keep-branch`
- Visual board: `crew ui`
