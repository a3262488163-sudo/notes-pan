/* notes-pan main app frontend (vanilla JS) */
const $ = (id) => document.getElementById(id);

let state = null;
let docs = [];
let currentDocId = null;
let currentDoc = null;
let currentBlocks = [];
let blockSaveTimers = new Map();
let tableSaveTimers = new Map();
let tableImportBlockId = null;
let pmProjects = [];
let pmCurrentId = null;
let pmDetail = null;
let pmDocsMilestoneId = null;
let dataMetaTables = null;
let titleSaveTimer = null;
let loginManual = false;
let prevLoggedIn = false;
let prevPullAt = null;
let prevConflicts = 0;
let toastTimer = null;
let activeBlockId = null;
let savedRange = null;
let uploadTargetBlockId = null;
let outlineTimer = null;
let prevSyncState = null;
let sidebarTab = "docs";
let syncOverviewData = null;
let elementsInfo = null;
let notebooks = [];
let elementsNotebookId = "default";
let moveDocId = null;
let docListView = "month";
let setupData = null;
let setupPollTimer = null;
let setupOverlayActive = false;
let setupManualLogin = false;
let setupAuthUrlLoaded = false;
let setupScopeKey = "";
let setupWsKey = "";
let setupWsCreateMode = false;

async function api(path, opts = {}) {
  const headers = Object.assign({ "Content-Type": "application/json" }, opts.headers || {});
  const res = await fetch(path, Object.assign({}, opts, { headers }));
  let data = {};
  try { data = await res.json(); } catch (e) {}
  if (!res.ok) {
    const err = new Error(data.error || `HTTP ${res.status}`);
    err.data = data;
    err.status = res.status;
    throw err;
  }
  return data;
}

function toast(msg) {
  const el = $("toast");
  el.textContent = msg;
  el.hidden = false;
  clearTimeout(toastTimer);
  const dur = Math.min(9000, Math.max(2600, 1200 + String(msg).length * 45));
  toastTimer = setTimeout(() => { el.hidden = true; }, dur);
}

function fmtDateTime(ts) {
  if (!ts) return "";
  const d = new Date(ts * 1000);
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

function fmtTime(ts) {
  const d = new Date(ts * 1000);
  const p = (n) => String(n).padStart(2, "0");
  return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

function setPill(el, cls, text) {
  el.className = "pill " + cls;
  el.querySelector("span").textContent = text;
}

/* ---------------- state / status ---------------- */

async function refreshState() {
  try {
    const st = await api("/api/state");
    renderState(st);
  } catch (e) {
    setPill($("pill-service"), "bad", "主程序未响应");
  }
}

function renderState(st) {
  state = st;
  const cfg = st.config || {};

  // service pill
  if (st.service === "ok") setPill($("pill-service"), "ok", "服务在线");
  else if (st.service === "down") setPill($("pill-service"), "bad", "网盘服务未启动");
  else if (st.service === "offline") setPill($("pill-service"), "warn", "离线");
  else setPill($("pill-service"), "muted", st.logged_in ? "连接中…" : "未登录");

  // netdisk pill (auth + baidu authorization)
  if (st.auth === "expired") setPill($("pill-netdisk"), "bad", "网盘登录失效");
  else if (st.auth === "error") setPill($("pill-netdisk"), "bad", "网盘登录异常");
  else if (st.netdisk === "expired" || st.netdisk === "error") setPill($("pill-netdisk"), "bad", "百度授权异常");
  else if (st.service === "offline" || st.service === "down") setPill($("pill-netdisk"), "warn", "网盘离线");
  else if (st.auth === "ok" && st.netdisk === "ok") setPill($("pill-netdisk"), "ok", "网盘已登录");
  else setPill($("pill-netdisk"), "muted", "网盘");

  // sync pill
  switch (st.sync) {
    case "ok": setPill($("pill-sync"), "ok", "已同步" + (st.last_sync_at ? " " + fmtTime(st.last_sync_at) : "")); break;
    case "syncing": setPill($("pill-sync"), "busy", "同步中…"); break;
    case "offline": setPill($("pill-sync"), "warn", "离线（本地已保存）"); break;
    case "auth_required": setPill($("pill-sync"), "bad", "等待重新登录"); break;
    case "netdisk_expired": setPill($("pill-sync"), "bad", "等待重新授权"); break;
    case "error": setPill($("pill-sync"), "bad", "同步出错"); break;
    default: setPill($("pill-sync"), "muted", st.logged_in ? "准备同步" : "未登录");
  }

  const pending = $("pill-pending");
  if (st.pending_ops > 0) {
    pending.hidden = false;
    pending.textContent = `待同步 ${st.pending_ops} 条`;
  } else {
    pending.hidden = true;
  }

  $("btn-logout").hidden = !st.logged_in;
  $("btn-push").disabled = !st.logged_in;
  $("btn-pull").disabled = !st.logged_in;
  $("btn-rebuild").disabled = !st.logged_in;
  $("btn-snapshot").disabled = !st.logged_in;

  const conflictCount = st.conflicts || 0;
  $("btn-conflicts").hidden = !(st.logged_in && conflictCount > 0);
  $("conflict-badge").textContent = conflictCount;
  if (st.logged_in && conflictCount > prevConflicts && $("conflicts-overlay").hidden) {
    toast(`发现 ${conflictCount} 个拉取冲突，可点击「冲突处理」查看`);
  }
  prevConflicts = st.logged_in ? conflictCount : 0;

  // Manual pull finished -> refresh docs/blocks from local DB.
  if (st.logged_in) {
    if (prevPullAt === null) {
      prevPullAt = st.last_pull_at || 0;
    } else if ((st.last_pull_at || 0) !== prevPullAt && st.sync !== "syncing") {
      // Wait until the whole sync cycle finishes before refreshing the editor,
      // otherwise a follow-up auto-push would make us miss the reload.
      prevPullAt = st.last_pull_at || 0;
      (async () => {
        await loadDocs();
        if (currentDocId) await selectDoc(currentDocId);
      })();
    }
  } else {
    prevPullAt = null;
  }

  const acct = (cfg.baidu_account || {});
  const pillBaidu = $("pill-baidu");
  if (acct.baidu_name) {
    pillBaidu.hidden = false;
    pillBaidu.className = "pill ok";
    pillBaidu.querySelector("span").textContent = `百度: ${acct.baidu_name}`;
  } else {
    pillBaidu.hidden = true;
  }
  // keep reauth modal status synced with server state
  if (!reAuthOverlay().hidden && reauthAutoFlow) {
    const ra = st.reauth || {};
    if (ra.state === "waiting" || ra.state === "success" || ra.state === "error") {
      setReauthStatus(ra.state, ra.message || "");
    }
  }

  renderBanners(st);
  renderProgress(st);

  // Pull/sync finished -> toast result (the progress panel disappears once done).
  if (prevSyncState === "syncing" && st.sync === "ok" && st.last_result &&
      Object.prototype.hasOwnProperty.call(st.last_result, "ops_applied")) {
    const lr = st.last_result;
    let msg = `拉取完成：应用 ${lr.ops_applied} 条改动`;
    if (lr.snapshot_adopted) msg += "，已采用最新快照";
    if (lr.time_window) msg += "（按时间窗口）";
    if (lr.evicted_skipped) msg += `；${lr.evicted_skipped} 条仅云端文档改动未合并，点列表 ☁ 仅云端 可恢复`;
    if (lr.rebuild) {
      if (lr.rebuild.error) msg += `；重建仅云端文档失败：${lr.rebuild.error}`;
      else if (lr.rebuild.count) msg += `；已重建 ${lr.rebuild.count} 篇仅云端文档`;
      else if (lr.rebuild.missing && lr.rebuild.missing.length) {
        msg += `；${lr.rebuild.missing.length} 篇仅云端文档在云端不存在`;
      } else msg += "；没有需要重建的仅云端文档";
    }
    toast(msg);
  } else if (prevSyncState === "syncing" && st.sync && st.sync !== "ok" && st.sync !== "syncing") {
    toast(st.message || "同步失败");
  }
  prevSyncState = st.sync;

  // first-run setup / login overlay auto-management
  const overlay = $("login-overlay");
  if (st.logged_in) {
    if (!overlay.hidden && !loginManual) hideLogin();
    setupManualLogin = false;
    if (setupOverlayActive && setupData && setupData.complete) closeSetup();
    if (!prevLoggedIn) {
      prevLoggedIn = true;
      loadDocs();
    }
  } else {
    prevLoggedIn = false;
    if (st.setup_required && !setupManualLogin) {
      if (!overlay.hidden) hideLogin();
      if (!setupOverlayActive) openSetup();
    } else if (overlay.hidden) {
      openLogin(false);
    }
  }
}

function fmtBytes(n) {
  n = Number(n) || 0;
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / 1048576).toFixed(2)} MB`;
}

function renderProgress(st) {
  const panel = $("progress-panel");
  const prog = st && st.progress;
  const show = !!(prog && (st.sync === "syncing" || prog.active));
  if (!show) {
    panel.hidden = true;
    return;
  }
  panel.hidden = false;
  $("pp-title").textContent = prog.title ||
    (prog.op === "restore" ? "正在从云端恢复文档…" : "正在拉取…");

  const pct = (prog.percent === null || prog.percent === undefined)
    ? null : Number(prog.percent);
  const fill = $("pp-bar-fill");
  if (pct === null || isNaN(pct)) {
    fill.classList.add("indeterminate");
    fill.style.width = "100%";
    $("pp-percent").textContent = "处理中…";
  } else {
    fill.classList.remove("indeterminate");
    const clamped = Math.max(0, Math.min(100, pct));
    fill.style.width = clamped + "%";
    $("pp-percent").textContent = (clamped >= 99.95 ? "100" : clamped.toFixed(clamped < 10 ? 1 : 0)) + "%";
  }

  $("pp-message").textContent = prog.message || "";

  const stepsBox = $("pp-steps");
  stepsBox.innerHTML = "";
  (prog.steps || []).forEach((s) => {
    const li = document.createElement("div");
    li.className = "pp-step " + (s.state || "pending");
    const ic = document.createElement("span");
    ic.className = "pp-step-icon";
    ic.textContent = s.state === "done" ? "✓" : (s.state === "active" ? "●" : "○");
    const lb = document.createElement("span");
    lb.textContent = s.label || s.key || "";
    li.appendChild(ic);
    li.appendChild(lb);
    stepsBox.appendChild(li);
  });

  const parts = [];
  if ((prog.total || 0) > 0) parts.push(`进度 ${prog.done || 0}/${prog.total}`);
  if ((prog.bytes_total || 0) > 0) {
    parts.push(`${fmtBytes(prog.bytes_done)} / ${fmtBytes(prog.bytes_total)}`);
  } else if ((prog.bytes_done || 0) > 0) {
    parts.push(fmtBytes(prog.bytes_done));
  }
  if ((prog.bytes_current || 0) > 0) {
    parts.push((prog.bytes_current_total || 0) > 0
      ? `当前文件 ${fmtBytes(prog.bytes_current)} / ${fmtBytes(prog.bytes_current_total)}`
      : `当前文件已下载 ${fmtBytes(prog.bytes_current)}`);
  }
  if (prog.item) parts.push(prog.item);
  const detail = $("pp-detail");
  detail.textContent = parts.join(" · ");
  detail.title = parts.join(" · ");

  const started = prog.started_at || (Date.now() / 1000);
  const elapsed = Math.max(0, Math.round(Date.now() / 1000 - started));
  $("pp-elapsed").textContent = `已用 ${elapsed}s`;
}

function renderBanners(st) {
  const box = $("banners");
  box.innerHTML = "";
  if (!st.logged_in && st.setup_required) return;
  const cfg = st.config || {};
  const add = (cls, text, detail, actions) => {
    const div = document.createElement("div");
    div.className = "banner " + cls;
    const t = document.createElement("div");
    t.className = "banner-text";
    t.textContent = text;
    if (detail) {
      const d = document.createElement("span");
      d.className = "banner-detail";
      d.textContent = detail;
      t.appendChild(d);
    }
    div.appendChild(t);
    (actions || []).forEach((a) => {
      const b = document.createElement("button");
      b.textContent = a.label;
      b.addEventListener("click", a.onClick);
      div.appendChild(b);
    });
    box.appendChild(div);
  };

  if (st.auth === "expired" || st.sync === "auth_required") {
    add("bad", "网盘登录已失效，请重新输入账号和密码。", st.detail, [
      { label: "重新登录", onClick: () => openLogin(true) },
    ]);
    return;
  }
  if (st.netdisk === "expired" || st.netdisk === "error" || st.sync === "netdisk_expired") {
    add("bad", st.message || "百度网盘授权可能已失效，请重新授权。", st.detail, [
      { label: "重新授权百度网盘", onClick: openBaiduModal },
    ]);
    return;
  }
  if (st.service === "down") {
    const actions = [];
    if (cfg.alist_exe_exists) actions.push({ label: "启动网盘服务", onClick: startService });
    add("bad", "网盘服务（AList）未启动或无法连接。", "", actions);
    return;
  }
  if (st.service === "offline" || st.sync === "offline") {
    add("warn", st.message || "当前处于离线状态，改动已保存在本地，联网后会自动同步。", st.detail);
    return;
  }
  if (st.sync === "error") {
    add("bad", st.message || "同步出错，改动已保存在本地。", st.detail, [
      { label: "重试", onClick: () => triggerPush() },
    ]);
  }
}

async function startService() {
  toast("正在启动网盘服务…");
  try {
    const r = await api("/api/start-service", { method: "POST", body: "{}" });
    if (r.ok) toast(r.message || "服务已启动");
    else toast(r.error || "启动失败");
  } catch (e) { toast(e.message); }
  refreshState();
}

async function triggerPush() {
  try {
    await api("/api/push", { method: "POST", body: "{}" });
    toast("已触发推送");
  } catch (e) { toast(e.message); }
  refreshState();
}

function toLocalInputValue(date) {
  const p = (n) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${p(date.getMonth() + 1)}-${p(date.getDate())}T${p(date.getHours())}:${p(date.getMinutes())}`;
}

function setPullRange(hours) {
  const now = new Date();
  const from = new Date(now.getTime() - hours * 3600 * 1000);
  $("pull-since").value = toLocalInputValue(from);
  $("pull-until").value = toLocalInputValue(now);
}

function openPullModal() {
  if (!state || !state.logged_in) { toast("请先登录"); return; }
  const radios = document.getElementsByName("pull-mode");
  radios.forEach((r) => { r.checked = (r.value === "incremental"); });
  $("pull-time-fields").hidden = true;
  $("pull-err").textContent = "";
  const cfg = (state.config && state.config.settings) || {};
  setPullRange(Number(cfg.pull_default_hours) || 24);
  const last = state.last_pull_at
    ? fmtDateTime(state.last_pull_at)
    : "尚未拉取过";
  $("pull-info").textContent = `上次拉取：${last}`;
  $("pull-rebuild").checked = false;
  updatePullRebuildHint();
  $("pull-overlay").hidden = false;
}

function closePullModal() {
  $("pull-overlay").hidden = true;
}

function updatePullRebuildHint() {
  const mode = (Array.from(document.getElementsByName("pull-mode")).find((r) => r.checked) || {}).value || "incremental";
  const hint = $("pull-rebuild-hint");
  if (mode === "time") {
    hint.textContent = "勾选后：按时间拉取完成后，会从云端快照+日志重建「所选时间段内最后更新或释放过」的仅云端文档（显示在进度面板中）。";
  } else {
    hint.textContent = "勾选后：增量拉取完成后，会从云端快照+日志重建当前全部仅云端文档（显示在进度面板中）。";
  }
}

async function submitPull() {
  const btn = $("pull-submit");
  const errEl = $("pull-err");
  errEl.textContent = "";
  const mode = (Array.from(document.getElementsByName("pull-mode")).find((r) => r.checked) || {}).value || "incremental";
  const payload = { mode, rebuild_evicted: $("pull-rebuild").checked };
  if (mode === "time") {
    const sv = $("pull-since").value;
    const uv = $("pull-until").value;
    const since = sv ? new Date(sv).getTime() : null;
    const until = uv ? new Date(uv).getTime() : null;
    if ((sv && isNaN(since)) || (uv && isNaN(until))) { errEl.textContent = "时间格式不正确"; return; }
    if (!sv && !uv) { errEl.textContent = "请选择开始时间或结束时间"; return; }
    if (since !== null && until !== null && since > until) { errEl.textContent = "开始时间不能晚于结束时间"; return; }
    payload.since_ms = since;
    payload.until_ms = until;
  }
  btn.disabled = true;
  btn.textContent = "提交中…";
  try {
    const r = await api("/api/pull", { method: "POST", body: JSON.stringify(payload) });
    if (!r.ok) { errEl.textContent = r.error || "拉取失败"; return; }
    closePullModal();
    const rebuild = payload.rebuild_evicted ? "并重建仅云端文档" : "";
    toast((mode === "time" ? "已开始按时间拉取" : "已开始增量拉取") + rebuild);
    refreshState();
  } catch (e) {
    errEl.textContent = e.message || "拉取失败";
  } finally {
    btn.disabled = false;
    btn.textContent = "开始拉取";
  }
}

async function triggerSnapshot() {
  try {
    await api("/api/snapshot", { method: "POST", body: "{}" });
    toast("已请求生成快照");
  } catch (e) { toast(e.message); }
  refreshState();
}

/* ---------------- first-run setup wizard ---------------- */

function setupStepLabel(status) {
  return {
    pending: "等待中",
    running: "进行中",
    done: "已完成",
    failed: "失败",
    skipped: "已跳过",
  }[status] || "等待中";
}

function renderSetupStatus(data) {
  setupData = data || {};
  const steps = setupData.steps || [];
  const box = $("setup-steps");
  box.innerHTML = "";
  let baiduActive = false;
  steps.forEach((s, idx) => {
    const row = document.createElement("div");
    row.className = "setup-step " + (s.status || "pending");
    const ic = document.createElement("span");
    ic.className = "setup-step-icon";
    ic.textContent = s.status === "done" ? "✓"
      : s.status === "failed" ? "✗"
      : s.status === "running" ? "●"
      : s.status === "skipped" ? "—" : "○";
    const body = document.createElement("div");
    body.className = "setup-step-body";
    const title = document.createElement("div");
    title.className = "setup-step-title";
    title.textContent = `${idx + 1}. ${s.title || s.id}`;
    const detail = document.createElement("div");
    detail.className = "setup-step-detail";
    detail.textContent = s.detail || "";
    body.appendChild(title);
    body.appendChild(detail);
    if (s.message) {
      const msg = document.createElement("div");
      msg.className = "setup-step-msg";
      msg.textContent = s.message;
      body.appendChild(msg);
    }
    if (s.log && (s.status === "failed" || s.id === "env")) {
      const log = document.createElement("div");
      log.className = "setup-step-log";
      log.textContent = s.log;
      body.appendChild(log);
    }
    const badge = document.createElement("span");
    badge.className = "setup-step-status";
    badge.textContent = setupStepLabel(s.status);
    row.appendChild(ic);
    row.appendChild(body);
    row.appendChild(badge);
    box.appendChild(row);
    if (s.id === "baidu" && s.status === "running") baiduActive = true;
  });

  const running = !!setupData.running;
  const startBtn = $("setup-start");
  const err = $("setup-err");
  const anyFailed = steps.some((s) => s.status === "failed");
  if (running) {
    startBtn.disabled = true;
    startBtn.textContent = "初始化中…";
    $("setup-alist-url").disabled = true;
    err.textContent = "";
  } else if (setupData.complete) {
    startBtn.disabled = true;
    startBtn.textContent = "初始化完成";
    $("setup-alist-url").disabled = true;
    err.textContent = "";
  } else {
    startBtn.disabled = false;
    startBtn.textContent = (anyFailed || setupData.error) ? "重试初始化" : "开始初始化并同步";
    $("setup-alist-url").disabled = false;
    err.textContent = setupData.error || "";
  }
  // join/create workspace chooser: setup pauses after Baidu binding
  const aw = setupData.awaiting_workspace;
  const wsPanel = $("setup-workspace-panel");
  if (aw && running) {
    const wsKey = `${aw.dir}:${aw.exists}:${aw.ws_id}:${aw.suggested_dir}`;
    if (wsKey !== setupWsKey) {
      setupWsKey = wsKey;
      setupWsCreateMode = !aw.exists;
      renderSetupWorkspacePanel(aw);
    }
    wsPanel.hidden = false;
    startBtn.hidden = true;
  } else {
    wsPanel.hidden = true;
    if (!running) setupWsKey = "";
    startBtn.hidden = false;
  }
  const waiting = !!(running && baiduActive);
  $("setup-waiting-hint").hidden = !waiting;
  $("setup-manual-callback").hidden = !waiting;
  if (waiting) $("setup-manual-callback").open = true;

  // folder/project scope picker (setup pauses while the user chooses)
  const scope = setupData.awaiting_scope;
  if (scope && Array.isArray(scope.options)) {
    const key = scope.kind + ":" + scope.options.map((o) => o.id).join(",");
    if (key !== setupScopeKey) {
      setupScopeKey = key;
      $("setup-scope-title").textContent = scope.kind === "folder"
        ? "选择要同步到本机的文档夹（可多选）"
        : "选择要同步到本机的项目（可多选）";
      const box = $("setup-scope-options");
      box.innerHTML = "";
      scope.options.forEach((o) => {
        const lbl = document.createElement("label");
        const cb = document.createElement("input");
        cb.type = "checkbox";
        cb.value = o.id;
        const sp = document.createElement("span");
        sp.textContent = `${o.name}（${o.count || 0} 篇）`;
        lbl.appendChild(cb);
        lbl.appendChild(sp);
        box.appendChild(lbl);
      });
    }
    $("setup-scope-panel").hidden = false;
    $("setup-scope-submit").disabled = false;
    $("setup-scope-submit").textContent = "继续同步所选范围";
    $("setup-err").textContent = "";
  } else {
    setupScopeKey = "";
    $("setup-scope-panel").hidden = true;
  }
}

function renderSetupWorkspacePanel(aw) {
  const probe = $("setup-ws-probe");
  if (aw.exists) {
    probe.textContent = `检测到云端已有工作区：目录 /${aw.dir}，工作区编号 ${aw.ws_id}。要共享其中的笔记，请输入创建者设置的工作区口令；想用自己的口令，可在下方改用另一个目录创建独立工作区。`;
  } else {
    probe.textContent = `未检测到云端工作区（目录 /${aw.dir} 可用）。将创建一个新的加密工作区，请设置目录名与口令。`;
  }
  $("setup-ws-dir").value = aw.suggested_dir || aw.dir || "notes-pan";
  $("setup-join-passphrase").value = "";
  $("setup-create-passphrase").value = "";
  $("setup-create-passphrase2").value = "";
  $("setup-ws-err").textContent = "";
  applySetupWorkspaceMode();
}

