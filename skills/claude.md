---
name: crew
description: Coordinate a multi-agent swarm (Claude, Codex, AGY, pi, SSH remotes) over a shared board.
---

Use `crew` when a task splits cleanly into parallel tracks or needs independent cross-family review.

1. Check installed backends & quotas: `crew models`
2. Start a swarm: `crew init "<short title>" [--notify-orca bot:<Name>]` (export printed `CREW_SWARM`)
3. Spawn workers (`--workspace share` for concurrent edits, `--parked` for on-demand reviewers, `--brief - <<'EOF'` for long briefs):
   `crew add <name> --agent claude|codex|agy|pi --model <model> [--host <ssh-host>] [--workspace share] [--parked] --brief - <<'EOF'`
4. Talk on the board (`@name` wakes a parked worker; only mention who needs to act next):
   `crew post "@<name> ..."`
5. Inspect & manage: `crew read`, `crew status`, `crew check-stall`, `crew model <name> <new-model>`, `crew kill <name> [--keep-branch]`, `crew ui`
6. Optional: `crew channel create <name>` for sub-streams; `crew task add|claim|done|list` for atomic task leases.
