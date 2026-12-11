// crew Interactive Web Board UI — pure vanilla ES module, SSE live updates, draggable graph + replay
const state = {
  swarmId: new URLSearchParams(location.search).get("id") || "",
  swarms: [],
  swarm: null,
  quotas: null,
  activeTab: "feed",
  search: "",
  channelFilter: "",
  memberFilter: "",
  follow: true,
  showKilled: false,
  drawerMember: null,
  drawerEvents: [],
  drawerRaw: "",
  sse: null,
  // Graph state
  nodePos: {},
  dragging: null,
  expandAll: false,
  replaySeq: null, // null = live
  replayTimer: null,
};

const $ = (id) => document.getElementById(id);

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function fmtTokens(n) {
  if (!n) return "0";
  if (n >= 1e6) return (n / 1e6).toFixed(1) + "M";
  if (n >= 1e3) return (n / 1e3).toFixed(1) + "k";
  return String(n);
}

function showToast(msg, ms = 2600) {
  const el = $("toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(showToast._t);
  showToast._t = setTimeout(() => el.classList.add("hidden"), ms);
}

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

// Theme (studio dark default, with instant light toggle)
function initTheme() {
  const saved = localStorage.getItem("crew-theme");
  const dark = saved ? saved === "dark" : true;
  document.documentElement.dataset.theme = dark ? "dark" : "light";
}
$("themeBtn").onclick = () => {
  const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  document.documentElement.dataset.theme = next;
  localStorage.setItem("crew-theme", next);
  renderGraph();
};

// Tabs
document.querySelectorAll(".tab").forEach((btn) => {
  btn.onclick = () => {
    state.activeTab = btn.dataset.tab;
    document.querySelectorAll(".tab").forEach((b) => b.classList.toggle("active", b === btn));
    document.querySelectorAll(".tab-pane").forEach((p) => p.classList.toggle("active", p.id === `tab-${state.activeTab}`));
    if (state.activeTab === "graph") renderGraph();
    if (state.activeTab === "overview") loadQuotas();
  };
});

// Modals
document.querySelectorAll("[data-close-modal]").forEach((el) => {
  el.onclick = () => $(el.dataset.closeModal).classList.add("hidden");
});
$("newSwarmBtn").onclick = () => $("newSwarmModal").classList.remove("hidden");
$("openAddWorkerBtn").onclick = () => {
  const sel = $("addWorkerForkSelect");
  sel.innerHTML = `<option value="">不分叉（冷启动）</option>`;
  (state.swarm?.members || []).forEach((m) => {
    if (!m.killed && m.name !== "coordinator") {
      sel.innerHTML += `<option value="${esc(m.name)}">@${esc(m.name)} (${esc(m.agent)}/${esc(m.model)})</option>`;
    }
  });
  $("addWorkerModal").classList.remove("hidden");
};

$("newSwarmForm").onsubmit = async (e) => {
  e.preventDefault();
  const fd = new FormData(e.target);
  try {
    const res = await api("/api/swarm/init", {
      method: "POST",
      body: JSON.stringify({ title: fd.get("title"), repo: fd.get("repo") || null }),
    });
    $("newSwarmModal").classList.add("hidden");
    e.target.reset();
    state.swarmId = res.swarm_id;
    history.replaceState(null, "", `?id=${encodeURIComponent(state.swarmId)}`);
    showToast(`已创建蜂群：${res.title}`);
    await refreshAll(true);
  } catch (err) {
    showToast(`创建失败：${err.message}`, 4000);
  }
};

$("addWorkerForm").onsubmit = async (e) => {
  e.preventDefault();
  const fd = new FormData(e.target);
  try {
    const res = await api("/api/member/add", {
      method: "POST",
      body: JSON.stringify({
        swarm_id: state.swarmId,
        name: fd.get("name"),
        agent: fd.get("agent"),
        model: fd.get("model") || null,
        host: fd.get("host"),
        workspace: fd.get("workspace"),
        fork: fd.get("fork") || null,
        brief: fd.get("brief"),
      }),
    });
    $("addWorkerModal").classList.add("hidden");
    e.target.reset();
    showToast(`已启动 @${res.name} (${res.agent}/${res.model})`);
    await loadSwarm();
  } catch (err) {
    showToast(`启动失败：${err.message}`, 4500);
  }
};

// Swarm switcher
$("swarmSelect").onchange = async (e) => {
  state.swarmId = e.target.value;
  state.nodePos = {};
  state.replaySeq = null;
  history.replaceState(null, "", state.swarmId ? `?id=${encodeURIComponent(state.swarmId)}` : "/");
  await loadSwarm();
  connectSSE();
};
$("refreshBtn").onclick = () => refreshAll(false);

// Feed controls
$("feedSearch").oninput = (e) => { state.search = e.target.value.trim().toLowerCase(); renderFeed(); };
$("followToggle").onchange = (e) => { state.follow = e.target.checked; };
$("showKilledToggle").onchange = (e) => { state.showKilled = e.target.checked; renderMembers(); };

// Composer
$("composerInput").addEventListener("keydown", (e) => {
  if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
    e.preventDefault();
    $("composerForm").requestSubmit();
  }
});
$("composerForm").onsubmit = async (e) => {
  e.preventDefault();
  const text = $("composerInput").value.trim();
  if (!text || !state.swarmId) return;
  const ch = $("composerChannel").value || null;
  $("composerSendBtn").disabled = true;
  try {
    const res = await api("/api/post", {
      method: "POST",
      body: JSON.stringify({ swarm_id: state.swarmId, as: "human", text, channel: ch }),
    });
    $("composerInput").value = "";
    const woke = (res.woke || []).length ? `，已唤醒 ${res.woke.map((w) => "@" + w).join(" ")}` : "";
    showToast(`已发帖 #${res.seq}${woke}`);
    await loadSwarm();
  } catch (err) {
    showToast(`发帖失败：${err.message}`, 4000);
  } finally {
    $("composerSendBtn").disabled = false;
  }
};

