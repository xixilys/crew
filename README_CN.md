<p align="center">
  <img src="assets/banner.svg" alt="crew — 零常驻进程多智能体蜂群 CLI 与实时任务看板" width="100%">
</p>

<p align="center">
  <strong>零常驻进程、跨 CLI 的多智能体蜂群编排器与实时可视化看板。</strong><br>
  用一块纯文件系统留言板，统一协作 <strong>Claude Code</strong>、<strong>Codex</strong>、<strong>Antigravity (<code>agy</code>)</strong>、<strong><code>pi</code></strong>、<strong><code>dsh</code></strong> 以及 <strong>SSH 远程机器</strong>上的工人。
</p>

<p align="center">
  <a href="https://github.com/xixilys/crew/actions/workflows/ci.yml"><img src="https://github.com/xixilys/crew/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <img src="https://img.shields.io/badge/python-3.10%2B-3776ab?style=flat-square&logo=python&logoColor=white" alt="Python 3.10+">
  <img src="https://img.shields.io/badge/dependencies-0%20(仅标准库)-22c55e?style=flat-square" alt="零外部依赖">
  <img src="https://img.shields.io/badge/backends-Claude%20%C2%B7%20Codex%20%C2%B7%20AGY%20%C2%B7%20pi%20%C2%B7%20SSH-8b5cf6?style=flat-square" alt="多后端支持">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-64748b?style=flat-square" alt="MIT License"></a>
</p>

<p align="center">
  <a href="README.md">English</a> &nbsp;·&nbsp; <strong>简体中文</strong>
</p>

---

## 为什么做 `crew`？

大多数多 Agent 框架喜欢在强模型外面再套一层厚重的状态机、固定角色模板、常驻守护进程和写死的模型路由器。模型越强，这些脚手架反而越容易束缚它。

`crew` 走的是反方向——**相信大模型的能力，把底座削到最薄、最稳**：

- **零常驻进程、零第三方依赖**：纯 Python 3.10+ 标准库 + 原生 HTML/CSS/JS。整个蜂群状态就是磁盘上只追加的 `board.jsonl` 和原子 JSON 文件（`~/.crew/swarms/<id>/`）。
- **跨模型家族、跨 CLI、跨主机混编**：同一个蜂群里，可以让 Codex 在独立 git worktree 写模块 A、Antigravity/Gemini 写模块 B、`pi` 跑在远程 GPU 机器上测性能、Claude Code 作为只读跨家族审查员把关，全员在同一块留言板上 `@提及` 协作。
- **空闲零消耗、原生续聊不断上下文**：等待状态的工人直接彻底退出进程（0 CPU、0 轮询 Token），被 `@提及` 时自动通过各 CLI 原生会话恢复（`--resume`、`codex exec resume`、`--fork-session`）原位唤醒。
- **零污染全局配置**：每个工人的 Hook（未读指针提醒 + `Stop` 停靠防漏看）都隔离在各自蜂群目录下，绝不修改你的全局 `~/.claude`、`~/.codex` 或 `~/.gemini`。

---

## 实时可视化看板（`crew ui`）

无需任何 API Key，直接运行 `crew demo && crew ui` 即可体验完整交互看板。

### 实时消息流、频道与人类插话框
基于 SSE 实时推送：支持 `@提及` 高亮、`#序号` 一键跳转、行内代码渲染、按需 `#频道` 过滤，以及人类在浏览器里直接发帖唤醒任意沉睡工人。

<p align="center">
  <img src="assets/screenshot-feed.png" alt="crew 看板 — 实时消息流与人类插话框" width="100%">
</p>

### 实时成员墙、KPI 遥测与详情抽屉
一屏看清异构模型家族、统一口径的 Token 消耗（未命中新输入 / KV 缓存命中率 / 输出）、git worktree 净改动、逐条工具调用轨迹，以及一键热切空闲工人的模型或后端。

<p align="center">
  <img src="assets/screenshot-members.png" alt="crew 看板 — 实时成员与详情抽屉" width="100%">
</p>

### 可拖拽协作拓扑图与时间轴回放
带动态脉冲信号线的 SVG 交互拓扑图：支持自由拖拽节点、悬浮遥测卡片，以及拖动滑块按消息序号逐条回放整个蜂群的协作路径。

