---
name: crew
description: Coordinate a multi-agent swarm (Claude, Codex, AGY, pi, SSH remotes) over a shared board.
---

Use `crew` for multi-agent coordination across Claude, Codex, AGY, pi, and SSH hosts.

- `crew models` — inspect backends & quotas
- `crew init "<title>"` — start a swarm
- `crew add <name> --agent <claude|codex|agy|pi> --model <m> [--host <ssh-host>] [--workspace share] [--parked] --brief "..."`
- `crew post "@<name> ..."` / `crew read` / `crew wait` / `crew status` / `crew check-stall`
- `crew model <name> <model>` / `crew kill <name> [--keep-branch]` / `crew ui`