// Drawer controls
$("drawerBackdrop").onclick = $("drawerClose").onclick = () => {
  state.drawerMember = null;
  $("memberDrawer").classList.add("hidden");
};
$("drawerRawToggle").onchange = (e) => {
  $("drawerRawLog").classList.toggle("hidden", !e.target.checked);
  $("drawerTimeline").classList.toggle("hidden", e.target.checked);
};
$("drawerNudgeBtn").onclick = async () => {
  const txt = $("drawerNudgeInput").value.trim();
  if (!txt || !state.drawerMember) return;
  const body = txt.includes(`@${state.drawerMember}`) ? txt : `@${state.drawerMember} ${txt}`;
  try {
    const res = await api("/api/post", {
      method: "POST",
      body: JSON.stringify({ swarm_id: state.swarmId, as: "human", text: body }),
    });
    $("drawerNudgeInput").value = "";
    showToast(`已发送 #${res.seq} 给 @${state.drawerMember}`);
    await loadSwarm();
  } catch (err) {
    showToast(`发送失败：${err.message}`, 4000);
  }
};
$("drawerSwitchBtn").onclick = async () => {
  const model = $("drawerSwitchModel").value.trim();
  const agent = $("drawerSwitchAgent").value || null;
  if (!model || !state.drawerMember) return showToast("请先输入目标模型名");
  try {
    await api("/api/member/model", {
      method: "POST",
      body: JSON.stringify({ swarm_id: state.swarmId, name: state.drawerMember, model, agent }),
    });
    $("drawerSwitchModel").value = "";
    showToast(`已将 @${state.drawerMember} 切换为 ${model} 并唤醒`);
    await loadSwarm();
  } catch (err) {
    showToast(`切换失败：${err.message}`, 4500);
  }
};
$("drawerArchiveBtn").onclick = async () => {
  if (!state.drawerMember) return;
  try {
    const res = await api("/api/member/archive", {
      method: "POST",
      body: JSON.stringify({ swarm_id: state.swarmId, name: state.drawerMember }),
    });
    const extra = (res.worktree_kept_dirty || []).length ? "（有未提交改动，已保留工作目录）" : "";
    showToast(`已归档 @${state.drawerMember}（分支已保留，名额已释放）${extra}`);
    await loadSwarm();
  } catch (err) {
    showToast(`归档失败：${err.message}`, 4000);
  }
};
$("drawerKillBtn").onclick = async () => {
  if (!state.drawerMember) return;
  const keepBranch = $("drawerKeepBranch").checked;
  if (!confirm(`确定停止并移除 @${state.drawerMember}？`)) return;
  try {
    await api("/api/member/kill", {
      method: "POST",
      body: JSON.stringify({ swarm_id: state.swarmId, name: state.drawerMember, keep_branch: keepBranch }),
    });
    showToast(`已停止 @${state.drawerMember}`);
    await loadSwarm();
  } catch (err) {
    showToast(`操作失败：${err.message}`, 4000);
  }
};

// Overview actions
$("runStallCheckBtn").onclick = async () => {
  if (!state.swarmId) return;
  try {
    await api("/api/check-stall", { method: "POST", body: JSON.stringify({ swarm_id: state.swarmId }) });
    await loadSwarm();
    showToast("已完成状态与卡死诊断");
  } catch (err) {
    showToast(err.message, 4000);
  }
};
$("killAllBtn").onclick = async () => {
  if (!state.swarmId || !confirm("急停当前蜂群所有在跑工人（将保留 git 分支）？")) return;
  try {
    const res = await api("/api/member/kill", {
      method: "POST",
      body: JSON.stringify({ swarm_id: state.swarmId, all: true, keep_branch: true }),
    });
    showToast(`已停止 ${res.targets.length} 个工人`);
    await loadSwarm();
  } catch (err) {
    showToast(err.message, 4000);
  }
};

// Graph replay controls
$("expandAllToggle").onchange = (e) => { state.expandAll = e.target.checked; renderGraph(); };
$("resetLayoutBtn").onclick = () => { state.nodePos = {}; renderGraph(); };
$("replayLiveBtn").onclick = () => { stopReplay(); state.replaySeq = null; renderGraph(); };
$("replaySlider").oninput = (e) => {
  stopReplay();
  const val = Number(e.target.value);
  const head = state.swarm?.head || 0;
  state.replaySeq = val >= head ? null : val;
  renderGraph();
};
$("replayPlayBtn").onclick = () => {
  if (state.replayTimer) {
    stopReplay();
    return;
  }
  const head = state.swarm?.head || 0;
  if (head === 0) return;
  if (state.replaySeq === null || state.replaySeq >= head) state.replaySeq = 1;
  $("replayPlayBtn").textContent = "⏸ 暂停";
  renderGraph();
  const speed = Number($("replaySpeed").value) || 900;
  state.replayTimer = setInterval(() => {
    const max = state.swarm?.head || 0;
    if (state.replaySeq === null || state.replaySeq >= max) {
      stopReplay();
      state.replaySeq = null;
      renderGraph();
      return;
    }
    state.replaySeq += 1;
    renderGraph();
  }, speed);
};
function stopReplay() {
  if (state.replayTimer) clearInterval(state.replayTimer);
  state.replayTimer = null;
  $("replayPlayBtn").textContent = "▶ 回放";
}

