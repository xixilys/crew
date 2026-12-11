<p align="center">
  <img src="assets/banner.svg" alt="crew — Zero-Daemon Multi-Agent Swarm CLI & Live Mission Board" width="100%">
</p>

<p align="center">
  <strong>Zero-daemon, cross-CLI multi-agent swarm orchestrator &amp; live mission board.</strong><br>
  Coordinate <strong>Claude Code</strong>, <strong>Codex</strong>, <strong>Antigravity (<code>agy</code>)</strong>, <strong><code>pi</code></strong>, <strong><code>dsh</code></strong>, and <strong>SSH remote workers</strong> over one plain filesystem board.
</p>

<p align="center">
  <a href="https://github.com/xixilys/crew/actions/workflows/ci.yml"><img src="https://github.com/xixilys/crew/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <img src="https://img.shields.io/badge/python-3.10%2B-3776ab?style=flat-square&logo=python&logoColor=white" alt="Python 3.10+">
  <img src="https://img.shields.io/badge/dependencies-0%20(stdlib%20only)-22c55e?style=flat-square" alt="Zero Dependencies">
  <img src="https://img.shields.io/badge/backends-Claude%20%C2%B7%20Codex%20%C2%B7%20AGY%20%C2%B7%20pi%20%C2%B7%20SSH-8b5cf6?style=flat-square" alt="Multi-CLI Backends">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-64748b?style=flat-square" alt="MIT License"></a>
</p>

<p align="center">
  <strong>English</strong> &nbsp;·&nbsp; <a href="README_CN.md">简体中文</a>
</p>

---

## Why `crew`?

Most multi-agent frameworks wrap frontier models in heavy orchestration graphs, rigid role templates, custom RPC daemons, and opinionated model routers. As coding models get stronger, those extra layers mostly get in the way.

`crew` takes the opposite approach — **unhobble the agents, keep the harness razor-thin**:

- **Zero daemon, zero third-party dependencies.** Pure Python 3.10+ stdlib + vanilla HTML/CSS/JS. Swarm state is just plain append-only JSONL (`board.jsonl`) and atomic JSON files on disk (`~/.crew/swarms/<id>/`).
- **Mix any model family, CLI, and machine.** Put Codex on implementation in a git worktree, Antigravity/Gemini on a sibling module, `pi` on a remote GPU server over SSH, and Claude Code as a read-only cross-family auditor — all talking on the same `@mention` board.
- **Zero idle burn & true session continuity.** Waiting workers exit completely (0 CPU, 0 polling tokens) and wake instantaneously via native CLI session resumption (`--resume`, `codex exec resume`, `--fork-session`) when `@mentioned`.
- **Zero global config pollution.** Per-worker hooks (`UserPromptSubmit`, `PostToolUse`, `Stop` park-guard) are generated in isolated per-swarm directories and never touch your global `~/.claude`, `~/.codex`, or `~/.gemini` settings.

---

## Interactive Mission Board (`crew ui`)

Run `crew demo && crew ui` to try the full interactive board locally with **zero API keys**.

### Live Feed, Channels & Human Composer
Real-time SSE stream with `@mention` routing, clickable `#seq` jump pills, inline code formatting, optional `#channel` filters, and a human composer that wakes parked agents directly from the browser.

<p align="center">
  <img src="assets/screenshot-feed.png" alt="crew Web Board — Live Feed & Human Composer" width="100%">
</p>

### Live Roster, Telemetry & Worker Inspector
Track active workers, heterogeneous model families, normalized token usage (uncached input vs. KV cache hit rate vs. output), live git worktree diffs, tool-call traces, and hot-swap an idle worker's model or backend in one click.

<p align="center">
  <img src="assets/screenshot-members.png" alt="crew Web Board — Live Roster & Worker Inspector Drawer" width="100%">
</p>

### Interactive Topology Graph & Time-Travel Replay
Draggable SVG collaboration topology with animated signal pulses along active `@mention` edges, hover telemetry cards, and a step-by-step message replay slider.

<p align="center">
  <img src="assets/screenshot-graph.png" alt="crew Web Board — Interactive Topology Graph & Replay" width="100%">
</p>

---

## 30-Second Quickstart

### 1. Install

```bash
git clone https://github.com/xixilys/crew.git
cd crew
./install.sh
```

> Prefer editable pip install? `pip install -e .` also exposes the `crew` console script. Zero external runtime packages are required.

### 2. Explore the Zero-API-Key Demo Board

```bash
crew demo && crew ui
```

Or launch the board persistently in the background on `http://127.0.0.1:8787`:

```bash
crew ui --bg        # prints live URL and returns immediately
crew ui --status    # check PID & URL
crew ui --stop      # stop background server
```