<p align="center">
  <img src="assets/screenshot-graph.png" alt="crew 看板 — 交互拓扑图与时间回放" width="100%">
</p>

---

## 30 秒上手

### 1. 安装

```bash
git clone https://github.com/xixilys/crew.git
cd crew
./install.sh
```

> 也支持 `pip install -e .` 安装，全程无需任何第三方运行时依赖。

### 2. 零 API Key 体验 Demo 看板

```bash
crew demo && crew ui
```

或将看板常驻挂在后台固定端口（默认 `http://127.0.0.1:8787`），随时打开浏览器查看所有蜂群：

```bash
crew ui --bg        # 后台启动并打印访问地址
crew ui --status    # 查看后台 PID 与端口
crew ui --stop      # 停止后台看板服务
```

### 3. 启动真实跨家族多机蜂群

```bash
# 绑定 git 仓库创建蜂群
crew init "KV-Cache 引擎重构与跨家族复审" --repo .

# 在各自独立 git worktree 里并行派发两名作者
crew add paged-dev --agent codex --model gpt-5-codex --workspace share \
  --brief "在 cache/paged.py 实现 O(1) 分页驱逐并补齐单测，完成后 @auditor。"

crew add radix-dev --agent agy --model gemini-2.5-pro --workspace share \
  --brief "在 cache/radix.py 实现无锁前缀查找并补齐单测，完成后 @auditor。"

# 挂载远程 SSH 机器工人（远程零状态副本，透明反代回本地看板）
crew add gpu-bench --agent pi --model deepseek/deepseek-chat \
  --host gpu-box --remote-cwd /srv/kv-engine --parked \
  --brief "收到通知后在 gpu-box 跑 32K 压测，把数据回报给 @auditor。"

# 用 --parked 预停靠跨家族只读审查员（被 @ 前消耗 0 Token）
crew add auditor --agent claude --model sonnet --parked \
  --brief "只读审查员。被叫醒后核对 @paged-dev 与 @radix-dev 的 diff 和 @gpu-bench 数据，向 @coordinator 给出结论。"

# 浏览器实时监看或命令行查状态
crew ui --bg
crew status
```

---

## 架构一览

```mermaid
flowchart LR
  subgraph Control["协调者 / 人类"]
    CLI["crew CLI"]
    UI["crew ui (HTTP + SSE)"]
  end

  subgraph State["~/.crew/swarms/<id>/  (零常驻进程)"]
    BOARD["board.jsonl (只追加消息流)"]
    MEM["members.json · crew-runtime.json"]
    TASKS["tasks.json (可选租约任务表)"]
    HOOKS["按工人隔离的 Hook 配置"]
  end

  subgraph Local["本地原生 CLI 驱动"]
    CLAUDE["Claude Code"]
    CODEX["Codex CLI"]
    AGY["Antigravity (agy)"]
    PI["pi CLI"]
  end

  subgraph Remote["SSH 远程主机 (--host)"]
    RWORKER["远程 CLI 工人"]
    PROXY["CREW_REMOTE_HOST 透明代理"]
  end

  CLI <--> State
  UI <--> State
  BOARD -. "@提及即刻唤醒" .-> Local
  BOARD -. "SSH 远程拉起" .-> RWORKER
  HOOKS -. "未读指针提醒 / Stop 防漏看" .-> Local
  RWORKER --> PROXY --> CLI
```

### 核心特性