// Data Loading & SSE
async function loadSwarmsList() {
  const data = await api("/api/swarms");
  state.swarms = data.swarms || [];
  if (!state.swarmId && data.current) state.swarmId = data.current;
  const sel = $("swarmSelect");
  sel.innerHTML = "";
  if (!state.swarms.length) {
    sel.innerHTML = `<option value="">(无蜂群)</option>`;
    return;
  }
  state.swarms.forEach((s) => {
    const opt = document.createElement("option");
    opt.value = s.swarm_id;
    opt.textContent = `${s.title} (#${s.head} · ${s.live_workers}在跑)`;
    if (s.swarm_id === state.swarmId) opt.selected = true;
    sel.appendChild(opt);
  });
}

async function loadSwarm() {
  if (!state.swarmId) {
    state.swarm = null;
    $("emptyState").classList.remove("hidden");
    document.querySelectorAll(".tab-pane").forEach((p) => p.classList.add("hidden"));
    return;
  }
  $("emptyState").classList.add("hidden");
  document.querySelectorAll(".tab-pane").forEach((p) => p.classList.remove("hidden"));
  const data = await api(`/api/swarm?id=${encodeURIComponent(state.swarmId)}`);
  state.swarm = data.swarm;
  renderAll();
  if (state.drawerMember) await loadDrawerEvents(state.drawerMember);
}

async function loadQuotas() {
  try {
    state.quotas = await api("/api/quotas");
    renderQuotas();
  } catch (_) {}
}

async function loadDrawerEvents(name) {
  try {
    const data = await api(`/api/member/events?id=${encodeURIComponent(state.swarmId)}&name=${encodeURIComponent(name)}&limit=160`);
    state.drawerEvents = data.events || [];
    state.drawerRaw = data.raw_tail || "";
    renderDrawer();
  } catch (_) {}
}

function connectSSE() {
  if (state.sse) state.sse.close();
  const url = `/api/events${state.swarmId ? `?id=${encodeURIComponent(state.swarmId)}` : ""}`;
  const es = new EventSource(url);
  state.sse = es;
  es.onopen = () => {
    $("liveBadge").classList.remove("offline");
    $("liveText").textContent = "Live";
  };
  es.addEventListener("update", () => {
    loadSwarm().catch(() => {});
  });
  es.onerror = () => {
    $("liveBadge").classList.add("offline");
    $("liveText").textContent = "重连中";
  };
}

async function refreshAll(reconnect) {
  await loadSwarmsList();
  await loadSwarm();
  await loadQuotas();
  if (reconnect) connectSSE();
}

// Rendering
function renderAll() {
  const sw = state.swarm;
  if (!sw) return;
  const liveWorkers = sw.members.filter((m) => !m.killed && !m.archived && m.name !== "coordinator");
  const working = liveWorkers.filter((m) => m.status === "working").length;
  const waiting = liveWorkers.filter((m) => m.status === "waiting").length;
  const msgs = sw.messages.filter((m) => !m.control);

  $("countFeed").textContent = msgs.length;
  $("countMembers").textContent = `${working}/${liveWorkers.length}`;
  $("metaSummary").textContent = `${working} 运行 · ${waiting} 等待 · #${sw.head}`;

  const issues = sw.stall?.issues || [];
  $("badgeAlerts").textContent = issues.length;
  $("badgeAlerts").classList.toggle("hidden", issues.length === 0);

  renderFeed();
  renderMembers();
  renderOverview();
  if (state.activeTab === "graph") renderGraph();
  if (state.drawerMember) renderDrawer();
}

function formatMessageHtml(text) {
  const parts = String(text ?? "").split(/(`[^`\n]+`)/g);
  return parts.map((seg, i) => {
    if (i % 2 === 1) {
      return `<code class="inline-code">${esc(seg.slice(1, -1))}</code>`;
    }
    let html = esc(seg);
    // Highlight @mentions and @#channels
    html = html.replace(/(^|[^\w-])(@#?[a-zA-Z0-9_-]+)/g, `$1<span class="mention-pill">$2</span>`);
    // Make #seq clickable pills (never match HTML entities like &#39;)
    html = html.replace(/(^|[^\w#@&])#(\d+)\b/g, `$1<button type="button" class="seq-pill" data-jump-seq="$2">#$2</button>`);
    return html;
  }).join("");
}

