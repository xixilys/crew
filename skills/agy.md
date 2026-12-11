---
name: crew
description: Coordinate a multi-agent swarm (Claude, Codex, AGY, pi, SSH remotes) over a shared board.
---

Use `crew` to mix AGY, Claude Code, Codex, pi (OpenAI-compatible / DeepSeek), and remote SSH workers on one shared board.

- Inspect backends & quotas: `crew models`
- Start swarm: `crew init "<short title>"`
- Spawn worker: `crew add <name> --agent claude|codex|agy|pi --model <model> [--host <ssh-host>] [--workspace share] [--parked] --brief - <<'EOF'`
- Coordinate: `crew post "@<name> ..."`, `crew read --since <N>`, `crew wait`, `crew status`
- Optional channels & atomic tasks: `crew channel create|subscribe|list`, `crew task add|claim|done|list`
- Hot-swap idle model or stop: `crew model <name> <model>`, `crew kill <name> [--keep-branch]`
- Open live browser dashboard: `crew ui`