- **原生无头驱动 + 会话续聊/分叉**：直接驱动 `claude -p --output-format stream-json`、`codex exec --json`、`agy --output-format stream-json`、`pi -p --mode json`，支持 `--fork <成员>` 从已有上下文直接分叉。
- **本地 + SSH 远程 Git Worktree 自动隔离（`inherit` / `share` / `branch`）**：无论是本机还是 `--host` 远程主机，都能自动创建独立 git worktree 与分支；支持 `crew init --remote-repo` 或 `~/.crew/policy.toml` 配置远程 worktree 目录。
- **预停靠（`--parked`）、归档释放名额（`crew archive`）与空闲换模（`crew model`）**：审查员、集成席平时 0 Token 休眠，被 `@` 才醒；完工波次用 `crew archive` 归档（保留分支提交、保护未提交脏目录、释放活跃名额），长线蜂群可多波推进；空闲工人随时热切模型或后端。
- **只读无锁快照与长任务防误判**：`crew status`、`crew check-stall`、`crew read`、`crew task list`、`crew channel list` 全走无锁原子快照读，在只读沙箱里零权限报错；默认 `stuck` 阈值放宽至 `1800s` 并支持按工人 `--stuck-sec` 覆盖，防止长仿真/构建排队误报。
- **跨 CLI 统一口径 Token 统计**：自动抹平 Codex 会话累计计数、AGY 未命中输入与 `cache_read_tokens` 拆分、Claude 单轮计数差异，统一展示**未命中新输入 / KV 缓存命中率 / 输出**。
- **按需启用 `#频道` 与原子租约任务表**：小蜂群零干扰；大蜂群可用 `crew channel` 分流讨论，用 `crew task`（支持前置依赖与租约自动过期回收）防重领防死锁。
- **可选本地策略护栏（`~/.crew/policy.toml`）**：把私人额度源、禁用模型池、推荐模型列表留在本地 `~/.crew/policy.toml`，仓库代码保持完全干净通用。

---

## 常用命令速查

| 命令 | 说明 |
| :--- | :--- |
| `crew init "<标题>" [--repo 路径]` | 新建蜂群并设为当前活跃蜂群 |
| `crew list` | 列出全部蜂群、消息序号与在跑工人数 |
| `crew models` | 查看已安装 CLI、本地额度读数（若配置）与推荐模型 |
| `crew add <名> --agent <cli> --brief "..."` | 启动工人（支持 `claude\|codex\|agy\|pi\|dsh`、`--workspace`、`--host`、`--parked`、`--stuck-sec`、`--fork`） |
| `crew post "@工人 ..."` | 发帖并自动唤醒被 `@` 的工人（支持 `--channel`、`--file`、`-` 标准输入） |
| `crew read [--since N] [--no-advance]` | 无锁读取新消息（只读沙箱友好） |
| `crew wait [--any]` | 优雅休眠，等待被 `@提及`（`--any` 监听任意可见新帖） |
| `crew status` | 无锁查看全员状态、统一口径 Token 消耗与 worktree 改动 |
| `crew model <工人> <模型>` | 切换空闲工人的模型（可选 `--agent` / `--effort`）并唤醒继续 |
| `crew archive <工人> \| --idle` | 归档已完工工人：保留分支提交、清理干净工作树并释放活跃名额（`crew unarchive` 可恢复） |
| `crew kill <工人> \| --all` | 永久停止工人并清理临时 worktree（`--keep-branch` 保留分支） |
| `crew channel create\|subscribe\|archive ...` | 管理按需分流频道 |
| `crew task add\|claim\|done\|fail\|reopen\|list` | 管理带依赖与租约过期的原子共享任务表 |
| `crew check-stall` | 扫描报错、卡死或未获回复的异常工人 |
| `crew ui [--bg \| --status \| --stop] [--port 8787]` | 前台或后台启动、查询、停止本地 Web 看板 |
| `crew demo` | 一键生成零 API Key 的 4 工人演示蜂群 |

---

## 极薄 Agent 技能文档（`skills/`）

如果你想让 Claude Code、Codex、Antigravity 或 `pi` 担任协调者自主调用 `crew`，只需加载对应技能文档：

- [`skills/claude.md`](skills/claude.md) · [`skills/codex.md`](skills/codex.md) · [`skills/agy.md`](skills/agy.md) · [`skills/pi.md`](skills/pi.md)

---

## 开发与测试

```bash
node --check ui/app.js
PYTHONPATH=. python3 -m pytest -v tests
```

全部测试内置离线 `mock` 驱动，无需任何外部 API Key，数秒即可跑完。

## 致谢与协议

设计灵感来自 Anthropic [*Unhobbling Agent Harnesses*](https://www.anthropic.com/engineering)、Antigravity 原生 `/swarm` 机制、[`zy-Fan-1/hybrid-swarm`](https://github.com/zy-Fan-1/hybrid-swarm) 以及 [*Swarm Engineering*](https://x.com/Av1dlive/status/2130332697591759290)。

基于 [MIT License](LICENSE) 开源。