function renderFeed() {
  const sw = state.swarm;
  if (!sw) return;

  // Channel filters (only shown if custom channels exist)
  const chBar = $("channelFilterBar");
  const chSel = $("composerChannel");
  const activeChs = (sw.channels || []).filter((c) => !c.archived);
  if (activeChs.length) {
    chBar.innerHTML = ["", "main", ...activeChs.map((c) => c.name)].map((ch) => {
      const label = ch === "" ? "全部频道" : `#${ch}`;
      return `<button type="button" class="chip ${state.channelFilter === ch ? "active" : ""}" data-ch="${esc(ch)}">${esc(label)}</button>`;
    }).join("");
    chBar.querySelectorAll("[data-ch]").forEach((b) => {
      b.onclick = () => { state.channelFilter = b.dataset.ch; renderFeed(); };
    });
    chSel.classList.remove("hidden");
    const prevVal = chSel.value;
    chSel.innerHTML = [`<option value="main">#main</option>`, ...activeChs.map((c) => `<option value="${esc(c.name)}">#${esc(c.name)}</option>`)].join("");
    if (prevVal) chSel.value = prevVal;
  } else {
    chBar.innerHTML = "";
    chSel.classList.add("hidden");
  }

  // Member filter chips + composer quick @mentions
  const names = sw.members.filter((m) => !m.killed && !m.archived).map((m) => m.name);
  const mfBar = $("memberFilterBar");
  mfBar.innerHTML = ["", ...names].map((n) => {
    const label = n === "" ? "全员" : `@${n}`;
    return `<button type="button" class="chip ${state.memberFilter === n ? "active" : ""}" data-mf="${esc(n)}">${esc(label)}</button>`;
  }).join("");
  mfBar.querySelectorAll("[data-mf]").forEach((b) => {
    b.onclick = () => { state.memberFilter = b.dataset.mf; renderFeed(); };
  });

  const qm = $("quickMentions");
  qm.innerHTML = [...names.filter((n) => n !== "coordinator"), "all"].map((n) =>
    `<button type="button" class="chip" data-insert="@${esc(n)} ">@${esc(n)}</button>`
  ).join("");
  qm.querySelectorAll("[data-insert]").forEach((b) => {
    b.onclick = () => {
      const inp = $("composerInput");
      inp.value = b.dataset.insert + inp.value;
      inp.focus();
    };
  });

  // Render messages
  const list = $("feedList");
  const filtered = sw.messages.filter((m) => {
    if (state.channelFilter) {
      const ch = m.channel || "main";
      if (ch !== state.channelFilter) return false;
    }
    if (state.memberFilter) {
      const hitSender = m.agent === state.memberFilter;
      const hitTarget = (m.mentions || []).includes(state.memberFilter) || m.all;
      if (!hitSender && !hitTarget) return false;
    }
    if (state.search) {
      const hay = `#${m.seq} ${m.agent} ${m.text || ""}`.toLowerCase();
      if (!hay.includes(state.search)) return false;
    }
    return true;
  });

  if (!filtered.length) {
    list.innerHTML = `<div class="empty-state"><p>暂无匹配消息</p></div>`;
    return;
  }

  list.innerHTML = filtered.map((m) => {
    if (m.control) {
      return `<div class="msg-row is-control" data-seq="${m.seq}">#${m.seq} · ${esc(m.text)} · ${esc(m.time)}</div>`;
    }
    const cls = ["msg-row"];
    if (m.agent === "human") cls.push("is-human");
    if (m.kind === "brief") cls.push("is-brief");
    const targets = [...(m.mentions || []).map((t) => `@${t}`), ...(m.all ? ["@all"] : [])];
    const chBadge = m.channel && m.channel !== "main" ? `<span class="tag tag-ch">#${esc(m.channel)}</span>` : "";
    const briefBadge = m.kind === "brief" ? `<span class="tag tag-brief">BRIEF</span>` : "";
    return `
      <div class="${cls.join(" ")}" data-seq="${m.seq}">
        <div class="msg-head">
          <div class="msg-sender-wrap">
            <span class="msg-sender" data-open-member="${esc(m.agent)}">${esc(m.agent)}</span>
            ${targets.length ? `<span class="msg-targets">→ ${esc(targets.join(" "))}</span>` : ""}
            ${briefBadge}${chBadge}
          </div>
          <span class="msg-time">#${m.seq} · ${esc((m.time || "").slice(11, 19) || m.time)}</span>
        </div>
        <div class="msg-body">${formatMessageHtml(m.text || "")}</div>
      </div>`;
  }).join("");

  list.querySelectorAll("[data-jump-seq]").forEach((btn) => {
    btn.onclick = () => {
      const target = list.querySelector(`.msg-row[data-seq="${btn.dataset.jumpSeq}"]`);
      if (!target) return showToast(`#${btn.dataset.jumpSeq} 当前被筛选隐藏`);
      target.scrollIntoView({ behavior: "smooth", block: "center" });
      target.classList.add("flash");
      setTimeout(() => target.classList.remove("flash"), 1400);
    };
  });
  list.querySelectorAll("[data-open-member]").forEach((el) => {
    el.onclick = () => openDrawer(el.dataset.openMember);
  });

  if (state.follow) list.scrollTop = list.scrollHeight;
}

const AGENT_ICON = { claude: "✦", codex: "⌘", agy: "◈", pi: "⚡", dsh: "◆", coordinator: "◎", human: "●" };