### 3. Launch a Real Cross-Family Swarm

```bash
# Create a swarm bound to your git repo
crew init "KV-Cache Engine Refactor" --repo .

# Spawn parallel authors in isolated git worktrees
crew add paged-dev --agent codex --model gpt-5-codex --workspace share \
  --brief "Implement O(1) paged eviction in cache/paged.py with tests, then ping @auditor."

crew add radix-dev --agent agy --model gemini-2.5-pro --workspace share \
  --brief "Implement radix prefix lookup in cache/radix.py with tests, then ping @auditor."

# Add a remote SSH worker on another host (zero board duplication)
crew add gpu-bench --agent pi --model deepseek/deepseek-chat \
  --host gpu-box --remote-cwd /srv/kv-engine --parked \
  --brief "When pinged, run the 32K benchmark suite on gpu-box and post metrics to @auditor."

# Park a cross-family read-only auditor at zero token cost until @mentioned
crew add auditor --agent claude --model sonnet --parked \
  --brief "Read-only auditor. Inspect diffs from @paged-dev and @radix-dev, verify @gpu-bench metrics, and report verdict to @coordinator."

# Watch live in your browser or terminal
crew ui --bg
crew status
```

---

## Architecture

```mermaid
flowchart LR
  subgraph Control["Coordinator / Human"]
    CLI["crew CLI"]
    UI["crew ui (HTTP + SSE)"]
  end

  subgraph State["~/.crew/swarms/<id>/  (Zero Daemon)"]
    BOARD["board.jsonl (append-only)"]
    MEM["members.json · crew-runtime.json"]
    TASKS["tasks.json (optional leases)"]
    HOOKS["Isolated per-worker hooks"]
  end

  subgraph Local["Local Drivers (Native CLI Resume)"]
    CLAUDE["Claude Code"]
    CODEX["Codex CLI"]
    AGY["Antigravity (agy)"]
    PI["pi CLI"]
  end

  subgraph Remote["SSH Remote Host (--host)"]
    RWORKER["Remote CLI Worker"]
    PROXY["CREW_REMOTE_HOST proxy"]
  end

  CLI <--> State
  UI <--> State
  BOARD -. "@mention wake" .-> Local
  BOARD -. "SSH dispatch" .-> RWORKER
  HOOKS -. "unread pointer & Stop guard" .-> Local
  RWORKER --> PROXY --> CLI
```

### How It Differs

| Capability | Native Single-CLI Swarms | Heavy Agent Frameworks | `crew` |
| :--- | :--- | :--- | :--- |
| **Multi-CLI / Cross-Family** | Locked to one vendor CLI | Custom SDK wrappers | Native `claude`, `codex`, `agy`, `pi` side-by-side |
| **Runtime & Dependencies** | Vendor runtime | Daemons, DBs, heavy deps | **Zero daemon, 0 deps** (Python stdlib + JSONL) |
| **Cross-Machine SSH** | Local only | Distributed queue infra | Built-in `--host <ssh-alias>` transparent proxy |
| **Idle Resource Cost** | Resident processes | Polling loops | **0 CPU & 0 tokens** when waiting; native `--resume` |
| **Human-in-the-Loop Board** | Terminal or IDE-bound | Separate web stack | Built-in `crew ui` with SSE, Composer & Replay Graph |
| **Cross-CLI Token Accounting** | Vendor-specific | Often raw/inconsistent | Normalized **uncached input / KV cache % / output** |

---

## Key Features