function applySetupWorkspaceMode() {
  const aw = (setupData && setupData.awaiting_workspace) || {};
  const showCreate = setupWsCreateMode || !aw.exists;
  $("setup-join-form").hidden = showCreate;
  $("setup-create-form").hidden = !showCreate;
  $("setup-switch-join").hidden = !(showCreate && aw.exists);
  $("setup-switch-create").hidden = showCreate || !aw.exists;
  $("setup-ws-err").textContent = "";
}

async function submitSetupWorkspace(mode) {
  const errEl = $("setup-ws-err");
  errEl.textContent = "";
  const aw = (setupData && setupData.awaiting_workspace) || {};
  let payload;
  let btn;
  if (mode === "join") {
    const pass = $("setup-join-passphrase").value;
    if (pass.length < 6) {
      errEl.textContent = "请输入至少 6 位的已有工作区口令";
      return;
    }
    payload = { workspace_mode: "join", workspace_passphrase: pass, workspace_dir: aw.dir || "" };
    btn = $("setup-join-submit");
  } else {
    const dir = $("setup-ws-dir").value.trim();
    const p1 = $("setup-create-passphrase").value;
    const p2 = $("setup-create-passphrase2").value;
    if (!dir) {
      errEl.textContent = "请填写网盘工作区目录名";
      return;
    }
    if (/[\\/:*?"<>|]/.test(dir)) {
      errEl.textContent = "目录名不能包含 / \\ : * ? \" < > |";
      return;
    }
    if (p1.length < 6) {
      errEl.textContent = "工作区口令至少 6 位";
      return;
    }
    if (p1 !== p2) {
      errEl.textContent = "两次输入的口令不一致";
      return;
    }
    payload = { workspace_mode: "create", workspace_passphrase: p1, workspace_dir: dir };
    btn = $("setup-create-submit");
  }
  const label = btn.textContent;
  btn.disabled = true;
  btn.textContent = "正在检查并继续…";
  try {
    const r = await api("/api/setup/workspace", { method: "POST", body: JSON.stringify(payload) });
    renderSetupStatus(r);
    stopSetupPoll();
    setupPollTimer = setTimeout(async () => {
      setupPollTimer = null;
      await refreshSetupStatus();
    }, 400);
  } catch (e) {
    errEl.textContent = e.message || "提交工作区选择失败";
    btn.disabled = false;
    btn.textContent = label;
  }
}

function setupSelectedStrategy() {
  const el = document.querySelector('input[name="setup-strategy"]:checked');
  return el ? el.value : "full";
}

function onSetupStrategyChange() {
  $("setup-time-fields").hidden = setupSelectedStrategy() !== "time";
}

function setupDefaultTimeRange() {
  const fmt = (d) => {
    const p = (n) => String(n).padStart(2, "0");
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}`;
  };
  const now = new Date();
  if (!$("setup-time-since").value) {
    $("setup-time-since").value = fmt(new Date(now.getTime() - 7 * 24 * 3600 * 1000));
  }
  if (!$("setup-time-until").value) {
    $("setup-time-until").value = fmt(now);
  }
}

async function submitSetupScope() {
  const ids = Array.from(document.querySelectorAll("#setup-scope-options input:checked"))
    .map((x) => x.value);
  const errEl = $("setup-err");
  if (!ids.length) {
    errEl.textContent = "请至少选择一项";
    return;
  }
  errEl.textContent = "";
  const btn = $("setup-scope-submit");
  btn.disabled = true;
  btn.textContent = "正在继续…";
  try {
    const r = await api("/api/setup/scope", {
      method: "POST",
      body: JSON.stringify({ ids }),
    });
    renderSetupStatus(r);
    stopSetupPoll();
    setupPollTimer = setTimeout(async () => {
      setupPollTimer = null;
      await refreshSetupStatus();
    }, 400);
  } catch (e) {
    errEl.textContent = e.message || "提交同步范围失败";
    btn.disabled = false;
    btn.textContent = "继续同步所选范围";
  }
}

function stopSetupPoll() {
  if (setupPollTimer) {
    clearTimeout(setupPollTimer);
    setupPollTimer = null;
  }
}

function openSetup() {
  setupOverlayActive = true;
  setupManualLogin = false;
  setupWsKey = "";
  setupWsCreateMode = false;
  $("setup-overlay").hidden = false;
  setupDefaultTimeRange();
  onSetupStrategyChange();
  if (!setupAuthUrlLoaded) {
    api("/api/baidu/auth-url").then((r) => {
      if (r.url) $("setup-auth-link").href = r.url;
      setupAuthUrlLoaded = true;
    }).catch(() => {});
  }
  refreshSetupStatus();
}

function closeSetup() {
  setupOverlayActive = false;
  $("setup-overlay").hidden = true;
  stopSetupPoll();
}

async function refreshSetupStatus() {
  try {
    const data = await api("/api/setup/status");
    renderSetupStatus(data);
    if (data.complete) {
      stopSetupPoll();
      closeSetup();
      toast("初始化完成，已从云端同步全部数据");
      await refreshState();
      await loadDocs();
      return data;
    }
    if (data.running) {
      if (!setupPollTimer) {
        setupPollTimer = setTimeout(async () => {
          setupPollTimer = null;
          await refreshSetupStatus();
        }, 500);
      }
    } else {
      stopSetupPoll();
    }
    return data;
  } catch (e) {
    if (setupOverlayActive) {
      $("setup-err").textContent = "读取初始化状态失败：" + (e.message || e);
    }
    return null;
  }
}

async function startSetup() {
  const errEl = $("setup-err");
  errEl.textContent = "";
  const payload = {};
  const strategy = setupSelectedStrategy();
  payload.sync_strategy = strategy;
  if (strategy === "time") {
    const sinceVal = $("setup-time-since").value;
    const untilVal = $("setup-time-until").value;
    if (!sinceVal && !untilVal) {
      errEl.textContent = "按时间同步请选择开始时间或结束时间";
      return;
    }
    if (sinceVal) payload.since_ms = new Date(sinceVal).getTime();
    if (untilVal) payload.until_ms = new Date(untilVal).getTime();
    if (payload.since_ms != null && payload.until_ms != null &&
        payload.since_ms > payload.until_ms) {
      errEl.textContent = "开始时间不能晚于结束时间";
      return;
    }
  }
  const alistUrl = $("setup-alist-url").value.trim();
  if (alistUrl) payload.alist_url = alistUrl;
  setupScopeKey = "";
  $("setup-scope-panel").hidden = true;
  const btn = $("setup-start");
  btn.disabled = true;
  btn.textContent = "正在启动…";
  try {
    const r = await api("/api/setup/start", { method: "POST", body: JSON.stringify(payload) });
    renderSetupStatus(r);
    stopSetupPoll();
    setupPollTimer = setTimeout(async () => {
      setupPollTimer = null;
      await refreshSetupStatus();
    }, 400);
  } catch (e) {
    errEl.textContent = e.message || "启动初始化失败";
    btn.disabled = false;
    btn.textContent = "开始初始化并同步";
  }
}

function setupUseManualLogin() {
  setupManualLogin = true;
  closeSetup();
  openLogin(true);
}

async function submitSetupBaiduCallback() {
  const errEl = $("setup-callback-err");
  errEl.textContent = "";
  const text = $("setup-callback").value.trim();
  if (!text) {
    errEl.textContent = "请粘贴百度回调 URL 或页面内容";
    return;
  }
  try {
    const r = await api("/api/baidu/exchange", {
      method: "POST",
      body: JSON.stringify({ callback_text: text }),
    });
    if (!r.ok) {
      errEl.textContent = r.error || "提交授权码失败";
      return;
    }
    $("setup-callback").value = "";
    toast("百度授权已提交，正在继续初始化…");
    refreshSetupStatus();
  } catch (e) {
    errEl.textContent = e.message || "提交授权码失败";
  }
}

/* ---------------- login modal ---------------- */

function openLogin(manual) {
  loginManual = !!manual;
  const st = state || { config: {} };
  const cfg = st.config || {};
  $("login-remote").value = cfg.remote_url || "";
  $("login-user").value = cfg.username || "";
  $("login-pass").value = "";
  $("login-passphrase").value = "";
  const needsPassphrase = !cfg.workspace_ready && !cfg.has_saved_passphrase;
  $("passphrase-row").hidden = !needsPassphrase;
  const baiduAcct = (cfg.baidu_account || {}).baidu_name;
  const acctLine = baiduAcct ? `
已绑定百度网盘账号：${baiduAcct}` : "";
  if (st.logged_in) {
    $("login-title").textContent = "重新登录网盘账号";
    $("login-hint").textContent = "只需再次输入网盘账号和密码即可恢复同步；本地数据和工作区口令已保存。" + acctLine;
  } else if (cfg.has_workspace) {
    $("login-title").textContent = "登录网盘";
    if (cfg.has_saved_passphrase) {
      $("login-hint").textContent = "输入网盘账号和密码即可继续；本地笔记和工作区口令已保存在本机，重新登录后会自动同步。";
    } else {
      $("login-hint").textContent = "本地笔记已保留；请输入网盘账号和密码，并输入工作区口令解锁本地笔记。";
    }
  } else {
    $("login-title").textContent = "登录网盘并开始";
    $("login-hint").textContent = "首次使用请设置工作区口令（多设备一致，用于端到端加密）；已有工作区的设备填原口令即可加入。" + acctLine;
  }
  $("login-cancel").hidden = !manual;
  $("login-err").textContent = "";
  $("login-overlay").hidden = false;
  setTimeout(() => $("login-pass").focus(), 30);
}

function hideLogin() {
  $("login-overlay").hidden = true;
  loginManual = false;
}

function resetNotesView() {
  docs = [];
  currentDocId = null;
  currentDoc = null;
  currentBlocks = [];
  blockSaveTimers.clear();
  activeBlockId = null;
  savedRange = null;
  renderDocList();
  renderOutline();
  $("doc-view").hidden = true;
  $("empty-state").hidden = false;
  $("doc-title").value = "";
  $("blocks").innerHTML = "";
}

async function logout() {
  if (!confirm("退出登录？本地笔记会保留在本机，之后重新输入网盘账号和密码即可继续同步。")) return;
  try {
    const r = await api("/api/logout", { method: "POST", body: "{}" });
    resetNotesView();
    hideLogin();
    renderState(r.state);
    refreshState();
    openLogin(false);
  } catch (e) {
    toast("退出登录失败：" + e.message);
  }
}

async function submitLogin() {
  const btn = $("login-submit");
  const errEl = $("login-err");
  errEl.textContent = "";
  const payload = {
    remote_url: $("login-remote").value.trim(),
    username: $("login-user").value.trim(),
    password: $("login-pass").value,
  };
  if (!$("passphrase-row").hidden) payload.workspace_passphrase = $("login-passphrase").value;
  btn.disabled = true;
  btn.textContent = "登录中…";
  try {
    const r = await api("/api/login", { method: "POST", body: JSON.stringify(payload) });
    if (!r.ok) {
      errEl.textContent = r.error || "登录失败";
      return;
    }
    hideLogin();
    renderState(r.state);
    loadDocs();
  } catch (e) {
    errEl.textContent = e.message || "登录失败";
  } finally {
    btn.disabled = false;
    btn.textContent = "登录";
  }
}

/* ---------------- baidu account / reauthorization ---------------- */

let reauthPollTimer = null;
let reauthAutoFlow = false;   // true only for an auth flow started in this modal session

function reAuthOverlay() { return $("baidu-overlay"); }

function setReauthStatus(state, message) {
  const el = $("baidu-status");
  el.textContent = message || "";
  el.className = "reauth-status" + (state === "success" ? " ok" : state === "error" ? " err" : "");
  if (state === "error") $("baidu-err").textContent = message || "";
}

function stopReauthPolling() {
  if (reauthPollTimer) { clearInterval(reauthPollTimer); reauthPollTimer = null; }
}

async function checkReauthStatus() {
  try {
    const r = await api("/api/baidu/reauth-status");
    const ra = r.reauth || {};
    if (ra.state === "waiting") {
      setReauthStatus("waiting", ra.message || "等待在百度授权窗口完成登录授权…");
    } else if (ra.state === "success") {
      stopReauthPolling();
      setReauthStatus("success", ra.message || "授权成功");
      if (reauthAutoFlow) {
        reauthAutoFlow = false;
        setTimeout(() => {
          reAuthOverlay().hidden = true;
          toast(ra.message || "百度网盘授权已更新");
          refreshState();
        }, 500);
      }
    } else if (ra.state === "error") {
      stopReauthPolling();
      setReauthStatus("error", ra.message || "授权失败");
    }
  } catch (e) { /* ignore transient poll errors */ }
}

async function openBaiduModal() {
  const acct = ((state && state.config && state.config.baidu_account) || {});
  $("baidu-account-hint").textContent = acct.baidu_name
    ? `当前绑定百度网盘账号：${acct.baidu_name}（授权凭证由系统维护；点下方按钮可重新获取授权）`
    : "尚未绑定百度网盘账号；点下方按钮登录百度账号完成授权。";
  $("baidu-logout").hidden = !acct.baidu_name;
  $("baidu-callback").value = "";
  $("baidu-err").textContent = "";
  $("baidu-status").textContent = "";
  $("baidu-status").className = "reauth-status";
  try {
    const r = await api("/api/baidu/auth-url");
    $("baidu-auth-link").href = r.url;
  } catch (e) {}
  reauthAutoFlow = false;
  reAuthOverlay().hidden = false;
  // Only resume polling if an authorization is actually in flight; never treat a
  // historical "success" from an earlier flow as a reason to auto-close the modal.
  try {
    const r = await api("/api/baidu/reauth-status");
    const ra = r.reauth || {};
    if (ra.state === "waiting") {
      reauthAutoFlow = true;
      setReauthStatus("waiting", ra.message || "等待在百度授权窗口完成登录授权…");
      stopReauthPolling();
      reauthPollTimer = setInterval(checkReauthStatus, 1000);
    } else if (ra.state === "success") {
      setReauthStatus("success", ra.message ? "上次" + ra.message : "上次授权成功");
    } else if (ra.state === "error") {
      setReauthStatus("error", ra.message || "");
    }
  } catch (e) {}
}

async function startBaiduAuth() {
  const btn = $("baidu-auto-start");
  $("baidu-err").textContent = "";
  reauthAutoFlow = true;
  setReauthStatus("waiting", "正在打开百度授权窗口…");
  btn.disabled = true;
  try {
    const r = await api("/api/baidu/start-auth", { method: "POST", body: "{}" });
    if (!r.ok) {
      reauthAutoFlow = false;
      setReauthStatus("error", r.error || "无法发起授权");
      return;
    }
    setReauthStatus("waiting", r.message || "等待在百度授权窗口完成登录授权…");
    stopReauthPolling();
    reauthPollTimer = setInterval(checkReauthStatus, 1000);
  } catch (e) {
    reauthAutoFlow = false;
    setReauthStatus("error", e.message || "无法发起授权");
  } finally {
    btn.disabled = false;
  }
}

async function logoutBaidu() {
  if (!confirm("退出百度网盘账号并解除本地授权？本地笔记不受影响，之后可用百度官方授权页重新登录。")) return;
  const btn = $("baidu-logout");
  btn.disabled = true;
  $("baidu-err").textContent = "";
  try {
    const r = await api("/api/baidu/logout", { method: "POST", body: "{}" });
    if (!r.ok) { $("baidu-err").textContent = r.error || "退出失败"; return; }
    stopReauthPolling();
    reauthAutoFlow = false;
    $("baidu-account-hint").textContent = "尚未绑定百度网盘账号；点下方按钮登录百度账号完成授权。";
    btn.hidden = true;
    setReauthStatus("", "已退出百度网盘授权，可重新点「打开百度授权页」登录");
    renderState(r.state);
    refreshState();
  } catch (e) {
    $("baidu-err").textContent = e.message || "退出失败";
  } finally {
    btn.disabled = false;
  }
}

async function submitBaidu() {
  const btn = $("baidu-submit");
  const errEl = $("baidu-err");
  errEl.textContent = "";
  const text = $("baidu-callback").value.trim();
  if (!text) { errEl.textContent = "请先粘贴授权回调 URL 或页面内容"; return; }
  btn.disabled = true;
  btn.textContent = "提交中…";
  try {
    const r = await api("/api/baidu/exchange", { method: "POST", body: JSON.stringify({ callback_text: text }) });
    if (!r.ok) { errEl.textContent = r.error || "授权失败"; return; }
    stopReauthPolling();
    reAuthOverlay().hidden = true;
    const name = (r.baidu_account || {}).baidu_name;
    toast(name ? `百度网盘授权已更新：${name}` : "百度网盘授权已更新");
    renderState(r.state);
    refreshState();
  } catch (e) {
    errEl.textContent = e.message || "授权失败";
  } finally {
    btn.disabled = false;
    btn.textContent = "提交授权码";
  }
}

/* ---------------- settings ---------------- */

async function openSettingsModal() {
  $("settings-err").textContent = "";
  try {
    const r = await api("/api/settings");
    const cfg = r.settings || {};
    $("set-auto-push").checked = !!cfg.auto_push;
    $("set-debounce").value = cfg.push_debounce_sec;
    $("set-interval").value = cfg.sync_interval;
    $("set-auto-pull").checked = !!cfg.auto_pull;
    $("set-pull-interval").value = cfg.auto_pull_interval_sec;
    $("set-pull-hours").value = cfg.pull_default_hours;
    $("set-auto-compact").checked = !!cfg.auto_compact;
    $("set-compact-after").value = cfg.compact_after_segments;
    $("set-compact-retain").value = cfg.compact_retain_hours;
    $("set-compact-keep").value = cfg.compact_keep_segments;
    $("set-asset-default").value = cfg.asset_default_level || "on_demand";
    renderAssetRules(cfg.asset_rules || []);
    $("set-llm-enabled").checked = !!cfg.llm_enabled;
    $("set-llm-provider").value = cfg.llm_provider || "openai";
    $("set-llm-base-url").value = cfg.llm_base_url || "";
    $("set-llm-model").value = cfg.llm_model || "";
    $("set-llm-timeout").value = cfg.llm_timeout_sec ?? 120;
    $("set-llm-key").value = "";
    $("set-llm-key").placeholder = cfg.has_llm_api_key ? "已保存（留空则不修改）" : "未设置";
    $("set-llm-clear-key").checked = false;
    $("llm-test-status").textContent = "";
  } catch (e) {
    $("settings-err").textContent = e.message || "读取设置失败";
  }
  $("settings-overlay").hidden = false;
}

async function testLlm() {
  const st = $("llm-test-status");
  st.textContent = "测试中…";
  try {
    const r = await api("/api/llm/test", { method: "POST", body: "{}" });
    st.textContent = `连接成功（${r.latency_sec}s）：${r.reply || "OK"}`;
  } catch (e) {
    st.textContent = e.message || "测试失败";
  }
}

function addAssetRuleRow(rule) {
  const row = document.createElement("div");
  row.className = "asset-rule-row";
  const inp = document.createElement("input");
  inp.className = "asset-rule-suffixes";
  inp.placeholder = "后缀，逗号分隔，如 png,jpg,gif";
  inp.value = (rule && rule.suffixes) || "";
  const sel = document.createElement("select");
  sel.className = "asset-rule-level";
  [["auto", "auto 自动"], ["on_demand", "on_demand 按需"], ["manual", "manual 手动"], ["off", "off 不同步"]].forEach(([v, label]) => {
    const opt = document.createElement("option");
    opt.value = v; opt.textContent = label;
    sel.appendChild(opt);
  });
  sel.value = (rule && rule.level) || "on_demand";
  const del = document.createElement("button");
  del.type = "button";
  del.textContent = "删除";
  del.addEventListener("click", () => row.remove());
  row.appendChild(inp); row.appendChild(sel); row.appendChild(del);
  $("asset-rules").appendChild(row);
}

function renderAssetRules(rules) {
  const box = $("asset-rules");
  box.innerHTML = "";
  (rules || []).forEach((r) => addAssetRuleRow(r));
}

function collectAssetRules() {
  return Array.from(document.querySelectorAll("#asset-rules .asset-rule-row"))
    .map((row) => ({
      suffixes: row.querySelector(".asset-rule-suffixes").value.trim(),
      level: row.querySelector(".asset-rule-level").value,
    }))
    .filter((r) => r.suffixes);
}

function closeSettingsModal() {
  $("settings-overlay").hidden = true;
}

async function saveSettings() {
  const btn = $("settings-save");
  const errEl = $("settings-err");
  errEl.textContent = "";
  const num = (id) => {
    const v = $(id).value;
    return v === "" ? null : Number(v);
  };
  const payload = {
    auto_push: $("set-auto-push").checked,
    push_debounce_sec: num("set-debounce"),
    sync_interval: num("set-interval"),
    auto_pull: $("set-auto-pull").checked,
    auto_pull_interval_sec: num("set-pull-interval"),
    pull_default_hours: num("set-pull-hours"),
    auto_compact: $("set-auto-compact").checked,
    compact_after_segments: num("set-compact-after"),
    compact_retain_hours: num("set-compact-retain"),
    compact_keep_segments: num("set-compact-keep"),
    asset_default_level: $("set-asset-default").value,
    asset_rules: collectAssetRules(),
    llm_enabled: $("set-llm-enabled").checked,
    llm_provider: $("set-llm-provider").value,
    llm_base_url: $("set-llm-base-url").value.trim(),
    llm_model: $("set-llm-model").value.trim(),
    llm_timeout_sec: num("set-llm-timeout"),
  };
  const llmKey = $("set-llm-key").value.trim();
  if (llmKey) payload.llm_api_key = llmKey;
  if ($("set-llm-clear-key").checked) payload.llm_clear_api_key = true;
  for (const k of Object.keys(payload)) {
    if (payload[k] === null || (typeof payload[k] === "number" && isNaN(payload[k]))) {
      errEl.textContent = "请填写完整的数字设置";
      return;
    }
  }
  btn.disabled = true;
  btn.textContent = "保存中…";
  try {
    const r = await api("/api/settings", { method: "POST", body: JSON.stringify(payload) });
    if (!r.ok) { errEl.textContent = r.error || "保存失败"; return; }
    closeSettingsModal();
    toast("设置已保存");
    renderState(r.state);
    if (sidebarTab === "elements") refreshElementsView();
    refreshState();
  } catch (e) {
    errEl.textContent = e.message || "保存失败";
  } finally {
    btn.disabled = false;
    btn.textContent = "保存设置";
  }
}

/* ---------------- search ---------------- */

let searchDebounceTimer = null;

const SEARCH_TYPE_LABELS = {
  doc: "文档标题", paragraph: "段落", heading: "标题块", code: "代码", quote: "引用", list_item: "列表", table: "数据库表格",
};

function openSearchModal() {
  $("search-overlay").hidden = false;
  setTimeout(() => { $("search-q").focus(); $("search-q").select(); }, 30);
}

function closeSearchModal() {
  $("search-overlay").hidden = true;
}

function setSearchTimeRange(days) {
  if (!days) {
    $("search-since").value = "";
    $("search-until").value = "";
    return;
  }
  const now = new Date();
  const from = new Date(now.getTime() - Number(days) * 24 * 3600 * 1000);
  $("search-since").value = toLocalInputValue(from);
  $("search-until").value = toLocalInputValue(now);
}

function collectSearchParams() {
  const params = new URLSearchParams();
  params.set("q", $("search-q").value.trim());
  params.set("mode", $("search-mode").value);
  params.set("sort", $("search-sort").value);
  params.set("limit", "50");
  if ($("search-scope").value === "doc" && currentDocId) params.set("doc_id", currentDocId);
  const t = $("search-type").value;
  if (t) params.set("types", t);
  if ($("search-conflicts").checked) params.set("include_conflict", "1");
  const sv = $("search-since").value;
  const uv = $("search-until").value;
  if (sv) { const ms = new Date(sv).getTime(); if (!isNaN(ms)) params.set("since_ms", String(ms)); }
  if (uv) { const ms = new Date(uv).getTime(); if (!isNaN(ms)) params.set("until_ms", String(ms)); }
  return params;
}

function renderHighlightedInto(container, text, matches) {
  text = text || "";
  let start = 0;
  let end = text.length;
  if (text.length > 260) {
    const first = matches && matches.length ? matches[0].start : 0;
    start = Math.max(0, first - 70);
    end = Math.min(text.length, start + 260);
    if (end - start < 260) start = Math.max(0, end - 260);
  }
  if (start > 0) container.appendChild(document.createTextNode("…"));
  const inWin = (matches || [])
    .map((m) => ({ s: Math.max(start, m.start), e: Math.min(end, m.start + m.length) }))
    .filter((m) => m.e > m.s)
    .sort((a, b) => a.s - b.s);
  let pos = start;
  for (const m of inWin) {
    if (m.s > pos) container.appendChild(document.createTextNode(text.slice(pos, m.s)));
    const mark = document.createElement("mark");
    mark.textContent = text.slice(m.s, m.e);
    container.appendChild(mark);
    pos = Math.max(pos, m.e);
  }
  if (pos < end) container.appendChild(document.createTextNode(text.slice(pos, end)));
  if (end < text.length) container.appendChild(document.createTextNode("…"));
}

function renderSearchResults(res) {
  const summary = $("search-summary");
  const box = $("search-results");
  box.innerHTML = "";
  summary.className = "search-summary";
  const modeLabel = { fts: "全文（分词）", substring: "子串精确", regex: "正则" }[res.mode] || res.mode;
  let stext = `找到 ${res.total} 个匹配，${res.groups.length} 篇文档 · ${modeLabel} · 耗时 ${res.took_ms} ms`;
  if (res.truncated) stext += "（候选超过 5000 条，仅扫描前 5000 条，请缩小时间范围）";
  summary.textContent = stext;
  if (!res.groups.length) {
    const empty = document.createElement("div");
    empty.className = "search-empty";
    empty.textContent = "没有找到相关内容";
    box.appendChild(empty);
    return;
  }
  res.groups.forEach((g) => {
    const group = document.createElement("div");
    group.className = "search-group";
    const head = document.createElement("div");
    head.className = "search-group-head";
    const title = document.createElement("span");
    title.textContent = g.doc_title || "未命名笔记";
    head.appendChild(title);
    if (g.title_hit) {
      const badge = document.createElement("span");
      badge.className = "title-hit";
      badge.textContent = "标题命中";
      head.appendChild(badge);
    }
    const cnt = document.createElement("span");
    cnt.className = "hit-count";
    cnt.textContent = `${g.hits.length} 个匹配块`;
    head.appendChild(cnt);
    head.addEventListener("click", () => openSearchHit(g.doc_id, g.doc_id));
    group.appendChild(head);

    g.hits.forEach((h) => {
      const row = document.createElement("div");
      row.className = "search-hit";
      const meta = document.createElement("div");
      meta.className = "hit-meta";
      const tag = document.createElement("span");
      tag.className = "type-tag" + (h.is_conflict_copy ? " conflict" : "");
      tag.textContent = h.is_conflict_copy ? "冲突副本" : (SEARCH_TYPE_LABELS[h.type] || h.type);
      meta.appendChild(tag);
      if (h.hlc_wall) {
        const tm = document.createElement("span");
        tm.className = "hit-time";
        tm.textContent = fmtDateTime(h.hlc_wall / 1000);
        meta.appendChild(tm);
      }
      row.appendChild(meta);
      const txt = document.createElement("div");
      txt.className = "hit-text";
      renderHighlightedInto(txt, h.text, h.matches);
      row.appendChild(txt);
      row.addEventListener("click", () => openSearchHit(h.doc_id, h.block_id));
      group.appendChild(row);
    });
    box.appendChild(group);
  });
}

async function runSearch() {
  const q = $("search-q").value.trim();
  const summary = $("search-summary");
  const box = $("search-results");
  if (!q) {
    summary.className = "search-summary";
    summary.textContent = "请输入关键词";
    box.innerHTML = "";
    return;
  }
  const params = collectSearchParams();
  try {
    const res = await api("/api/search?" + params.toString());
    if (!res.ok) {
      summary.className = "search-summary err";
      summary.textContent = res.error || "搜索失败";
      box.innerHTML = "";
      return;
    }
    renderSearchResults(res);
  } catch (e) {
    summary.className = "search-summary err";
    summary.textContent = e.message || "搜索失败";
    box.innerHTML = "";
  }
}

function scheduleSearch() {
  clearTimeout(searchDebounceTimer);
  searchDebounceTimer = setTimeout(runSearch, 350);
}

async function openSearchHit(docId, blockId) {
  closeSearchModal();
  try {
    await selectDoc(docId);
  } catch (e) {
    toast("打开文档失败：" + e.message);
    return;
  }
  if (!blockId || blockId === docId) {
    const t = $("doc-title");
    if (t) {
      t.scrollIntoView({ block: "center" });
      t.classList.remove("search-flash");
      void t.offsetWidth;
      t.classList.add("search-flash");
      setTimeout(() => t.classList.remove("search-flash"), 2000);
    }
    return;
  }
  const el = document.querySelector(`.block[data-id="${CSS.escape(blockId)}"]`);
  if (el) {
    el.scrollIntoView({ behavior: "smooth", block: "center" });
    el.classList.remove("search-flash");
    void el.offsetWidth;
    el.classList.add("search-flash");
    setTimeout(() => el.classList.remove("search-flash"), 2000);
  } else {
    toast("该块在当前文档中不存在（可能已被删除）");
  }
}

/* ---------------- pull conflict resolution ---------------- */

async function openConflictsModal() {
  $("conflicts-overlay").hidden = false;
  await loadConflicts();
}

async function loadConflicts() {
  try {
    const r = await api("/api/conflicts");
    renderConflictList(r.conflicts || []);
  } catch (e) {
    if (e.status === 401) { $("conflicts-overlay").hidden = true; refreshState(); }
    else toast("读取冲突列表失败：" + e.message);
  }
}

function makeConflictTextarea(value, cls, readonly) {
  const ta = document.createElement("textarea");
  ta.rows = 4;
  if (cls) ta.className = cls;
  if (readonly) ta.readOnly = true;
  ta.value = value || "";
  return ta;
}

function renderConflictList(conflicts) {
  const box = $("conflict-list");
  box.innerHTML = "";
  $("conflict-total").textContent = conflicts.length ? `（${conflicts.length} 条待处理）` : "";
  if (!conflicts.length) {
    const empty = document.createElement("div");
    empty.className = "conflict-empty";
    empty.textContent = "当前没有待处理的冲突";
    box.appendChild(empty);
    return;
  }
  conflicts.forEach((c) => {
    const card = document.createElement("div");
    card.className = "conflict-card";

    const head = document.createElement("div");
    head.className = "conflict-head";
    const title = document.createElement("b");
    title.textContent = `文档：${c.doc_title || "未命名笔记"}`;
    const meta = document.createElement("span");
    meta.className = "muted";
    meta.textContent = `冲突副本 ${c.copy_id}`;
    head.appendChild(title);
    head.appendChild(meta);
    card.appendChild(head);

    const cols = document.createElement("div");
    cols.className = "conflict-cols";

    const left = document.createElement("div");
    const l1 = document.createElement("label");
    l1.textContent = c.original_deleted ? "原块（已被删除）" : "原块（当前版本）";
    left.appendChild(l1);
    left.appendChild(makeConflictTextarea(c.original_text, "", true));

    const right = document.createElement("div");
    const l2 = document.createElement("label");
    l2.textContent = "冲突副本（另一台设备的版本）";
    right.appendChild(l2);
    right.appendChild(makeConflictTextarea(c.copy_text, "", true));

    cols.appendChild(left);
    cols.appendChild(right);
    card.appendChild(cols);

    if (c.history && c.history.length) {
      const details = document.createElement("details");
      details.className = "conflict-history";
      const summary = document.createElement("summary");
      summary.textContent = `历史版本（${c.history.length}）`;
      details.appendChild(summary);
      c.history.forEach((h) => {
        const item = document.createElement("div");
        item.className = "conflict-history-item";
        item.textContent = `[${h.reason}] ${h.saved_at || ""}  HLC ${h.hlc || ""}
${h.text || ""}`;
        details.appendChild(item);
      });
      card.appendChild(details);
    }

    const mergeLabel = document.createElement("label");
    mergeLabel.textContent = "合并结果（可编辑，点「应用合并结果」写回原块并删除副本）";
    card.appendChild(mergeLabel);
    let defaultMerged;
    if (c.original_deleted) defaultMerged = c.copy_text || "";
    else defaultMerged = (c.original_text || "") + (c.copy_text ? "\n\n" + c.copy_text : "");
    const mergeTa = makeConflictTextarea(defaultMerged, "merge-text", false);
    card.appendChild(mergeTa);

    const actions = document.createElement("div");
    actions.className = "conflict-actions";
    const buttons = [
      { action: "keep_original", label: "采用原块（丢弃副本）", primary: false },
      { action: "use_copy", label: "采用冲突副本", primary: false },
      { action: "keep_both", label: "保留两份（副本转为普通块）", primary: false },
      { action: "merge", label: "应用合并结果", primary: true },
    ];
    buttons.forEach((b) => {
      const btn = document.createElement("button");
      btn.textContent = b.label;
      if (b.primary) btn.className = "primary";
      btn.addEventListener("click", async () => {
        const payload = { action: b.action };
        if (b.action === "merge") payload.merged_text = mergeTa.value;
        const allBtns = actions.querySelectorAll("button");
        allBtns.forEach((x) => { x.disabled = true; });
        try {
          const r = await api(`/api/conflicts/${encodeURIComponent(c.copy_id)}/resolve`, {
            method: "POST", body: JSON.stringify(payload),
          });
          if (!r.ok) { toast(r.error || "处理失败"); return; }
          toast("冲突已处理");
          renderConflictList(r.conflicts || []);
          if (r.state) renderState(r.state);
          refreshState();
          if (currentDocId && c.doc_id === currentDocId) await selectDoc(currentDocId);
        } catch (e) {
          toast("处理失败：" + e.message);
        } finally {
          allBtns.forEach((x) => { x.disabled = false; });
        }
      });
      actions.appendChild(btn);
    });
    card.appendChild(actions);
    box.appendChild(card);
  });
}

/* ---------------- docs ---------------- */

async function loadDocs() {
  if (!state || !state.logged_in) return;
  try {
    const [r, nb] = await Promise.all([api("/api/docs"), api("/api/notebooks")]);
    docs = r.docs || [];
    notebooks = nb.notebooks || [];
    ensureSelectedNotebook();
    renderNotebookSelect();
    renderDocList();
    const localDocs = docs.filter((d) => !d.evicted);
    if (docs.length === 0) {
      currentDocId = null;
      currentDoc = null;
      currentBlocks = [];
      $("doc-view").hidden = true;
      $("empty-state").hidden = false;
      return;
    }
    if (!currentDocId || !localDocs.some((d) => d.id === currentDocId)) {
      if (localDocs.length) {
        await selectDoc(localDocs[0].id);
      } else {
        currentDocId = null;
        currentDoc = null;
        currentBlocks = [];
        $("doc-view").hidden = true;
        $("empty-state").hidden = false;
      }
    }
  } catch (e) {
    if (e.status === 401) { refreshState(); }
  }
}

function ensureSelectedNotebook() {
  if (!notebooks.length) { elementsNotebookId = "default"; return; }
  if (!notebooks.some((n) => n.id === elementsNotebookId)) {
    const def = notebooks.find((n) => n.id === "default");
    elementsNotebookId = def ? def.id : notebooks[0].id;
  }
}

function renderNotebookSelect() {
  const sel = $("elements-notebook");
  if (!sel) return;
  const prev = elementsNotebookId;
  sel.innerHTML = "";
  notebooks.forEach((nb) => {
    const opt = document.createElement("option");
    opt.value = nb.id;
    opt.textContent = `${nb.name}（${(nb.doc_ids || []).length}）`;
    sel.appendChild(opt);
  });
  sel.value = notebooks.some((n) => n.id === prev) ? prev : (notebooks[0] ? notebooks[0].id : "default");
}

function docItemElement(d) {
  const item = document.createElement("div");
  const evicted = !!d.evicted;
  item.className = "doc-item" + (d.id === currentDocId && !evicted ? " active" : "") +
    (evicted ? " evicted" : "");
  const t = document.createElement("span");
  t.className = "doc-title-text";
  t.textContent = d.title || "未命名笔记";
  item.appendChild(t);
  if (evicted) {
    const badge = document.createElement("span");
    badge.className = "doc-badge";
    badge.textContent = d.remote_deleted ? "云端已删除" : "☁ 仅云端";
    item.appendChild(badge);
    item.title = d.remote_deleted ? "该文档已在云端删除" : "仅保存在云端，点击从云端恢复";
    item.addEventListener("click", () => restoreDoc(d.id));
  } else {
    const mbtn = document.createElement("button");
    mbtn.type = "button";
    mbtn.className = "doc-move";
    mbtn.textContent = "📁";
    mbtn.title = "移动到文档夹";
    mbtn.addEventListener("click", (e) => {
      e.stopPropagation();
      openMoveDocModal(d.id);
    });
    item.appendChild(mbtn);
    const sbtn = document.createElement("button");
    sbtn.type = "button";
    const pmode = (d.sync_policy && d.sync_policy.mode) || "inherit";
    sbtn.className = "doc-sync" + (pmode !== "inherit" ? " active" : "");
    sbtn.textContent = "⏱";
    sbtn.title = "文档同步策略：" + docPolicyLabel(d.sync_policy);
    sbtn.addEventListener("click", (e) => {
      e.stopPropagation();
      openDocSyncModal(d.id);
    });
    item.appendChild(sbtn);
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "doc-evict";
    btn.textContent = "☁";
    btn.title = "仅删除本机副本（云端保留，可随时从云端恢复）";
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      evictDoc(d.id);
    });
    item.appendChild(btn);
    item.addEventListener("click", () => selectDoc(d.id));
  }
  return item;
}

function renderDocList() {
  const list = $("doc-list");
  list.innerHTML = "";
  $("view-month").classList.toggle("active", docListView === "month");
  $("view-folder").classList.toggle("active", docListView === "folder");
  if (docListView === "month") {
    const groups = new Map();
    docs.forEach((d) => {
      const ms = Number(d.created_ms || d.updated_ms || 0);
      let key, label;
      if (ms > 0) {
        const dt = new Date(ms);
        const y = dt.getFullYear(), m = dt.getMonth() + 1;
        key = String(y * 100 + m);
        label = `${y}年${String(m).padStart(2, "0")}月`;
      } else {
        key = "000000";
        label = "未知时间";
      }
      if (!groups.has(key)) groups.set(key, { label, items: [] });
      groups.get(key).items.push(d);
    });
    const entries = Array.from(groups.entries()).sort((a, b) => b[0].localeCompare(a[0]));
    entries.forEach(([, g]) => {
      const h = document.createElement("div");
      h.className = "nb-header month-header";
      const nm = document.createElement("span");
      nm.className = "nb-name";
      nm.textContent = "🗓 " + g.label;
      h.appendChild(nm);
      const cnt = document.createElement("span");
      cnt.className = "nb-count";
      cnt.textContent = String(g.items.length);
      h.appendChild(cnt);
      list.appendChild(h);
      g.items
        .slice()
        .sort((a, b) => Number(b.created_ms || 0) - Number(a.created_ms || 0) || String(a.order_key || "").localeCompare(String(b.order_key || "")))
        .forEach((d) => list.appendChild(docItemElement(d)));
    });
    if (!docs.length) {
      const empty = document.createElement("div");
      empty.className = "nb-empty";
      empty.textContent = "还没有文档";
      list.appendChild(empty);
    }
    return;
  }
  const nbs = (notebooks && notebooks.length) ? notebooks : [{ id: "default", name: "默认笔记本" }];
  nbs.forEach((nb) => {
    const items = docs.filter((d) => {
      const ms = d.notebook_ids || [];
      return nb.id === "default" ? ms.length === 0 : ms.includes(nb.id);
    });
    const h = document.createElement("div");
    h.className = "nb-header" + (elementsNotebookId === nb.id ? " active" : "");
    const nm = document.createElement("span");
    nm.className = "nb-name";
    nm.textContent = "📁 " + (nb.name || "未命名文档夹");
    nm.title = "双击重命名文档夹";
    nm.addEventListener("dblclick", async (e) => {
      e.stopPropagation();
      const v = prompt("重命名文档夹", nb.name || "");
      if (v && v.trim()) {
        try {
          const r = await api(`/api/notebooks/${encodeURIComponent(nb.id)}`, {
            method: "PATCH", body: JSON.stringify({ name: v.trim() }),
          });
          notebooks = r.notebooks || notebooks;
          renderNotebookSelect();
          renderDocList();
          if (sidebarTab === "elements") refreshElementsView();
        } catch (err) { toast("重命名失败：" + err.message); }
      }
    });
    h.appendChild(nm);
    const cnt = document.createElement("span");
    cnt.className = "nb-count";
    cnt.textContent = String(items.length);
    h.appendChild(cnt);
    const gbtn = document.createElement("button");
    gbtn.type = "button";
    gbtn.textContent = "图";
    gbtn.title = "选择该文档夹并切到「要素」页生成要素图";
    gbtn.addEventListener("click", (e) => {
      e.stopPropagation();
      elementsNotebookId = nb.id;
      renderNotebookSelect();
      renderDocList();
      switchSidebarTab("elements");
    });
    h.appendChild(gbtn);
    if (nb.id !== "default") {
      const dbtn = document.createElement("button");
      dbtn.type = "button";
      dbtn.className = "nb-del";
      dbtn.textContent = "×";
      dbtn.title = "删除文档夹（文档保留，仅移出该文档夹）";
      dbtn.addEventListener("click", async (e) => {
        e.stopPropagation();
        if (!confirm(`删除文档夹「${nb.name}」？不会删除文档，文档会从该文档夹移出。`)) return;
        try {
          const r = await api(`/api/notebooks/${encodeURIComponent(nb.id)}`, { method: "DELETE" });
          notebooks = r.notebooks || [];
          docs = r.docs || docs;
          ensureSelectedNotebook();
          renderNotebookSelect();
          renderDocList();
          if (sidebarTab === "elements") refreshElementsView();
        } catch (err) { toast("删除文档夹失败：" + err.message); }
      });
      h.appendChild(dbtn);
    }
    list.appendChild(h);
    if (!items.length) {
      const empty = document.createElement("div");
      empty.className = "nb-empty";
      empty.textContent = "（空）";
      list.appendChild(empty);
    }
    items.forEach((d) => list.appendChild(docItemElement(d)));
  });
}

/* ---------------- notebooks / document folders ---------------- */

async function createNotebook() {
  const name = prompt("新建文档夹名称（用于归类和按文档夹生成要素图）", "");
  if (!name || !name.trim()) return;
  try {
    const r = await api("/api/notebooks", {
      method: "POST", body: JSON.stringify({ name: name.trim() }),
    });
    notebooks = r.notebooks || notebooks;
    renderNotebookSelect();
    renderDocList();
    toast(`已创建文档夹「${(r.notebook && r.notebook.name) || name.trim()}」`);
  } catch (e) { toast("新建文档夹失败：" + e.message); }
}

function openMoveDocModal(docId) {
  const d = docs.find((x) => x.id === docId);
  if (!d) return;
  moveDocId = docId;
  $("move-doc-err").textContent = "";
  $("move-doc-title").textContent = `文档：${d.title || "未命名笔记"}`;
  const box = $("move-doc-checkboxes");
  box.innerHTML = "";
  const current = new Set(d.notebook_ids || []);
  const folders = notebooks.filter((nb) => nb.id !== "default");
  if (!folders.length) {
    const hint = document.createElement("div");
    hint.className = "hint";
    hint.textContent = "还没有文档夹，可先关闭本弹窗并用顶部「＋夹」新建。";
    box.appendChild(hint);
  }
  folders.forEach((nb) => {
    const row = document.createElement("label");
    row.className = "folder-check";
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.value = nb.id;
    cb.checked = current.has(nb.id);
    const txt = document.createElement("span");
    txt.textContent = nb.name || nb.id;
    row.appendChild(cb);
    row.appendChild(txt);
    box.appendChild(row);
  });
  $("move-doc-overlay").hidden = false;
}

function closeMoveDocModal() {
  $("move-doc-overlay").hidden = true;
  moveDocId = null;
}

async function submitMoveDoc() {
  if (!moveDocId) return;
  const ids = Array.from(document.querySelectorAll("#move-doc-checkboxes input[type=checkbox]:checked"))
    .map((x) => x.value);
  try {
    const r = await api(`/api/docs/${encodeURIComponent(moveDocId)}/notebook`, {
      method: "POST", body: JSON.stringify({ notebook_ids: ids }),
    });
    notebooks = r.notebooks || notebooks;
    docs = r.docs || docs;
    ensureSelectedNotebook();
    renderNotebookSelect();
    renderDocList();
    if (sidebarTab === "elements") refreshElementsView();
    const names = ids.map((id) => (notebooks.find((n) => n.id === id) || {}).name || id);
    toast(ids.length ? `已保存文档夹归属：${names.join("、")}` : "已移出全部文档夹（归入默认笔记本）");
    closeMoveDocModal();
  } catch (e) {
    $("move-doc-err").textContent = e.message || "保存失败";
  }
}

async function evictDoc(id) {
  const d = docs.find((x) => x.id === id);
  const title = d ? (d.title || "未命名笔记") : id;
  if (!confirm(`仅从本机删除「${title}」的本地副本？\n\n云端和其他设备上的内容不受影响，之后可以随时从云端恢复；本机该文档的历史版本记录会一并清除。`)) return;
  try {
    const r = await api(`/api/docs/${encodeURIComponent(id)}/evict`, { method: "POST" });
    const kb = Math.max(0, Math.round((r.bytes_freed || 0) / 1024));
    toast(`已释放本地副本（约 ${kb} KB），可随时从云端恢复`);
    if (currentDocId === id) {
      currentDocId = null;
      currentDoc = null;
      currentBlocks = [];
      $("doc-view").hidden = true;
      $("empty-state").hidden = false;
    }
    await loadDocs();
    refreshState();
  } catch (e) {
    toast("释放本地副本失败：" + e.message);
  }
}

async function restoreDoc(id) {
  toast("正在从云端恢复…");
  try {
    const r = await api(`/api/docs/${encodeURIComponent(id)}/restore`, { method: "POST" });
    await loadDocs();
    if (r.deleted) {
      toast("该文档已在云端删除");
    } else {
      toast("已从云端恢复");
      await selectDoc(id);
    }
    refreshState();
  } catch (e) {
    toast("从云端恢复失败：" + e.message);
  }
}

/* ---------------- per-document sync policy ---------------- */

let docSyncDocId = null;

function docPolicyLabel(p) {
  p = p || { mode: "inherit" };
  switch (p.mode) {
    case "debounce": return `编辑后 ${Math.round(Number(p.debounce_sec) || 0)} 秒同步`;
    case "periodic": return `在线定时 ${Math.round(Number(p.interval_sec) || 0)} 秒同步`;
    case "manual": return "仅手动推送";
    default: return "跟随全局";
  }
}

function selectedDocSyncMode() {
  const el = Array.from(document.getElementsByName("doc-sync-mode")).find((r) => r.checked);
  return el ? el.value : "inherit";
}

function updateDocSyncInputs() {
  const mode = selectedDocSyncMode();
  $("doc-sync-debounce").disabled = mode !== "debounce";
  $("doc-sync-interval").disabled = mode !== "periodic";
}

function openDocSyncModal(docId) {
  const d = docs.find((x) => x.id === docId);
  if (!d) { toast("文档不存在"); return; }
  docSyncDocId = docId;
  $("doc-sync-err").textContent = "";
  $("doc-sync-doc-title").textContent = `文档：${d.title || "未命名笔记"}`;
  const cfg = (state && state.config && state.config.settings) || {};
  const auto = cfg.auto_push ? "开" : "关";
  const deb = cfg.push_debounce_sec;
  const iv = Number(cfg.sync_interval) || 0;
  $("doc-sync-global").textContent =
    `全局：自动推送 ${auto} · 编辑后延迟 ${deb} 秒 · 定时推送 ${iv > 0 ? `每 ${iv} 秒` : "关闭"}`;
  const pol = d.sync_policy || { mode: "inherit" };
  document.getElementsByName("doc-sync-mode").forEach((r) => {
    r.checked = (r.value === (pol.mode || "inherit"));
  });
  $("doc-sync-debounce").value = pol.debounce_sec || 120;
  $("doc-sync-interval").value = pol.interval_sec || 300;
  updateDocSyncInputs();
  $("doc-sync-overlay").hidden = false;
}

function closeDocSyncModal() {
  $("doc-sync-overlay").hidden = true;
  docSyncDocId = null;
}

async function saveDocSyncPolicy() {
  const errEl = $("doc-sync-err");
  errEl.textContent = "";
  if (!docSyncDocId) return;
  const mode = selectedDocSyncMode();
  const payload = { mode };
  if (mode === "debounce") {
    const v = Number($("doc-sync-debounce").value);
    if (!isFinite(v) || v < 1 || v > 86400) {
      errEl.textContent = "延迟秒数需在 1~86400 之间";
      return;
    }
    payload.debounce_sec = v;
  } else if (mode === "periodic") {
    const v = Number($("doc-sync-interval").value);
    if (!isFinite(v) || v < 1 || v > 86400) {
      errEl.textContent = "定时间隔秒数需在 1~86400 之间";
      return;
    }
    payload.interval_sec = v;
  }
  const btn = $("doc-sync-save");
  btn.disabled = true;
  btn.textContent = "保存中…";
  try {
    const r = await api(`/api/docs/${encodeURIComponent(docSyncDocId)}/sync-policy`, {
      method: "POST", body: JSON.stringify(payload),
    });
    if (r.docs) { docs = r.docs; renderDocList(); }
    toast("已保存文档同步策略：" + docPolicyLabel(r.sync_policy));
    closeDocSyncModal();
    if (sidebarTab === "sync") refreshSyncOverview();
    refreshState();
  } catch (e) {
    errEl.textContent = e.message || "保存失败";
  } finally {
    btn.disabled = false;
    btn.textContent = "保存";
  }
}

/* ---------------- rebuild cloud-only docs from snapshot ---------------- */

function setRebuildInputs(sinceDate, untilDate) {
  $("rebuild-since").value = sinceDate ? toLocalInputValue(sinceDate) : "";
  $("rebuild-until").value = untilDate ? toLocalInputValue(untilDate) : "";
}

async function openRebuildModal() {
  if (!state || !state.logged_in) { toast("请先登录"); return; }
  try {
    const r = await api("/api/docs");
    docs = r.docs || [];
    renderDocList();
  } catch (e) {
    if (e.status === 401) { refreshState(); return; }
  }
  $("rebuild-err").textContent = "";
  const now = new Date();
  setRebuildInputs(new Date(now.getTime() - 30 * 24 * 3600 * 1000), now);
  renderRebuildPreview();
  $("rebuild-overlay").hidden = false;
}

function closeRebuildModal() {
  $("rebuild-overlay").hidden = true;
}

function renderRebuildPreview() {
  const since = parseLocalInputMs($("rebuild-since"), false);
  const until = parseLocalInputMs($("rebuild-until"), true);
  const errEl = $("rebuild-err");
  if (since !== null && until !== null && since > until) {
    errEl.textContent = "开始时间不能晚于结束时间";
  } else {
    errEl.textContent = "";
  }
  const list = docs.filter((d) => {
    if (!d.evicted) return false;
    const t = Number(d.updated_ms || 0);
    if (since !== null && t < since) return false;
    if (until !== null && t > until) return false;
    return true;
  });
  const box = $("rebuild-list");
  box.innerHTML = "";
  if (!list.length) {
    const empty = document.createElement("div");
    empty.className = "batch-empty";
    empty.textContent = "该时间段内没有仅云端文档";
    box.appendChild(empty);
  }
  let selectable = 0;
  list.forEach((d) => {
    const deleted = !!d.remote_deleted;
    const row = document.createElement("label");
    row.className = "batch-row" + (deleted ? " deleted" : "");
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.value = d.id;
    cb.checked = !deleted;
    cb.disabled = deleted;
    if (!deleted) selectable += 1;
    const t = document.createElement("span");
    t.className = "batch-title";
    t.textContent = d.title || "未命名笔记";
    const tm = document.createElement("span");
    tm.className = "batch-time-text";
    const ms = Number(d.updated_ms || 0);
    tm.textContent = ms ? `更新/释放 ${fmtDateTime(ms / 1000)}` : "";
    row.appendChild(cb);
    row.appendChild(t);
    row.appendChild(tm);
    if (deleted) {
      const badge = document.createElement("span");
      badge.className = "batch-badge";
      badge.textContent = "云端已删除";
      row.appendChild(badge);
    }
    box.appendChild(row);
  });
  const deletedCount = list.length - selectable;
  $("rebuild-summary").textContent = `匹配 ${list.length} 篇仅云端文档` +
    (deletedCount ? `（其中 ${deletedCount} 篇云端已删除，不可恢复）` : "");
  const btn = $("rebuild-submit");
  btn.disabled = selectable === 0;
  btn.textContent = `重建 ${selectable} 篇`;
}

async function submitRebuild() {
  const errEl = $("rebuild-err");
  errEl.textContent = "";
  const ids = Array.from(
    document.querySelectorAll("#rebuild-list input[type=checkbox]:checked:not(:disabled)")
  ).map((x) => x.value);
  if (!ids.length) { errEl.textContent = "请至少选择一篇可重建的文档"; return; }
  const btn = $("rebuild-submit");
  btn.disabled = true;
  btn.textContent = "重建中…";
  try {
    const r = await api("/api/docs/rebuild", {
      method: "POST", body: JSON.stringify({ doc_ids: ids }),
    });
    const failed = r.failed || [];
    let msg = `已重建 ${r.count} 篇仅云端文档`;
    if ((r.missing || []).length) msg += `，${r.missing.length} 篇云端不存在`;
    if (failed.length) msg += `，${failed.length} 篇失败`;
    toast(msg);
    closeRebuildModal();
    await loadDocs();
    refreshState();
  } catch (e) {
    errEl.textContent = e.message || "重建失败";
  } finally {
    btn.disabled = false;
    renderRebuildPreview();
  }
}

/* ---------------- batch delete by time ---------------- */

function parseLocalInputMs(el, isEnd) {
  const v = el.value;
  if (!v) return null;
  const d = new Date(v);
  if (isNaN(d.getTime())) return null;
  let ms = d.getTime();
  if (isEnd) ms += 59999; // include the whole selected minute
  return ms;
}

function currentBatchMode() {
  const el = Array.from(document.getElementsByName("batch-mode")).find((r) => r.checked);
  return el ? el.value : "evict";
}

function setBatchInputs(sinceDate, untilDate) {
  $("batch-since").value = sinceDate ? toLocalInputValue(sinceDate) : "";
  $("batch-until").value = untilDate ? toLocalInputValue(untilDate) : "";
}

async function openBatchDelete() {
  try {
    const r = await api("/api/docs");
    docs = r.docs || [];
    renderDocList();
  } catch (e) {
    if (e.status === 401) { refreshState(); return; }
  }
  $("batch-err").textContent = "";
  document.getElementsByName("batch-mode").forEach((r) => { r.checked = (r.value === "evict"); });
  const now = new Date();
  setBatchInputs(new Date(now.getTime() - 30 * 24 * 3600 * 1000), now);
  renderBatchPreview();
  $("batch-delete-overlay").hidden = false;
}

function closeBatchDelete() {
  $("batch-delete-overlay").hidden = true;
}

function renderBatchPreview() {
  const mode = currentBatchMode();
  const since = parseLocalInputMs($("batch-since"), false);
  const until = parseLocalInputMs($("batch-until"), true);
  if (since !== null && until !== null && since > until) {
    $("batch-err").textContent = "开始时间不能晚于结束时间";
  } else {
    $("batch-err").textContent = "";
  }
  const list = docs.filter((d) => {
    if (d.evicted) return false;
    const t = Number(d.updated_ms || 0);
    if (since !== null && t < since) return false;
    if (until !== null && t > until) return false;
    return true;
  });
  const box = $("batch-list");
  box.innerHTML = "";
  if (!list.length) {
    const empty = document.createElement("div");
    empty.className = "batch-empty";
    empty.textContent = "该时间段内没有本机文档";
    box.appendChild(empty);
  }
  list.forEach((d) => {
    const row = document.createElement("label");
    row.className = "batch-row";
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.checked = true;
    cb.value = d.id;
    const t = document.createElement("span");
    t.className = "batch-title";
    t.textContent = d.title || "未命名笔记";
    const tm = document.createElement("span");
    tm.className = "batch-time-text";
    tm.textContent = d.updated_ms ? fmtDateTime(Number(d.updated_ms) / 1000) : "";
    row.appendChild(cb);
    row.appendChild(t);
    row.appendChild(tm);
    box.appendChild(row);
  });
  $("batch-summary").textContent = `匹配 ${list.length} 篇本机文档` +
    (mode === "delete" ? " · 永久删除会同步到云端与其他设备，不可恢复" : " · 仅释放本机副本，云端保留可随时恢复");
  const btn = $("batch-submit");
  btn.disabled = list.length === 0;
  btn.className = mode === "delete" ? "danger" : "primary";
  btn.textContent = mode === "delete"
    ? `永久删除 ${list.length} 篇`
    : `释放 ${list.length} 篇本机副本`;
}

async function submitBatchDelete() {
  const errEl = $("batch-err");
  errEl.textContent = "";
  const mode = currentBatchMode();
  const ids = Array.from(
    document.querySelectorAll("#batch-list input[type=checkbox]:checked")
  ).map((x) => x.value);
  if (!ids.length) { errEl.textContent = "请至少选择一篇文档"; return; }
  if (mode === "delete") {
    if (!confirm(`永久删除选中的 ${ids.length} 篇文档？\n\n删除会同步到云端和其他设备，操作不可恢复。`)) return;
  }
  const btn = $("batch-submit");
  btn.disabled = true;
  const oldLabel = btn.textContent;
  btn.textContent = "处理中…";
  try {
    const r = await api("/api/docs/batch-delete", {
      method: "POST", body: JSON.stringify({ mode, doc_ids: ids }),
    });
    const failed = r.failed || [];
    if (mode === "evict") {
      const kb = Math.max(0, Math.round((r.bytes_freed || 0) / 1024));
      toast(`已释放 ${r.count} 篇文档的本机副本（约 ${kb} KB）` + (failed.length ? `，${failed.length} 篇失败` : ""));
    } else {
      toast(`已永久删除 ${r.count} 篇文档` + (failed.length ? `，${failed.length} 篇失败` : ""));
    }
    if (currentDocId && (r.doc_ids || []).includes(currentDocId)) {
      currentDocId = null;
      currentDoc = null;
      currentBlocks = [];
      $("doc-view").hidden = true;
      $("empty-state").hidden = false;
    }
    closeBatchDelete();
    await loadDocs();
    refreshState();
  } catch (e) {
    errEl.textContent = e.message || "批量删除失败";
  } finally {
    btn.disabled = false;
    if (!btn.textContent || btn.textContent === "处理中…") btn.textContent = oldLabel;
  }
}

async function newDoc() {
  try {
    const r = await api("/api/docs", { method: "POST", body: JSON.stringify({ title: "未命名笔记" }) });
    const doc = r.doc;
    docs.push(doc);
    await selectDoc(doc.id, true);
    renderDocList();
    refreshState();
  } catch (e) { toast(e.message); }
}

async function selectDoc(id, focusTitle = false) {
  try {
    const r = await api(`/api/docs/${id}`);
    currentDocId = id;
    currentDoc = r.doc;
    currentBlocks = r.blocks || [];
    activeBlockId = null;
    savedRange = null;
    renderDocList();
    renderEditor();
    if (focusTitle) {
      const t = $("doc-title");
      t.focus();
      t.select();
    }
  } catch (e) {
    if (e.status === 404) { currentDocId = null; loadDocs(); }
    else toast(e.message);
  }
}

/* ---------------- rich block editor + assets + outline ---------------- */

function blockTypeValue(t) {
  if (["paragraph", "h1", "h2", "h3", "ul", "ol", "quote", "code"].includes(t)) return t;
  if (t === "heading") return "h1";
  return "paragraph";
}

function escapeHtml(s) {
  return String(s || "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}

function blockPlainText(b) {
  if (!b) return "";
  const c = b.content || {};
  if (typeof c.text === "string" && c.text.trim()) return c.text.replace(/\s+/g, " ").trim();
  if (c.html) {
    const tmp = document.createElement("div");
    tmp.innerHTML = c.html;
    return (tmp.innerText || tmp.textContent || "").replace(/\s+/g, " ").trim();
  }
  return (c.text || "").replace(/\s+/g, " ").trim();
}

function getSettingsCfg() {
  return (state && state.config && state.config.settings) || {};
}

function assetLevelFor(name) {
  const cfg = getSettingsCfg();
  const rules = cfg.asset_rules || [];
  const m = /\.([a-z0-9_+-]+)$/i.exec(name || "");
  const suffix = m ? m[1].toLowerCase() : "";
  if (suffix) {
    for (const r of rules) {
      const sfx = String(r.suffixes || "").split(",").map((x) => x.trim().toLowerCase().replace(/^\./, ""));
      if (sfx.includes(suffix)) return r.level || "on_demand";
    }
  }
  return cfg.asset_default_level || "on_demand";
}

function assetLevelLabel(l) {
  return { auto: "自动", on_demand: "按需", manual: "手动", off: "不同步" }[l] || l;
}

function assetRawUrl(hash, name, mime) {
  return `/api/assets/${encodeURIComponent(hash)}/raw?name=${encodeURIComponent(name || "")}&mime=${encodeURIComponent(mime || "")}`;
}

function markAssetPending(img, name, reason) {
  img.removeAttribute("src");
  img.classList.add("asset-pending");
  img.style.minWidth = "190px";
  img.style.minHeight = "38px";
  img.title = `${name || "图片"} · ${reason}`;
  img.alt = `${name || "图片"} · ${reason}`;
}

function hydrateBlockAssets(rootEl) {
  if (!rootEl) return;
  rootEl.querySelectorAll("img[data-asset]").forEach((img) => {
    if (img.dataset.hydrated === "1") return;
    img.dataset.hydrated = "1";
    const hash = img.dataset.asset;
    const name = img.dataset.name || "image";
    const mime = img.dataset.mime || "image/*";
    const level = assetLevelFor(name);
    img.classList.add("asset-img");
    if (level === "off") {
      markAssetPending(img, name, "不同步文件（off）");
      return;
    }
    if (level === "auto") {
      img.loading = "lazy";
      img.onerror = () => markAssetPending(img, name, "图片加载失败（可能尚未推送/拉取）");
      img.src = assetRawUrl(hash, name, mime);
    } else {
      markAssetPending(img, name, "点击从网盘拉取（" + assetLevelLabel(level) + "）");
    }
  });
  rootEl.querySelectorAll("a[data-asset]").forEach((a) => {
    if (a.dataset.hydrated === "1") return;
    a.dataset.hydrated = "1";
    a.classList.add("asset-link");
    a.setAttribute("href", "#");
    if (!a.textContent) a.textContent = a.dataset.name || a.dataset.asset;
    a.title = `点击从网盘拉取：${a.dataset.name || ""}`;
  });
}

function rememberSelection(blockId) {
  const ed = document.querySelector(`.block[data-id="${CSS.escape(blockId)}"] .block-editor`);
  const sel = window.getSelection();
  if (!ed || !sel || sel.rangeCount === 0) return;
  const r = sel.getRangeAt(0);
  if (ed.contains(r.commonAncestorContainer)) savedRange = r.cloneRange();
}

function restoreSelectionForActive(blockId) {
  const id = blockId || activeBlockId;
  if (!id) return null;
  const ed = document.querySelector(`.block[data-id="${CSS.escape(id)}"] .block-editor`);
  if (!ed) return null;
  activeBlockId = id;
  ed.focus();
  if (savedRange && ed.contains(savedRange.commonAncestorContainer)) {
    const sel = window.getSelection();
    sel.removeAllRanges();
    sel.addRange(savedRange);
  }
  return ed;
}

function syncToolbarForBlock(b) {
  if (!b) return;
  $("tb-block-type").value = blockTypeValue(b.type);
  const bg = (b.props && b.props.bg_color) || "";
  if (/^#[0-9a-fA-F]{6}$/.test(bg)) $("tb-bg-color").value = bg;
}

function onBlockEdited(blockId) {
  scheduleBlockSave(blockId);
  if (outlineTimer) clearTimeout(outlineTimer);
  outlineTimer = setTimeout(() => { renderOutline(); }, 300);
}

function renderEditor() {
  if (!currentDoc) {
    $("doc-view").hidden = true;
    $("empty-state").hidden = false;
    renderOutline();
    return;
  }
  $("empty-state").hidden = true;
  $("doc-view").hidden = false;
  const title = $("doc-title");
  if (document.activeElement !== title) title.value = currentDoc.title || "";
  renderBlocks();
}

/* ---------------- database table block ---------------- */

const TABLE_COL_TYPES = [
  ["text", "文本"], ["number", "数字"], ["select", "单选"], ["date", "日期"],
  ["checkbox", "勾选"], ["progress", "进度"], ["url", "链接"],
];

function tableUid(prefix) {
  return prefix + Date.now().toString(36) + Math.random().toString(36).slice(2, 6);
}

function cloneTableData(content) {
  let t = content && content.table;
  if (!t || !Array.isArray(t.columns) || !t.columns.length) {
    t = {
      columns: [
        { id: "c1", name: "名称", type: "text" },
        { id: "c2", name: "状态", type: "select", options: ["未开始", "进行中", "已完成"] },
        { id: "c3", name: "进度", type: "progress" },
        { id: "c4", name: "日期", type: "date" },
      ],
      rows: [{ id: "r1", cells: { c1: "", c2: "未开始", c3: 0, c4: "" } }],
    };
  }
  t.columns = t.columns.map((c) => ({ ...c, options: Array.isArray(c.options) ? [...c.options] : undefined }));
  t.rows = (t.rows || []).map((r) => ({ id: r.id, cells: { ...(r.cells || {}) } }));
  return t;
}

function scheduleTableSave(blockId) {
  clearTimeout(tableSaveTimers.get(blockId));
  tableSaveTimers.set(blockId, setTimeout(() => flushTableSave(blockId), 450));
}

async function flushTableSave(blockId) {
  const t = tableSaveTimers.get(blockId);
  if (t) { clearTimeout(t); tableSaveTimers.delete(blockId); }
  const b = currentBlocks.find((x) => x.id === blockId);
  if (!b || !b._tableData) return;
  const data = b._tableData;
  try {
    const r = await api(`/api/blocks/${blockId}`, {
      method: "PATCH", body: JSON.stringify({ content: { table: data } }),
    });
    if (r.block && r.block.content) {
      b.content = Object.assign({}, b.content || {}, {
        table: data,
        text: r.block.content.text,
      });
    }
    setTimeout(refreshState, 600);
  } catch (e) {
    toast("保存表格失败：" + e.message);
  }
}

function renderTableBlock(b, row) {
  const data = cloneTableData(b.content);
  b._tableData = data;
  const rerender = () => {
    b.content = Object.assign({}, b.content || {}, { table: data });
    scheduleTableSave(b.id);
    renderBlocks();
  };
  const wrap = document.createElement("div");
  wrap.className = "db-table-wrap";

  const bar = document.createElement("div");
  bar.className = "db-table-bar";
  const nameInput = document.createElement("input");
  nameInput.className = "db-table-name";
  nameInput.placeholder = "表名（可选，SQL 用）";
  nameInput.value = data.name || "";
  nameInput.title = "表名：用于元数据视图与 SQL 控制台中引用该表";
  nameInput.addEventListener("input", () => {
    data.name = nameInput.value.trim();
    b.content = Object.assign({}, b.content || {}, { table: data });
    scheduleTableSave(b.id);
  });
  bar.appendChild(nameInput);
  const impBtn = document.createElement("button");
  impBtn.type = "button";
  impBtn.textContent = "导入";
  impBtn.title = "从 CSV / TSV / Markdown 表格文本或文件导入";
  impBtn.addEventListener("click", () => openTableImport(b.id));
  const addCol = document.createElement("button");
  addCol.type = "button";
  addCol.textContent = "＋ 列";
  addCol.title = "添加一列";
  addCol.addEventListener("click", () => {
    if (data.columns.length >= 50) { toast("最多 50 列"); return; }
    const cid = tableUid("c");
    data.columns.push({ id: cid, name: "新列", type: "text" });
    data.rows.forEach((r) => { r.cells[cid] = ""; });
    rerender();
  });
  const addRow = document.createElement("button");
  addRow.type = "button";
  addRow.textContent = "＋ 行";
  addRow.title = "添加一行";
  addRow.addEventListener("click", () => {
    if (data.rows.length >= 2000) { toast("最多 2000 行"); return; }
    const cells = {};
    data.columns.forEach((c) => {
      cells[c.id] = c.type === "checkbox" ? false : (c.type === "progress" ? 0 : "");
    });
    data.rows.push({ id: tableUid("r"), cells });
    rerender();
  });
  const info = document.createElement("span");
  info.className = "db-info";
  info.textContent = `${data.columns.length} 列 × ${data.rows.length} 行`;
  bar.appendChild(impBtn);
  bar.appendChild(addCol);
  bar.appendChild(addRow);
  bar.appendChild(info);
  wrap.appendChild(bar);

  const scroll = document.createElement("div");
  scroll.className = "db-table-scroll";
  const table = document.createElement("table");
  table.className = "db-table";

  const thead = document.createElement("thead");
  const htr = document.createElement("tr");
  data.columns.forEach((col, ci) => {
    const th = document.createElement("th");
    const inner = document.createElement("div");
    inner.className = "db-th-inner";
    const nameInput = document.createElement("input");
    nameInput.className = "db-col-name";
    nameInput.value = col.name || "";
    nameInput.title = "列名（可修改）";
    nameInput.addEventListener("input", () => {
      col.name = nameInput.value;
      scheduleTableSave(b.id);
    });
    const typeSel = document.createElement("select");
    typeSel.className = "db-col-type";
    typeSel.title = "列类型";
    TABLE_COL_TYPES.forEach(([v, label]) => {
      const opt = document.createElement("option");
      opt.value = v; opt.textContent = label;
      typeSel.appendChild(opt);
    });
    typeSel.value = col.type || "text";
    typeSel.addEventListener("change", () => {
      const nt = typeSel.value;
      col.type = nt;
      if (nt === "select" && !Array.isArray(col.options)) col.options = ["未开始", "进行中", "已完成"];
      data.rows.forEach((r) => {
        let v = r.cells[col.id];
        if (nt === "checkbox") r.cells[col.id] = !!v && v !== "false";
        else if (nt === "progress") r.cells[col.id] = Math.max(0, Math.min(100, parseInt(v, 10) || 0));
        else if (nt === "number") {
          const n = parseFloat(v);
          r.cells[col.id] = isNaN(n) ? "" : n;
        } else r.cells[col.id] = v == null ? "" : String(v);
      });
      rerender();
    });
    inner.appendChild(nameInput);
    inner.appendChild(typeSel);
    if ((col.type || "text") === "select") {
      const optsBtn = document.createElement("button");
      optsBtn.type = "button";
      optsBtn.className = "db-col-opts";
      optsBtn.textContent = "选项";
      optsBtn.title = "编辑单选选项（逗号分隔）";
      optsBtn.addEventListener("click", () => {
        const v = prompt("单选选项（逗号分隔）", (col.options || []).join(","));
        if (v !== null) {
          col.options = v.split(/[,，]/).map((x) => x.trim()).filter(Boolean);
          rerender();
        }
      });
      inner.appendChild(optsBtn);
    }
    const delCol = document.createElement("button");
    delCol.type = "button";
    delCol.className = "db-col-del";
    delCol.textContent = "×";
    delCol.title = "删除该列";
    delCol.addEventListener("click", () => {
      if (data.columns.length <= 1) { toast("至少保留一列"); return; }
      if (!confirm(`删除列「${col.name || "未命名"}」？该列数据会一并删除。`)) return;
      data.columns.splice(ci, 1);
      data.rows.forEach((r) => { delete r.cells[col.id]; });
      rerender();
    });
    inner.appendChild(delCol);
    th.appendChild(inner);
    htr.appendChild(th);
  });
  const thOps = document.createElement("th");
  thOps.style.width = "30px";
  htr.appendChild(thOps);
  thead.appendChild(htr);
  table.appendChild(thead);

  const tbody = document.createElement("tbody");
  data.rows.forEach((r) => {
    const tr = document.createElement("tr");
    data.columns.forEach((col) => {
      const td = document.createElement("td");
      const t = col.type || "text";
      const val = r.cells[col.id];
      if (t === "checkbox") {
        const cb = document.createElement("input");
        cb.type = "checkbox";
        cb.className = "db-cell-check";
        cb.checked = !!val;
        cb.addEventListener("change", () => { r.cells[col.id] = cb.checked; scheduleTableSave(b.id); });
        td.appendChild(cb);
      } else if (t === "progress") {
        const box = document.createElement("div");
        box.className = "db-progress-cell";
        const range = document.createElement("input");
        range.type = "range"; range.min = "0"; range.max = "100"; range.step = "1";
        range.value = String(Number(val) || 0);
        const num = document.createElement("span");
        num.textContent = `${Number(val) || 0}%`;
        range.addEventListener("input", () => {
          const v = parseInt(range.value, 10) || 0;
          r.cells[col.id] = v;
          num.textContent = `${v}%`;
          scheduleTableSave(b.id);
        });
        box.appendChild(range); box.appendChild(num);
        td.appendChild(box);
      } else if (t === "select") {
        const sel = document.createElement("select");
        sel.className = "db-cell-select";
        const blank = document.createElement("option");
        blank.value = ""; blank.textContent = "—";
        sel.appendChild(blank);
        (col.options || []).forEach((o) => {
          const opt = document.createElement("option");
          opt.value = o; opt.textContent = o;
          sel.appendChild(opt);
        });
        if (val && !(col.options || []).includes(val)) {
          const opt = document.createElement("option");
          opt.value = val; opt.textContent = val;
          sel.appendChild(opt);
        }
        sel.value = val == null ? "" : String(val);
        sel.addEventListener("change", () => { r.cells[col.id] = sel.value; scheduleTableSave(b.id); });
        td.appendChild(sel);
      } else {
        const inp = document.createElement("input");
        inp.className = "db-cell-input";
        inp.type = t === "date" ? "date" : (t === "number" ? "number" : (t === "url" ? "url" : "text"));
        inp.value = val == null ? "" : String(val);
        if (t === "url") inp.placeholder = "https://…";
        inp.addEventListener("input", () => {
          if (t === "number") {
            const n = parseFloat(inp.value);
            r.cells[col.id] = inp.value === "" || isNaN(n) ? "" : n;
          } else {
            r.cells[col.id] = inp.value;
          }
          scheduleTableSave(b.id);
        });
        td.appendChild(inp);
      }
      tr.appendChild(td);
    });
    const opTd = document.createElement("td");
    const delRow = document.createElement("button");
    delRow.type = "button";
    delRow.className = "db-row-del";
    delRow.textContent = "×";
    delRow.title = "删除该行";
    delRow.addEventListener("click", () => {
      if (data.rows.length <= 1) { toast("至少保留一行"); return; }
      if (!confirm("删除这一行？")) return;
      const idx = data.rows.indexOf(r);
      if (idx >= 0) data.rows.splice(idx, 1);
      rerender();
    });
    opTd.appendChild(delRow);
    tr.appendChild(opTd);
    tbody.appendChild(tr);
  });
  table.appendChild(tbody);
  scroll.appendChild(table);
  wrap.appendChild(scroll);

  const del = document.createElement("button");
  del.className = "block-del";
  del.textContent = "×";
  del.title = "删除表格块";
  del.addEventListener("click", () => removeBlock(b.id));
  row.appendChild(wrap);
  if (b.props && b.props.conflict_copy_of) {
    const badge = document.createElement("span");
    badge.className = "badge";
    badge.textContent = "冲突副本";
    badge.title = "与另一台设备的并发编辑冲突时保留的版本";
    row.appendChild(badge);
  }
  row.appendChild(del);
}

async function insertTableBlock() {
  if (!currentDocId) { toast("请先打开或新建一篇文档"); return; }
  await flushAllBlocks();
  try {
    const payload = { type: "table" };
    if (activeBlockId) payload.after_id = activeBlockId;
    const r = await api(`/api/docs/${currentDocId}/blocks`, {
      method: "POST", body: JSON.stringify(payload),
    });
    if (r.ok === false) { toast("插入表格失败"); return; }
    await selectDoc(currentDocId);
    toast("已插入数据库表格块");
    setTimeout(refreshState, 400);
  } catch (e) { toast("插入表格失败：" + e.message); }
}

function renderBlocks() {
  const box = $("blocks");
  box.innerHTML = "";
  let olCounter = 0;
  currentBlocks.forEach((b) => {
    if (b.type === "table") {
      const trow = document.createElement("div");
      trow.className = "block btype-table" + (b.props && b.props.conflict_copy_of ? " conflict" : "");
      trow.dataset.id = b.id;
      renderTableBlock(b, trow);
      box.appendChild(trow);
      return;
    }
    const btype = blockTypeValue(b.type);
    if (btype !== "ol") olCounter = 0;
    const row = document.createElement("div");
    row.className = "block btype-" + btype + (b.props && b.props.conflict_copy_of ? " conflict" : "");
    row.dataset.id = b.id;
    const bg = b.props && b.props.bg_color;
    if (bg) row.style.backgroundColor = bg;

    const marker = document.createElement("span");
    marker.className = "list-marker";
    if (btype === "ul") marker.textContent = "•";
    else if (btype === "ol") { olCounter += 1; marker.textContent = olCounter + "."; }
    else marker.hidden = true;
    row.appendChild(marker);

    const ed = document.createElement("div");
    ed.className = "block-editor";
    ed.contentEditable = "true";
    ed.spellcheck = false;
    ed.dataset.placeholder = "输入内容…";
    const c = b.content || {};
    if (c.html != null) ed.innerHTML = c.html;
    else ed.textContent = c.text || "";
    row.appendChild(ed);

    if (b.props && b.props.conflict_copy_of) {
      const badge = document.createElement("span");
      badge.className = "badge";
      badge.textContent = "冲突副本";
      badge.title = "与另一台设备的并发编辑冲突时保留的版本";
      row.appendChild(badge);
    }

    const del = document.createElement("button");
    del.className = "block-del";
    del.textContent = "×";
    del.title = "删除段落";
    row.appendChild(del);

    ed.addEventListener("focus", () => {
      activeBlockId = b.id;
      savedRange = null;
      syncToolbarForBlock(b);
      rememberSelection(b.id);
    });
    ed.addEventListener("input", () => onBlockEdited(b.id));
    ed.addEventListener("keyup", () => rememberSelection(b.id));
    ed.addEventListener("mouseup", () => rememberSelection(b.id));
    ed.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" && !ev.shiftKey && !ev.isComposing) {
        ev.preventDefault();
        insertBlockAfter(b.id);
      } else if (ev.key === "Backspace" && ed.innerText.trim() === "" && currentBlocks.length > 1) {
        ev.preventDefault();
        removeBlock(b.id);
      }
    });
    ed.addEventListener("paste", (ev) => handleEditorPaste(ev, b));
    ed.addEventListener("blur", () => { flushBlockSave(b.id); });

    box.appendChild(row);
    hydrateBlockAssets(ed);
  });
  renderOutline();
}

function scheduleBlockSave(id) {
  clearTimeout(blockSaveTimers.get(id));
  blockSaveTimers.set(id, setTimeout(() => flushBlockSave(id), 450));
}

async function flushBlockSave(id) {
  const t = blockSaveTimers.get(id);
  if (t) { clearTimeout(t); blockSaveTimers.delete(id); }
  const row = document.querySelector(`.block[data-id="${CSS.escape(id)}"]`);
  const ed = row && row.querySelector(".block-editor");
  const b = currentBlocks.find((x) => x.id === id);
  if (!ed || !b) return;
  const html = ed.innerHTML;
  const text = (ed.innerText || "").replace(/\u00a0/g, " ");
  const c = b.content || {};
  const oldHtml = c.html != null ? c.html : null;
  const oldText = typeof c.text === "string" ? c.text : "";
  if (oldHtml !== null) {
    if (oldHtml === html && oldText === text) return;
  } else {
    if (oldText === text && !/<[a-zA-Z][^>]*>/.test(html)) return;
    if (oldText === text && html.trim() === escapeHtml(text).trim()) return;
  }
  b.content = { html, text };
  try {
    const r = await api(`/api/blocks/${id}`, {
      method: "PATCH", body: JSON.stringify({ content: { html, text } }),
    });
    if (r.block && r.block.content) b.content = r.block.content;
    setTimeout(refreshState, 600);
    renderOutline();
  } catch (e) {
    toast("保存失败：" + e.message);
  }
}

async function flushAllBlocks() {
  for (const b of currentBlocks) {
    if (b.type === "table") {
      await flushTableSave(b.id);
    } else {
      await flushBlockSave(b.id);
    }
  }
}

function applyInlineCode() {
  const ed = restoreSelectionForActive();
  if (!ed) { toast("请先点击要编辑的块"); return; }
  const sel = window.getSelection();
  const text = sel && sel.rangeCount ? sel.toString() : "";
  if (!text) { toast("先选中要设为行内代码的文字"); return; }
  try { document.execCommand("insertHTML", false, `<code>${escapeHtml(text)}</code>`); } catch (e) {}
  rememberSelection(activeBlockId);
  onBlockEdited(activeBlockId);
}

function execFormat(cmd, value) {
  const ed = restoreSelectionForActive();
  if (!ed) { toast("请先点击要编辑的块"); return; }
  try { document.execCommand("styleWithCSS", false, false); } catch (e) {}
  try { document.execCommand(cmd, false, value); } catch (e) { toast("格式操作失败：" + e.message); }
  rememberSelection(activeBlockId);
  onBlockEdited(activeBlockId);
}

function updateBlockRowType() {
  let olCounter = 0;
  currentBlocks.forEach((b) => {
    const row = document.querySelector(`.block[data-id="${CSS.escape(b.id)}"]`);
    if (!row) return;
    const bt = blockTypeValue(b.type);
    if (bt !== "ol") olCounter = 0;
    row.className = "block btype-" + bt + (b.props && b.props.conflict_copy_of ? " conflict" : "");
    const marker = row.querySelector(".list-marker");
    if (marker) {
      if (bt === "ul") { marker.hidden = false; marker.textContent = "•"; }
      else if (bt === "ol") { olCounter += 1; marker.hidden = false; marker.textContent = olCounter + "."; }
      else marker.hidden = true;
    }
  });
}

async function setActiveBlockType(newType) {
  if (!activeBlockId) { toast("请先点击要设置的块"); return; }
  const b = currentBlocks.find((x) => x.id === activeBlockId);
  if (!b) return;
  if (blockTypeValue(b.type) === newType) return;
  try {
    await api(`/api/blocks/${activeBlockId}`, { method: "PATCH", body: JSON.stringify({ type: newType }) });
    b.type = newType;
    updateBlockRowType();
    renderOutline();
    setTimeout(refreshState, 400);
  } catch (e) {
    toast("修改块类型失败：" + e.message);
    syncToolbarForBlock(b);
  }
}

async function setActiveBlockBg(color) {
  if (!activeBlockId) { toast("请先点击要设置的块"); return; }
  const b = currentBlocks.find((x) => x.id === activeBlockId);
  if (!b) return;
  const row = document.querySelector(`.block[data-id="${CSS.escape(activeBlockId)}"]`);
  b.props = Object.assign({}, b.props || {}, { bg_color: color || "" });
  if (row) row.style.backgroundColor = color || "";
  try {
    await api(`/api/blocks/${activeBlockId}`, {
      method: "PATCH", body: JSON.stringify({ props: { bg_color: color || "" } }),
    });
    setTimeout(refreshState, 500);
  } catch (e) { toast("设置块底色失败：" + e.message); }
}

function insertHtmlIntoBlock(blockId, html) {
  const ed = document.querySelector(`.block[data-id="${CSS.escape(blockId)}"] .block-editor`);
  if (!ed) { toast("目标块不存在"); return; }
  activeBlockId = blockId;
  ed.focus();
  const sel0 = window.getSelection();
  if (savedRange && ed.contains(savedRange.commonAncestorContainer)) {
    sel0.removeAllRanges();
    sel0.addRange(savedRange);
  } else {
    const range = document.createRange();
    range.selectNodeContents(ed);
    range.collapse(false);
    sel0.removeAllRanges();
    sel0.addRange(range);
  }
  let ok = false;
  try { ok = document.execCommand("insertHTML", false, html); } catch (e) {}
  if (!ok) ed.insertAdjacentHTML("beforeend", html);
  hydrateBlockAssets(ed);
  rememberSelection(blockId);
  onBlockEdited(blockId);
}

async function uploadAndInsertAsset(file, mode, targetBlockId) {
  const targetId = targetBlockId || activeBlockId;
  if (!targetId) { toast("请先点击要插入内容的块"); return; }
  toast("正在上传：" + (file.name || "image") + " …");
  const fd = new FormData();
  let fname = file.name || "";
  if (!fname) {
    const ext = (file.type && file.type.split("/")[1]) || "png";
    fname = `image-${Date.now()}.${ext === "jpeg" ? "jpg" : ext}`;
  }
  fd.append("file", file, fname);
  try {
    const res = await fetch("/api/assets/upload", { method: "POST", body: fd });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || !data.ok) throw new Error(data.error || `HTTP ${res.status}`);
    const a = data.asset;
    const esc = escapeHtml;
    let html;
    if (mode === "image") {
      html = `<img data-asset="${a.hash}" data-name="${esc(a.name)}" data-mime="${esc(a.mime)}" alt="${esc(a.name)}">&nbsp;`;
    } else {
      html = `<a href="#" data-asset="${a.hash}" data-name="${esc(a.name)}" data-mime="${esc(a.mime)}">${esc(a.name)}</a>&nbsp;`;
    }
    insertHtmlIntoBlock(targetId, html);
    toast(`已插入：${a.name}（${assetLevelLabel(a.level)}）`);
    setTimeout(refreshState, 600);
  } catch (e) {
    toast("上传失败：" + e.message);
  }
}

async function handleEditorPaste(ev, b) {
  const cd = ev.clipboardData;
  if (!cd) return;
  const files = [];
  if (cd.items) {
    for (const it of Array.from(cd.items)) {
      if (it.kind === "file") {
        const f = it.getAsFile();
        if (f) files.push(f);
      }
    }
  }
  if (files.length) {
    ev.preventDefault();
    activeBlockId = b.id;
    rememberSelection(b.id);
    for (const f of files) {
      const isImg = (f.type || "").startsWith("image/");
      await uploadAndInsertAsset(f, isImg ? "image" : "file", b.id);
    }
    return;
  }
  const text = cd.getData("text/plain");
  if (text) {
    ev.preventDefault();
    insertHtmlIntoBlock(b.id, escapeHtml(text).replace(/\n/g, "<br>"));
  }
}

function triggerDownload(url, name) {
  const a = document.createElement("a");
  a.href = url;
  a.download = name || "file";
  document.body.appendChild(a);
  a.click();
  a.remove();
}

async function openAssetFile(hash, name, mime) {
  toast("正在获取文件：" + (name || "") + "（本地无缓存时会从百度网盘拉取）…");
  try {
    const res = await fetch(assetRawUrl(hash, name, mime));
    if (!res.ok) {
      let msg = `HTTP ${res.status}`;
      try { const j = await res.json(); if (j.error) msg = j.error; } catch (e) {}
      throw new Error(msg);
    }
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const type = mime || blob.type || "";
    if (/^(image\/|text\/|application\/pdf)/.test(type)) {
      const w = window.open(url, "_blank");
      if (!w) triggerDownload(url, name);
    } else {
      triggerDownload(url, name);
    }
    setTimeout(() => URL.revokeObjectURL(url), 60000);
  } catch (e) {
    toast("拉取文件失败：" + e.message);
  }
}

function scheduleTitleSave() {
  clearTimeout(titleSaveTimer);
  titleSaveTimer = setTimeout(saveTitle, 500);
}

async function saveTitle() {
  clearTimeout(titleSaveTimer);
  titleSaveTimer = null;
  if (!currentDoc) return;
  const title = $("doc-title").value;
  if (currentDoc.title === title) return;
  currentDoc.title = title;
  const d = docs.find((x) => x.id === currentDocId);
  if (d) d.title = title || "未命名笔记";
  renderDocList();
  try {
    await api(`/api/docs/${currentDocId}`, { method: "PATCH", body: JSON.stringify({ title }) });
    setTimeout(refreshState, 600);
  } catch (e) {
    toast("保存标题失败：" + e.message);
  }
}

/* ---------------- outline ---------------- */

function switchSidebarTab(tab) {
  const panes = { docs: "pane-docs", outline: "pane-outline", sync: "pane-sync", elements: "pane-elements" };
  Object.keys(panes).forEach((k) => {
    $(panes[k]).hidden = k !== tab;
    $("tab-" + k).classList.toggle("active", k === tab);
  });
  sidebarTab = tab;
  if (tab === "outline") renderOutline();
  if (tab === "sync") refreshSyncOverview();
  if (tab === "elements") refreshElementsView();
}

function _hashStr(s) {
  let h = 2166136261 >>> 0;
  const str = String(s == null ? "" : s);
  for (let i = 0; i < str.length; i++) {
    h ^= str.charCodeAt(i);
    h = Math.imul(h, 16777619) >>> 0;
  }
  return h >>> 0;
}

function _mulberry32(a) {
  return function () {
    a |= 0; a = (a + 0x6D2B79F5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

// Deterministic force-directed layout: repulsion between all nodes, spring
// attraction along relations, category centroid pull, light gravity + bounds.
function computeElementLayout(els, rels, W, H, large) {
  const n = els.length;
  const pos = {};
  if (!n) return pos;
  const padX = large ? 90 : 34;
  const padTop = large ? 42 : 26;
  const padBot = large ? 42 : 26;
  const cats = Array.from(new Set(els.map((e) => e.category)));
  const catCenters = {};
  const usableW = Math.max(60, W - padX * 2);
  cats.forEach((cat, ci) => {
    catCenters[cat] = {
      x: padX + usableW * ((ci + 0.5) / Math.max(1, cats.length)),
      y: H / 2,
    };
  });
  const k = Math.sqrt(((W - padX * 2) * (H - padTop - padBot)) / Math.max(1, n)) * (large ? 1.05 : 0.92);
  const nodes = els.map((e, idx) => {
    const c = catCenters[e.category];
    const list = els.filter((x) => x.category === e.category);
    const j = list.findIndex((x) => x.id === e.id);
    const rng = _mulberry32(_hashStr(e.id) ^ 0x9e3779b9);
    const angle = (2 * Math.PI * (j + 0.5)) / Math.max(1, list.length) + (rng() - 0.5) * 0.4;
    const radius = Math.min(usableW / Math.max(1, cats.length) * 0.32, k * (0.9 + rng() * 0.4) * Math.sqrt(Math.max(1, list.length)));
    return {
      id: e.id, x: c.x + Math.cos(angle) * radius, y: c.y + Math.sin(angle) * radius,
      cat: e.category, node: e,
    };
  });
  const idx = {};
  nodes.forEach((nd, i) => { idx[nd.id] = i; });
  const edges = [];
  rels.forEach((r) => {
    if (idx[r.from] === undefined || idx[r.to] === undefined || r.from === r.to) return;
    edges.push({ a: idx[r.from], b: idx[r.to], w: Math.max(0.1, Math.min(1, Number(r.weight) || 0.6)) });
  });
  const xMin = large ? 40 : 12;
  const xMax = large ? W - 260 : W - 64;
  const iterations = n <= 1 ? 0 : (large ? 320 : 220);
  const catPull = large ? 0.018 : 0.022;
  const gravity = 0.004;
  for (let it = 0; it < iterations; it++) {
    const disp = nodes.map(() => ({ x: 0, y: 0 }));
    // pairwise repulsion
    for (let i = 0; i < n; i++) {
      for (let j = i + 1; j < n; j++) {
        let dx = nodes[i].x - nodes[j].x;
        let dy = nodes[i].y - nodes[j].y;
        let dist2 = dx * dx + dy * dy;
        if (dist2 < 0.01) {
          const ang = ((i * 31 + j * 17) % 360) * Math.PI / 180;
          dx = Math.cos(ang) * 0.5; dy = Math.sin(ang) * 0.5; dist2 = 0.25;
        }
        const dist = Math.sqrt(dist2);
        const force = (k * k) / Math.max(1, dist);
        const fx = (dx / dist) * force;
        const fy = (dy / dist) * force;
        disp[i].x += fx; disp[i].y += fy;
        disp[j].x -= fx; disp[j].y -= fy;
      }
    }
    // spring attraction along relations
    for (const e of edges) {
      const a = nodes[e.a], b = nodes[e.b];
      let dx = a.x - b.x, dy = a.y - b.y;
      const dist = Math.sqrt(dx * dx + dy * dy) + 0.01;
      const desired = k * (0.55 + 0.35 * e.w);
      const force = (dist - desired) * 0.12 * (0.5 + 0.5 * e.w);
      const fx = (dx / dist) * force;
      const fy = (dy / dist) * force;
      disp[e.a].x -= fx; disp[e.a].y -= fy;
      disp[e.b].x += fx; disp[e.b].y += fy;
    }
    // category centroid pull + light gravity + integration with cooling
    const temp = Math.max(1.0, (Math.min(W, H) / 6) * (1 - it / iterations));
    for (let i = 0; i < n; i++) {
      const nd = nodes[i];
      const c = catCenters[nd.cat];
      disp[i].x += (c.x - nd.x) * catPull * k;
      disp[i].y += (c.y - nd.y) * catPull * k;
      disp[i].x += (W / 2 - nd.x) * gravity * k;
      disp[i].y += (H / 2 - nd.y) * gravity * k;
      const dlen = Math.sqrt(disp[i].x * disp[i].x + disp[i].y * disp[i].y) + 0.01;
      const step = Math.min(dlen, temp);
      nd.x += (disp[i].x / dlen) * step;
      nd.y += (disp[i].y / dlen) * step;
      nd.x = Math.max(xMin, Math.min(xMax, nd.x));
      nd.y = Math.max(padTop, Math.min(H - padBot, nd.y));
    }
  }
  nodes.forEach((nd) => { pos[nd.id] = { x: nd.x, y: nd.y, el: nd.node }; });
  return pos;
}

function buildElementGraphSvg(els, rels, W, H, large) {
  const cats = Array.from(new Set(els.map((e) => e.category)));
  const pos = computeElementLayout(els, rels, W, H, large);
  const byId = {};
  els.forEach((e) => { byId[e.id] = e; });
  const markerId = large ? "el-arr-big" : "el-arr-small";
  const defs = `<defs><marker id="${markerId}" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">` +
    `<path d="M 0 0 L 10 5 L 0 10 z" fill="#9aa7b8" /></marker></defs>`;
  const lines = rels.map((r, ri) => {
    const a = pos[r.from], b = pos[r.to];
    if (!a || !b) return "";
    const dx = b.x - a.x, dy = b.y - a.y;
    const dist = Math.sqrt(dx * dx + dy * dy) + 0.01;
    const curve = (large ? 14 : 6) * (ri % 2 === 0 ? 1 : -1);
    const cx = (a.x + b.x) / 2 + (-dy / dist) * curve;
    const cy = (a.y + b.y) / 2 + (dx / dist) * curve;
    // trim line end slightly so the arrow does not sit on the node center
    const ex = b.x - (dx / dist) * (large ? 9 : 6);
    const ey = b.y - (dy / dist) * (large ? 9 : 6);
    const title = `${elEsc((byId[r.from] || {}).label || r.from)} —${elEsc(r.type_label || r.type)}→ ${elEsc((byId[r.to] || {}).label || r.to)}` +
      (r.weight != null ? ` (${r.weight})` : "") + (r.evidence ? `\n${elEsc(r.evidence)}` : "");
    return `<path class="el-edge" d="M ${a.x.toFixed(1)} ${a.y.toFixed(1)} Q ${cx.toFixed(1)} ${cy.toFixed(1)} ${ex.toFixed(1)} ${ey.toFixed(1)}" ` +
      `marker-end="url(#${markerId})" fill="none"><title>${title}</title></path>`;
  }).join("");
  const palette = { logic: "#4c7bd9", narrative: "#2e9e6b" };
  const fallback = ["#8b5cf6", "#d97706", "#0891b2", "#be185d"];
  const nodes = els.map((e) => {
    const p = pos[e.id];
    if (!p) return "";
    const color = palette[e.category] || fallback[cats.indexOf(e.category) % fallback.length];
    const maxLen = large ? 20 : 8;
    const short = (e.label || e.anchor || e.id).slice(0, Math.max(2, maxLen));
    const title = `${e.label}（${e.category_label}/${e.role_label}）\nanchor: ${e.anchor}\n${e.evidence || ""}`;
    const r = large ? 7 : 4.5;
    let node = `<g><title>${elEsc(title)}</title>` +
      `<circle cx="${p.x.toFixed(1)}" cy="${p.y.toFixed(1)}" r="${r}" fill="${color}" />` +
      `<text class="el-node-label" x="${(p.x + r + 4).toFixed(1)}" y="${(p.y + 3).toFixed(1)}">${elEsc(short)}</text>`;
    if (large) {
      node += `<text class="el-node-sub" x="${(p.x + r + 4).toFixed(1)}" y="${(p.y + 16).toFixed(1)}">${elEsc(e.role_label || e.role)}</text>`;
    }
    node += `</g>`;
    return node;
  }).join("");
  return `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="xMidYMid meet">${defs}${lines}${nodes}</svg>`;
}

function openGraphModal() {
  const res = elementsInfo && elementsInfo.cache && elementsInfo.cache.result;
  if (!res) return;
  const els = res.elements || [];
  const rels = res.relations || [];
  $("graph-modal-title").textContent = `${els.length} 个要素 · ${rels.length} 条关系`;
  $("graph-big").innerHTML = buildElementGraphSvg(els, rels, 1000, 620, true);
  $("graph-overlay").hidden = false;
}

function closeGraphModal() {
  $("graph-overlay").hidden = true;
}

/* ---------------- LLM element graph (advanced feature, default off) ---------------- */

function elEsc(s) {
  return String(s == null ? "" : s).replace(/&/g, "&amp;").replace(/</g, "&lt;")
    .replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}

function docTitleById(id) {
  const d = (docs || []).find((x) => x.id === id);
  return d ? (d.title || "未命名笔记") : String(id || "").slice(0, 12);
}

async function refreshElementsView() {
  if (!state || !state.logged_in) {
    $("elements-view").innerHTML = '<div class="el-msg">请先登录</div>';
    return;
  }
  const nbId = elementsNotebookId || "default";
  try {
    elementsInfo = await api(`/api/elements/graph?notebook_id=${encodeURIComponent(nbId)}`);
  } catch (e) {
    if (e.status === 401) { refreshState(); return; }
    $("elements-view").innerHTML = `<div class="el-msg">读取要素图状态失败：${elEsc(e.message)}</div>`;
    return;
  }
  renderElementsView();
}

function renderElementsView() {
  const box = $("elements-view");
  const info = elementsInfo;
  const genBtn = $("btn-elements-generate");
  genBtn.disabled = !(info && info.enabled && info.configured);
  genBtn.title = !(info && info.enabled) ? "高级功能未启用，请到设置中开启"
    : (!info.configured ? "请先在设置中配置 API Key 与模型名称" : "调用大模型 API 生成要素图");
  if (!info) { box.innerHTML = ""; return; }
  if (!info.enabled) {
    box.innerHTML = '<div class="el-msg"><b>高级功能未启用。</b><br/>请到「设置 → 高级功能：大模型要素图」配置 API Key / 模型并勾选启用；启用后在「要素」页点击「生成」才会调用模型 API 构建要素图（默认不启用、不联网）。</div>';
    return;
  }
  if (!info.configured) {
    box.innerHTML = '<div class="el-msg"><b>已启用，但 API 配置不完整。</b><br/>请到「设置 → 高级功能：大模型要素图」填写 API Key 与模型名称（以及对应的 Base URL），保存后再点「生成」。</div>';
    return;
  }
  const cache = info.cache;
  const nbObj = notebooks.find((n) => n.id === info.notebook_id);
  const nbName = nbObj ? nbObj.name : (info.notebook_id || "当前文档夹");
  if (!cache || !cache.result) {
    box.innerHTML = `<div class="el-msg">已启用（${elEsc(info.provider)} / ${elEsc(info.model)}）。<br/>当前文档夹：<b>${elEsc(nbName)}</b>。<br/>点击右上角「生成」调用模型 API：读取该文档夹内的本地文档，抽取逻辑要素与叙事要素并生成关系图。</div>`;
    return;
  }
  const result = cache.result || {};
  const els = result.elements || [];
  const rels = result.relations || [];
  const meta = result.meta || {};
  const modelTxt = `${cache.provider || meta.provider || info.provider} / ${cache.model || meta.model || info.model}`;
  const timeTxt = cache.created_at ? fmtDateTime(cache.created_at) : "—";
  const counts = result.counts || {};
  const parts = [];
  parts.push(`<div class="el-status">文档夹：<b>${elEsc(meta.notebook_name || nbName)}</b> · 模型：${elEsc(modelTxt)} · 生成于 ${elEsc(timeTxt)}` +
    ` · 本地文档 ${meta.docs_count ?? "—"} 篇` +
    (meta.truncated ? ' · <span class="warn">内容过长已截断</span>' : "") +
    (info.stale ? ' · <span class="warn">文档已变化，建议重新生成</span>' : "") +
    ` · 要素 ${els.length} / 关系 ${rels.length}` +
    (counts.dropped_elements || counts.dropped_relations
      ? `（已过滤无效项 ${counts.dropped_elements || 0}/${counts.dropped_relations || 0}）` : "") +
    `</div>`);

  // ---- auto-laid-out SVG graph (no manual drawing; double-click to enlarge) ----
  if (els.length) {
    parts.push(`<div class="el-graph-wrap" title="双击放大查看">${buildElementGraphSvg(els, rels, 360, 320, false)}<div class="el-graph-hint">双击图表放大</div></div>`);
  }

  // ---- elements by category ----
  const catOrder = Object.keys(info.category_labels || {}).concat(
    Array.from(new Set(els.map((e) => e.category))).filter((c) => !(info.category_labels || {})[c])
  );
  catOrder.forEach((cat) => {
    const list = els.filter((e) => e.category === cat);
    if (!list.length) return;
    const catLabel = (info.category_labels || {})[cat] || cat;
    const rows = list.map((e) => {
      const docTitles = (e.doc_ids || []).map((id) => docTitleById(id)).join("、");
      return `<div class="el-elem-row">` +
        `<div class="el-elem-head"><span class="el-badge ${elEsc(e.category)}">${elEsc(catLabel)}</span>` +
        `<span class="el-badge">${elEsc(e.role_label || e.role)}</span>` +
        `<span class="el-elem-label">${elEsc(e.label)}</span></div>` +
        `<div class="el-elem-anchor">锚点：${elEsc(e.anchor)}${docTitles ? " · 文档：" + elEsc(docTitles) : ""}</div>` +
        (e.evidence ? `<div class="el-elem-ev">“${elEsc(e.evidence)}”</div>` : "") +
        `</div>`;
    }).join("");
    parts.push(`<div class="el-section"><div class="el-section-title">${elEsc(catLabel)} <span class="muted-hint">${list.length} 个</span></div>${rows}</div>`);
  });

  // ---- relations ----
  if (rels.length) {
    const byId = {};
    els.forEach((e) => { byId[e.id] = e; });
    const relRows = rels.map((r) => {
      const a = byId[r.from], b = byId[r.to];
      const aTxt = a ? a.label : r.from, bTxt = b ? b.label : r.to;
      return `<div class="el-rel-row"><b>${elEsc(aTxt)}</b> —${elEsc(r.type_label || r.type)}${r.weight != null ? `(${r.weight})` : ""}→ <b>${elEsc(bTxt)}</b>` +
        (r.evidence ? `<div class="el-rel-ev">“${elEsc(r.evidence)}”</div>` : "") + `</div>`;
    }).join("");
    parts.push(`<div class="el-section"><div class="el-section-title">要素关系 <span class="muted-hint">${rels.length} 条</span></div>${relRows}</div>`);
  }

  // ---- hubs ----
  if ((result.hubs || []).length) {
    const hubs = result.hubs.slice(0, 10).map((h) =>
      `<div class="el-group-row"><div class="el-group-label">${elEsc(h.anchor)}</div>` +
      `<div class="el-group-docs">要素：${elEsc((h.labels || []).join("、"))} · 文档：${elEsc((h.doc_ids || []).map(docTitleById).join("、"))}</div></div>`
    ).join("");
    parts.push(`<div class="el-section"><div class="el-section-title">共享锚点 <span class="muted-hint">${result.hubs.length} 个</span></div>${hubs}</div>`);
  }

  // ---- groups ----
  if ((result.groups || []).length) {
    const groups = result.groups.slice(0, 10).map((g) =>
      `<div class="el-group-row"><div class="el-group-label">${elEsc(g.label)}</div>` +
      `<div class="el-group-docs">${g.element_ids.length} 个要素 · 文档：${elEsc((g.doc_ids || []).map(docTitleById).join("、"))}</div></div>`
    ).join("");
    parts.push(`<div class="el-section"><div class="el-section-title">自动分组 <span class="muted-hint">${result.groups.length} 组</span></div>${groups}</div>`);
  }

  box.innerHTML = parts.join("");
  const wrap = box.querySelector(".el-graph-wrap");
  if (wrap) {
    wrap.addEventListener("dblclick", openGraphModal);
  }
}

async function generateElementsGraph() {
  if (!elementsInfo || !elementsInfo.enabled) {
    toast("高级功能未启用：请到设置中配置并启用大模型要素图");
    return;
  }
  if (!elementsInfo.configured) {
    toast("请先在设置中配置 API Key 与模型名称");
    return;
  }
  const btn = $("btn-elements-generate");
  const old = btn.textContent;
  btn.disabled = true;
  btn.textContent = "生成中…";
  $("elements-view").innerHTML = '<div class="el-msg">正在调用模型 API 生成要素图，可能需要数十秒，请稍候…</div>';
  try {
    const r = await api("/api/elements/generate", {
      method: "POST", body: JSON.stringify({ notebook_id: elementsNotebookId }),
    });
    const c = (r.result && r.result.counts) || {};
    const nb = (r.result && r.result.meta && r.result.meta.notebook_name) || "";
    toast(`要素图已生成${nb ? "（" + nb + "）" : ""}：${c.elements || 0} 个要素 / ${c.relations || 0} 条关系`);
    await refreshElementsView();
  } catch (e) {
    toast("生成要素图失败：" + e.message);
    $("elements-view").innerHTML = `<div class="el-msg"><b>生成失败：</b>${elEsc(e.message)}</div>`;
  } finally {
    btn.disabled = false;
    btn.textContent = old || "生成";
    if (elementsInfo) renderElementsView();
  }
}

/* ---------------- sync overview view ---------------- */

async function refreshSyncOverview() {
  if (!state || !state.logged_in) {
    $("sync-global-summary").textContent = "请先登录";
    $("sync-overview-list").innerHTML = "";
    return;
  }
  try {
    const r = await api("/api/sync/overview");
    syncOverviewData = r;
    if (r.docs) {
      docs = r.docs;
      renderDocList();
    }
    renderSyncOverview();
  } catch (e) {
    if (e.status === 401) { refreshState(); return; }
    $("sync-global-summary").textContent = "读取同步状态失败：" + e.message;
  }
}

function renderSyncOverview() {
  const data = syncOverviewData;
  if (!data) return;
  const gbox = $("sync-global-summary");
  const lbox = $("sync-overview-list");
  const g = data.global || {};
  const syncText = {
    ok: "已同步", syncing: "同步中…", offline: "离线", auth_required: "等待重新登录",
    netdisk_expired: "等待重新授权", error: "同步出错", idle: "空闲",
  }[g.sync] || g.sync || "—";
  const iv = Number(g.sync_interval) || 0;
  gbox.textContent = `全局：${syncText} · 最后推送 ${g.last_sync_at ? fmtDateTime(g.last_sync_at) : "—"}` +
    ` · 最后拉取 ${g.last_pull_at ? fmtDateTime(g.last_pull_at) : "—"}` +
    ` · 自动推送 ${g.auto_push ? "开" : "关"}（编辑后 ${g.push_debounce_sec} 秒 / 定时 ${iv > 0 ? `每 ${iv} 秒` : "关闭"}）` +
    ` · 待推送 ${g.pending_ops || 0} 条`;

  lbox.innerHTML = "";
  const list = data.docs || [];
  if (!list.length) {
    const empty = document.createElement("div");
    empty.className = "sync-overview-empty";
    empty.textContent = "暂无文档";
    lbox.appendChild(empty);
    return;
  }
  list.forEach((d) => {
    const row = document.createElement("div");
    row.className = "sync-doc-row";
    const top = document.createElement("div");
    top.className = "sync-doc-top";
    const title = document.createElement("span");
    title.className = "sync-doc-title";
    title.textContent = d.title || "未命名笔记";
    top.appendChild(title);

    const badge = document.createElement("span");
    if (d.evicted) {
      badge.className = "sync-badge " + (d.remote_deleted ? "deleted" : "evicted");
      badge.textContent = d.remote_deleted ? "云端已删除" : "☁ 仅云端";
    } else if ((d.pending_ops || 0) > 0) {
      badge.className = "sync-badge pending";
      badge.textContent = `待同步 ${d.pending_ops} 条`;
    } else {
      badge.className = "sync-badge synced";
      badge.textContent = "已同步";
    }
    top.appendChild(badge);

    const pbtn = document.createElement("button");
    pbtn.type = "button";
    pbtn.className = "sync-doc-policy-btn";
    pbtn.textContent = docPolicyLabel(d.sync_policy);
    pbtn.title = "点击修改该文档的同步策略";
    pbtn.addEventListener("click", (e) => {
      e.stopPropagation();
      openDocSyncModal(d.id);
    });
    top.appendChild(pbtn);
    row.appendChild(top);

    const meta = document.createElement("div");
    meta.className = "sync-doc-meta";
    if (d.evicted) {
      const kb = Math.max(0, Math.round((d.bytes_freed || 0) / 1024));
      meta.innerHTML = `仅云端（本机副本已释放${kb ? `，约 ${kb} KB` : ""}）` +
        ` · 最后更新/释放 ${d.updated_ms ? fmtDateTime(Number(d.updated_ms) / 1000) : "—"}`;
    } else {
      meta.innerHTML = `最晚同步：<b>${d.last_synced_at ? fmtDateTime(d.last_synced_at) : "—"}</b>` +
        ` · 最后编辑：${d.updated_ms ? fmtDateTime(Number(d.updated_ms) / 1000) : "—"}`;
    }
    row.appendChild(meta);

    if (!d.evicted) {
      row.title = "点击打开文档";
      row.addEventListener("click", () => {
        switchSidebarTab("docs");
        selectDoc(d.id);
      });
    }
    lbox.appendChild(row);
  });
}

function renderOutline() {
  const box = $("outline-list");
  if (!box) return;
  box.innerHTML = "";
  if (!currentDoc) {
    const empty = document.createElement("div");
    empty.className = "outline-empty";
    empty.textContent = "打开一篇笔记后显示大纲";
    box.appendChild(empty);
    return;
  }
  const headings = currentBlocks.filter((b) => ["h1", "h2", "h3"].includes(blockTypeValue(b.type)));
  if (!headings.length) {
    const empty = document.createElement("div");
    empty.className = "outline-empty";
    empty.textContent = "当前文档还没有标题块。\n把光标放到某个块，在工具栏把块类型设为一级/二级/三级标题。";
    box.appendChild(empty);
    return;
  }
  headings.forEach((b) => {
    const lvl = blockTypeValue(b.type);
    const item = document.createElement("div");
    item.className = "outline-item outline-" + lvl;
    item.textContent = blockPlainText(b) || "（空标题）";
    item.title = item.textContent;
    item.addEventListener("click", () => scrollToBlock(b.id));
    box.appendChild(item);
  });
}

function scrollToBlock(id) {
  const el = document.querySelector(`.block[data-id="${CSS.escape(id)}"]`);
  if (!el) { toast("块不存在"); return; }
  el.scrollIntoView({ behavior: "smooth", block: "center" });
  el.classList.remove("search-flash");
  void el.offsetWidth;
  el.classList.add("search-flash");
  setTimeout(() => el.classList.remove("search-flash"), 2000);
}

function focusBlockEditor(id) {
  const ed = document.querySelector(`.block[data-id="${CSS.escape(id)}"] .block-editor`);
  if (!ed) return;
  ed.focus();
  const range = document.createRange();
  range.selectNodeContents(ed);
  range.collapse(false);
  const sel = window.getSelection();
  sel.removeAllRanges();
  sel.addRange(range);
  activeBlockId = id;
  const b = currentBlocks.find((x) => x.id === id);
  syncToolbarForBlock(b);
  rememberSelection(id);
}

async function insertBlockAfter(afterId) {
  if (!currentDocId) return;
  await flushAllBlocks();
  try {
    const r = await api(`/api/docs/${currentDocId}/blocks`, {
      method: "POST", body: JSON.stringify({ text: "", after_id: afterId }),
    });
    const newId = r.block.id;
    await selectDoc(currentDocId);
    focusBlockEditor(newId);
    setTimeout(refreshState, 400);
  } catch (e) { toast("添加段落失败：" + e.message); }
}

async function addBlockAtEnd() {
  if (!currentDocId) return;
  await flushAllBlocks();
  try {
    const r = await api(`/api/docs/${currentDocId}/blocks`, {
      method: "POST", body: JSON.stringify({ text: "" }),
    });
    const newId = r.block.id;
    await selectDoc(currentDocId);
    focusBlockEditor(newId);
    setTimeout(refreshState, 400);
  } catch (e) { toast("添加段落失败：" + e.message); }
}

async function removeBlock(id) {
  const idx = currentBlocks.findIndex((b) => b.id === id);
  const prevId = idx > 0 ? currentBlocks[idx - 1].id : (currentBlocks[idx + 1] || {}).id;
  const t = blockSaveTimers.get(id);
  if (t) { clearTimeout(t); blockSaveTimers.delete(id); }
  try {
    await api(`/api/blocks/${id}`, { method: "DELETE" });
    await selectDoc(currentDocId);
    if (prevId) focusBlockEditor(prevId);
    setTimeout(refreshState, 400);
  } catch (e) { toast("删除段落失败：" + e.message); }
}

/* ---------------- table block import (CSV / TSV / Markdown) ---------------- */

function openTableImport(blockId) {
  tableImportBlockId = blockId;
  $("table-import-target").textContent = "";
  $("table-import-mode").value = "replace";
  $("table-import-text").value = "";
  $("table-import-file").value = "";
  $("table-import-err").textContent = "";
  $("table-import-overlay").hidden = false;
}

function closeTableImport() {
  $("table-import-overlay").hidden = true;
  tableImportBlockId = null;
}

function splitCsvLine(line, delim) {
  const out = [];
  let cur = "";
  let inQ = false;
  for (let i = 0; i < line.length; i++) {
    const ch = line[i];
    if (inQ) {
      if (ch === '"') {
        if (line[i + 1] === '"') { cur += '"'; i++; }
        else inQ = false;
      } else cur += ch;
    } else if (ch === '"' && cur === "") {
      inQ = true;
    } else if (ch === delim) {
      out.push(cur); cur = "";
    } else cur += ch;
  }
  out.push(cur);
  return out.map((x) => x.trim());
}

function inferColType(vals) {
  const vs = vals.map((v) => String(v == null ? "" : v).trim()).filter((v) => v !== "");
  if (!vs.length) return "text";
  if (vs.every((v) => /^-?\d+(\.\d+)?$/.test(v))) return "number";
  if (vs.every((v) => /^\d{4}-\d{2}-\d{2}$/.test(v))) return "date";
  if (vs.every((v) => /^(true|false|yes|no|是|否|✓|✔|1|0)$/i.test(v))) return "checkbox";
  if (vs.every((v) => /^\d{1,3}%$/.test(v))) return "progress";
  return "text";
}

function parseTableText(text) {
  let raw = String(text || "").replace(/\r\n/g, "\n").replace(/\r/g, "\n").trim();
  if (!raw) return null;
  let lines = raw.split("\n").filter((l) => l.trim() !== "");
  if (!lines.length) return null;
  let header = [];
  let dataCells = [];
  if (lines[0].includes("|")) {
    const rows = lines.map((l) => l.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map((c) => c.trim()));
    if (rows.length >= 2 && rows[1].every((c) => /^:?-{2,}:?$/.test(c))) {
      header = rows[0];
      dataCells = rows.slice(2);
    } else {
      header = rows[0];
      dataCells = rows.slice(1);
    }
  } else {
    const delim = lines[0].includes("\t") ? "\t" : ",";
    const rows = lines.map((l) => splitCsvLine(l, delim));
    header = rows[0];
    dataCells = rows.slice(1);
  }
  const width = Math.max(header.length, ...dataCells.map((r) => r.length), 1);
  const head = [];
  for (let i = 0; i < width; i++) head.push(String(header[i] || `列${i + 1}`).trim() || `列${i + 1}`);
  const data = dataCells.map((r) => {
    const out = [];
    for (let i = 0; i < width; i++) out.push(r[i] == null ? "" : String(r[i]).trim());
    return out;
  });
  const columns = head.map((name, j) => {
    const type = inferColType(data.map((r) => r[j]));
    const col = { id: `c${j + 1}`, name, type };
    return col;
  });
  const rows = data.map((r, i) => {
    const cells = {};
    columns.forEach((col, j) => {
      const v = r[j] == null ? "" : r[j];
      if (col.type === "number") {
        const n = parseFloat(v);
        cells[col.id] = v === "" || isNaN(n) ? "" : n;
      } else if (col.type === "checkbox") {
        cells[col.id] = /^(true|yes|是|✓|✔|1)$/i.test(String(v).trim());
      } else if (col.type === "progress") {
        cells[col.id] = Math.max(0, Math.min(100, parseInt(String(v).replace("%", ""), 10) || 0));
      } else {
        cells[col.id] = String(v);
      }
    });
    return { id: `r${i + 1}`, cells };
  });
  return { columns, rows };
}

function mergeTableAppend(target, incoming) {
  const byName = {};
  target.columns.forEach((c) => { byName[(c.name || "").trim()] = c; });
  const mapCols = [];
  incoming.columns.forEach((ic) => {
    let tc = byName[(ic.name || "").trim()];
    if (!tc) {
      tc = { id: tableUid("c"), name: ic.name || "列", type: ic.type || "text" };
      if (Array.isArray(ic.options)) tc.options = [...ic.options];
      target.columns.push(tc);
      byName[tc.name.trim()] = tc;
    }
    mapCols.push(tc);
  });
  incoming.rows.forEach((ir) => {
    const cells = {};
    target.columns.forEach((c) => {
      cells[c.id] = c.type === "checkbox" ? false : (c.type === "progress" ? 0 : "");
    });
    incoming.columns.forEach((ic, i) => {
      cells[mapCols[i].id] = ir.cells[ic.id];
    });
    target.rows.push({ id: tableUid("r"), cells });
  });
  return target;
}

async function submitTableImport() {
  const errEl = $("table-import-err");
  errEl.textContent = "";
  let text = $("table-import-text").value;
  const file = $("table-import-file").files[0];
  if (!text.trim() && file) {
    try { text = await file.text(); } catch (e) { errEl.textContent = "读取文件失败：" + e.message; return; }
  }
  if (!text.trim()) { errEl.textContent = "请粘贴表格文本或选择文件"; return; }
  const parsed = parseTableText(text);
  if (!parsed || !parsed.columns.length) { errEl.textContent = "没有解析到表格数据"; return; }
  const b = currentBlocks.find((x) => x.id === tableImportBlockId);
  if (!b) { errEl.textContent = "目标表格块不存在"; return; }
  let data = cloneTableData(b.content);
  if ($("table-import-mode").value === "append") {
    data = mergeTableAppend(data, parsed);
  } else {
    data = { columns: parsed.columns, rows: parsed.rows };
  }
  b._tableData = data;
  b.content = Object.assign({}, b.content || {}, { table: data });
  try {
    await flushTableSave(b.id);
    renderBlocks();
    closeTableImport();
    toast(`已导入 ${parsed.columns.length} 列 / ${parsed.rows.length} 行`);
  } catch (e) {
    errEl.textContent = e.message || "导入失败";
  }
}

/* ---------------- project management ---------------- */

async function openProjectsModal() {
  if (!state || !state.logged_in) { toast("请先登录"); return; }
  $("projects-overlay").hidden = false;
  try {
    const r = await api("/api/pm/projects");
    pmProjects = r.projects || [];
  } catch (e) {
    toast("读取项目失败：" + e.message);
    pmProjects = [];
  }
  renderPmProjectList();
  if (pmCurrentId && pmProjects.some((p) => p.id === pmCurrentId)) {
    await openPmProject(pmCurrentId);
  } else if (pmProjects.length) {
    await openPmProject(pmProjects[0].id);
  } else {
    pmCurrentId = null;
    pmDetail = null;
    $("pm-empty").hidden = false;
    $("pm-workspace").hidden = true;
  }
}

function closeProjectsModal() {
  $("projects-overlay").hidden = true;
}

function renderPmProjectList() {
  const box = $("pm-project-list");
  box.innerHTML = "";
  if (!pmProjects.length) {
    const d = document.createElement("div");
    d.className = "el-msg";
    d.textContent = "暂无项目";
    box.appendChild(d);
    return;
  }
  pmProjects.forEach((p) => {
    const item = document.createElement("div");
    item.className = "pm-proj-item" + (p.id === pmCurrentId ? " active" : "");
    const nm = document.createElement("div");
    nm.className = "pm-proj-item-name";
    nm.textContent = p.name;
    const meta = document.createElement("div");
    meta.className = "pm-proj-item-meta";
    meta.textContent = `${p.progress || 0}% · 里程碑 ${p.done_count || 0}/${p.milestone_count || 0}`;
    item.appendChild(nm); item.appendChild(meta);
    item.addEventListener("click", () => openPmProject(p.id));
    box.appendChild(item);
  });
}

async function openPmProject(id) {
  pmCurrentId = id;
  try {
    pmDetail = await api(`/api/pm/projects/${encodeURIComponent(id)}`);
  } catch (e) {
    toast("读取项目失败：" + e.message);
    return;
  }
  renderPmProjectList();
  renderPmDetail();
}

function msToDateInput(ms) {
  if (!ms) return "";
  const d = new Date(Number(ms));
  if (isNaN(d.getTime())) return "";
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
}

function escAttr(s) {
  return String(s == null ? "" : s).replace(/&/g, "&amp;").replace(/"/g, "&quot;").replace(/</g, "&lt;");
}

async function openDocById(id) {
  closeProjectsModal();
  let d = (docs || []).find((x) => x.id === id);
  if (d && d.evicted) {
    switchSidebarTab("docs");
    await restoreDoc(id);
    return;
  }
  switchSidebarTab("docs");
  await selectDoc(id);
}

function renderPmDetail() {
  if (!pmDetail || !pmDetail.project) return;
  const p = pmDetail.project;
  $("pm-empty").hidden = true;
  $("pm-workspace").hidden = false;
  $("pm-proj-name").value = p.name || "";
  $("pm-proj-status").value = p.status || "active";
  $("pm-proj-desc").value = p.description || "";
  $("pm-summary").innerHTML =
    `总进度 <b>${p.progress || 0}%</b> · 里程碑 <b>${p.done_count || 0}/${p.milestone_count || 0}</b> 完成` +
    ` · 最近打卡 ${p.last_checkin ? `<b>${elEsc(p.last_checkin)}</b>` : "—"}` +
    ` · 连续打卡 <b>${p.checkin_streak || 0}</b> 天` +
    (p.checked_in_today ? " · <b>今日已打卡</b>" : "");
  $("pm-checkin-btn").textContent = p.checked_in_today ? "今日已打卡（修改）" : "今日打卡";
  const msList = pmDetail.milestones || [];
  $("pm-ms-count").textContent = `${msList.length} 个`;
  const table = $("pm-ms-table");
  table.innerHTML = "";
  const head = document.createElement("tr");
  ["里程碑", "状态", "进度", "目标日期", "关联文档", "最近跟进", "操作"].forEach((h) => {
    const th = document.createElement("th");
    th.textContent = h;
    head.appendChild(th);
  });
  table.appendChild(head);
  if (!msList.length) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = 7;
    td.className = "el-msg";
    td.textContent = "还没有里程碑，点「＋ 里程碑」创建（例如：古代数学 / 17世纪微积分 / 19世纪分析严格化）。";
    tr.appendChild(td); table.appendChild(tr);
  }
  msList.forEach((m) => {
    const tr = document.createElement("tr");
    // title
    let td = document.createElement("td");
    const titleInp = document.createElement("input");
    titleInp.className = "pm-ms-input";
    titleInp.value = m.title || "";
    titleInp.addEventListener("change", async () => {
      try { await api(`/api/pm/milestones/${m.id}`, { method: "PATCH", body: JSON.stringify({ title: titleInp.value }) }); await openPmProject(pmCurrentId); refreshState(); }
      catch (e) { toast("保存失败：" + e.message); }
    });
    td.appendChild(titleInp); tr.appendChild(td);
    // status
    td = document.createElement("td");
    const statusSel = document.createElement("select");
    statusSel.className = "pm-ms-select";
    [["todo", "待开始"], ["doing", "进行中"], ["done", "已完成"], ["blocked", "阻塞"]].forEach(([v, label]) => {
      const o = document.createElement("option"); o.value = v; o.textContent = label; statusSel.appendChild(o);
    });
    statusSel.value = m.status || "todo";
    statusSel.addEventListener("change", async () => {
      try {
        const payload = { status: statusSel.value };
        if (statusSel.value === "done") payload.progress = 100;
        await api(`/api/pm/milestones/${m.id}`, { method: "PATCH", body: JSON.stringify(payload) });
        await openPmProject(pmCurrentId); refreshState();
      } catch (e) { toast("保存失败：" + e.message); }
    });
    td.appendChild(statusSel); tr.appendChild(td);
    // progress
    td = document.createElement("td");
    const progBox = document.createElement("div");
    progBox.className = "pm-progress-cell";
    const range = document.createElement("input");
    range.type = "range"; range.min = "0"; range.max = "100"; range.step = "5";
    range.value = String(Number(m.progress) || 0);
    const pv = document.createElement("span");
    pv.textContent = `${Number(m.progress) || 0}%`;
    range.addEventListener("input", () => { pv.textContent = `${range.value}%`; });
    range.addEventListener("change", async () => {
      try {
        await api(`/api/pm/milestones/${m.id}`, { method: "PATCH", body: JSON.stringify({ progress: Number(range.value) }) });
        await openPmProject(pmCurrentId); refreshState();
      } catch (e) { toast("保存失败：" + e.message); }
    });
    progBox.appendChild(range); progBox.appendChild(pv);
    td.appendChild(progBox); tr.appendChild(td);
    // due
    td = document.createElement("td");
    const due = document.createElement("input");
    due.type = "date";
    due.className = "pm-ms-input";
    due.value = msToDateInput(m.due_ms);
    due.addEventListener("change", async () => {
      try {
        const v = due.value ? new Date(due.value + "T00:00:00").getTime() : 0;
        await api(`/api/pm/milestones/${m.id}`, { method: "PATCH", body: JSON.stringify({ due_ms: v }) });
        await openPmProject(pmCurrentId);
      } catch (e) { toast("保存失败：" + e.message); }
    });
    td.appendChild(due); tr.appendChild(td);
    // docs
    td = document.createElement("td");
    td.className = "pm-docs-cell";
    (m.docs || []).forEach((d) => {
      const chip = document.createElement("span");
      chip.className = "pm-doc-chip" + (d.local ? "" : " cloud");
      chip.title = d.local ? "打开文档" : "仅云端，点击从云端恢复并打开";
      const t = document.createElement("span");
      t.className = "t";
      t.textContent = d.title || d.id;
      const x = document.createElement("button");
      x.type = "button"; x.textContent = "×"; x.title = "移出该里程碑";
      x.addEventListener("click", async (ev) => {
        ev.stopPropagation();
        const remain = (m.docs || []).filter((z) => z.id !== d.id).map((z) => z.id);
        try { await api(`/api/pm/milestones/${m.id}/docs`, { method: "POST", body: JSON.stringify({ doc_ids: remain }) }); await openPmProject(pmCurrentId); }
        catch (e) { toast("更新文档失败：" + e.message); }
      });
      chip.appendChild(t); chip.appendChild(x);
      chip.addEventListener("click", () => openDocById(d.id));
      td.appendChild(chip);
    });
    const manageDocs = document.createElement("button");
    manageDocs.type = "button";
    manageDocs.className = "pm-cell-btn";
    manageDocs.textContent = "＋文档";
    manageDocs.addEventListener("click", () => openPmDocsModal(m));
    td.appendChild(manageDocs);
    tr.appendChild(td);
    // latest log + follow-up
    td = document.createElement("td");
    const latest = (m.logs || [])[0];
    const logDiv = document.createElement("div");
    logDiv.className = "pm-log-text";
    logDiv.textContent = latest
      ? `${latest.note || `进度 ${latest.progress}%`} · ${fmtDateTime(latest.created_ms / 1000)}`
      : "—";
    const followBtn = document.createElement("button");
    followBtn.type = "button";
    followBtn.className = "pm-cell-btn";
    followBtn.textContent = "跟进";
    followBtn.addEventListener("click", async () => {
      const v = prompt("跟进说明（会记录到该里程碑的进度时间线）", "");
      if (v === null) return;
      if (!v.trim()) { toast("请输入跟进说明"); return; }
      try {
        await api(`/api/pm/milestones/${m.id}`, { method: "PATCH", body: JSON.stringify({ log_note: v.trim() }) });
        await openPmProject(pmCurrentId); refreshState();
      } catch (e) { toast("保存跟进失败：" + e.message); }
    });
    td.appendChild(logDiv); td.appendChild(followBtn); tr.appendChild(td);
    // ops delete
    td = document.createElement("td");
    const delBtn = document.createElement("button");
    delBtn.type = "button";
    delBtn.className = "pm-cell-del";
    delBtn.textContent = "删除";
    delBtn.addEventListener("click", async () => {
      if (!confirm(`删除里程碑「${m.title}」？关联文档不会删除，只解除关联。`)) return;
      try {
        await api(`/api/pm/milestones/${m.id}`, { method: "DELETE" });
        await openPmProject(pmCurrentId); refreshState();
      } catch (e) { toast("删除失败：" + e.message); }
    });
    td.appendChild(delBtn); tr.appendChild(td);
    table.appendChild(tr);
  });
  // checkins
  const cl = $("pm-checkin-list");
  cl.innerHTML = "";
  const cis = pmDetail.checkins || [];
  if (!cis.length) {
    const d = document.createElement("div");
    d.className = "el-msg";
    d.textContent = "还没有打卡记录。";
    cl.appendChild(d);
  }
  const msTitles = {};
  msList.forEach((m) => { msTitles[m.id] = m.title; });
  cis.slice(0, 30).forEach((c) => {
    const row = document.createElement("div");
    row.className = "pm-checkin-row";
    const dateEl = document.createElement("span"); dateEl.className = "date"; dateEl.textContent = c.date;
    const meta = document.createElement("span"); meta.className = "meta";
    meta.textContent = `${c.minutes || 0} 分钟` + (c.milestone_id ? ` · ${msTitles[c.milestone_id] || "里程碑"}` : " · 项目");
    const note = document.createElement("span"); note.className = "note"; note.textContent = c.note || "";
    note.title = c.note || "";
    const del = document.createElement("button"); del.type = "button"; del.textContent = "×"; del.title = "删除打卡";
    del.addEventListener("click", async () => {
      if (!confirm("删除这条打卡记录？")) return;
      try { await api(`/api/pm/checkins/${encodeURIComponent(c.id)}`, { method: "DELETE" }); await openPmProject(pmCurrentId); }
      catch (e) { toast("删除失败：" + e.message); }
    });
    row.appendChild(dateEl); row.appendChild(meta); row.appendChild(note); row.appendChild(del);
    cl.appendChild(row);
  });
}

async function createPmProject() {
  const name = prompt("新建项目名称（例如：研究数学史）", "");
  if (!name || !name.trim()) return;
  try {
    const r = await api("/api/pm/projects", { method: "POST", body: JSON.stringify({ name: name.trim() }) });
    pmProjects = (await api("/api/pm/projects")).projects || [];
    await openProjectsModal();
    pmCurrentId = r.project.id;
    await openPmProject(pmCurrentId);
    refreshState();
  } catch (e) { toast("新建项目失败：" + e.message); }
}

async function savePmProject() {
  if (!pmCurrentId) return;
  try {
    await api(`/api/pm/projects/${encodeURIComponent(pmCurrentId)}`, {
      method: "PATCH", body: JSON.stringify({
        name: $("pm-proj-name").value.trim(),
        status: $("pm-proj-status").value,
        description: $("pm-proj-desc").value,
      }),
    });
    toast("项目已保存");
    await openProjectsModal();
    refreshState();
  } catch (e) { toast("保存项目失败：" + e.message); }
}

async function createPmMilestone() {
  if (!pmCurrentId) return;
  const title = prompt("里程碑名称", "新里程碑");
  if (!title || !title.trim()) return;
  try {
    await api(`/api/pm/projects/${encodeURIComponent(pmCurrentId)}/milestones`, {
      method: "POST", body: JSON.stringify({ title: title.trim() }),
    });
    await openPmProject(pmCurrentId);
    refreshState();
  } catch (e) { toast("新建里程碑失败：" + e.message); }
}

function openPmDocsModal(m) {
  pmDocsMilestoneId = m.id;
  $("pm-docs-err").textContent = "";
  $("pm-docs-title").textContent = `里程碑：${m.title || ""}（已关联 ${(m.docs || []).length} 篇）`;
  const box = $("pm-docs-list");
  box.innerHTML = "";
  const checked = new Set((m.docs || []).map((d) => d.id));
  (docs || []).forEach((d) => {
    const row = document.createElement("label");
    row.className = "folder-check";
    const cb = document.createElement("input");
    cb.type = "checkbox"; cb.value = d.id; cb.checked = checked.has(d.id);
    const txt = document.createElement("span");
    txt.textContent = (d.title || "未命名笔记") + (d.evicted ? "（☁ 仅云端）" : "");
    row.appendChild(cb); row.appendChild(txt); box.appendChild(row);
  });
  if (!(docs || []).length) {
    const d = document.createElement("div"); d.className = "hint"; d.textContent = "暂无文档";
    box.appendChild(d);
  }
  $("pm-docs-overlay").hidden = false;
}

function closePmDocsModal() {
  $("pm-docs-overlay").hidden = true;
  pmDocsMilestoneId = null;
}

async function submitPmDocs() {
  if (!pmDocsMilestoneId) return;
  const ids = Array.from(document.querySelectorAll("#pm-docs-list input[type=checkbox]:checked")).map((x) => x.value);
  try {
    await api(`/api/pm/milestones/${encodeURIComponent(pmDocsMilestoneId)}/docs`, {
      method: "POST", body: JSON.stringify({ doc_ids: ids }),
    });
    closePmDocsModal();
    await openPmProject(pmCurrentId);
    refreshState();
  } catch (e) {
    $("pm-docs-err").textContent = e.message || "保存失败";
  }
}

function openPmCheckinModal() {
  if (!pmDetail) return;
  const today = new Date();
  const p = (n) => String(n).padStart(2, "0");
  const ds = `${today.getFullYear()}-${p(today.getMonth() + 1)}-${p(today.getDate())}`;
  $("pm-checkin-title").textContent = `项目：${pmDetail.project.name}`;
  $("pm-checkin-date").value = ds;
  $("pm-checkin-minutes").value = 30;
  $("pm-checkin-note").value = "";
  $("pm-checkin-err").textContent = "";
  const sel = $("pm-checkin-ms");
  sel.innerHTML = "";
  const opt0 = document.createElement("option"); opt0.value = ""; opt0.textContent = "项目级打卡";
  sel.appendChild(opt0);
  (pmDetail.milestones || []).forEach((m) => {
    const o = document.createElement("option"); o.value = m.id; o.textContent = m.title || m.id; sel.appendChild(o);
  });
  $("pm-checkin-overlay").hidden = false;
}

function closePmCheckinModal() {
  $("pm-checkin-overlay").hidden = true;
}

async function submitPmCheckin() {
  if (!pmCurrentId) return;
  $("pm-checkin-err").textContent = "";
  try {
    await api(`/api/pm/projects/${encodeURIComponent(pmCurrentId)}/checkins`, {
      method: "POST", body: JSON.stringify({
        date: $("pm-checkin-date").value,
        milestone_id: $("pm-checkin-ms").value || "",
        minutes: Number($("pm-checkin-minutes").value) || 0,
        note: $("pm-checkin-note").value,
      }),
    });
    closePmCheckinModal();
    toast("已打卡");
    await openPmProject(pmCurrentId);
    refreshState();
  } catch (e) {
    $("pm-checkin-err").textContent = e.message || "打卡失败";
  }
}

/* ---------------- metadata data-table views ---------------- */

let currentDataViewKey = "docs";

function fmtMetaCell(col, val) {
  if (col.type === "time") {
    const n = Number(val) || 0;
    return n > 0 ? fmtDateTime(n / 1000) : "";
  }
  if (val == null) return "";
  return String(val);
}

async function loadDataMetaTables() {
  const r = await api("/api/meta/tables");
  dataMetaTables = r.tables || {};
  const sel = $("data-view-select");
  sel.innerHTML = "";
  Object.keys(dataMetaTables).forEach((key) => {
    const opt = document.createElement("option");
    opt.value = key;
    opt.textContent = dataMetaTables[key].label || key;
    sel.appendChild(opt);
  });
  if (!dataMetaTables[currentDataViewKey]) currentDataViewKey = Object.keys(dataMetaTables)[0] || "docs";
  sel.value = currentDataViewKey;
}

async function openDataViewsModal() {
  if (!state || !state.logged_in) { toast("请先登录"); return; }
  try {
    await loadDataMetaTables();
  } catch (e) { toast("读取元数据表失败：" + e.message); return; }
  renderDataViewTable();
  $("sql-status").textContent = "";
  $("sql-result").innerHTML = "";
  $("data-views-overlay").hidden = false;
}

function renderSqlResultTable(cols, rows) {
  const box = $("sql-result");
  box.innerHTML = "";
  const table = document.createElement("table");
  table.className = "data-view-table";
  const thead = document.createElement("thead");
  const htr = document.createElement("tr");
  cols.forEach((c) => {
    const th = document.createElement("th");
    th.textContent = c;
    htr.appendChild(th);
  });
  thead.appendChild(htr);
  table.appendChild(thead);
  const tbody = document.createElement("tbody");
  rows.forEach((r) => {
    const tr = document.createElement("tr");
    r.forEach((v) => {
      const td = document.createElement("td");
      td.textContent = v == null ? "" : String(v);
      td.title = td.textContent;
      tr.appendChild(td);
    });
    tbody.appendChild(tr);
  });
  table.appendChild(tbody);
  box.appendChild(table);
}

async function runSqlConsole() {
  const sql = $("sql-input").value.trim();
  const status = $("sql-status");
  const box = $("sql-result");
  status.textContent = "";
  box.innerHTML = "";
  if (!sql) { status.textContent = "请输入 SQL"; return; }
  try {
    const r = await api("/api/sql/query", { method: "POST", body: JSON.stringify({ sql }) });
    if (r.result) {
      status.textContent = `查询成功：${r.result.row_count} 行` + (r.changed ? "（含自定义表变更）" : "");
      renderSqlResultTable(r.result.columns || [], r.result.rows || []);
    } else {
      status.textContent = r.message || "执行成功";
    }
    if (r.changed) {
      await loadDataMetaTables();
      renderDataViewTable();
      refreshState();
    }
  } catch (e) {
    status.textContent = "失败：" + e.message;
    box.innerHTML = `<div class="el-msg">${elEsc(e.message)}</div>`;
  }
}

async function showSqlSchema() {
  const box = $("sql-result");
  try {
    const r = await api("/api/sql/schema");
    const tables = r.tables || {};
    const lines = Object.keys(tables).map((name) => `${name} (${(tables[name] || []).join(", ")})`);
    box.innerHTML = `<div class="el-msg">${lines.map(elEsc).join("<br/>")}</div>`;
    $("sql-status").textContent = `可用表 ${Object.keys(tables).length} 个（自定义表：${(r.custom || []).join("、") || "无"}）`;
  } catch (e) {
    $("sql-status").textContent = "读取失败：" + e.message;
  }
}

function renderDataViewTable() {
  const wrap = $("data-view-table-wrap");
  wrap.innerHTML = "";
  const t = dataMetaTables && dataMetaTables[currentDataViewKey];
  if (!t) return;
  $("data-view-count").textContent = `${(t.rows || []).length} 行 · 元数据快照（只读）`;
  const table = document.createElement("table");
  table.className = "data-view-table";
  const thead = document.createElement("thead");
  const htr = document.createElement("tr");
  (t.columns || []).forEach((c) => {
    const th = document.createElement("th");
    th.textContent = c.label || c.key;
    htr.appendChild(th);
  });
  thead.appendChild(htr);
  table.appendChild(thead);
  const tbody = document.createElement("tbody");
  (t.rows || []).forEach((row) => {
    const tr = document.createElement("tr");
    (t.columns || []).forEach((c, ci) => {
      const td = document.createElement("td");
      const txt = fmtMetaCell(c, row[c.key]);
      td.textContent = txt;
      td.title = txt;
      if (ci === 0 && t.doc_link && row.id) {
        td.classList.add("clickable");
        td.title = "打开文档";
        td.addEventListener("click", () => { $("data-views-overlay").hidden = true; openDocById(row.id); });
      }
      if (c.key === "note" || c.key === "description") td.classList.add("wrap");
      tr.appendChild(td);
    });
    tbody.appendChild(tr);
  });
  table.appendChild(tbody);
  wrap.appendChild(table);
}

async function importDataViewToDoc() {
  if (!currentDocId) { toast("请先打开或新建一篇文档，再导入为表格块"); return; }
  const t = dataMetaTables && dataMetaTables[currentDataViewKey];
  if (!t) return;
  const columns = (t.columns || []).map((c, i) => ({
    id: `c${i + 1}`, name: c.label || c.key, type: c.type === "number" ? "number" : "text",
  }));
  const rows = (t.rows || []).map((row, ri) => {
    const cells = {};
    (t.columns || []).forEach((c, ci) => {
      const col = columns[ci];
      const txt = fmtMetaCell(c, row[c.key]);
      if (col.type === "number") {
        const n = parseFloat(txt);
        cells[col.id] = isNaN(n) ? "" : n;
      } else cells[col.id] = txt;
    });
    return { id: `r${ri + 1}`, cells };
  });
  try {
    const r = await api(`/api/docs/${encodeURIComponent(currentDocId)}/blocks`, {
      method: "POST", body: JSON.stringify({ type: "table" }),
    });
    const bid = r.block.id;
    await api(`/api/blocks/${encodeURIComponent(bid)}`, {
      method: "PATCH", body: JSON.stringify({ content: { table: { columns, rows } } }),
    });
    $("data-views-overlay").hidden = true;
    await selectDoc(currentDocId);
    toast(`已导入「${t.label || currentDataViewKey}」为表格块（${rows.length} 行）`);
    refreshState();
  } catch (e) { toast("导入失败：" + e.message); }
}

/* ---------------- wiring ---------------- */

window.addEventListener("DOMContentLoaded", () => {
  $("btn-push").addEventListener("click", triggerPush);
  $("btn-pull").addEventListener("click", openPullModal);
  $("btn-snapshot").addEventListener("click", triggerSnapshot);
  $("btn-search").addEventListener("click", openSearchModal);
  $("search-close").addEventListener("click", closeSearchModal);
  $("search-go").addEventListener("click", runSearch);
  $("search-q").addEventListener("input", scheduleSearch);
  $("search-q").addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") { ev.preventDefault(); clearTimeout(searchDebounceTimer); runSearch(); }
    if (ev.key === "Escape") { ev.preventDefault(); closeSearchModal(); }
  });
  $("search-mode").addEventListener("change", runSearch);
  $("search-scope").addEventListener("change", runSearch);
  $("search-type").addEventListener("change", runSearch);
  $("search-sort").addEventListener("change", runSearch);
  $("search-conflicts").addEventListener("change", runSearch);
  $("search-since").addEventListener("change", runSearch);
  $("search-until").addEventListener("change", runSearch);
  document.querySelectorAll("#search-overlay .quick-times button").forEach((b) => {
    b.addEventListener("click", () => {
      setSearchTimeRange(Number(b.dataset.days));
      runSearch();
    });
  });
  document.addEventListener("keydown", (ev) => {
    if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "k") {
      ev.preventDefault();
      if (state && state.logged_in) openSearchModal();
    } else if (ev.key === "Escape" && !$("search-overlay").hidden) {
      closeSearchModal();
    }
  });
  $("btn-conflicts").addEventListener("click", openConflictsModal);
  $("conflicts-close").addEventListener("click", () => { $("conflicts-overlay").hidden = true; });
  $("conflicts-refresh").addEventListener("click", loadConflicts);
  $("btn-settings").addEventListener("click", openSettingsModal);
  $("settings-cancel").addEventListener("click", closeSettingsModal);
  $("settings-save").addEventListener("click", saveSettings);
  document.getElementsByName("pull-mode").forEach((r) => {
    r.addEventListener("change", () => {
      const mode = (Array.from(document.getElementsByName("pull-mode")).find((x) => x.checked) || {}).value;
      $("pull-time-fields").hidden = mode !== "time";
      updatePullRebuildHint();
    });
  });
  document.querySelectorAll("#pull-time-fields .quick-times button").forEach((b) => {
    b.addEventListener("click", () => setPullRange(Number(b.dataset.hours)));
  });
  $("pull-submit").addEventListener("click", submitPull);
  $("pull-cancel").addEventListener("click", closePullModal);
  $("btn-account").addEventListener("click", () => openLogin(true));
  $("btn-logout").addEventListener("click", logout);
  $("btn-new-doc").addEventListener("click", newDoc);
  $("btn-new-notebook").addEventListener("click", createNotebook);
  $("view-month").addEventListener("click", () => {
    docListView = "month";
    renderDocList();
  });
  $("view-folder").addEventListener("click", () => {
    docListView = "folder";
    renderDocList();
  });
  $("move-doc-cancel").addEventListener("click", closeMoveDocModal);
  $("move-doc-ok").addEventListener("click", submitMoveDoc);
  $("move-doc-overlay").addEventListener("click", (ev) => {
    if (ev.target === $("move-doc-overlay")) closeMoveDocModal();
  });
  $("elements-notebook").addEventListener("change", () => {
    elementsNotebookId = $("elements-notebook").value || "default";
    renderDocList();
    refreshElementsView();
  });
  $("doc-sync-cancel").addEventListener("click", closeDocSyncModal);
  $("doc-sync-save").addEventListener("click", saveDocSyncPolicy);
  document.getElementsByName("doc-sync-mode").forEach((r) => {
    r.addEventListener("change", updateDocSyncInputs);
  });
  $("btn-rebuild").addEventListener("click", openRebuildModal);
  $("rebuild-cancel").addEventListener("click", closeRebuildModal);
  $("rebuild-submit").addEventListener("click", submitRebuild);
  $("rebuild-since").addEventListener("change", renderRebuildPreview);
  $("rebuild-until").addEventListener("change", renderRebuildPreview);
  document.querySelectorAll("#rebuild-overlay .quick-times button").forEach((b) => {
    b.addEventListener("click", () => {
      const now = new Date();
      if (b.dataset.days === "all") {
        setRebuildInputs(null, null);
      } else if (b.dataset.beforeDays) {
        const cutoff = new Date(now.getTime() - Number(b.dataset.beforeDays) * 24 * 3600 * 1000);
        setRebuildInputs(null, cutoff);
      } else {
        const hours = Number(b.dataset.hours) || 24;
        setRebuildInputs(new Date(now.getTime() - hours * 3600 * 1000), now);
      }
      renderRebuildPreview();
    });
  });
  $("btn-batch-delete").addEventListener("click", openBatchDelete);
  $("batch-cancel").addEventListener("click", closeBatchDelete);
  $("batch-submit").addEventListener("click", submitBatchDelete);
  $("batch-since").addEventListener("change", renderBatchPreview);
  $("batch-until").addEventListener("change", renderBatchPreview);
  document.getElementsByName("batch-mode").forEach((r) => {
    r.addEventListener("change", renderBatchPreview);
  });
  document.querySelectorAll("#batch-delete-overlay .quick-times button").forEach((b) => {
    b.addEventListener("click", () => {
      const now = new Date();
      if (b.dataset.days === "all") {
        setBatchInputs(null, null);
      } else if (b.dataset.beforeDays) {
        const cutoff = new Date(now.getTime() - Number(b.dataset.beforeDays) * 24 * 3600 * 1000);
        setBatchInputs(null, cutoff);
      } else {
        const hours = Number(b.dataset.hours) || 24;
        setBatchInputs(new Date(now.getTime() - hours * 3600 * 1000), now);
      }
      renderBatchPreview();
    });
  });
  $("btn-add-block").addEventListener("click", addBlockAtEnd);
  $("doc-title").addEventListener("input", scheduleTitleSave);
  $("doc-title").addEventListener("blur", () => { if (titleSaveTimer) saveTitle(); });

  // sidebar tabs
  $("tab-docs").addEventListener("click", () => switchSidebarTab("docs"));
  $("tab-outline").addEventListener("click", () => switchSidebarTab("outline"));
  $("tab-sync").addEventListener("click", () => switchSidebarTab("sync"));
  $("tab-elements").addEventListener("click", () => switchSidebarTab("elements"));
  $("btn-sync-refresh").addEventListener("click", refreshSyncOverview);
  $("btn-elements-refresh").addEventListener("click", refreshElementsView);
  $("btn-elements-generate").addEventListener("click", generateElementsGraph);
  $("btn-llm-test").addEventListener("click", testLlm);
  $("graph-close").addEventListener("click", closeGraphModal);
  $("graph-overlay").addEventListener("click", (ev) => {
    if (ev.target === $("graph-overlay")) closeGraphModal();
  });
  // table block import
  $("table-import-cancel").addEventListener("click", closeTableImport);
  $("table-import-ok").addEventListener("click", submitTableImport);
  $("table-import-overlay").addEventListener("click", (ev) => {
    if (ev.target === $("table-import-overlay")) closeTableImport();
  });
  $("table-import-file").addEventListener("change", async () => {
    const f = $("table-import-file").files[0];
    if (f) {
      try { $("table-import-text").value = await f.text(); } catch (e) { /* ignore */ }
    }
  });
  // projects
  $("btn-projects").addEventListener("click", openProjectsModal);
  $("projects-close").addEventListener("click", closeProjectsModal);
  $("projects-overlay").addEventListener("click", (ev) => {
    if (ev.target === $("projects-overlay")) closeProjectsModal();
  });
  $("pm-new-project").addEventListener("click", createPmProject);
  $("pm-proj-save").addEventListener("click", savePmProject);
  $("pm-proj-delete").addEventListener("click", async () => {
    if (!pmCurrentId || !pmDetail) return;
    if (!confirm(`删除项目「${pmDetail.project.name}」？其里程碑、打卡记录和日志会一并删除（不会删除关联文档）。`)) return;
    try {
      await api(`/api/pm/projects/${encodeURIComponent(pmCurrentId)}`, { method: "DELETE" });
      pmCurrentId = null; pmDetail = null;
      await openProjectsModal();
      refreshState();
    } catch (e) { toast("删除项目失败：" + e.message); }
  });
  $("pm-new-milestone").addEventListener("click", createPmMilestone);
  $("pm-refresh").addEventListener("click", async () => {
    if (!pmCurrentId) return;
    await openPmProject(pmCurrentId);
  });
  $("pm-checkin-btn").addEventListener("click", openPmCheckinModal);
  $("pm-checkin-cancel").addEventListener("click", closePmCheckinModal);
  $("pm-checkin-submit").addEventListener("click", submitPmCheckin);
  $("pm-checkin-overlay").addEventListener("click", (ev) => {
    if (ev.target === $("pm-checkin-overlay")) closePmCheckinModal();
  });
  $("pm-docs-cancel").addEventListener("click", closePmDocsModal);
  $("pm-docs-submit").addEventListener("click", submitPmDocs);
  $("pm-docs-overlay").addEventListener("click", (ev) => {
    if (ev.target === $("pm-docs-overlay")) closePmDocsModal();
  });
  // metadata data views
  $("btn-data-views").addEventListener("click", openDataViewsModal);
  $("data-view-close").addEventListener("click", () => { $("data-views-overlay").hidden = true; });
  $("data-view-select").addEventListener("change", () => {
    currentDataViewKey = $("data-view-select").value;
    renderDataViewTable();
  });
  $("data-view-to-doc").addEventListener("click", importDataViewToDoc);
  $("sql-run").addEventListener("click", runSqlConsole);
  $("sql-schema-btn").addEventListener("click", showSqlSchema);
  $("sql-input").addEventListener("keydown", (ev) => {
    if ((ev.ctrlKey || ev.metaKey) && ev.key === "Enter") { ev.preventDefault(); runSqlConsole(); }
  });
  $("data-views-overlay").addEventListener("click", (ev) => {
    if (ev.target === $("data-views-overlay")) $("data-views-overlay").hidden = true;
  });

  // editor toolbar: keep selection when clicking buttons
  document.querySelectorAll("#editor-toolbar button").forEach((btn) => {
    btn.addEventListener("mousedown", (ev) => ev.preventDefault());
  });
  $("tb-block-type").addEventListener("change", () => setActiveBlockType($("tb-block-type").value));
  $("tb-bold").addEventListener("click", () => execFormat("bold"));
  $("tb-italic").addEventListener("click", () => execFormat("italic"));
  $("tb-underline").addEventListener("click", () => execFormat("underline"));
  $("tb-strike").addEventListener("click", () => execFormat("strikeThrough"));
  $("tb-code").addEventListener("click", applyInlineCode);
  $("tb-clear-format").addEventListener("click", () => execFormat("removeFormat"));
  $("tb-text-color").addEventListener("change", () => execFormat("foreColor", $("tb-text-color").value));
  $("tb-bg-color").addEventListener("change", () => setActiveBlockBg($("tb-bg-color").value));
  $("tb-bg-clear").addEventListener("click", () => setActiveBlockBg(""));
  $("tb-insert-file").addEventListener("click", () => {
    if (!activeBlockId) { toast("请先点击要插入内容的块"); return; }
    uploadTargetBlockId = activeBlockId;
    $("tb-file-input").value = "";
    $("tb-file-input").click();
  });
  $("tb-insert-image").addEventListener("click", () => {
    if (!activeBlockId) { toast("请先点击要插入内容的块"); return; }
    uploadTargetBlockId = activeBlockId;
    $("tb-image-input").value = "";
    $("tb-image-input").click();
  });
  $("tb-insert-table").addEventListener("click", insertTableBlock);
  $("tb-file-input").addEventListener("change", async () => {
    const f = $("tb-file-input").files[0];
    if (f) await uploadAndInsertAsset(f, "file", uploadTargetBlockId);
    $("tb-file-input").value = "";
    uploadTargetBlockId = null;
  });
  $("tb-image-input").addEventListener("change", async () => {
    const f = $("tb-image-input").files[0];
    if (f) await uploadAndInsertAsset(f, "image", uploadTargetBlockId);
    $("tb-image-input").value = "";
    uploadTargetBlockId = null;
  });

  // asset clicks in blocks (links / lazy images)
  $("blocks").addEventListener("click", async (ev) => {
    const a = ev.target.closest("a[data-asset]");
    if (a) {
      ev.preventDefault();
      await openAssetFile(a.dataset.asset, a.dataset.name || "file", a.dataset.mime || "");
      return;
    }
    const img = ev.target.closest("img[data-asset]");
    if (img) {
      const name = img.dataset.name || "image";
      const level = assetLevelFor(name);
      if (level === "off" && !img.getAttribute("src")) {
        toast("该文件类型设置为不同步（off）");
        return;
      }
      if (img.classList.contains("asset-pending") || !img.getAttribute("src")) {
        ev.preventDefault();
        img.classList.remove("asset-pending");
        img.removeAttribute("style");
        img.onerror = () => markAssetPending(img, name, "图片加载失败（可能尚未推送/拉取）");
        img.src = assetRawUrl(img.dataset.asset, name, img.dataset.mime || "image/*");
        img.dataset.hydrated = "1";
      }
    }
  });

  // settings asset rules
  $("asset-rule-add").addEventListener("click", () => addAssetRuleRow({ suffixes: "", level: "on_demand" }));

  $("login-submit").addEventListener("click", submitLogin);
  $("login-cancel").addEventListener("click", () => {
    setupManualLogin = false;
    hideLogin();
    if (state && state.setup_required && !state.logged_in) openSetup();
    refreshState();
  });
  $("login-overlay").addEventListener("keydown", (ev) => {
    if (ev.key === "Enter" && ev.target.tagName === "INPUT") submitLogin();
  });

  // first-run setup wizard
  $("setup-start").addEventListener("click", startSetup);
  $("setup-join-submit").addEventListener("click", () => submitSetupWorkspace("join"));
  $("setup-create-submit").addEventListener("click", () => submitSetupWorkspace("create"));
  $("setup-switch-create").addEventListener("click", () => {
    setupWsCreateMode = true;
    applySetupWorkspaceMode();
  });
  $("setup-switch-join").addEventListener("click", () => {
    setupWsCreateMode = false;
    applySetupWorkspaceMode();
  });
  $("setup-join-passphrase").addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") submitSetupWorkspace("join");
  });
  $("setup-create-passphrase2").addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") submitSetupWorkspace("create");
  });
  $("setup-manual-login").addEventListener("click", setupUseManualLogin);
  $("setup-callback-submit").addEventListener("click", submitSetupBaiduCallback);
  $("setup-scope-submit").addEventListener("click", submitSetupScope);
  document.querySelectorAll('input[name="setup-strategy"]').forEach((el) => {
    el.addEventListener("change", onSetupStrategyChange);
  });

  $("baidu-submit").addEventListener("click", submitBaidu);
  $("baidu-auto-start").addEventListener("click", startBaiduAuth);
  $("baidu-logout").addEventListener("click", logoutBaidu);
  $("baidu-cancel").addEventListener("click", () => { $("baidu-overlay").hidden = true; });
  $("pill-baidu").addEventListener("click", openBaiduModal);

  refreshState();
  scheduleStatePoll();
});

async function scheduleStatePoll() {
  await refreshState();
  if (sidebarTab === "sync" && state && state.logged_in) {
    await refreshSyncOverview();
  }
  // Poll faster while a pull/restore is running so the progress panel stays live.
  const fast = !!(state && (state.sync === "syncing" ||
    (state.progress && state.progress.active)));
  setTimeout(scheduleStatePoll, fast ? 500 : 2000);
}