function renderMembers() {
  const sw = state.swarm;
  if (!sw) return;
  const retiredCount = sw.members.filter((m) => m.killed || m.archived).length;
  $("killedLabel").textContent = `显示已停止/归档 (${retiredCount})`;

  // Render KPI summary strip
  const workers = sw.members.filter((m) => m.name !== "coordinator");
  const liveW = workers.filter((m) => !m.killed && !m.archived);
  const totTurns = workers.reduce((a, m) => a + (m.turns || 0), 0);
  const totIn = workers.reduce((a, m) => a + ((m.tokens || {}).input || 0), 0);
  const totCached = workers.reduce((a, m) => a + ((m.tokens || {}).cached || 0), 0);
  const totUncached = Math.max(0, totIn - totCached);
  const totOut = workers.reduce((a, m) => a + ((m.tokens || {}).output || 0), 0);
  const avgCache = totIn > 0 ? Math.round((totCached / totIn) * 100) : 0;
  const totAdd = workers.reduce((a, m) => a + ((m.diff || {}).total_added || 0), 0);
  const totDel = workers.reduce((a, m) => a + ((m.diff || {}).total_deleted || 0), 0);
  const hosts = new Set(workers.map((m) => m.host || "local"));
  const families = new Set(workers.map((m) => m.agent));
  $("kpiStrip").innerHTML = `
    <div class="kpi-card">
      <div class="kpi-label">活跃工人 / 异构后端</div>
      <div class="kpi-val">${liveW.length} <span class="muted" style="font-size:13px">/ ${families.size} families</span></div>
      <div class="kpi-sub">${hosts.size} host(s) · ${totTurns} turns</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-label">未命中新输入 / 输出</div>
      <div class="kpi-val">${fmtTokens(totUncached)} <span class="muted" style="font-size:13px">/ ${fmtTokens(totOut)}</span></div>
      <div class="kpi-sub">总输入(含缓存) ${fmtTokens(totIn)}</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-label">KV 缓存命中率</div>
      <div class="kpi-val" style="color:var(--ok)">${avgCache}%</div>
      <div class="kpi-sub">cached ${fmtTokens(totCached)}</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-label">工作区净改动</div>
      <div class="kpi-val"><span class="diff-add">+${totAdd}</span> <span class="diff-del">-${totDel}</span></div>
      <div class="kpi-sub">${(sw.tasks || []).filter((t) => t.status === "done").length}/${(sw.tasks || []).length} tasks done</div>
    </div>
  `;

  const list = sw.members.filter((m) => state.showKilled || (!m.killed && !m.archived));
  const grid = $("membersGrid");
  grid.innerHTML = list.map((m) => {
    const tk = m.tokens || {};
    const totIn = tk.input || 0;
    const cached = tk.cached || 0;
    const uncached = Math.max(0, totIn - cached);
    const cachePct = totIn > 0 ? Math.round((cached / totIn) * 100) : 0;
    const tokSummary = totIn > 0
      ? `新输入 ${fmtTokens(uncached)} · 缓存 ${cachePct}% · 输出 ${fmtTokens(tk.output || 0)}`
      : `Token 0`;
    const diff = m.diff || {};
    const diffHtml = (diff.total_added || diff.total_deleted || (diff.untracked || []).length)
      ? `<span class="diff-pill"><span class="diff-add">+${diff.total_added || 0}</span> <span class="diff-del">-${diff.total_deleted || 0}</span> (${(diff.files || []).length + (diff.untracked || []).length}文件)</span>`
      : "";
    const branchBadge = m.branch ? `<span class="tag">${esc(m.branch)}</span>` : "";
    const hostBadge = m.host && m.host !== "local" ? `<span class="tag tag-ch">${esc(m.host)}</span>` : "";
    const chBadges = (m.channels || []).map((c) => `<span class="tag">#${esc(c)}</span>`).join("");
    const actHtml = m.status === "working" && m.activity
      ? `<div class="activity-line">⚡ ${esc(m.activity)}</div>`
      : (m.last_error ? `<div class="error-line">✕ ${esc(m.last_error)}</div>` : "");
    const icon = AGENT_ICON[m.agent] || "●";
    return `
      <div class="member-card ${m.killed || m.archived ? "killed" : ""}" data-member="${esc(m.name)}">
        <div class="member-top">
          <div class="member-id">
            <span class="status-dot ${esc(m.status)}"></span>
            <span>@${esc(m.name)}</span>
            <span class="agent-badge agent-${esc(m.agent)}">${icon} ${esc(m.agent)}</span>
            ${hostBadge}
          </div>
          <span class="tag">${esc(m.status)}</span>
        </div>
        <div class="member-sub">
          <span>${esc(m.model || "-")}</span>
          <span>·</span>
          <span>${esc(m.workspace_mode)}</span>
          ${branchBadge}${chBadges}
        </div>
        <div class="member-metrics">
          <span>轮次 ${m.turns || 0}</span>
          <span>步数 ${m.steps || 0}</span>
          <span>耗时 ${m.duration_sec || 0}s</span>
          <span title="总输入(含缓存) ${fmtTokens(totIn)}">${tokSummary}</span>
          <span>未读 ${m.unread || 0}</span>
          ${diffHtml}
        </div>
        ${actHtml}
      </div>`;
  }).join("");

  grid.querySelectorAll("[data-member]").forEach((card) => {
    card.onclick = () => openDrawer(card.dataset.member);
  });
}

async function openDrawer(name) {
  if (!state.swarm?.members.some((m) => m.name === name)) return;
  state.drawerMember = name;
  $("memberDrawer").classList.remove("hidden");
  renderDrawer();
  await loadDrawerEvents(name);
}