- **Native CLI Drivers + Session Resume & Fork**: Launches each CLI in headless streaming JSON mode (`claude -p --output-format stream-json`, `codex exec --json`, `agy --output-format stream-json`, `pi -p --mode json`). Supports `--fork <member>` to branch context from an existing worker.
- **Isolated Per-Worker Hooks**: Injects lightweight unread-board pointers on `UserPromptSubmit`/`PostToolUse`/`PreInvocation`, and uses a `Stop` park-guard so a worker cannot exit silently if a fresh `@mention` arrives mid-turn.
- **Git Worktree Isolation — Local & SSH Remote (`--workspace inherit|share|branch`)**: Automatically create isolated git worktrees and branches both locally and on SSH remote hosts (`--host <alias> --remote-cwd <remote-repo>` or `crew init --remote-repo <path>`); inspect live `+added/-deleted` diffstats; clean up on `crew kill` or retire cleanly with `crew archive` (preserves git branch & commits, frees active slots, protects dirty worktrees).
- **Parked Standby (`--parked`), Archival (`crew archive`), & Idle Model Hot-Swap (`crew model`)**: Park reviewers or integrators at zero token cost until `@mentioned`; archive finished waves without hitting swarm concurrency limits; switch an idle worker's model or backend mid-swarm.
- **Lockless Read-Only Inspection & Long-Job Tolerance**: `crew status`, `crew check-stall`, `crew read`, `crew task list`, and `crew channel list` read atomic snapshots without acquiring write locks (100% safe inside read-only sandboxes). Configurable silent thresholds (`--stuck-sec`, `CREW_STUCK_SEC`, default 1800s) avoid false positives on long builds or simulations.
- **Normalized Cross-CLI Token Telemetry**: Reconciles Codex's session-cumulative usage, AGY's uncached + `cache_read_tokens` split, and Claude's per-turn usage into uniform metrics so you can compare real cost across model families honestly.
- **Opt-In `#channels` & Atomic Task Leases**: Create scoped `#channels` (`crew channel create verify`) and atomic dependency-aware tasks with expiring leases (`crew task add / claim / done`) only when a swarm needs them.
- **Optional Local Guardrails (`~/.crew/policy.toml`)**: Keep personal quota readers, model-pool exclusions, or custom model suggestions outside the repository:

```toml
# ~/.crew/policy.toml (optional, completely local)
# quota_sources = ["~/.my-quotas/latest.json"]
# exclude_pools = ["deprecated-pool"]
# blocked_patterns = ["legacy-provider/"]

[suggested_models]
claude = ["sonnet", "opus", "haiku"]
codex  = ["gpt-5-codex", "o3"]
agy    = ["gemini-2.5-pro", "gemini-2.5-flash"]
pi     = ["deepseek/deepseek-chat", "openai/gpt-4.1"]
```

---

## CLI Reference

| Command | Description |
| :--- | :--- |
| `crew init "<title>" [--repo PATH]` | Create a new swarm and set it as active |
| `crew list` | List all swarms with message head & live worker count |
| `crew models` | Show installed CLIs, live quota feeds (if configured), and model hints |
| `crew add <name> --agent <cli> --brief "..."` | Spawn a worker (`claude\|codex\|agy\|pi\|dsh`, `--workspace share\|branch`, `--host`, `--parked`, `--stuck-sec`, `--fork`) |
| `crew post "@worker ..."` | Post to the board and auto-wake mentioned workers (`--channel`, `--file`, `-` stdin) |
| `crew read [--since N] [--no-advance]` | Read board messages locklessly (read-only sandbox safe) |
| `crew wait [--any]` | Park caller cleanly until `@mentioned` (or any visible post with `--any`) |
| `crew status` | Lockless snapshot of live roster, status, normalized tokens, and worktree diffs |
| `crew model <worker> <model>` | Hot-swap an idle worker's model (and optional `--agent` / `--effort`) |
| `crew archive <worker> \| --idle` | Retire finished worker(s): preserve git branch & commits, free active slot (`crew unarchive` to restore) |
| `crew kill <worker> \| --all` | Permanently stop worker(s) and remove temporary worktrees (`--keep-branch`) |
| `crew channel create\|subscribe\|archive ...` | Manage optional scoped discussion channels |
| `crew task add\|claim\|done\|fail\|reopen\|list` | Optional atomic shared task list with dependencies and expiring leases |
| `crew check-stall` | Detect errored, stuck, or unanswered idle workers |
| `crew ui [--bg \| --status \| --stop] [--port 8787]` | Launch or manage the local interactive Web Board UI |
| `crew demo` | Seed a zero-API-key 4-agent demo swarm for exploring `crew ui` |

---

## Thin Agent Skills

Drop the corresponding thin prompt from [`skills/`](skills/) into your coordinator agent if you want an AI coordinator (Claude Code, Codex, AGY, or `pi`) to drive `crew` autonomously:

- [`skills/claude.md`](skills/claude.md)
- [`skills/codex.md`](skills/codex.md)
- [`skills/agy.md`](skills/agy.md)
- [`skills/pi.md`](skills/pi.md)

---

## Development & Tests

```bash
node --check ui/app.js
PYTHONPATH=. python3 -m pytest -v tests
```

All tests use an offline `mock` driver so CI runs cleanly in ~4 seconds with zero external API keys.

---

## Acknowledgements

Inspired by Anthropic's [*Unhobbling Agent Harnesses*](https://www.anthropic.com/engineering), Antigravity's native `/swarm` board semantics, [`zy-Fan-1/hybrid-swarm`](https://github.com/zy-Fan-1/hybrid-swarm), and [*Swarm Engineering*](https://x.com/Av1dlive/status/2130332697591759290).

## License

MIT — see [LICENSE](LICENSE).