function renderDrawer() {
  const sw = state.swarm;
  const m = sw?.members.find((x) => x.name === state.drawerMember);
  if (!m) return;
  $("drawerName").textContent = `@${m.name}`;
  $("drawerSub").textContent = `${m.agent} / ${m.model} · ${m.host} · ${m.status} · session=${m.session_id || "(new)"}`;

  const tk = m.tokens || {};
  const totIn = tk.input || 0;
  const cached = tk.cached || 0;
  const uncached = Math.max(0, totIn - cached);
  const cacheRate = totIn > 0 ? Math.round((cached / totIn) * 100) : 0;
  const diff = m.diff || {};
  const filesHtml = [
    ...(diff.files || []).map((f) => `<div class="mono">${esc(f.path)} <span class="diff-add">+${f.added}</span> <span class="diff-del">-${f.deleted}</span></div>`),
    ...(diff.untracked || []).map((u) => `<div class="mono muted">+ ${esc(u)} (new)</div>`),
  ].join("") || `<span class="muted">无文件改动</span>`;

  $("drawerCockpit").innerHTML = `
    <div class="cockpit-box">
      <div class="cockpit-label">状态 / 游标</div>
      <div class="cockpit-val">${esc(m.status)} (${esc(m.wake_mode)})</div>
      <div class="muted mono">已读 #${m.last_read_seq} · 未读 ${m.unread} · 发帖 ${m.posts}</div>
    </div>
    <div class="cockpit-box">
      <div class="cockpit-label">Token（未命中 / 输出）</div>
      <div class="cockpit-val">新输入 ${fmtTokens(uncached)} / 输出 ${fmtTokens(tk.output || 0)}</div>
      <div class="muted mono">总输入 ${fmtTokens(totIn)}（缓存命中 ${cacheRate}%）· 思考 ${fmtTokens(tk.thinking)} · ${m.duration_sec}s</div>
    </div>
    <div class="cockpit-box">
      <div class="cockpit-label">工作区 / 分支</div>
      <div class="cockpit-val">${esc(m.workspace_mode)} ${m.branch ? `(${esc(m.branch)})` : ""}</div>
      <div class="muted mono">${esc(m.workspace || "(inherit)")}</div>
    </div>
    <div class="cockpit-box">
      <div class="cockpit-label">改动文件 (+${diff.total_added || 0} / -${diff.total_deleted || 0})</div>
      <div style="max-height:74px;overflow:auto">${filesHtml}</div>
    </div>
  `;

  const tl = $("drawerTimeline");
  if (!state.drawerEvents.length) {
    tl.innerHTML = `<div class="muted">暂无执行轨迹</div>`;
  } else {
    tl.innerHTML = state.drawerEvents.slice(-80).map((ev) => {
      const t = (ev.ts || "").slice(11, 19);
      if (ev.type === "turn_start") return `<div class="ev-item ev-turn">[${t}] ▶ Turn #${ev.turn} (${esc(ev.agent)}/${esc(ev.model)} · ${esc(ev.reason)})</div>`;
      if (ev.type === "turn_end") return `<div class="ev-item ev-turn">[${t}] ■ Done rc=${ev.exit_code} · ${ev.duration_sec}s · in ${fmtTokens(ev.input_tokens)} / out ${fmtTokens(ev.output_tokens)}</div>`;
      if (ev.type === "tool") return `<div class="ev-item">[${t}] ⚙ ${esc(ev.name)}: ${esc(ev.summary || "")}</div>`;
      if (ev.type === "error") return `<div class="ev-item ev-error">[${t}] ✕ ${esc(ev.text || "")}</div>`;
      if (ev.type === "text") return `<div class="ev-item ev-text">${esc(ev.text || "")}</div>`;
      return `<div class="ev-item">[${t}] ${esc(JSON.stringify(ev))}</div>`;
    }).join("");
    tl.scrollTop = tl.scrollHeight;
  }
  $("drawerRawLog").textContent = state.drawerRaw || "(empty)";
}

function renderOverview() {
  const sw = state.swarm;
  if (!sw) return;
  $("overviewMeta").innerHTML = `
    <div><strong>标题：</strong>${esc(sw.title || "(untitled)")}</div>
    <div><strong>Swarm ID：</strong><span class="mono">${esc(sw.swarm_id)}</span></div>
    <div><strong>仓库：</strong><span class="mono">${esc(sw.repo || "-")}</span></div>
    <div><strong>消息总数：</strong>#${sw.head} · <strong>成员数：</strong>${sw.members.length}</div>
  `;

  const issues = sw.stall?.issues || [];
  const alertsEl = $("stallAlerts");
  if (!issues.length) {
    alertsEl.innerHTML = `<div class="alert-item ok"><span>✓ 未检测到卡死、报错或未响应点名</span></div>`;
  } else {
    alertsEl.innerHTML = issues.map((it) => `
      <div class="alert-item ${it.kind === "error" ? "err" : ""}">
        <span><strong>[${esc(it.kind)}] @${esc(it.member)}</strong>：${esc(it.detail)}</span>
        <button class="btn btn-ghost btn-sm" data-alert-member="${esc(it.member)}">查看</button>
      </div>`).join("");
    alertsEl.querySelectorAll("[data-alert-member]").forEach((b) => {
      b.onclick = () => openDrawer(b.dataset.alertMember);
    });
  }

  // Optional shared tasks table
  const tasks = sw.tasks || [];
  $("tasksCard").classList.toggle("hidden", tasks.length === 0);
  if (tasks.length) {
    $("tasksSummary").innerHTML = tasks.map((t) => `
      <div class="ws-row">
        <div><span class="tag">${esc(t.id)}</span> <strong>${esc(t.title)}</strong></div>
        <div class="mono">
          <span class="tag">${esc(t.status)}${t.lease_expired ? " (租约过期)" : ""}</span>
          ${t.owner ? ` @${esc(t.owner)}` : ""}
        </div>
      </div>`).join("");
  }

  // Workspaces & diffs
  const workers = sw.members.filter((m) => m.name !== "coordinator");
  $("workspaceSummary").innerHTML = workers.length ? workers.map((m) => {
    const d = m.diff || {};
    const fc = (d.files || []).length + (d.untracked || []).length;
    return `
      <div class="ws-row">
        <div>
          <strong>@${esc(m.name)}</strong>
          <span class="agent-badge agent-${esc(m.agent)}">${esc(m.agent)}</span>
          <span class="mono muted">${esc(m.workspace_mode)}${m.branch ? ` · ${esc(m.branch)}` : ""}</span>
        </div>
        <div class="mono">
          <span class="diff-add">+${d.total_added || 0}</span>
          <span class="diff-del">-${d.total_deleted || 0}</span>
          <span class="muted">(${fc} 文件)</span>
        </div>
      </div>`;
  }).join("") : `<div class="muted">暂无工人工作区</div>`;
}

function renderQuotas() {
  const q = state.quotas;
  if (!q) return;
  $("quotaUpdated").textContent = (q.updated_at || "").replace("T", " ").replace("Z", " UTC");
  const list = $("quotaList");
  list.innerHTML = (q.pools || []).map((p) => {
    const wins = Object.entries(p.windows || {});
    return wins.map(([wk, wv]) => {
      const pct = Number(wv.remaining_pct ?? 0);
      const cls = pct < 15 ? "low" : (pct < 40 ? "mid" : "");
      const note = wv.note ? ` · ${wv.note}` : (p.stale ? " · 陈旧" : "");
      return `
        <div class="quota-row">
          <div class="quota-head">
            <span>${esc(p.id)} [${esc(wk)}]</span>
            <span>${pct.toFixed(1)}%${esc(note)}</span>
          </div>
          <div class="bar-track"><div class="bar-fill ${cls}" style="width:${Math.max(0, Math.min(100, pct))}%"></div></div>
        </div>`;
    }).join("");
  }).join("");

  $("guardrailsList").innerHTML = `<strong>活跃安全底线：</strong><ul>${(q.guardrails || []).map((g) => `<li>${esc(g)}</li>`).join("")}</ul>`;
}

// Interactive Draggable Mention Graph + Replay
function renderGraph() {
  const sw = state.swarm;
  if (!sw) return;
  const svg = $("graphSvg");
  const rect = $("graphStage").getBoundingClientRect();
  const W = Math.max(rect.width || 800, 480);
  const H = Math.max(rect.height || 500, 380);
  svg.setAttribute("viewBox", `0 0 ${W} ${H}`);

  // Replay slider bounds
  const slider = $("replaySlider");
  slider.max = sw.head || 0;
  slider.value = state.replaySeq === null ? (sw.head || 0) : state.replaySeq;
  $("replayLabel").textContent = state.replaySeq === null ? `Live (#${sw.head})` : `回放 #${state.replaySeq} / #${sw.head}`;

  // Collect nodes (members + human if posted)
  const nodes = sw.members.map((m) => ({ ...m }));
  if (sw.messages.some((m) => m.agent === "human") && !nodes.some((n) => n.name === "human")) {
    nodes.push({ name: "human", agent: "human", model: "owner", status: "waiting", killed: false, host: "local" });
  }

  // Compute default circle positions if missing
  const cx = W / 2;
  const cy = H / 2;
  const rx = Math.min(W * 0.34, 280);
  const ry = Math.min(H * 0.34, 190);
  nodes.forEach((n, i) => {
    if (!state.nodePos[n.name]) {
      const ang = (Math.PI * 2 * i) / Math.max(nodes.length, 1) - Math.PI / 2;
      state.nodePos[n.name] = { x: cx + Math.cos(ang) * rx, y: cy + Math.sin(ang) * ry };
    }
  });

  // Compute edges up to replaySeq
  const maxSeq = state.replaySeq === null ? Infinity : state.replaySeq;
  const visMsgs = sw.messages.filter((m) => !m.control && m.seq <= maxSeq);
  const currentMsg = state.replaySeq !== null ? visMsgs.find((m) => m.seq === state.replaySeq) : visMsgs[visMsgs.length - 1];
  const edgeMap = new Map();
  const allCounts = {};

  visMsgs.forEach((m) => {
    const src = m.agent;
    (m.mentions || []).forEach((dst) => {
      if (dst === src) return;
      const k = `${src}->${dst}`;
      const e = edgeMap.get(k) || { from: src, to: dst, count: 0, viaAll: false, lastSeq: 0 };
      e.count += 1;
      e.lastSeq = m.seq;
      edgeMap.set(k, e);
    });
    if (m.all) {
      allCounts[src] = (allCounts[src] || 0) + 1;
      if (state.expandAll) {
        nodes.forEach((n) => {
          if (n.name === src || n.name === "human") return;
          const k = `${src}->${n.name}`;
          const e = edgeMap.get(k) || { from: src, to: n.name, count: 0, viaAll: true, lastSeq: 0 };
          e.count += 1;
          e.lastSeq = m.seq;
          edgeMap.set(k, e);
        });
      }
    }
  });

  const isDark = document.documentElement.dataset.theme === "dark";
  const edgeStroke = isDark ? "#52525b" : "#a1a1aa";
  const hiStroke = isDark ? "#60a5fa" : "#2563eb";
  const surface = isDark ? "#14161b" : "#ffffff";
  const border = isDark ? "#343846" : "#d4d4d8";
  const fg = isDark ? "#f4f4f5" : "#18181b";

  let out = `
    <defs>
      <marker id="arrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
        <path d="M 0 1 L 10 5 L 0 9 z" fill="${edgeStroke}" />
      </marker>
      <marker id="arrow-hi" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
        <path d="M 0 1 L 10 5 L 0 9 z" fill="${hiStroke}" />
      </marker>
    </defs>`;

  // Draw edges
  for (const e of edgeMap.values()) {
    const p1 = state.nodePos[e.from];
    const p2 = state.nodePos[e.to];
    if (!p1 || !p2) continue;
    const dx = p2.x - p1.x;
    const dy = p2.y - p1.y;
    const dist = Math.hypot(dx, dy) || 1;
    const pad = 54;
    const sx = p1.x + (dx / dist) * pad;
    const sy = p1.y + (dy / dist) * Math.min(24, pad * 0.5);
    const tx = p2.x - (dx / dist) * pad;
    const ty = p2.y - (dy / dist) * Math.min(24, pad * 0.5);
    const nx = -dy / dist;
    const ny = dx / dist;
    const mx = (sx + tx) / 2 + nx * 24;
    const my = (sy + ty) / 2 + ny * 24;
    const isHi = currentMsg && e.lastSeq === currentMsg.seq;
    const color = isHi ? hiStroke : edgeStroke;
    const width = Math.min(1.4 + e.count * 0.5, 4);
    const dash = e.viaAll ? `stroke-dasharray="5 4"` : "";
    const pathD = `M ${sx} ${sy} Q ${mx} ${my} ${tx} ${ty}`;
    out += `<path d="${pathD}" fill="none" stroke="${color}" stroke-width="${width}" ${dash} marker-end="url(#${isHi ? "arrow-hi" : "arrow"})" />`;
    if (isHi) {
      out += `<circle r="3.8" fill="${hiStroke}"><animateMotion dur="1.6s" repeatCount="indefinite" path="${pathD}" /></circle>`;
    }
    out += `<g transform="translate(${mx},${my})">
      <rect x="-15" y="-9" width="30" height="18" rx="9" fill="${surface}" stroke="${color}" stroke-width="1" />
      <text text-anchor="middle" dy="4" font-size="10.5" font-family="ui-monospace,monospace" fill="${color}">${isHi ? "#" + e.lastSeq : e.count}</text>
    </g>`;
  }

  // Draw nodes
  nodes.forEach((n) => {
    const p = state.nodePos[n.name];
    const dotColor = n.status === "working" ? "#16a34a" : n.status === "error" ? "#dc2626" : n.status === "stuck" || n.status === "quota" ? "#d97706" : "#71717a";
    const allTag = allCounts[n.name] && !state.expandAll ? ` @all×${allCounts[n.name]}` : "";
    const label = `@${n.name}`;
    const sub = `${n.agent}${n.host && n.host !== "local" ? "@" + n.host : ""}${allTag}`;
    const w = Math.max(118, Math.max(label.length, sub.length) * 7.6 + 34);
    out += `
      <g class="graph-node" data-node="${esc(n.name)}" transform="translate(${p.x},${p.y})" style="cursor:grab;opacity:${n.killed ? 0.5 : 1}">
        <rect x="${-w / 2}" y="-22" width="${w}" height="44" rx="10" fill="${surface}" stroke="${n.status === "working" ? dotColor : border}" stroke-width="${n.status === "working" ? 1.8 : 1.2}" />
        <circle cx="${-w / 2 + 14}" cy="-5" r="4.5" fill="${n.status === "waiting" ? "none" : dotColor}" stroke="${dotColor}" stroke-width="1.8" />
        <text x="${-w / 2 + 25}" y="-1" font-size="12.5" font-weight="600" fill="${fg}">${esc(label)}</text>
        <text x="${-w / 2 + 25}" y="14" font-size="10.5" font-family="ui-monospace,monospace" fill="#71717a">${esc(sub)}</text>
      </g>`;
  });

  svg.innerHTML = out;

  // Bind drag & click on nodes
  svg.querySelectorAll(".graph-node").forEach((g) => {
    const name = g.dataset.node;
    g.onpointerdown = (ev) => {
      ev.stopPropagation();
      const pt = svgPoint(svg, ev);
      state.dragging = { name, dx: state.nodePos[name].x - pt.x, dy: state.nodePos[name].y - pt.y, moved: false };
      g.setPointerCapture(ev.pointerId);
    };
    g.onpointermove = (ev) => {
      if (!state.dragging || state.dragging.name !== name) return;
      const pt = svgPoint(svg, ev);
      state.nodePos[name] = { x: pt.x + state.dragging.dx, y: pt.y + state.dragging.dy };
      state.dragging.moved = true;
      renderGraph();
    };
    g.onpointerenter = (ev) => {
      if (state.dragging) return;
      const m = nodes.find((x) => x.name === name);
      if (!m) return;
      const tk = m.tokens || {};
      const uncached = Math.max(0, (tk.input || 0) - (tk.cached || 0));
      const hit = tk.input ? Math.round((tk.cached / tk.input) * 100) : 0;
      const d = m.diff || {};
      const hc = $("graphHoverCard");
      hc.innerHTML = `
        <div style="font-weight:700;margin-bottom:4px">@${esc(m.name)} <span class="muted mono">${esc(m.agent)}/${esc(m.model || "-")}</span></div>
        <div class="mono muted">host=${esc(m.host || "local")} · status=${esc(m.status)} · turns=${m.turns || 0}</div>
        ${tk.input ? `<div class="mono" style="margin-top:4px">new ${fmtTokens(uncached)} · cache ${hit}% · out ${fmtTokens(tk.output || 0)}</div>` : ""}
        ${(d.total_added || d.total_deleted) ? `<div class="mono" style="margin-top:2px"><span class="diff-add">+${d.total_added}</span> <span class="diff-del">-${d.total_deleted}</span></div>` : ""}
      `;
      const stRect = $("graphStage").getBoundingClientRect();
      hc.style.left = Math.min(ev.clientX - stRect.left + 16, stRect.width - 290) + "px";
      hc.style.top = Math.max(12, ev.clientY - stRect.top - 10) + "px";
      hc.classList.remove("hidden");
    };
    g.onpointerleave = () => $("graphHoverCard").classList.add("hidden");
    g.onpointerup = () => {
      const wasClick = state.dragging && !state.dragging.moved;
      state.dragging = null;
      if (wasClick && name !== "human") openDrawer(name);
    };
  });

  // Replay preview bar
  const preview = $("replayPreview");
  if (state.replaySeq !== null && currentMsg) {
    preview.classList.remove("hidden");
    preview.innerHTML = `<strong>#${currentMsg.seq} @${esc(currentMsg.agent)}</strong> <span class="muted mono">${esc(currentMsg.time)}</span><div style="margin-top:4px">${formatMessageHtml((currentMsg.text || "").slice(0, 260))}</div>`;
  } else {
    preview.classList.add("hidden");
  }
}

function svgPoint(svg, ev) {
  const rect = svg.getBoundingClientRect();
  const vb = svg.viewBox.baseVal;
  return {
    x: ((ev.clientX - rect.left) / rect.width) * vb.width,
    y: ((ev.clientY - rect.top) / rect.height) * vb.height,
  };
}

// Boot
initTheme();
refreshAll(true);
setInterval(() => loadSwarmsList().catch(() => {}), 10000);
setInterval(() => loadQuotas(), 30000);
