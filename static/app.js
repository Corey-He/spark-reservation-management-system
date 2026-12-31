const state = {
  user: null,
  overview: null,
  publicInfo: null,
  activeTab: "calendar",
  adminSubtab: "online",
  onlineFilter: "online",
  monitorMinutes: 5,
  monitorPaused: false,
  monitorTimer: null,
  lastMetrics: null,
  chartData: {},
  historyHours: 24,
  historyCustomRange: null,
  historyZoomStack: [],
  lastHistoryData: null,
  historyChartData: {},
  _historyInFlight: false,
  usageDays: 7,
  usageRecordFilter: "all",
  lastUsageData: null,
  _usageInFlight: false,
  manualMeta: null,
  calendarItems: [],
  upcomingReservations: [],
  mineItems: [],
  mineFilter: "all",
  adminUsers: [],
  systemGroups: [],
  groupPolicy: { user_default_groups: ["sparkusers"], admin_extra_groups: ["sudo"] },
  pendingBooking: null,
  pendingConfirmInfo: null,
  unbookedMaxMinutes: 360,
  limitHoursNormal: 48,
  maxAdvanceDays: 14,
  clockOffsetSec: 0,
  bookingFormDirty: false,
  openDetailDate: null,
  dragState: null,
  dtPicker: null,
  _metricsInFlight: false,
  _onlineInFlight: false,
};

const STATUS_LABEL = {
  pending_approval: "待审批",
  approved: "已预约",
  active: "进行中",
  completed: "已完成",
  cancelled: "已取消",
  cancelled_idle: "空闲取消",
  rejected: "已驳回",
};

const SLURM_STATE_LABEL = {
  RUNNING: "运行中",
  PENDING: "排队中",
  COMPLETING: "收尾中",
  CONFIGURING: "准备中",
  CANCELLED: "已取消",
  FAILED: "失败",
  COMPLETED: "已完成",
  TIMEOUT: "已超时",
  PREEMPTED: "已抢占",
  SUSPENDED: "已暂停",
};

const EVENT_TYPE_LABEL = {
  booking_created: "新预约登记",
  booking_started: "预约已生效",
  booking_cancelled: "预约已取消",
  over48h_pending: "超上限待审批",
  over48h_approved: "超上限已批准",
  over48h_rejected: "超上限已驳回",
  pre_start_remind: "即将开始提醒",
  pre_end_remind: "即将到期提醒",
  gpu_idle_warn: "GPU 空闲提醒",
  gpu_idle_cancelled: "空闲自动释放",
  hard_reclaim: "已释放资源",
  unbooked_login_warn: "未预约超时提醒",
  unbooked_evicted: "未预约超时退出",
  admin_jupyter_idle_stopped: "空闲 JupyterLab 回收",
  user_jupyter_idle_stopped: "空闲 JupyterLab 回收",
  dingtalk_test: "接口测试",
};

const AUDIT_ACTION_LABEL = {
  web_login: "网页登录",
  reservation_create: "提交预约",
  reservation_cancel: "取消预约",
  reservation_approve: "批准预约",
  reservation_reject: "驳回预约",
  user_create: "新建账号",
  user_role_change: "变更角色",
  user_password_reset: "重置密码",
  user_self_password_change: "自助修改密码",
  user_disk_quota_update: "调整磁盘上限",
  user_display_name_update: "修改显示昵称",
  user_groups_update: "调整系统用户组",
  user_groups_sync: "同步默认用户组",
  user_lock_toggle: "禁用/启用账号",
  user_shell_disabled: "登录 Shell 已禁用",
  booking_activated: "预约自动生效",
  booking_continued: "连续预约无缝续接",
  booking_expired: "预约到期结束",
  auto_reject_expired: "过期自动驳回",
  cancelled_gpu_idle: "GPU 空闲取消",
  cancelled_user_disabled: "禁用自动取消",
  hard_reclaim: "到期资源回收",
  slurm_job_extended: "自动延长 Slurm 时长",
  admin_jupyter_idle_stopped: "空闲 JupyterLab 自动回收",
  user_jupyter_idle_stopped: "空闲 JupyterLab 自动回收",
  unbooked_6h_evict: "未预约超时退出",
  manual_upload: "上传使用文档",
  manual_update: "更新使用文档",
  manual_delete: "删除使用文档",
};

const NOTIF_RESP_LABEL = {
  reserved_disabled: "未启用（仅记录）",
};

function $(id) { return document.getElementById(id); }

function esc(str) {
  return String(str ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

function fmtUserDisplay(username, displayName) {
  const disp = String(displayName || "").trim();
  return disp || String(username || "");
}

function fmtUserDisplayWithAccount(username, displayName) {
  const u = String(username || "");
  const disp = String(displayName || "").trim();
  return (disp && disp !== u) ? `${disp} (${u})` : u;
}

function updateWhoamiBadge() {
  const badge = $("whoami-badge");
  if (!badge || !state.user) return;
  const isAdmin = state.user.role === "admin";
  const disp = fmtUserDisplay(state.user.username, state.user.display_name);
  badge.textContent = `${disp}（${isAdmin ? "管理员" : "普通用户"}）`;
  badge.title = disp !== state.user.username ? `系统账号：${state.user.username}` : "";
}

function syncDateTimeDisplays() {
  const pairs = [
    ["book-start", "book-start-display"],
    ["book-end", "book-end-display"],
  ];
  for (const [inputId, dispId] of pairs) {
    const val = $(inputId)?.value || "";
    const out = $(dispId);
    if (!out) continue;
    const m = val.match(/^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2})/);
    out.textContent = m ? `${m[1]} ${m[2]}` : "--";
  }
}

function formatApiError(data, fallback = "操作失败") {
  if (!data) return fallback;
  const d = data.detail;
  if (typeof d === "string" && d.trim()) return d;
  if (Array.isArray(d) && d.length) {
    return d.map((item) => {
      if (typeof item === "string") return item;
      const loc = Array.isArray(item?.loc) ? item.loc.slice(1).join(".") : "";
      const msg = item?.msg || JSON.stringify(item);
      return loc ? `${loc}: ${msg}` : msg;
    }).join("；");
  }
  return fallback;
}

function fmtBytesToGiB(raw) {
  if (raw === undefined || raw === null || raw === "" || raw === "infinity" || raw === "[not set]") return "-";
  const n = Number(raw);
  if (!Number.isFinite(n) || n < 0) return "-";
  return `${(n / (1024 ** 3)).toFixed(1)} GB`;
}

function fmtCpuQuotaPct(raw) {
  const s = String(raw || "").trim();
  if (!s) return "-";
  if (s.endsWith("%")) {
    const val = Number(s.slice(0, -1));
    if (Number.isFinite(val)) {
      const cores = val / 100;
      return `${Number.isInteger(cores) ? cores : cores.toFixed(1)} 核 CPU`;
    }
  }
  return s;
}

function fmtMemConfig(raw) {
  const s = String(raw || "").trim().toUpperCase();
  if (!s) return "-";
  for (const [suf, unit] of [["G", "GB"], ["M", "MB"], ["T", "TB"], ["K", "KB"]]) {
    if (s.endsWith(suf)) return `${s.slice(0, -1).trim()} ${unit}`;
  }
  return s;
}

function fmtQuotaDesc(qCfg, fallbackCpu = "-", fallbackMem = "-") {
  const q = qCfg || {};
  const cpu = q.cpu_quota ? fmtCpuQuotaPct(q.cpu_quota) : fallbackCpu;
  const mem = q.memory_max ? `${fmtMemConfig(q.memory_max)} 内存` : fallbackMem;
  return `${cpu} / ${mem}`;
}

function fmtCpuQuotaSystemd(raw) {
  const s = String(raw || "").trim();
  if (!s) return "-";
  if (s === "infinity" || s === "[not set]") return "不限 CPU";
  const m = s.match(/^(\d+(?:\.\d+)?)(ms|us|s|min)$/);
  if (!m) return s;
  const num = Number(m[1]);
  const unit = m[2];
  let sec = num;
  if (unit === "ms") sec = num / 1000;
  else if (unit === "us") sec = num / 1000000;
  else if (unit === "min") sec = num * 60;
  const rounded = Math.round(sec * 10) / 10;
  return `${Number.isInteger(rounded) ? rounded : rounded} 核 CPU`;
}

function fmtHumanMinutes(totalMin) {
  const m = Math.max(0, Math.round(Number(totalMin) || 0));
  if (m < 60) return `${m} 分钟`;
  const h = Math.floor(m / 60);
  const rem = m % 60;
  return rem === 0 ? `${h} 小时` : `${h} 小时 ${rem} 分钟`;
}

function fmtHumanHours(hours) {
  const h = Number(hours) || 0;
  return Number.isInteger(h) ? String(h) : h.toFixed(1).replace(/\.0$/, "");
}

function fmtDateTime(ts) {
  if (!ts) return "--";
  const d = new Date(ts * 1000);
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

function fmtShortTime(ts) {
  const d = new Date(ts * 1000);
  const p = (n) => String(n).padStart(2, "0");
  return `${p(d.getHours())}:${p(d.getMinutes())}`;
}

function fmtTimeSec(ts) {
  const d = new Date(ts * 1000);
  const p = (n) => String(n).padStart(2, "0");
  return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

function fmtShortDateTime(ts) {
  const d = new Date(ts * 1000);
  const now = new Date(getServerNowSec() * 1000);
  const p = (n) => String(n).padStart(2, "0");
  if (d.getFullYear() === now.getFullYear() && d.getMonth() === now.getMonth() && d.getDate() === now.getDate()) {
    return `${p(d.getHours())}:${p(d.getMinutes())}`;
  }
  return `${d.getMonth() + 1}/${d.getDate()} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

function parseLocalInputValue(val) {
  const m = String(val || "").match(/^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/);
  if (!m) return null;
  const d = new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]), Number(m[4]), Number(m[5]), 0, 0);
  return isNaN(d.getTime()) ? null : d;
}

function localMidnight(d) { return new Date(d.getFullYear(), d.getMonth(), d.getDate(), 0, 0, 0, 0); }
function addDays(d, n) { return new Date(d.getFullYear(), d.getMonth(), d.getDate() + n, 0, 0, 0, 0); }
function isSameDay(a, b) {
  return a.getFullYear() === b.getFullYear() && a.getMonth() === b.getMonth() && a.getDate() === b.getDate();
}
function toDateInputValue(d) {
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
}
function toLocalInputValue(d) {
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}`;
}
function roundUpMinutes(d, stepMin = 5) {
  const out = new Date(d.getTime());
  out.setSeconds(0, 0);
  const rem = out.getMinutes() % stepMin;
  if (rem !== 0) out.setMinutes(out.getMinutes() + (stepMin - rem));
  return out;
}
function getServerNowSec() {
  return Math.floor(Date.now() / 1000) + (state.clockOffsetSec || 0);
}
function getServerMinuteFloorSec() {
  const now = getServerNowSec();
  return now - (now % 60);
}
function getMinAllowedStartSec() {
  return getServerNowSec() - 120;
}
function getDefaultBookStartSec() {
  return getServerMinuteFloorSec() + 300;
}
function getMaxAllowedTs() {
  return getServerNowSec() + (Number(state.maxAdvanceDays) || 14) * 86400;
}
function clearBookMsg() {
  const msgEl = $("book-msg");
  if (msgEl) {
    msgEl.classList.add("hidden");
    msgEl.classList.remove("ok", "err");
    msgEl.textContent = "";
  }
}
function syncBookingInputBounds() {
  const startEl = $("book-start");
  const endEl = $("book-end");
  if (!startEl || !endEl) return;
  const graceFloor = getMinAllowedStartSec() - (getMinAllowedStartSec() % 60);
  const startMinVal = toLocalInputValue(new Date(graceFloor * 1000));
  const endMinVal = toLocalInputValue(new Date(getServerMinuteFloorSec() * 1000));
  const maxVal = toLocalInputValue(new Date(getMaxAllowedTs() * 1000));
  startEl.min = startMinVal;
  startEl.max = maxVal;
  endEl.min = endMinVal;
  endEl.max = maxVal;
}

function toast(msg, ms = 2600) {
  const el = $("toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(toast._t);
  toast._t = setTimeout(() => el.classList.add("hidden"), ms);
}

async function api(url, opts = {}) {
  try {
    const isFormData = typeof FormData !== "undefined" && opts.body instanceof FormData;
    const headers = {
      "X-Requested-With": "XMLHttpRequest",
      ...(opts.headers || {}),
    };
    if (!isFormData && !Object.keys(headers).some((k) => k.toLowerCase() === "content-type")) {
      headers["Content-Type"] = "application/json";
    }
    const res = await fetch(url, {
      credentials: "same-origin",
      ...opts,
      headers,
    });
    let data = {};
    try { data = await res.json(); } catch (_) {}
    return { ok: res.ok, status: res.status, data };
  } catch (_) {
    return {
      ok: false,
      status: 0,
      networkError: true,
      data: { detail: "网络连接失败，请检查 SSH 隧道或服务器状态" },
    };
  }
}

function applyPublicInfo(info) {
  if (!info) return;
  state.publicInfo = info;
  const pol = info.policy || {};
  const q = info.quotas || {};
  const bookedDesc = fmtQuotaDesc(q.booked, "16 核 CPU", "100 GB 内存");
  const unbookedDesc = fmtQuotaDesc(q.user_unbooked, "1 核 CPU", "1 GB 内存");
  const defaultDisk = Number(q.default_disk_quota_gb) || 300;
  const maxLoginH = fmtHumanHours((Number(pol.unbooked_login_max_minutes) || 360) / 60);
  const idleWarnH = fmtHumanHours((Number(pol.gpu_idle_warn_minutes) || 300) / 60);
  const idleCancelH = fmtHumanHours((Number(pol.gpu_idle_cancel_minutes) || 360) / 60);
  const maxAdvDays = Math.max(1, Number(pol.max_advance_days) || 14);
  const gapMin = Math.max(0, Number(pol.contiguous_gap_minutes ?? 5));
  state.maxAdvanceDays = maxAdvDays;
  syncBookingInputBounds();

  const windowPill = $("booking-window-pill");
  if (windowPill) windowPill.textContent = `未来 ${maxAdvDays} 天内可约`;

  const tipsEl = $("login-tips");
  if (tipsEl) {
    tipsEl.innerHTML = `
      <div>• 预约生效期间：<strong>独占 GPU，解锁 ${esc(bookedDesc)}</strong></div>
      <div>• 未预约登录期间：<strong>${esc(unbookedDesc)}</strong>（无 GPU，单次 ≤ ${esc(maxLoginH)} 小时）</div>
      <div>• 个人磁盘空间：<strong>默认 ${esc(defaultDisk)} GB</strong>（<code>/home/用户名</code> 独立隔离）</div>
    `;
  }

  const rulesMini = $("rules-mini");
  if (rulesMini) {
    rulesMini.innerHTML = `
      <div>• 最多可预约未来 <strong>${esc(maxAdvDays)} 天内</strong>，不可选过去时间。</div>
      <div>• 生效后独占 GPU，同人连续预约（间隔 ≤ ${esc(gapMin)} 分钟）不中断任务。</div>
      <div>• GPU 空闲 <strong>${esc(idleWarnH)} 小时</strong>提醒，满 <strong>${esc(idleCancelH)} 小时</strong>自动释放。</div>
      <div>• 未预约普通用户无 GPU，单次在线 ≤ <strong>${esc(maxLoginH)} 小时</strong>。</div>
    `;
  }

  const createDesc = $("create-user-desc");
  if (createDesc) {
    createDesc.textContent = `自动创建独立个人目录，默认未预约限制 ${unbookedDesc}（无 GPU），个人磁盘空间 ${defaultDisk} GB。`;
  }
}

async function loadPublicInfo() {
  const r = await api("/api/public-info");
  if (r.ok) applyPublicInfo(r.data);
}

function stopMonitorLoop() {
  if (state.monitorTimer) {
    clearInterval(state.monitorTimer);
    state.monitorTimer = null;
  }
}

function shouldPollLive() {
  if (!state.user || state.monitorPaused || document.visibilityState !== "visible") return false;
  if (state.activeTab === "calendar") return true;
  if (state.activeTab === "admin" && state.adminSubtab === "online") return true;
  return false;
}

function syncMonitorLoop() {
  stopMonitorLoop();
  if (!shouldPollLive()) return;
  state.monitorTimer = setInterval(() => {
    if (!shouldPollLive()) return;
    if (state.activeTab === "calendar") loadMetrics();
    if (state.activeTab === "admin" && state.adminSubtab === "online") loadOnlineUsers();
  }, 3000);
}

function showLogin() {
  stopMonitorLoop();
  closeAllModals();
  const pwEl = $("login-pass");
  if (pwEl) pwEl.value = "";
  document.body.removeAttribute("data-active-tab");
  state.user = null;
  state.overview = null;
  state.pendingBooking = null;
  state.pendingConfirmInfo = null;
  $("login-view").classList.remove("hidden");
  $("app-view").classList.add("hidden");
  loadPublicInfo();
}

function showApp() {
  $("login-view").classList.add("hidden");
  $("app-view").classList.remove("hidden");
  document.body.dataset.activeTab = state.activeTab || "calendar";
  const isAdmin = state.user.role === "admin";
  updateWhoamiBadge();
  $("tab-btn-admin").classList.toggle("hidden", !isAdmin);
  setDefaultBookTimes();
  refreshAll();
  loadManualMeta();
  syncMonitorLoop();
  if (state.user && state.user.must_change_password) {
    openSelfPasswordModal("管理员设置了首次登录修改初始密码，修改后网页、SSH 与 JupyterHub 将同步生效。");
  }
}

function setDefaultBookTimes(keepMsg = false) {
  syncBookingInputBounds();
  const maxTs = getMaxAllowedTs();
  const startSec = Math.min(getDefaultBookStartSec(), maxTs - 900);
  const endSec = Math.min(startSec + 2 * 3600, maxTs);
  $("book-start").value = toLocalInputValue(new Date(startSec * 1000));
  $("book-end").value = toLocalInputValue(new Date(endSec * 1000));
  syncDateTimeDisplays();
  state.bookingFormDirty = false;
  if (!keepMsg) clearBookMsg();
  highlightDurationChip(2);
  updateDurationPreview();
}

function highlightDurationChip(hours) {
  document.querySelectorAll("#dur-quick-btns button").forEach((btn) => {
    btn.classList.toggle("active-chip", Number(btn.dataset.dur) === Number(hours));
  });
}

function syncDurationChipFromInputs() {
  const sd = parseLocalInputValue($("book-start").value);
  const ed = parseLocalInputValue($("book-end").value);
  if (!sd || !ed || ed.getTime() <= sd.getTime()) {
    highlightDurationChip(-1);
    return;
  }
  const h = (ed.getTime() - sd.getTime()) / 3600000;
  let matched = -1;
  document.querySelectorAll("#dur-quick-btns button").forEach((btn) => {
    if (Math.abs(Number(btn.dataset.dur) - h) < 0.01) matched = Number(btn.dataset.dur);
  });
  highlightDurationChip(matched);
}

function findLocalConflicts(startSec, endSec) {
  const pool = new Map();
  for (const it of state.upcomingReservations) pool.set(it.id, it);
  for (const it of state.calendarItems) pool.set(it.id, it);
  const nowSec = getServerNowSec();
  const hits = [];
  for (const it of pool.values()) {
    if (!["active", "approved"].includes(it.status)) continue;
    if (it.end_ts <= nowSec) continue;
    if (it.start_ts < endSec && it.end_ts > startSec) hits.push(it);
  }
  hits.sort((a, b) => a.start_ts - b.start_ts);
  return hits;
}

function findLocalConflict(startSec, endSec) {
  return findLocalConflicts(startSec, endSec)[0] || null;
}

function formatConflictMessage(conflicts) {
  const c = conflicts[0];
  const who = fmtUserDisplay(c.username, c.display_name);
  if (conflicts.length === 1) {
    return `与 ${who}（${fmtShortDateTime(c.start_ts)} – ${fmtShortDateTime(c.end_ts)}）的预约冲突，请拖动或调整时间。`;
  }
  return `与 ${who} 等 ${conflicts.length} 段预约冲突（如 ${fmtShortDateTime(c.start_ts)} – ${fmtShortDateTime(c.end_ts)}），请调整时间。`;
}

function updateDurationPreview() {
  syncBookingInputBounds();
  syncDurationChipFromInputs();
  const box = $("book-duration-preview");
  const submitBtn = $("btn-book-submit");
  box.classList.remove("hidden", "preview-ok", "preview-info", "preview-warn", "preview-err");

  const sd = parseLocalInputValue($("book-start").value);
  const ed = parseLocalInputValue($("book-end").value);
  if (!sd || !ed) {
    box.classList.add("hidden");
    if (submitBtn) submitBtn.disabled = true;
    return { valid: false, level: "err", conflicts: [] };
  }
  const sMs = sd.getTime();
  const eMs = ed.getTime();
  const nowSec = getServerNowSec();
  const minStartSec = getMinAllowedStartSec();
  const maxTs = getMaxAllowedTs();
  const startSec = Math.floor(sMs / 1000);
  const endSec = Math.floor(eMs / 1000);
  if (startSec < minStartSec) {
    box.classList.add("preview-err");
    box.textContent = "不允许预约当前系统时间之前的时间段。";
    if (submitBtn) submitBtn.disabled = true;
    return { valid: false, level: "err", conflicts: [] };
  }
  if (eMs <= sMs) {
    box.classList.add("preview-err");
    box.textContent = "结束时间必须晚于开始时间。";
    if (submitBtn) submitBtn.disabled = true;
    return { valid: false, level: "err", conflicts: [] };
  }
  if (startSec > maxTs || endSec > maxTs) {
    box.classList.add("preview-err");
    box.textContent = `最多只可以预约未来 ${state.maxAdvanceDays} 天内的时段（最晚至 ${fmtDateTime(maxTs)}）。`;
    if (submitBtn) submitBtn.disabled = true;
    return { valid: false, level: "err", conflicts: [] };
  }
  if (endSec <= nowSec + 60) {
    box.classList.add("preview-err");
    box.textContent = "结束时间须至少晚于当前时间 1 分钟。";
    if (submitBtn) submitBtn.disabled = true;
    return { valid: false, level: "err", conflicts: [] };
  }
  const effStart = Math.max(startSec, nowSec);
  const durMin = Math.round((endSec - effStart) / 60);
  const durH = Number(((endSec - effStart) / 3600).toFixed(2));
  const minBookMin = Number(state.overview?.policy?.min_booking_minutes) || 15;

  if (endSec - startSec < minBookMin * 60) {
    box.classList.add("preview-err");
    box.textContent = `单次预约至少 ${minBookMin} 分钟。`;
    if (submitBtn) submitBtn.disabled = true;
    return { valid: false, level: "err", conflicts: [] };
  }
  const conflicts = findLocalConflicts(effStart, endSec);
  if (conflicts.length) {
    box.classList.add("preview-err");
    box.textContent = formatConflictMessage(conflicts);
    if (submitBtn) submitBtn.disabled = true;
    return { valid: false, level: "conflict", conflicts };
  }
  if (submitBtn) submitBtn.disabled = false;
  const me = state.overview?.me;
  const limitH = Number(state.limitHoursNormal) || 48;
  if (me && me.role !== "admin") {
    const totalH = Number(((Number(me.booked_hours) || 0) + durH).toFixed(2));
    if (totalH > limitH) {
      box.classList.add("preview-warn");
      box.textContent = `本次 ${fmtHumanMinutes(durMin)}，累计 ${totalH}h（超 ${limitH}h 需管理员审批）。`;
      return { valid: true, level: "warn", conflicts: [] };
    }
  }
  if (startSec <= nowSec + 300) {
    box.classList.add("preview-ok");
    box.textContent = `本次 ${fmtHumanMinutes(durMin)} · 提交后立即生效。`;
  } else {
    box.classList.add("preview-info");
    box.textContent = `本次 ${fmtHumanMinutes(durMin)} · 时段可用。`;
  }
  return { valid: true, level: "ok", conflicts: [] };
}

async function refreshAll() {
  const tasks = [loadOverview(), loadCalendar(), loadUpcomingForChecks(), loadMine()];
  if (state.activeTab === "calendar") tasks.push(loadMetrics());
  await Promise.all(tasks);
  if (state.user && state.user.role === "admin") {
    await loadAdmin();
  }
}

async function loadUpcomingForChecks() {
  const nowSec = getServerNowSec();
  const r = await api(`/api/reservations?start_ts=${nowSec - 86400}&end_ts=${nowSec + 60 * 86400}`);
  if (r.status === 401) return showLogin();
  if (!r.ok) return;
  state.upcomingReservations = r.data.items || [];
  updateDurationPreview();
  if (state.openDetailDate && !$("modal-day-detail").classList.contains("hidden") && !state.dragState) {
    renderTimelineSelection();
  }
  if (state.user && state.user.role === "admin") renderAdminUpcoming();
}

async function loadOverview() {
  const r = await api("/api/overview");
  if (r.status === 401) return showLogin();
  if (!r.ok) return;
  state.overview = r.data;
  const { active_reservation: act, gpu, me, system, pending_approval_count, policy, quotas } = r.data;
  state.clockOffsetSec = Number(r.data.server_time || 0) - Math.floor(Date.now() / 1000);
  state.unbookedMaxMinutes = Number(policy.unbooked_login_max_minutes) || 360;
  state.limitHoursNormal = Number(policy.max_booking_hours_normal) || 48;
  state.maxAdvanceDays = Math.max(1, Number(policy.max_advance_days) || 14);
  applyPublicInfo({ policy, quotas });
  if (state.user && me) {
    state.user.display_name = me.display_name;
    updateWhoamiBadge();
  }

  const bookedDesc = fmtQuotaDesc(quotas?.booked, "16 核 CPU", "100 GB 内存");
  const adminDesc = fmtQuotaDesc(quotas?.admin_unbooked, "2 核 CPU", "4 GB 内存");
  const unbookedDesc = fmtQuotaDesc(quotas?.user_unbooked, "1 核 CPU", "1 GB 内存");

  const hwTag = $("hardware-tag");
  if (hwTag && gpu && system) {
    const hwText = `${gpu.name || "GPU"} · ${system.cpu_count || "-"} 核 · ${system.mem_total_gb || "-"} GB`;
    hwTag.innerHTML = `<span class="hw-live-dot"></span>${esc(hwText)}`;
  }

  // KPI 1: 当前预约人员
  const afterBtn = $("btn-start-after-active");
  if (act) {
    const actDisp = fmtUserDisplay(act.username, act.display_name);
    const chainEnd = Number(act.chain_end_ts || act.end_ts || 0);
    $("stat-owner").textContent = actDisp;
    $("stat-owner").title = actDisp !== act.username ? `系统账号：${act.username}` : "";
    const remMin = Math.max(0, Math.round((chainEnd - r.data.server_time) / 60));
    if (act.is_bridged) {
      $("stat-owner-sub").textContent = `连续续接中 · 至 ${fmtShortDateTime(chainEnd)} · 剩 ${fmtHumanMinutes(remMin)}`;
    } else if (chainEnd > Number(act.end_ts || 0)) {
      $("stat-owner-sub").textContent = `连续至 ${fmtShortDateTime(chainEnd)} · 剩 ${fmtHumanMinutes(remMin)}`;
    } else {
      $("stat-owner-sub").textContent = `至 ${fmtShortDateTime(act.end_ts)} · 剩 ${fmtHumanMinutes(remMin)}`;
    }
    if (afterBtn) {
      afterBtn.classList.remove("hidden");
      afterBtn.textContent = `接档 ${fmtShortDateTime(chainEnd)}`;
      afterBtn.dataset.endTs = String(chainEnd);
    }
  } else {
    $("stat-owner").textContent = "当前空闲";
    $("stat-owner").title = "";
    $("stat-owner-sub").textContent = "可立即预约使用 GPU";
    if (afterBtn) afterBtn.classList.add("hidden");
  }

  // KPI 2: GPU 实时状态
  const appsCount = Array.isArray(gpu.compute_apps) ? gpu.compute_apps.length : 0;
  const gpuBar = $("stat-gpu-bar");
  if (gpu.available === false) {
    $("stat-gpu").textContent = "异常";
    $("stat-gpu-sub").textContent = "暂无法读取状态";
    if (gpuBar) {
      gpuBar.style.width = "0%";
      gpuBar.classList.remove("warn", "danger");
    }
  } else {
    const util = Math.max(0, Math.min(100, Number(gpu.util_percent ?? 0) || 0));
    $("stat-gpu").textContent = `${util}%`;
    if (gpuBar) {
      gpuBar.style.width = `${util}%`;
      gpuBar.classList.remove("warn", "danger");
      if (util >= 92) gpuBar.classList.add("danger");
      else if (util >= 75) gpuBar.classList.add("warn");
    }
    const parts = [];
    if (gpu.temp_c !== null && gpu.temp_c !== undefined) parts.push(`${gpu.temp_c}°C`);
    if (gpu.power_w !== null && gpu.power_w !== undefined) parts.push(`${gpu.power_w} W`);
    if (act) {
      const idleMin = Math.round((act.idle_seconds || 0) / 60);
      parts.push(`空闲 ${fmtHumanMinutes(idleMin)}`);
    } else if (appsCount > 0) {
      parts.push(`任务 ${appsCount}`);
    }
    $("stat-gpu-sub").textContent = parts.length ? parts.join(" · ") : (gpu.name || "空闲");
  }

  // KPI 3: 我的预约时长
  if (me.role === "admin") {
    $("stat-budget-label").textContent = "我的预约时长";
    $("stat-budget").textContent = `${me.booked_hours} 小时`;
    $("stat-budget-sub").textContent = me.is_currently_booked ? `已生效 · ${bookedDesc}` : `不限时长 · 默认 ${adminDesc}`;
  } else {
    $("stat-budget-label").textContent = `我的预约时长（${state.limitHoursNormal}h 内免审）`;
    $("stat-budget").textContent = `${me.booked_hours} / ${state.limitHoursNormal} 小时`;
    $("stat-budget-sub").textContent = me.is_currently_booked
      ? `已生效 · ${bookedDesc}`
      : `余 ${me.remaining_48h_budget}h · 默认 ${unbookedDesc}`;
  }

  // KPI 4: 个人磁盘空间
  const dq = me.disk_usage || {};
  const usedGb = Number(dq.used_gb ?? 0);
  const quotaGb = Number(me.disk_quota_gb) || 300;
  const remGb = Math.max(0, quotaGb - usedGb);
  const pct = quotaGb > 0 ? Math.min(100, Math.round((usedGb / quotaGb) * 1000) / 10) : 0;
  $("stat-disk").textContent = `${usedGb} / ${quotaGb} GB`;
  const bar = $("stat-disk-bar");
  bar.style.width = `${pct}%`;
  bar.classList.remove("warn", "danger");
  if (pct >= 95) bar.classList.add("danger");
  else if (pct >= 80) bar.classList.add("warn");
  $("stat-disk-sub").textContent = `剩余 ${remGb.toFixed(1)} GB`;

  // Pending badges
  const badge = $("pending-badge");
  const subPill = $("subtab-pending-pill");
  const showPending = pending_approval_count > 0;
  badge.textContent = pending_approval_count;
  badge.classList.toggle("hidden", !showPending);
  if (subPill) {
    subPill.textContent = pending_approval_count;
    subPill.classList.toggle("hidden", !showPending);
  }

  // Slurm queue (compact single line when empty)
  const jobs = r.data.slurm_jobs || [];
  const dock = $("calendar-bottom-dock");
  const emptyLine = $("slurm-empty-line");
  const tableSec = $("slurm-table-section");
  const stb = $("slurm-tbody");
  if (dock) dock.classList.toggle("slurm-active", jobs.length > 0);
  if (jobs.length === 0) {
    emptyLine.classList.remove("hidden");
    tableSec.classList.add("hidden");
  } else {
    emptyLine.classList.add("hidden");
    tableSec.classList.remove("hidden");
    stb.innerHTML = jobs.map((j) => {
      const gresRaw = String(j.gres || "").trim();
      const gresClean = (!gresRaw || gresRaw === "N/A" || gresRaw === "(null)" || gresRaw === "-") ? "无 GPU" : gresRaw;
      const stLabel = SLURM_STATE_LABEL[j.state] || j.state;
      const jobUserDisp = fmtUserDisplay(j.user, j.display_name);
      const jobUserTitle = jobUserDisp !== j.user ? ` title="系统账号：${esc(j.user)}"` : "";
      return `
        <tr>
          <td><strong>#${esc(j.job_id)}</strong></td>
          <td${jobUserTitle}>${esc(jobUserDisp)}</td>
          <td>${esc(j.name)}</td>
          <td><span class="badge ${j.state === "RUNNING" ? "active" : "pending_approval"}">${esc(stLabel)}</span></td>
          <td>${esc(j.time_used)} / ${esc(j.time_limit)}</td>
          <td>${esc(j.cpus)} 核 / ${esc(j.mem)} / ${esc(gresClean)}</td>
          <td>${esc(j.reason_or_node)}</td>
        </tr>
      `;
    }).join("");
  }

  updateDurationPreview();
  renderMine();
}

// ---------- Fixed 14-Day Calendar & Day Detail Modal ----------

function get14DayRange() {
  const start = localMidnight(new Date(getServerNowSec() * 1000));
  const last = addDays(start, 13);
  return {
    fetchStart: start,
    fetchEnd: addDays(start, 14),
    label: `${start.getMonth() + 1}/${start.getDate()} – ${last.getMonth() + 1}/${last.getDate()} · 未来 14 天`,
  };
}

const OUTCOME_LABEL = {
  active: "进行中",
  completed: "正常完成",
  early_end: "提前结束",
  force_cancel: "强制结束",
  idle_reclaim: "空闲回收",
  disabled_stop: "禁用终止",
  cancelled_unused: "开始前取消",
};

function getCalBounds(it) {
  const s = Number(it.display_start_ts ?? it.actual_start_ts ?? it.start_ts);
  const e = Number(it.display_end_ts ?? ((it.status === "cancelled" || it.status === "cancelled_idle" || it.status === "completed") && it.actual_end_ts ? it.actual_end_ts : it.end_ts));
  return [s, Math.max(s, e)];
}

function getResStatusLabel(it) {
  if (!it) return "";
  if (it.status === "cancelled") {
    if (it.end_reason === "user_early_end") return "提前结束";
    if (it.end_reason === "admin_force_cancel") return "强制结束";
    if (it.end_reason === "user_disabled" || it.end_reason === "user_deleted") return "禁用终止";
  }
  if (it.status === "cancelled_idle" || it.end_reason === "gpu_idle_reclaim") return "空闲取消";
  return STATUS_LABEL[it.status] || it.status;
}

function fmtAxisTick(ts, spanSec) {
  const dt = new Date(ts * 1000);
  const p = (n) => String(n).padStart(2, "0");
  if (spanSec > 36 * 3600) {
    return `${p(dt.getMonth() + 1)}/${p(dt.getDate())} ${p(dt.getHours())}:00`;
  }
  return `${p(dt.getHours())}:${p(dt.getMinutes())}`;
}

function fmtFullDateTimeSec(ts) {
  const dt = new Date(ts * 1000);
  const p = (n) => String(n).padStart(2, "0");
  return `${dt.getFullYear()}-${p(dt.getMonth() + 1)}-${p(dt.getDate())} ${p(dt.getHours())}:${p(dt.getMinutes())}:${p(dt.getSeconds())}`;
}

function getMergedReservationsForDay(d0, d1) {
  const seen = new Set();
  const out = [];
  for (const it of [...state.upcomingReservations, ...state.calendarItems]) {
    if (!it || seen.has(it.id)) continue;
    seen.add(it.id);
    const [bs, be] = getCalBounds(it);
    if (bs < d1 && be > d0) out.push(it);
  }
  out.sort((a, b) => getCalBounds(a)[0] - getCalBounds(b)[0]);
  return out;
}

function buildOccBarHtml(dayItems, d0, d1) {
  const segs = dayItems.map((it) => {
    const [bs, be] = getCalBounds(it);
    const s = Math.max(d0, bs);
    const e = Math.min(d1, be);
    const leftPct = Math.max(0, Math.min(100, ((s - d0) / 86400) * 100));
    const widthPct = Math.max(1.5, Math.min(100 - leftPct, ((e - s) / 86400) * 100));
    return `<span class="occ-seg ${esc(it.status)}" style="left:${leftPct.toFixed(2)}%;width:${widthPct.toFixed(2)}%"></span>`;
  }).join("");
  return `<div class="occ-wrap"><div class="occ-bar">${segs}</div></div>`;
}

function computeDayBookedSeconds(dayItems, d0, d1) {
  const intervals = dayItems
    .filter((it) => it.status === "active" || it.status === "approved")
    .map((it) => {
      const [bs, be] = getCalBounds(it);
      return [Math.max(d0, bs), Math.min(d1, be)];
    })
    .filter(([s, e]) => e > s)
    .sort((a, b) => a[0] - b[0]);
  let total = 0;
  let curS = null;
  let curE = null;
  for (const [s, e] of intervals) {
    if (curS === null) { curS = s; curE = e; }
    else if (s <= curE) { curE = Math.max(curE, e); }
    else { total += curE - curS; curS = s; curE = e; }
  }
  if (curS !== null) total += curE - curS;
  return total;
}

function computeDayFreeGaps(dayItems, d0, d1, nowMinSec, maxTs, minGapSec) {
  const winStart = Math.max(d0, nowMinSec);
  const winEnd = Math.min(d1, maxTs);
  if (winEnd - winStart < minGapSec) return [];
  const busy = dayItems
    .filter((it) => it.status === "active" || it.status === "approved")
    .map((it) => [Math.max(winStart, it.start_ts), Math.min(winEnd, it.end_ts)])
    .filter(([s, e]) => e > s)
    .sort((a, b) => a[0] - b[0]);
  const gaps = [];
  let cur = winStart;
  for (const [bs, be] of busy) {
    if (bs >= cur + minGapSec) gaps.push([cur, bs]);
    cur = Math.max(cur, be);
    if (cur >= winEnd) break;
  }
  if (winEnd >= cur + minGapSec) gaps.push([cur, winEnd]);
  return gaps;
}

function computeEarliestFreeSlot() {
  const startBase = getDefaultBookStartSec();
  const maxTs = getMaxAllowedTs();
  const minGapSec = Math.max(15, Number(state.overview?.policy?.min_booking_minutes) || 15) * 60;
  const busy = [];
  const seen = new Set();
  for (const it of [...state.upcomingReservations, ...state.calendarItems]) {
    if (seen.has(it.id)) continue;
    seen.add(it.id);
    if (!["active", "approved"].includes(it.status)) continue;
    if (it.end_ts <= startBase || it.start_ts >= maxTs) continue;
    busy.push([Math.max(startBase, it.start_ts), Math.min(maxTs, it.end_ts)]);
  }
  busy.sort((a, b) => a[0] - b[0]);

  let cur = startBase;
  for (const [bs, be] of busy) {
    if (be <= cur) continue;
    if (bs >= cur + minGapSec) {
      return [cur, Math.min(cur + 7200, bs, maxTs)];
    }
    cur = Math.max(cur, be);
    if (cur >= maxTs) break;
  }
  if (cur + minGapSec <= maxTs) {
    return [cur, Math.min(cur + 7200, maxTs)];
  }
  return null;
}

function computeSmartSlotForDay(year, month, day) {
  const d0 = new Date(year, month, day, 0, 0, 0, 0);
  const d1 = addDays(d0, 1);
  const d0Sec = Math.floor(d0.getTime() / 1000);
  const d1Sec = Math.floor(d1.getTime() / 1000);
  const nowMinSec = getServerMinuteFloorSec();
  const maxTs = getMaxAllowedTs();
  const minGapSec = Math.max(15, Number(state.overview?.policy?.min_booking_minutes) || 15) * 60;
  const today0 = localMidnight(new Date(getServerNowSec() * 1000));
  const isToday = isSameDay(d0, today0);
  const rawWindowEnd = isToday && (Math.min(d1Sec, maxTs) - nowMinSec < minGapSec)
    ? Math.min(nowMinSec + 7200, maxTs)
    : Math.min(d1Sec, maxTs);
  const candidateSec = isToday
    ? Math.min(getDefaultBookStartSec(), maxTs - minGapSec)
    : Math.max(nowMinSec, Math.floor(new Date(year, month, day, 9, 0, 0, 0).getTime() / 1000));

  const busy = [];
  const seen = new Set();
  for (const it of [...state.upcomingReservations, ...state.calendarItems]) {
    if (seen.has(it.id)) continue;
    seen.add(it.id);
    if (!["active", "approved"].includes(it.status)) continue;
    if (it.start_ts < rawWindowEnd && it.end_ts > d0Sec) {
      busy.push([Math.max(d0Sec, it.start_ts), Math.min(rawWindowEnd, it.end_ts)]);
    }
  }
  busy.sort((a, b) => a[0] - b[0]);

  const findGapFrom = (fromSec) => {
    let cur = Math.max(nowMinSec, fromSec);
    for (const [bs, be] of busy) {
      if (be <= cur) continue;
      if (bs >= cur + minGapSec) return [cur, Math.min(cur + 7200, bs, maxTs)];
      cur = Math.max(cur, be);
      if (cur >= rawWindowEnd) return null;
    }
    if (cur + minGapSec <= rawWindowEnd) return [cur, Math.min(cur + 7200, rawWindowEnd, maxTs)];
    return null;
  };

  let picked = findGapFrom(candidateSec);
  if (!picked && !isToday) picked = findGapFrom(d0Sec);
  if (picked) return [picked[0], picked[1], ""];
  if (busy.length) {
    const tail = busy[busy.length - 1][1];
    if (tail + minGapSec <= maxTs) {
      return [Math.max(nowMinSec, tail), Math.min(Math.max(nowMinSec, tail) + 7200, maxTs), "当天已满，已接档至末尾预约之后"];
    }
  }
  const fallbackS = Math.max(nowMinSec, Math.min(candidateSec, maxTs - minGapSec));
  return [fallbackS, Math.min(fallbackS + 7200, maxTs), ""];
}

function getModalDayBounds(dateStr) {
  const parts = String(dateStr || "").split("-").map(Number);
  if (parts.length !== 3) return null;
  const d0Date = new Date(parts[0], parts[1] - 1, parts[2], 0, 0, 0, 0);
  const d1Date = addDays(d0Date, 1);
  return {
    year: parts[0],
    month: parts[1] - 1,
    day: parts[2],
    d0Date,
    d1Date,
    d0: Math.floor(d0Date.getTime() / 1000),
    d1: Math.floor(d1Date.getTime() / 1000),
  };
}

function setModalBookingRange(startSec, endSec, opts = {}) {
  const sEl = $("book-start");
  const eEl = $("book-end");
  if (!sEl || !eEl) return;
  sEl.value = toLocalInputValue(new Date(startSec * 1000));
  eEl.value = toLocalInputValue(new Date(endSec * 1000));
  syncDateTimeDisplays();
  state.bookingFormDirty = opts.dirty !== undefined ? opts.dirty : true;
  if (!opts.keepMsg) clearBookMsg();
  renderTimelineSelection();
}

function renderTimelineSelection(bubbleInfo = null) {
  const preview = updateDurationPreview();
  const track = $("day-detail-timeline");
  const readout = $("drag-range-readout");
  const sd = parseLocalInputValue($("book-start").value);
  const ed = parseLocalInputValue($("book-end").value);
  const hasRange = Boolean(sd && ed);
  const sSec = hasRange ? Math.floor(sd.getTime() / 1000) : 0;
  const eSec = hasRange ? Math.floor(ed.getTime() / 1000) : 0;

  if (readout) {
    readout.classList.remove("is-warn", "is-conflict");
    if (!hasRange || eSec <= sSec) {
      readout.textContent = "请选择有效时段";
      readout.classList.add("is-conflict");
    } else {
      const durMin = Math.round((eSec - sSec) / 60);
      const txt = `${fmtShortDateTime(sSec)} → ${fmtShortDateTime(eSec)} · ${fmtHumanMinutes(durMin)}`;
      if (preview.level === "conflict" || !preview.valid) {
        readout.textContent = `⚠ 冲突 · ${txt}`;
        readout.classList.add("is-conflict");
      } else if (preview.level === "warn") {
        readout.textContent = `${txt}（超免审）`;
        readout.classList.add("is-warn");
      } else {
        readout.textContent = txt;
      }
    }
  }

  if (!track || !state.openDetailDate) return;
  let layer = track.querySelector(".tl-selection-layer");
  if (!layer) {
    layer = document.createElement("div");
    layer.className = "tl-selection-layer";
    track.appendChild(layer);
  }
  const bounds = getModalDayBounds(state.openDetailDate);
  if (!bounds || !hasRange || eSec <= sSec) {
    layer.innerHTML = "";
    return;
  }
  const { d0, d1 } = bounds;
  if (eSec <= d0 || sSec >= d1) {
    layer.innerHTML = "";
    return;
  }

  const clipS = Math.max(d0, sSec);
  const clipE = Math.min(d1, eSec);
  const leftPct = Math.max(0, Math.min(100, ((clipS - d0) / 86400) * 100));
  const widthPct = Math.max(1.2, Math.min(100 - leftPct, ((clipE - clipS) / 86400) * 100));
  const extLeft = sSec < d0;
  const extRight = eSec > d1;
  const cls = [
    "tl-selection",
    extLeft ? "extends-left" : "",
    extRight ? "extends-right" : "",
    preview.level === "conflict" || !preview.valid ? "is-conflict" : (preview.level === "warn" ? "is-warn" : ""),
    state.dragState ? "is-dragging" : "",
  ].filter(Boolean).join(" ");

  const durH = ((eSec - sSec) / 3600).toFixed(1).replace(/\.0$/, "");
  let labelTxt;
  if (extLeft && extRight) labelTxt = `延续全天 (${durH}h)`;
  else if (extRight) labelTxt = `${fmtShortTime(sSec)} → ${fmtShortDateTime(eSec)} (${durH}h)`;
  else if (extLeft) labelTxt = `← 续至 ${fmtShortTime(eSec)} (${durH}h)`;
  else labelTxt = `${fmtShortTime(sSec)}–${fmtShortTime(eSec)} (${durH}h)`;

  let overlapsHtml = "";
  for (const c of (preview.conflicts || [])) {
    const os = Math.max(d0, sSec, c.start_ts);
    const oe = Math.min(d1, eSec, c.end_ts);
    if (oe <= os) continue;
    const ol = Math.max(0, Math.min(100, ((os - d0) / 86400) * 100));
    const ow = Math.max(0.8, Math.min(100 - ol, ((oe - os) / 86400) * 100));
    overlapsHtml += `<div class="tl-conflict-overlap" style="left:${ol.toFixed(2)}%;width:${ow.toFixed(2)}%"></div>`;
  }

  let bubbleHtml = "";
  if (bubbleInfo) {
    const bp = Math.max(4, Math.min(96, bubbleInfo.pct));
    bubbleHtml = `<div class="tl-drag-bubble" style="left:${bp.toFixed(2)}%">${esc(bubbleInfo.text)}</div>`;
  }

  layer.innerHTML = `
    <div class="${cls}" style="left:${leftPct.toFixed(2)}%;width:${widthPct.toFixed(2)}%">
      ${extLeft ? "" : '<div class="tl-handle tl-handle-start" data-handle="start" title="拖动调整开始时间"></div>'}
      <span class="tl-sel-label">${esc(labelTxt)}</span>
      ${extRight ? "" : '<div class="tl-handle tl-handle-end" data-handle="end" title="拖动调整结束时间"></div>'}
    </div>
    ${overlapsHtml}
    ${bubbleHtml}
  `;
}

function renderInteractiveTimeline(dateStr, dayItems) {
  const track = $("day-detail-timeline");
  const bounds = getModalDayBounds(dateStr);
  if (!track || !bounds) return;
  const { d0, d1, d0Date } = bounds;
  const nowSec = getServerNowSec();
  const today0 = localMidnight(new Date(nowSec * 1000));
  const isToday = isSameDay(d0Date, today0);

  let html = "";
  if (isToday) {
    const nowPct = Math.max(0, Math.min(100, ((nowSec - d0) / 86400) * 100));
    html += `<div class="tl-past-mask" style="width:${nowPct.toFixed(2)}%"></div>`;
    html += `<span class="timeline-now-pin" title="当前时间 ${fmtShortTime(nowSec)}" style="left:${nowPct.toFixed(2)}%"></span>`;
  }

  for (const it of dayItems) {
    const [bs, be] = getCalBounds(it);
    const s = Math.max(d0, bs);
    const e = Math.min(d1, be);
    const leftPct = Math.max(0, Math.min(100, ((s - d0) / 86400) * 100));
    const widthPct = Math.max(1.2, Math.min(100 - leftPct, ((e - s) / 86400) * 100));
    const who = fmtUserDisplay(it.username, it.display_name);
    const tip = `${getResStatusLabel(it)} · ${who} ${fmtShortTime(s)}–${fmtShortTime(e)}`;
    const showTxt = widthPct >= 9 ? esc(who) : "";
    html += `<div class="tl-existing ${esc(it.status)}" title="${esc(tip)}" style="left:${leftPct.toFixed(2)}%;width:${widthPct.toFixed(2)}%">${showTxt}</div>`;
  }
  html += `<div class="tl-selection-layer"></div>`;
  track.innerHTML = html;
}

function renderDayDetailModal(dateStr) {
  const bounds = getModalDayBounds(dateStr);
  if (!bounds) return;
  const { d0Date, d0, d1 } = bounds;
  const nowSec = getServerNowSec();
  const nowMinSec = getServerMinuteFloorSec();
  const maxTs = getMaxAllowedTs();
  const minGapSec = Math.max(15, Number(state.overview?.policy?.min_booking_minutes) || 15) * 60;
  const today0 = localMidnight(new Date(nowSec * 1000));
  const lastDay0 = addDays(today0, Math.max(0, (Number(state.maxAdvanceDays) || 14) - 1));
  const isToday = isSameDay(d0Date, today0);
  const weekDays = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"];

  const dayItems = getMergedReservationsForDay(d0, d1);
  const activeCount = dayItems.filter((it) => it.status === "active" || it.status === "approved").length;
  const bookedSec = computeDayBookedSeconds(dayItems, d0, d1);
  const freeH = Math.max(0, Math.round(((86400 - bookedSec) / 3600) * 10) / 10);

  $("day-detail-title").textContent = `${dateStr}（${weekDays[d0Date.getDay()]}）`;
  $("day-detail-badge").textContent = isToday
    ? `今天 · ${freeH > 0 ? `余 ${freeH}h` : "已满"}`
    : (activeCount === 0 ? "全天空闲 · 可约 24h" : `${activeCount} 段预约 · ${freeH > 0 ? `余 ${freeH}h` : "已满"}`);

  if ($("day-detail-prev")) $("day-detail-prev").disabled = d0Date <= today0;
  if ($("day-detail-next")) $("day-detail-next").disabled = d0Date >= lastDay0;
  if ($("btn-start-now")) $("btn-start-now").classList.toggle("hidden", !isToday);

  renderInteractiveTimeline(dateStr, dayItems);

  // Clickable free gaps
  const gaps = computeDayFreeGaps(dayItems, d0, d1, nowMinSec, maxTs, minGapSec);
  const gapsEl = $("day-detail-free-gaps");
  if (gaps.length) {
    gapsEl.innerHTML = `<span class="fine-print muted">空闲速填：</span>` + gaps.slice(0, 6).map(([gs, ge]) => {
      const sLbl = fmtShortTime(gs);
      const eLbl = ge >= d1 ? "24:00" : fmtShortTime(ge);
      return `<button type="button" class="gap-chip" data-action="pick-gap" data-start="${gs}" data-end="${ge}">${sLbl}–${eLbl}</button>`;
    }).join("");
  } else {
    gapsEl.innerHTML = `<span class="fine-print muted">当天已无可用空闲时段</span>`;
  }

  // Existing reservations list
  const listEl = $("day-detail-list");
  if (!dayItems.length) {
    listEl.innerHTML = `<div class="day-detail-empty">当天暂无预约记录，可直接在下方时间条拖选预约时段。</div>`;
  } else {
    listEl.innerHTML = dayItems.map((it) => {
      const [bs, be] = getCalBounds(it);
      const isCross = bs < d0 || be > d1;
      const isMine = state.user && it.username === state.user.username;
      const isAdmin = state.user && state.user.role === "admin";
      const durH = ((be - bs) / 3600).toFixed(1).replace(/\.0$/, "");
      const remTxt = it.status === "active"
        ? ` · 剩 ${fmtHumanMinutes(Math.max(0, (it.end_ts - nowSec) / 60))}`
        : "";
      const hasDiff = Boolean(it.is_early_ended) || (["completed", "cancelled_idle", "cancelled"].includes(it.status) && it.actual_end_ts && Math.abs(it.actual_end_ts - it.end_ts) >= 60);
      const releasedMin = hasDiff ? Math.max(0, Math.round((it.end_ts - be) / 60)) : 0;
      const planNote = hasDiff
        ? `<div class="detail-res-plan-note">原预约 ${fmtDateTime(it.start_ts)} → ${fmtDateTime(it.end_ts)}${releasedMin > 0 ? `（提前释放 ${fmtHumanMinutes(releasedMin)}）` : ""}</div>`
        : "";
      const userLabel = fmtUserDisplay(it.username, it.display_name);
      const userWithAcct = fmtUserDisplayWithAccount(it.username, it.display_name);
      const userTitle = userLabel !== it.username ? ` title="系统账号：${esc(it.username)}"` : "";
      const acts = [];
      if ((it.status === "active" || it.status === "approved") && it.end_ts + minGapSec <= maxTs) {
        acts.push(`<button type="button" class="btn ghost xs" data-action="detail-after" data-end-ts="${esc(it.end_ts)}">接档预约</button>`);
      }
      if (isMine && it.status === "active") {
        acts.push(`<button type="button" class="btn danger xs" data-action="detail-cancel" data-id="${esc(it.id)}" data-active="1">提前结束</button>`);
      } else if (isMine && (it.status === "approved" || it.status === "pending_approval")) {
        acts.push(`<button type="button" class="btn danger xs" data-action="detail-cancel" data-id="${esc(it.id)}" data-active="0">取消</button>`);
      } else if (isAdmin && (it.status === "active" || it.status === "approved")) {
        acts.push(`<button type="button" class="btn danger xs" data-action="detail-force-cancel" data-id="${esc(it.id)}" data-user="${esc(it.username)}" data-user-label="${esc(userWithAcct)}" data-active="${it.status === "active" ? "1" : "0"}">强制取消</button>`);
      }
      return `
        <div class="detail-res-card ${esc(it.status)}">
          <div class="detail-res-main">
            <div class="detail-res-top">
              <span class="badge ${esc(it.status)}">${esc(getResStatusLabel(it))}</span>
              <span class="detail-res-time">${fmtDateTime(bs)} → ${fmtDateTime(be)}</span>
              ${isCross ? '<span class="cross-day-pill">跨天</span>' : ""}
              <span class="detail-res-dur">${hasDiff ? "实际" : "共"} ${durH} 小时${remTxt}</span>
            </div>
            ${planNote}
            <div class="detail-res-user">
              <strong${userTitle}>${esc(userLabel)}</strong>
              ${isMine ? '<span class="self-pill">本人</span>' : ""}
              <span class="muted fine-print">#${esc(it.id)}</span>
            </div>
            <div class="detail-res-purpose">${it.purpose ? esc(it.purpose) : '<span class="muted">未填写用途</span>'}</div>
            ${it.status === "rejected" && it.reject_reason ? `<div class="detail-res-purpose" style="color:#b91c1c">驳回原因：${esc(it.reject_reason)}</div>` : ""}
          </div>
          ${acts.length ? `<div class="detail-res-actions">${acts.join("")}</div>` : ""}
        </div>
      `;
    }).join("");
  }

  renderTimelineSelection();
}

function openDayBookingModal(dateStr, opts = {}) {
  const bounds = getModalDayBounds(dateStr);
  if (!bounds) return;
  state.openDetailDate = dateStr;
  $("modal-day-detail").classList.remove("hidden");
  renderDayDetailModal(dateStr);
  if (Number.isFinite(opts.startSec) && Number.isFinite(opts.endSec)) {
    setModalBookingRange(opts.startSec, opts.endSec, { dirty: true });
  } else {
    const [slotS, slotE, notice] = computeSmartSlotForDay(bounds.year, bounds.month, bounds.day);
    setModalBookingRange(slotS, slotE, { dirty: false });
    if (notice) toast(notice);
  }
  if (opts.toastMsg) toast(opts.toastMsg);
}

async function loadCalendar() {
  const rng = get14DayRange();
  const startTs = Math.floor(rng.fetchStart.getTime() / 1000);
  const endTs = Math.floor(rng.fetchEnd.getTime() / 1000);
  $("cal-range").textContent = rng.label;

  const r = await api(`/api/reservations?start_ts=${startTs}&end_ts=${endTs}`);
  if (r.status === 401) return showLogin();
  if (!r.ok) return;
  const items = r.data.items || [];
  state.calendarItems = items;

  const upd = new Date();
  const p = (n) => String(n).padStart(2, "0");
  $("cal-updated-at").textContent = `更新于 ${p(upd.getHours())}:${p(upd.getMinutes())}`;

  const wrap = $("calendar-list");
  wrap.innerHTML = "";
  const today0 = localMidnight(new Date(getServerNowSec() * 1000));
  const weekDays = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"];

  for (let i = 0; i < 14; i++) {
    const dt = addDays(rng.fetchStart, i);
    const d0 = Math.floor(dt.getTime() / 1000);
    const d1 = Math.floor(addDays(dt, 1).getTime() / 1000);
    const isToday = isSameDay(dt, today0);
    const dayItems = items.filter((it) => {
      const [bs, be] = getCalBounds(it);
      return bs < d1 && be > d0;
    });
    const activeDayCount = dayItems.filter((it) => it.status === "active" || it.status === "approved").length;
    const bookedSec = computeDayBookedSeconds(dayItems, d0, d1);
    const freeH = Math.max(0, Math.round(((86400 - bookedSec) / 3600) * 10) / 10);
    const dateAttr = toDateInputValue(dt);

    const col = document.createElement("div");
    col.className = "day-col";

    const shown = dayItems.slice(0, 4).map((it) => {
      const [bs, be] = getCalBounds(it);
      let timeTxt;
      if (bs < d0 && be > d1) timeTxt = "全天延续";
      else if (bs < d0) timeTxt = `续→${fmtShortTime(be)}`;
      else if (be > d1) timeTxt = `${fmtShortTime(bs)}→次日`;
      else timeTxt = `${fmtShortTime(bs)}–${fmtShortTime(be)}`;
      const earlyHint = it.is_early_ended ? ` · 实际至 ${fmtShortTime(be)}` : "";
      return `
        <div class="day-item ${esc(it.status)}" data-action="open-day-booking" data-date="${dateAttr}" title="点击查看当日预约详情${esc(earlyHint)}">
          <div class="di-time">${timeTxt}</div>
          <div class="di-user">${esc(fmtUserDisplay(it.username, it.display_name))}</div>
          ${it.purpose ? `<div class="di-purpose">${esc(it.purpose)}</div>` : ""}
        </div>
      `;
    }).join("");
    const more = dayItems.length > 4
      ? `<div class="day-more-pill" data-action="open-day-booking" data-date="${dateAttr}">+${dayItems.length - 4} 条</div>`
      : "";
    const bodyHtml = dayItems.length
      ? `<div class="day-items">${shown}${more}</div>`
      : `<div class="day-free-zone">全天空闲</div>`;

    const footTxt = activeDayCount === 0
      ? `可约 24h`
      : `${activeDayCount} 段 · ${freeH > 0 ? `余 ${freeH}h` : "已满"}`;

    col.innerHTML = `
      <div class="day-title">
        <div class="day-title-left">
          <span>${dt.getMonth() + 1}/${dt.getDate()}</span>
          <span class="muted">${weekDays[dt.getDay()]}</span>
          ${isToday ? '<span class="today-pill">今</span>' : ""}
        </div>
        <button type="button" class="day-add-icon" data-action="open-day-booking" data-date="${dateAttr}" title="查看详情并预约当天" aria-label="预约当天">+</button>
      </div>
      ${buildOccBarHtml(dayItems, d0, d1)}
      <div class="day-body">${bodyHtml}</div>
      <div class="day-foot"><span>${footTxt}</span></div>
    `;
    wrap.appendChild(col);
  }

  if (state.openDetailDate && !$("modal-day-detail").classList.contains("hidden") && !state.dragState) {
    renderDayDetailModal(state.openDetailDate);
  }
}

// ---------- Real-time Performance Charts (Zero-dep SVG) ----------

function niceMax(val, fallbackMax, minStep = 1) {
  const v = Math.max(val, 0);
  if (v <= 0) return fallbackMax;
  const raw = v * 1.18;
  if (raw <= minStep) return minStep;
  const mag = Math.pow(10, Math.floor(Math.log10(raw)));
  const norm = raw / mag;
  let nice;
  if (norm <= 1.5) nice = 1.5;
  else if (norm <= 2) nice = 2;
  else if (norm <= 3) nice = 3;
  else if (norm <= 5) nice = 5;
  else if (norm <= 8) nice = 8;
  else nice = 10;
  return nice * mag;
}

function renderSvgChart(chartId, boxId, hist, seriesDefs, opts = {}) {
  const box = $(boxId);
  if (!box) return;
  const rect = box.getBoundingClientRect();
  const W = Math.max(140, Math.round(rect.width || 180));
  const H = Math.max(64, Math.round(rect.height || 86));
  const padL = 30;
  const padR = 7;
  const padT = 5;
  const padB = 15;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;

  const validPoints = hist.filter((pt) => seriesDefs.some((s) => typeof pt[s.key] === "number" && Number.isFinite(pt[s.key])));
  if (!validPoints.length) {
    box.innerHTML = `<div class="chart-empty">等待采集…</div>`;
    state.chartData[chartId] = null;
    return;
  }

  let dataMax = 0;
  for (const pt of validPoints) {
    for (const s of seriesDefs) {
      const v = pt[s.key];
      if (typeof v === "number" && Number.isFinite(v) && v > dataMax) dataMax = v;
    }
  }
  const yMin = opts.yMin !== undefined ? opts.yMin : 0;
  const yMax = opts.fixedMax !== undefined ? opts.fixedMax : niceMax(dataMax, opts.fallbackMax || 100, opts.minStep || 1);
  const ySpan = Math.max(0.001, yMax - yMin);

  const xAt = (i) => validPoints.length <= 1 ? padL + plotW : padL + (i / (validPoints.length - 1)) * plotW;
  const yAt = (v) => padT + plotH - ((Math.max(yMin, Math.min(yMax, v)) - yMin) / ySpan) * plotH;

  let gridHtml = "";
  for (let g = 0; g <= 2; g++) {
    const val = yMin + (ySpan * g) / 2;
    const y = yAt(val).toFixed(1);
    const lbl = val >= 100 ? Math.round(val) : (Number.isInteger(val) ? val : val.toFixed(1));
    gridHtml += `<line x1="${padL}" y1="${y}" x2="${W - padR}" y2="${y}" stroke="#e7eef2" stroke-width="1" />`;
    gridHtml += `<text x="${padL - 4}" y="${Number(y) + 3}" text-anchor="end" fill="#6b7c88" font-size="9">${lbl}</text>`;
  }

  const tFirst = fmtShortTime(validPoints[0].ts);
  const tLast = fmtShortTime(validPoints[validPoints.length - 1].ts);
  gridHtml += `<text x="${padL}" y="${H - 3}" text-anchor="start" fill="#6b7c88" font-size="9">${tFirst}</text>`;
  if (validPoints.length > 1) {
    gridHtml += `<text x="${W - padR}" y="${H - 3}" text-anchor="end" fill="#6b7c88" font-size="9">${tLast}</text>`;
  }

  let seriesHtml = "";
  seriesDefs.forEach((s) => {
    const coords = [];
    for (let i = 0; i < validPoints.length; i++) {
      const v = validPoints[i][s.key];
      if (typeof v === "number" && Number.isFinite(v)) {
        coords.push({ x: xAt(i), y: yAt(v), v, i });
      }
    }
    if (!coords.length) return;
    if (coords.length >= 2) {
      const linePath = coords.map((c, idx) => `${idx === 0 ? "M" : "L"}${c.x.toFixed(1)},${c.y.toFixed(1)}`).join(" ");
      if (s.area) {
        const baseY = (padT + plotH).toFixed(1);
        const areaPath = `${linePath} L${coords[coords.length - 1].x.toFixed(1)},${baseY} L${coords[0].x.toFixed(1)},${baseY} Z`;
        seriesHtml += `<path d="${areaPath}" fill="${s.color}" fill-opacity="0.12" stroke="none" />`;
      }
      seriesHtml += `<path d="${linePath}" fill="none" stroke="${s.color}" stroke-width="1.8" stroke-linejoin="round" stroke-linecap="round" />`;
    }
    const last = coords[coords.length - 1];
    seriesHtml += `<circle cx="${last.x.toFixed(1)}" cy="${last.y.toFixed(1)}" r="2.6" fill="${s.color}" />`;
  });

  box.innerHTML = `
    <svg class="chart-svg" viewBox="0 0 ${W} ${H}" data-chart-id="${esc(chartId)}">
      ${gridHtml}
      ${seriesHtml}
      <line class="chart-crosshair hidden" x1="0" y1="${padT}" x2="0" y2="${padT + plotH}" stroke="#94a3b8" stroke-width="1" stroke-dasharray="3,3" />
    </svg>
  `;

  state.chartData[chartId] = {
    points: validPoints,
    seriesDefs,
    padL,
    padR,
    plotW,
    W,
    unit: opts.unit || "",
  };
}

function renderLegend(elId, defs) {
  const el = $(elId);
  if (!el) return;
  el.innerHTML = defs.map((s) => `<span><i class="chart-leg-dot" style="background:${s.color}"></i>${esc(s.label)}</span>`).join("");
}

function renderAllCharts(data) {
  if (!data) return;
  const { latest = {}, history = [], hardware = {}, degraded, updated_at } = data;

  document.querySelectorAll("#monitor-window-bar .seg-btn").forEach((btn) => {
    btn.classList.toggle("active", Number(btn.dataset.min) === state.monitorMinutes);
  });

  const dot = $("monitor-live-dot");
  const stTxt = $("monitor-status-text");
  if (dot) dot.classList.toggle("paused", state.monitorPaused || Boolean(degraded));
  if (stTxt) {
    stTxt.textContent = state.monitorPaused
      ? "已暂停"
      : (degraded ? "等待后台采样" : `实时更新 · ${fmtTimeSec(updated_at)}`);
  }

  // 1. CPU
  $("chart-val-cpu").textContent = typeof latest.cpu_pct === "number" ? `${latest.cpu_pct.toFixed(1)}%` : "--";
  const cpuSub = [];
  if (hardware.cpu_count) cpuSub.push(`${hardware.cpu_count} 核`);
  if (latest.cpu_freq_ghz) cpuSub.push(`${latest.cpu_freq_ghz} GHz`);
  if (typeof latest.load1 === "number") cpuSub.push(`负载 ${latest.load1}`);
  $("chart-sub-cpu").textContent = cpuSub.join(" · ") || "--";
  renderSvgChart("cpu", "chart-box-cpu", history, [{ key: "cpu_pct", label: "CPU", color: "#0284c7", area: true }], { fixedMax: 100, unit: "%" });

  // 2. GPU
  $("chart-val-gpu").textContent = typeof latest.gpu_util === "number" ? `${latest.gpu_util}%` : "--";
  const gpuSub = [];
  if (hardware.gpu_name) gpuSub.push(hardware.gpu_name);
  if (typeof latest.gpu_mem_util === "number") gpuSub.push(`显存控制器 ${latest.gpu_mem_util}%`);
  if (latest.gpu_clock_mhz) gpuSub.push(`${latest.gpu_clock_mhz} MHz`);
  $("chart-sub-gpu").textContent = gpuSub.join(" · ") || "--";
  renderSvgChart("gpu", "chart-box-gpu", history, [{ key: "gpu_util", label: "GPU", color: "#059669", area: true }], { fixedMax: 100, unit: "%" });

  // 3. Temp (dual series)
  const tempParts = [];
  if (typeof latest.cpu_temp === "number") tempParts.push(`CPU ${latest.cpu_temp}°C`);
  if (typeof latest.gpu_temp === "number") tempParts.push(`GPU ${latest.gpu_temp}°C`);
  $("chart-val-temp").textContent = tempParts.length ? tempParts.join(" / ") : "--";
  $("chart-sub-temp").textContent = typeof latest.nvme_temp === "number" ? `NVMe ${latest.nvme_temp}°C` : "板载温度传感器";
  const tempDefs = [
    { key: "cpu_temp", label: "CPU", color: "#2563eb", area: false },
    { key: "gpu_temp", label: "GPU", color: "#d97706", area: false },
  ];
  renderSvgChart("temp", "chart-box-temp", history, tempDefs, { yMin: 20, fallbackMax: 90, minStep: 20, unit: "°C" });
  renderLegend("chart-leg-temp", tempDefs);

  // 4. Power (only show real CPU power if supported)
  const powerDefs = [{ key: "gpu_power", label: "GPU", color: "#7c3aed", area: true }];
  if (hardware.cpu_power_supported) {
    powerDefs.push({ key: "cpu_power", label: "CPU", color: "#059669", area: false });
  }
  $("chart-val-power").textContent = typeof latest.gpu_power === "number" ? `${latest.gpu_power} W` : "--";
  $("chart-sub-power").textContent = hardware.cpu_power_supported ? "GPU / CPU 实时功耗" : "GPU 封装功耗（GB10 统一封装）";
  renderSvgChart("power", "chart-box-power", history, powerDefs, { fallbackMax: 40, minStep: 10, unit: " W" });
  renderLegend("chart-leg-power", powerDefs);

  // 5. Unified memory
  $("chart-val-mem").textContent = typeof latest.mem_pct === "number" ? `${latest.mem_pct.toFixed(1)}%` : "--";
  $("chart-sub-mem").textContent = `${latest.mem_used_gb ?? 0} / ${hardware.mem_total_gb ?? 0} GB`;
  renderSvgChart("mem", "chart-box-mem", history, [{ key: "mem_pct", label: "内存", color: "#4f46e5", area: true }], { fixedMax: 100, unit: "%" });

  // 6. Fan RPM
  $("chart-val-fan").textContent = typeof latest.fan_rpm === "number" ? `${latest.fan_rpm} RPM` : "--";
  $("chart-sub-fan").textContent = typeof latest.fan_rpm === "number" ? "主板风扇平均转速" : "当前未检测到转速传感器";
  renderSvgChart("fan", "chart-box-fan", history, [{ key: "fan_rpm", label: "风扇转速", color: "#0d9488", area: true }], { fallbackMax: 4000, minStep: 500, unit: " RPM" });
}

async function loadMetrics() {
  if (state._metricsInFlight) return;
  state._metricsInFlight = true;
  try {
    const r = await api(`/api/metrics?minutes=${state.monitorMinutes}`);
    if (r.status === 401) return showLogin();
    if (!r.ok) return;
    state.lastMetrics = r.data;
    renderAllCharts(r.data);
  } finally {
    state._metricsInFlight = false;
  }
}

// ---------- Mine ----------

function renderMine() {
  const activeItems = state.mineItems.filter((it) => it.status === "active");
  const upcomingItems = state.mineItems.filter((it) => it.status === "approved");
  const pendingItems = state.mineItems.filter((it) => it.status === "pending_approval");
  const nowSec = getServerNowSec();

  if ($("mine-stat-active")) {
    $("mine-stat-active").textContent = activeItems.length ? `${activeItems.length} 项` : "无";
    $("mine-stat-active-sub").textContent = activeItems.length
      ? `剩 ${fmtHumanMinutes(Math.max(0, (activeItems[0].end_ts - nowSec) / 60))}`
      : "当前未占用 GPU";
  }
  if ($("mine-stat-upcoming")) {
    $("mine-stat-upcoming").textContent = `${upcomingItems.length} 项`;
    const nextUp = [...upcomingItems].sort((a, b) => a.start_ts - b.start_ts)[0];
    $("mine-stat-upcoming-sub").textContent = nextUp ? `最近 ${fmtShortDateTime(nextUp.start_ts)}` : "暂无待开始预约";
  }
  if ($("mine-stat-pending")) {
    $("mine-stat-pending").textContent = `${pendingItems.length} 项`;
    $("mine-stat-pending-sub").textContent = pendingItems.length ? "等待管理员审批" : "无待审批申请";
  }
  if ($("mine-stat-quota")) {
    const me = state.overview?.me;
    if (me) {
      $("mine-stat-quota").textContent = me.role === "admin"
        ? `${me.booked_hours} 小时`
        : `${me.booked_hours} / ${state.limitHoursNormal}h`;
      $("mine-stat-quota-sub").textContent = me.role === "admin"
        ? "管理员不限免审时长"
        : `剩余免审 ${me.remaining_48h_budget} 小时`;
    } else {
      $("mine-stat-quota").textContent = "--";
      $("mine-stat-quota-sub").textContent = "--";
    }
  }

  const tb = $("mine-tbody");
  const filter = state.mineFilter;
  const items = state.mineItems.filter((it) => {
    if (filter === "all") return true;
    if (filter === "upcoming") return it.status === "active" || it.status === "approved";
    if (filter === "pending") return it.status === "pending_approval";
    return ["completed", "cancelled", "cancelled_idle", "rejected"].includes(it.status);
  });
  document.querySelectorAll("#mine-filter-bar .seg-btn").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.mineFilter === filter);
  });
  if (!items.length) {
    tb.innerHTML = `<tr><td colspan="7" class="muted">暂无预约记录</td></tr>`;
    return;
  }
  tb.innerHTML = items.map((it) => {
    const hrs = ((it.end_ts - it.start_ts) / 3600).toFixed(2);
    const actualSub = it.is_early_ended && it.actual_end_ts
      ? `<div class="muted fine-print">实际 ${((it.actual_end_ts - (it.actual_start_ts ?? it.start_ts)) / 3600).toFixed(2)}h（至 ${fmtShortDateTime(it.actual_end_ts)}）</div>`
      : "";
    const remTxt = it.status === "active"
      ? `<div class="muted fine-print">剩 ${fmtHumanMinutes(Math.max(0, (it.end_ts - nowSec) / 60))}</div>`
      : actualSub;
    let noteTxt = esc(it.purpose || "-");
    if (it.status === "rejected" && it.reject_reason) {
      noteTxt = `<span style="color:#b91c1c">驳回：${esc(it.reject_reason)}</span>`;
    }
    const ops = [];
    if (it.status === "active" || it.status === "approved") {
      ops.push(`<button type="button" class="btn ghost xs" data-action="extend" data-end-ts="${esc(it.end_ts)}">续约</button>`);
    }
    if (it.status === "active") {
      ops.push(`<button type="button" class="btn danger xs" data-action="cancel" data-id="${esc(it.id)}" data-active="1">提前结束</button>`);
    } else if (it.status === "approved" || it.status === "pending_approval") {
      ops.push(`<button type="button" class="btn danger xs" data-action="cancel" data-id="${esc(it.id)}" data-active="0">取消</button>`);
    }
    return `
      <tr>
        <td>#${esc(it.id)}</td>
        <td>${fmtDateTime(it.start_ts)}</td>
        <td>${fmtDateTime(it.end_ts)}</td>
        <td>${hrs}h${remTxt}</td>
        <td><span class="badge ${esc(it.status)}">${esc(getResStatusLabel(it))}</span></td>
        <td class="cell-purpose" title="${esc(it.status === "rejected" && it.reject_reason ? `驳回：${it.reject_reason}` : (it.purpose || ""))}">${noteTxt}</td>
        <td class="ops">${ops.length ? ops.join("") : "-"}</td>
      </tr>
    `;
  }).join("");
}

async function loadMine() {
  const r = await api("/api/reservations?mine_only=true");
  if (r.status === 401) return showLogin();
  if (!r.ok) return;
  state.mineItems = r.data.items || [];
  renderMine();
}

// ---------- Admin ----------

function switchAdminSubtab(sub) {
  state.adminSubtab = sub;
  document.querySelectorAll("#admin-subtab-bar .seg-btn").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.subtab === sub);
  });
  document.querySelectorAll(".admin-subpanel").forEach((p) => p.classList.add("hidden"));
  const target = $(`admin-sub-${sub}`);
  if (target) target.classList.remove("hidden");
  $("chart-tooltip").classList.add("hidden");
  if (sub === "online") loadOnlineUsers();
  if (sub === "history") {
    requestAnimationFrame(() => {
      if (state.lastHistoryData) renderAllHistoryCharts(state.lastHistoryData);
      loadHistoryMetrics();
    });
  }
  if (sub === "usage") loadUsageDistribution();
  if (sub === "audit") loadAuditSummary();
  if (sub === "manual") loadManualMeta();
  syncMonitorLoop();
}

// ---------- Manual Document Download & Admin Management ----------

function triggerManualDownload() {
  const a = document.createElement("a");
  a.href = "/api/manual/download";
  a.rel = "noopener";
  document.body.appendChild(a);
  a.click();
  a.remove();
}

function renderAdminManual() {
  const box = $("admin-manual-status");
  const titleEl = $("admin-manual-upload-title");
  const uploadBtn = $("btn-admin-manual-upload");
  if (!box) return;
  const m = state.manualMeta;
  if (!m || !m.exists) {
    box.innerHTML = `<div class="manual-empty-box">暂未上传使用文档；普通用户点击顶栏「文档下载」时将收到提示。</div>`;
    if (titleEl) titleEl.textContent = "上传文档";
    if (uploadBtn) uploadBtn.textContent = "上传文档";
    return;
  }
  const uploader = fmtUserDisplayWithAccount(m.uploaded_by, m.uploaded_by_display);
  const shaShort = m.sha256 ? String(m.sha256).slice(0, 12) : "-";
  box.innerHTML = `
    <div class="manual-file-name">${esc(m.filename)}</div>
    <div class="manual-meta-row">
      <span>大小：${esc(fmtBytesCompact(m.size_bytes))}</span>
      <span>上传人：${esc(uploader)}</span>
      <span>更新时间：${fmtDateTime(m.uploaded_at)}</span>
      <span>校验：<code>${esc(shaShort)}</code></span>
    </div>
    <div class="manual-current-actions">
      <button type="button" class="btn btn-pearl btn-sm" id="btn-admin-manual-dl">下载预览</button>
      <button type="button" class="btn danger btn-sm" id="btn-admin-manual-del">删除文档</button>
    </div>
  `;
  if (titleEl) titleEl.textContent = "更新（替换）当前文档";
  if (uploadBtn) uploadBtn.textContent = "上传并替换";
}

async function loadManualMeta() {
  const r = await api("/api/manual");
  if (r.status === 401) return showLogin();
  if (!r.ok) return null;
  state.manualMeta = r.data || { exists: false };
  const btn = $("btn-doc-download");
  if (btn) {
    btn.title = state.manualMeta.exists
      ? `下载：${state.manualMeta.filename}（${fmtBytesCompact(state.manualMeta.size_bytes)}）`
      : "暂未上传使用文档";
  }
  if (state.user && state.user.role === "admin") {
    renderAdminManual();
  }
  return state.manualMeta;
}

// ---------- Admin 7-Day Historical Performance Curves ----------

function fmtBytesCompact(bytes) {
  const n = Number(bytes || 0);
  if (n >= 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB`;
  if (n >= 1024) return `${(n / 1024).toFixed(0)} KB`;
  return `${n} B`;
}

function renderHistorySvgChart(chartId, boxId, points, seriesDefs, opts = {}) {
  const box = $(boxId);
  if (!box) return;
  const rect = box.getBoundingClientRect();
  const W = Math.max(220, Math.round(rect.width || 320));
  const H = Math.max(150, Math.round(rect.height || 180));
  const padL = 36;
  const padR = 10;
  const padT = 8;
  const padB = 20;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;

  const validPoints = (points || []).filter((pt) => seriesDefs.some((s) => typeof pt[s.key] === "number" && Number.isFinite(pt[s.key])));
  if (!validPoints.length) {
    box.innerHTML = `<div class="chart-empty">所选时段暂无历史采样</div>`;
    state.historyChartData[chartId] = null;
    return;
  }

  const startTs = Number(opts.startTs ?? validPoints[0].ts);
  const endTs = Number(opts.endTs ?? validPoints[validPoints.length - 1].ts);
  const xSpan = Math.max(1, endTs - startTs);
  const bucketSec = Number(opts.bucketSec || 10);
  const sampleInterval = Number(opts.sampleInterval || 10);
  const gapBreakSec = Math.max(bucketSec * 3, 90);
  const showPeaks = bucketSec > sampleInterval;

  let dataMax = 0;
  for (const pt of validPoints) {
    for (const s of seriesDefs) {
      const v = pt[s.key];
      if (typeof v === "number" && Number.isFinite(v) && v > dataMax) dataMax = v;
      if (showPeaks && s.peakKey) {
        const pv = pt[s.peakKey];
        if (typeof pv === "number" && Number.isFinite(pv) && pv > dataMax) dataMax = pv;
      }
    }
  }
  const yMin = opts.yMin !== undefined ? opts.yMin : 0;
  const yMax = opts.fixedMax !== undefined ? opts.fixedMax : niceMax(dataMax, opts.fallbackMax || 100, opts.minStep || 1);
  const ySpan = Math.max(0.001, yMax - yMin);

  const xAtTs = (ts) => padL + Math.max(0, Math.min(1, (ts - startTs) / xSpan)) * plotW;
  const yAt = (v) => padT + plotH - ((Math.max(yMin, Math.min(yMax, v)) - yMin) / ySpan) * plotH;

  let gridHtml = "";
  for (let g = 0; g <= 3; g++) {
    const val = yMin + (ySpan * g) / 3;
    const y = yAt(val).toFixed(1);
    const lbl = val >= 100 ? Math.round(val) : (Number.isInteger(val) ? val : val.toFixed(1));
    gridHtml += `<line x1="${padL}" y1="${y}" x2="${W - padR}" y2="${y}" stroke="#e7edf3" stroke-width="1" />`;
    gridHtml += `<text x="${padL - 5}" y="${Number(y) + 3}" text-anchor="end" fill="#64748b" font-size="9.5">${lbl}</text>`;
  }

  const tickCount = 4;
  for (let t = 0; t <= tickCount; t++) {
    const ts = startTs + (xSpan * t) / tickCount;
    const x = xAtTs(ts).toFixed(1);
    const anchor = t === 0 ? "start" : (t === tickCount ? "end" : "middle");
    gridHtml += `<text x="${x}" y="${H - 4}" text-anchor="${anchor}" fill="#64748b" font-size="9.5">${esc(fmtAxisTick(ts, xSpan))}</text>`;
  }

  const buildSegments = (key) => {
    const segs = [];
    let cur = [];
    let prevTs = null;
    for (const pt of validPoints) {
      const v = pt[key];
      if (typeof v !== "number" || !Number.isFinite(v)) {
        if (cur.length) { segs.push(cur); cur = []; }
        prevTs = null;
        continue;
      }
      if (prevTs !== null && (pt.ts - prevTs) > gapBreakSec) {
        if (cur.length) segs.push(cur);
        cur = [];
      }
      cur.push({ x: xAtTs(pt.ts), y: yAt(v), v, ts: pt.ts });
      prevTs = pt.ts;
    }
    if (cur.length) segs.push(cur);
    return segs;
  };

  let seriesHtml = "";
  const baseY = (padT + plotH).toFixed(1);
  for (const s of seriesDefs) {
    if (showPeaks && s.peakKey) {
      for (const seg of buildSegments(s.peakKey)) {
        if (seg.length >= 2) {
          const pPath = seg.map((c, idx) => `${idx === 0 ? "M" : "L"}${c.x.toFixed(1)},${c.y.toFixed(1)}`).join(" ");
          seriesHtml += `<path d="${pPath}" fill="none" stroke="${s.color}" stroke-opacity="0.45" stroke-width="1.1" stroke-dasharray="3,2.5" />`;
        }
      }
    }
    for (const seg of buildSegments(s.key)) {
      if (seg.length >= 2) {
        const linePath = seg.map((c, idx) => `${idx === 0 ? "M" : "L"}${c.x.toFixed(1)},${c.y.toFixed(1)}`).join(" ");
        if (s.area) {
          const areaPath = `${linePath} L${seg[seg.length - 1].x.toFixed(1)},${baseY} L${seg[0].x.toFixed(1)},${baseY} Z`;
          seriesHtml += `<path d="${areaPath}" fill="${s.color}" fill-opacity="0.11" stroke="none" />`;
        }
        seriesHtml += `<path d="${linePath}" fill="none" stroke="${s.color}" stroke-width="1.7" stroke-linejoin="round" stroke-linecap="round" />`;
      } else if (seg.length === 1) {
        seriesHtml += `<circle cx="${seg[0].x.toFixed(1)}" cy="${seg[0].y.toFixed(1)}" r="2.2" fill="${s.color}" />`;
      }
    }
  }

  box.innerHTML = `
    <svg class="chart-svg hist-chart-svg" viewBox="0 0 ${W} ${H}" data-hist-chart-id="${esc(chartId)}">
      ${gridHtml}
      ${seriesHtml}
      <rect class="chart-brush-rect hidden" x="0" y="${padT}" width="0" height="${plotH}" fill="#4f46e5" fill-opacity="0.14" stroke="#4f46e5" stroke-width="1" />
      <line class="hist-crosshair hidden" x1="0" y1="${padT}" x2="0" y2="${padT + plotH}" stroke="#64748b" stroke-width="1" stroke-dasharray="3,3" />
    </svg>
  `;

  state.historyChartData[chartId] = {
    points: validPoints,
    seriesDefs,
    padL,
    padR,
    plotW,
    W,
    startTs,
    endTs,
    xSpan,
    bucketSec,
    sampleInterval,
    unit: opts.unit || "",
  };
}

function renderAllHistoryCharts(data) {
  if (!data) return;
  const { points = [], summary = {}, hardware = {}, start_ts, end_ts, bucket_seconds = 10, sample_interval_seconds = 10, raw_count = 0, db_coverage = {}, retention_days = 7 } = data;
  const isCustom = Boolean(state.historyCustomRange);

  document.querySelectorAll("#history-range-bar .seg-btn").forEach((btn) => {
    btn.classList.toggle("active", !isCustom && Number(btn.dataset.hours) === state.historyHours);
  });
  const resetBtn = $("btn-hist-reset-zoom");
  if (resetBtn) resetBtn.classList.toggle("hidden", !isCustom && !state.historyZoomStack.length);

  if (start_ts && end_ts) {
    const sEl = $("hist-start");
    const eEl = $("hist-end");
    if (sEl && (!state.dtPicker || state.dtPicker.targetId !== "hist-start")) sEl.value = toLocalInputValue(new Date(start_ts * 1000));
    if (eEl && (!state.dtPicker || state.dtPicker.targetId !== "hist-end")) eEl.value = toLocalInputValue(new Date(end_ts * 1000));
    syncHistDateDisplays();
  }

  const metaEl = $("history-meta-bar");
  if (metaEl) {
    const covTxt = db_coverage.first_ts
      ? `历史库已记录 ${fmtDateTime(db_coverage.first_ts)} ~ ${fmtDateTime(db_coverage.last_ts)}（共 ${db_coverage.total_samples} 点，占 ${fmtBytesCompact(db_coverage.db_size_bytes)}）`
      : `历史库暂未累积采样（每 ${sample_interval_seconds} 秒持久化，自动保留 ${retention_days} 天）`;
    const bucketTxt = bucket_seconds > sample_interval_seconds
      ? `当前窗口聚合 ${bucket_seconds}s/点（虚线为桶内峰值，拖拽任意曲线可放大至 10s 原始点）`
      : `当前窗口为 ${sample_interval_seconds}s 原始采样（${raw_count} 点）`;
    metaEl.innerHTML = `<span>${esc(covTxt)}</span><span>${esc(bucketTxt)}</span>`;
  }

  const common = { startTs: start_ts, endTs: end_ts, bucketSec: bucket_seconds, sampleInterval: sample_interval_seconds };
  const isAgg = bucket_seconds > sample_interval_seconds;

  // 1. GPU
  const gpuDefs = [{ key: "gpu_util", peakKey: "gpu_util_max", label: "GPU 均值", peakLabel: "峰值", color: "#059669", area: true }];
  $("hist-val-gpu").textContent = typeof summary.gpu_util_avg === "number" ? `均值 ${summary.gpu_util_avg}%` : "--";
  $("hist-sub-gpu").textContent = typeof summary.gpu_util_max === "number" ? `峰值 ${summary.gpu_util_max}% · ${hardware.gpu_name || "GPU"}` : "--";
  renderHistorySvgChart("hist-gpu", "hist-box-gpu", points, gpuDefs, { ...common, fixedMax: 100, unit: "%" });
  renderLegend("hist-leg-gpu", isAgg ? [{ label: "虚线=峰值", color: "#059669" }] : []);

  // 2. CPU
  const cpuDefs = [{ key: "cpu_pct", peakKey: "cpu_pct_max", label: "CPU 均值", peakLabel: "峰值", color: "#0284c7", area: true }];
  $("hist-val-cpu").textContent = typeof summary.cpu_pct_avg === "number" ? `均值 ${summary.cpu_pct_avg}%` : "--";
  $("hist-sub-cpu").textContent = typeof summary.cpu_pct_max === "number" ? `峰值 ${summary.cpu_pct_max}% · ${hardware.cpu_count || "-"} 核` : "--";
  renderHistorySvgChart("hist-cpu", "hist-box-cpu", points, cpuDefs, { ...common, fixedMax: 100, unit: "%" });
  renderLegend("hist-leg-cpu", isAgg ? [{ label: "虚线=峰值", color: "#0284c7" }] : []);

  // 3. Temp
  const tempDefs = [
    { key: "cpu_temp", peakKey: "cpu_temp_max", label: "CPU", color: "#2563eb", area: false },
    { key: "gpu_temp", peakKey: "gpu_temp_max", label: "GPU", color: "#d97706", area: false },
  ];
  const tParts = [];
  if (typeof summary.cpu_temp_avg === "number") tParts.push(`CPU ${summary.cpu_temp_avg}°C`);
  if (typeof summary.gpu_temp_avg === "number") tParts.push(`GPU ${summary.gpu_temp_avg}°C`);
  $("hist-val-temp").textContent = tParts.length ? tParts.join(" / ") : "--";
  const tSub = [];
  if (typeof summary.cpu_temp_max === "number") tSub.push(`CPU 峰 ${summary.cpu_temp_max}°C`);
  if (typeof summary.gpu_temp_max === "number") tSub.push(`GPU 峰 ${summary.gpu_temp_max}°C`);
  $("hist-sub-temp").textContent = tSub.join(" · ") || "--";
  renderHistorySvgChart("hist-temp", "hist-box-temp", points, tempDefs, { ...common, yMin: 20, fallbackMax: 90, minStep: 20, unit: "°C" });
  renderLegend("hist-leg-temp", tempDefs);

  // 4. Power
  const powerDefs = [{ key: "gpu_power", peakKey: "gpu_power_max", label: "GPU", peakLabel: "峰值", color: "#7c3aed", area: true }];
  if (hardware.cpu_power_supported) {
    powerDefs.push({ key: "cpu_power", label: "CPU", color: "#059669", area: false });
  }
  $("hist-val-power").textContent = typeof summary.gpu_power_avg === "number" ? `均值 ${summary.gpu_power_avg} W` : "--";
  $("hist-sub-power").textContent = typeof summary.gpu_power_max === "number" ? `峰值 ${summary.gpu_power_max} W` : "GPU 封装功耗";
  renderHistorySvgChart("hist-power", "hist-box-power", points, powerDefs, { ...common, fallbackMax: 40, minStep: 10, unit: " W" });
  renderLegend("hist-leg-power", isAgg ? [{ label: "虚线=峰值", color: "#7c3aed" }] : []);

  // 5. Unified Memory
  const memDefs = [{ key: "mem_pct", label: "统一内存", color: "#4f46e5", area: true }];
  $("hist-val-mem").textContent = typeof summary.mem_pct_avg === "number" ? `均值 ${summary.mem_pct_avg}%` : "--";
  $("hist-sub-mem").textContent = typeof summary.mem_used_gb_max === "number"
    ? `峰值 ${summary.mem_used_gb_max} / ${hardware.mem_total_gb ?? 0} GB`
    : "--";
  renderHistorySvgChart("hist-mem", "hist-box-mem", points, memDefs, { ...common, fixedMax: 100, unit: "%" });
  renderLegend("hist-leg-mem", []);

  // 6. Fan RPM
  const fanDefs = [{ key: "fan_rpm", peakKey: "fan_rpm_max", label: "风扇转速", peakLabel: "峰值", color: "#0d9488", area: true }];
  $("hist-val-fan").textContent = typeof summary.fan_rpm_avg === "number" ? `均值 ${summary.fan_rpm_avg} RPM` : "--";
  $("hist-sub-fan").textContent = typeof summary.fan_rpm_max === "number"
    ? `范围 ${summary.fan_rpm_min ?? "-"}–${summary.fan_rpm_max} RPM`
    : "--";
  renderHistorySvgChart("hist-fan", "hist-box-fan", points, fanDefs, { ...common, fallbackMax: 4000, minStep: 500, unit: " RPM" });
  renderLegend("hist-leg-fan", isAgg ? [{ label: "虚线=峰值", color: "#0d9488" }] : []);
}

async function loadHistoryMetrics() {
  if (state._historyInFlight) return;
  state._historyInFlight = true;
  try {
    let qs = "max_points=720";
    if (state.historyCustomRange) {
      qs += `&start_ts=${Math.floor(state.historyCustomRange.start_ts)}&end_ts=${Math.floor(state.historyCustomRange.end_ts)}`;
    } else {
      qs += `&hours=${state.historyHours}`;
    }
    const r = await api(`/api/admin/metrics/history?${qs}`);
    if (r.status === 401) return showLogin();
    if (!r.ok) {
      toast(formatApiError(r.data, "读取历史监控失败"));
      return;
    }
    state.lastHistoryData = r.data;
    renderAllHistoryCharts(r.data);
  } finally {
    state._historyInFlight = false;
  }
}

function exportHistoryCsv() {
  const data = state.lastHistoryData;
  if (!data || !(data.points || []).length) {
    toast("当前窗口暂无可导出的数据");
    return;
  }
  const cols = [
    "ts", "time", "samples", "gpu_util", "gpu_util_max", "cpu_pct", "cpu_pct_max",
    "gpu_temp", "cpu_temp", "nvme_temp", "gpu_power", "gpu_power_max", "cpu_power",
    "mem_pct", "mem_used_gb", "fan_rpm", "gpu_clock_mhz", "cpu_freq_ghz", "load1",
  ];
  const lines = [cols.join(",")];
  for (const pt of data.points) {
    const row = cols.map((k) => {
      if (k === "time") return `"${fmtFullDateTimeSec(pt.ts)}"`;
      const v = pt[k];
      return (v === null || v === undefined) ? "" : String(v);
    });
    lines.push(row.join(","));
  }
  const blob = new Blob(["\uFEFF" + lines.join("\n")], { type: "text/csv;charset=utf-8;" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  const stamp = new Date();
  const p = (n) => String(n).padStart(2, "0");
  a.href = url;
  a.download = `spark-metrics-${stamp.getFullYear()}${p(stamp.getMonth() + 1)}${p(stamp.getDate())}-${p(stamp.getHours())}${p(stamp.getMinutes())}.csv`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
}

// ---------- Admin Actual Reservation Usage Distribution ----------

function renderUsageDistribution() {
  const data = state.lastUsageData;
  if (!data) return;
  const { summary = {}, by_user = [], daily_buckets = [], records = [] } = data;

  document.querySelectorAll("#usage-range-bar .seg-btn").forEach((btn) => {
    btn.classList.toggle("active", Number(btn.dataset.days) === state.usageDays);
  });
  document.querySelectorAll("#usage-record-filter .seg-btn").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.usageFilter === state.usageRecordFilter);
  });

  $("usage-kpi-actual").textContent = `${summary.total_actual_hours ?? 0} 小时`;
  $("usage-kpi-actual-sub").textContent = `整机实际利用率 ${summary.utilization_pct ?? 0}%`;

  $("usage-kpi-fulfill").textContent = summary.fulfillment_pct !== null && summary.fulfillment_pct !== undefined
    ? `${summary.fulfillment_pct}%`
    : "--";
  $("usage-kpi-fulfill-sub").textContent = `原计划 ${summary.total_planned_hours ?? 0} 小时（已开始预约）`;

  $("usage-kpi-early").textContent = `${summary.early_ended_count ?? 0} / ${summary.idle_reclaim_count ?? 0} 次`;
  $("usage-kpi-early-sub").textContent = `共提前释放 ${summary.released_early_hours ?? 0} 小时 · 开始前取消 ${summary.cancelled_unused_count ?? 0} 次`;

  $("usage-kpi-users").textContent = `${summary.active_users_count ?? 0} 人`;
  $("usage-kpi-users-sub").textContent = `累计实际占用 ${summary.occupied_count ?? 0} 段`;

  // Daily 24h timeline
  const tlEl = $("usage-daily-timeline");
  const bucketsDesc = [...daily_buckets].reverse();
  if (!bucketsDesc.length) {
    tlEl.innerHTML = `<div class="muted fine-print">暂无统计数据</div>`;
  } else {
    tlEl.innerHTML = bucketsDesc.map((b) => {
      const d0 = b.day_start_ts;
      const dSpan = Math.max(1, b.day_end_ts - d0);
      const actSegs = (b.segments || []).map((seg) => {
        const l = Math.max(0, Math.min(100, ((seg.start_ts - d0) / dSpan) * 100));
        const w = Math.max(0.8, Math.min(100 - l, ((seg.end_ts - seg.start_ts) / dSpan) * 100));
        const who = fmtUserDisplay(seg.username, seg.display_name);
        const cls = seg.outcome === "active"
          ? "is-active"
          : (seg.outcome === "idle_reclaim" ? "is-idle" : (["early_end", "force_cancel", "disabled_stop"].includes(seg.outcome) ? "is-early" : ""));
        const tip = `实际占用 · #${seg.id} ${who} · ${fmtShortTime(seg.start_ts)}–${fmtShortTime(seg.end_ts)}（${OUTCOME_LABEL[seg.outcome] || seg.outcome}）`;
        return `<span class="usage-seg-actual ${cls}" data-tip="${esc(tip)}" style="left:${l.toFixed(2)}%;width:${w.toFixed(2)}%"></span>`;
      }).join("");
      const relSegs = (b.released_segments || []).map((seg) => {
        const l = Math.max(0, Math.min(100, ((seg.start_ts - d0) / dSpan) * 100));
        const w = Math.max(0.8, Math.min(100 - l, ((seg.end_ts - seg.start_ts) / dSpan) * 100));
        const who = fmtUserDisplay(seg.username, seg.display_name);
        const tip = `提前释放 · #${seg.id} ${who} · 原计划 ${fmtShortTime(seg.start_ts)}–${fmtShortTime(seg.end_ts)}（${OUTCOME_LABEL[seg.outcome] || seg.outcome}）`;
        return `<span class="usage-seg-released" data-tip="${esc(tip)}" style="left:${l.toFixed(2)}%;width:${w.toFixed(2)}%"></span>`;
      }).join("");
      return `
        <div class="usage-day-row">
          <span class="usage-day-label">${esc(b.label)}</span>
          <div class="usage-day-track">${relSegs}${actSegs}</div>
          <span class="usage-day-hours">${esc(b.actual_hours)}h</span>
        </div>
      `;
    }).join("");
  }

  // Per-user breakdown
  const userEl = $("usage-user-list");
  if (!by_user.length) {
    userEl.innerHTML = `<div class="muted fine-print">该时间范围内暂无预约使用记录</div>`;
  } else {
    const maxActual = Math.max(0.1, ...by_user.map((u) => Number(u.actual_hours || 0)));
    userEl.innerHTML = by_user.map((u) => {
      const pct = Math.max(0, Math.min(100, (Number(u.actual_hours || 0) / maxActual) * 100));
      const label = fmtUserDisplayWithAccount(u.username, u.display_name);
      const flags = [];
      if (u.early_ended_count > 0) flags.push(`提前结束 ${u.early_ended_count}`);
      if (u.idle_reclaim_count > 0) flags.push(`闲置回收 ${u.idle_reclaim_count}`);
      if (u.cancelled_unused_count > 0) flags.push(`未开始取消 ${u.cancelled_unused_count}`);
      return `
        <div class="usage-user-row">
          <div class="usage-user-top">
            <strong>${esc(label)}</strong>
            <span><strong>${esc(u.actual_hours)}h</strong> <span class="muted">/ 计划 ${esc(u.planned_hours)}h（${esc(u.share_pct)}%）</span></span>
          </div>
          <div class="progress-track"><div class="progress-fill" style="width:${pct.toFixed(1)}%"></div></div>
          <div class="usage-user-meta">
            <span>实际占用 ${esc(u.booking_count)} 段${u.released_early_hours > 0 ? ` · 释放 ${esc(u.released_early_hours)}h` : ""}</span>
            <span>${esc(flags.join(" · ") || "全部按计划完成")}</span>
          </div>
        </div>
      `;
    }).join("");
  }

  // Records table
  const tb = $("usage-records-tbody");
  const filtered = records.filter((r) => {
    if (state.usageRecordFilter === "early") {
      return ["early_end", "force_cancel", "idle_reclaim", "disabled_stop"].includes(r.outcome);
    }
    if (state.usageRecordFilter === "occupied") {
      return r.outcome !== "cancelled_unused";
    }
    return true;
  });
  if (!filtered.length) {
    tb.innerHTML = `<tr><td colspan="8" class="muted">暂无匹配明细</td></tr>`;
    return;
  }
  tb.innerHTML = filtered.map((r) => {
    const label = fmtUserDisplayWithAccount(r.username, r.display_name);
    const actualSpanTxt = r.outcome === "cancelled_unused"
      ? `<span class="muted">未开始</span>`
      : (r.outcome === "active"
        ? `${fmtShortDateTime(r.actual_start_ts ?? r.start_ts)} → 进行中`
        : `${fmtShortDateTime(r.actual_start_ts ?? r.start_ts)} → ${fmtShortDateTime(r.actual_end_ts ?? r.end_ts)}`);
    const hrsTxt = r.actual_hours === null || r.actual_hours === undefined
      ? `${r.planned_hours}h / -`
      : `${r.planned_hours}h / <strong>${r.actual_hours}h</strong>`;
    const diffTxt = r.released_early_hours > 0
      ? `<span style="color:#b45309">-${r.released_early_hours}h</span>`
      : "-";
    const curveBtn = r.can_view_metrics
      ? `<button type="button" class="link-btn" data-action="view-res-curve" data-start="${esc(r.actual_start_ts ?? r.start_ts)}" data-end="${esc(r.actual_end_ts ?? r.display_end_ts)}">查看曲线 ›</button>`
      : `<span class="muted fine-print">-</span>`;
    return `
      <tr>
        <td>#${esc(r.id)}</td>
        <td>${esc(label)}</td>
        <td>${fmtShortDateTime(r.start_ts)} → ${fmtShortDateTime(r.end_ts)}</td>
        <td>${actualSpanTxt}</td>
        <td>${hrsTxt}</td>
        <td>${diffTxt}</td>
        <td><span class="badge outcome-${esc(r.outcome)} ${esc(r.status)}">${esc(OUTCOME_LABEL[r.outcome] || r.outcome)}</span></td>
        <td>${curveBtn}</td>
      </tr>
    `;
  }).join("");
}

async function loadUsageDistribution() {
  if (state._usageInFlight) return;
  state._usageInFlight = true;
  try {
    const r = await api(`/api/admin/usage-distribution?days=${state.usageDays}`);
    if (r.status === 401) return showLogin();
    if (!r.ok) {
      toast(formatApiError(r.data, "读取使用分布失败"));
      return;
    }
    state.lastUsageData = r.data;
    renderUsageDistribution();
  } finally {
    state._usageInFlight = false;
  }
}

async function loadOnlineUsers() {
  if (state._onlineInFlight) return;
  state._onlineInFlight = true;
  try {
    const r = await api("/api/admin/online-users");
    if (r.status === 401) return showLogin();
    if (!r.ok) return;
    const { summary = {}, hardware = {}, items = [] } = r.data;
    $("online-stat-count").textContent = `${summary.online_count ?? 0} 人`;
    $("online-stat-total").textContent = `共 ${summary.total_count ?? 0} 个账号`;
    $("online-stat-cpu").textContent = `${summary.total_cpu_cores ?? 0} 核`;
    $("online-stat-cpu-sub").textContent = hardware.cpu_count ? `整机共 ${hardware.cpu_count} 核` : "实时采样";
    $("online-stat-mem").textContent = `${summary.total_mem_gb ?? 0} GB`;
    $("online-stat-mem-sub").textContent = hardware.mem_total_gb ? `整机共 ${hardware.mem_total_gb} GB` : "按 cgroup 统计";

    const filtered = state.onlineFilter === "online" ? items.filter((u) => u.online) : items;
    const tb = $("online-users-tbody");
    if (!filtered.length) {
      tb.innerHTML = `<tr><td colspan="5" class="muted">${state.onlineFilter === "online" ? "当前无在线用户" : "暂无账号"}</td></tr>`;
      return;
    }

    const hostCores = Math.max(1, Number(hardware.cpu_count) || 20);
    tb.innerHTML = filtered.map((u) => {
      const channels = (u.channels || []).length
        ? u.channels.map((c) => `<span class="channel-pill">${esc(c)}</span>`).join("")
        : `<span class="muted">${u.online ? "在线" : "离线"}</span>`;
      const cpuPctHost = Math.max(0, Math.min(100, (Number(u.cpu_cores || 0) / hostCores) * 100));
      const memMax = Number(u.mem_max_gb) || 0;
      const memPct = memMax > 0 ? Math.min(100, (Number(u.mem_gb || 0) / memMax) * 100) : 0;
      const memCls = memPct >= 90 ? "danger" : (memPct >= 75 ? "warn" : "");
      const badges = [
        `<span class="badge ${esc(u.role)}">${u.role === "admin" ? "管理员" : "普通"}</span>`,
        u.is_booked ? `<span class="badge active">预约中</span>` : "",
      ].join(" ");
      const hasCustomDisp = Boolean(u.display_name && u.display_name !== u.username);
      const nameHtml = hasCustomDisp
        ? `<strong>${esc(u.display_name)}</strong> ${badges}<div class="muted fine-print">系统账号 ${esc(u.username)}</div>`
        : `<strong>${esc(u.username)}</strong> ${badges}`;
      return `
        <tr>
          <td>${nameHtml}</td>
          <td><div class="channel-list">${channels}</div></td>
          <td class="meter-cell">
            <div class="meter-top"><span>${esc(u.cpu_cores)} 核</span><span class="muted">${esc(u.cpu_pct)}%</span></div>
            <div class="progress-track"><div class="progress-fill cpu-fill" style="width:${cpuPctHost.toFixed(1)}%"></div></div>
          </td>
          <td class="meter-cell">
            <div class="meter-top"><span>${esc(u.mem_gb)} GB</span><span class="muted">${memMax > 0 ? `/ ${memMax} GB` : ""}</span></div>
            <div class="progress-track"><div class="progress-fill ${memCls}" style="width:${memPct.toFixed(1)}%"></div></div>
          </td>
          <td>${esc(u.tasks)} 进程${u.gpu_procs > 0 ? ` · <strong>${esc(u.gpu_procs)} GPU</strong>` : ""}</td>
        </tr>
      `;
    }).join("");
  } finally {
    state._onlineInFlight = false;
  }
}

function renderAdminUpcoming() {
  const tb = $("admin-upcoming-tbody");
  if (!tb) return;
  const nowSec = getServerNowSec();
  const items = state.upcomingReservations.filter((it) => (it.status === "active" || it.status === "approved") && it.end_ts > nowSec);
  tb.innerHTML = items.length ? items.map((it) => {
    const hrs = ((it.end_ts - it.start_ts) / 3600).toFixed(2);
    const hasCustomDisp = Boolean(it.display_name && it.display_name !== it.username);
    const userHtml = hasCustomDisp
      ? `<strong>${esc(it.display_name)}</strong><div class="muted fine-print">${esc(it.username)}</div>`
      : `<strong>${esc(it.username)}</strong>`;
    const userWithAcct = fmtUserDisplayWithAccount(it.username, it.display_name);
    return `
      <tr>
        <td>#${esc(it.id)}</td>
        <td>${userHtml}</td>
        <td>${fmtDateTime(it.start_ts)}</td>
        <td>${fmtDateTime(it.end_ts)}</td>
        <td>${hrs}h</td>
        <td><span class="badge ${esc(it.status)}">${esc(STATUS_LABEL[it.status] || it.status)}</span></td>
        <td class="cell-purpose" title="${esc(it.purpose || "")}">${esc(it.purpose || "-")}</td>
        <td><button type="button" class="btn danger xs" data-action="force-cancel" data-id="${esc(it.id)}" data-user="${esc(it.username)}" data-user-label="${esc(userWithAcct)}" data-active="${it.status === "active" ? "1" : "0"}">强制取消</button></td>
      </tr>
    `;
  }).join("") : `<tr><td colspan="8" class="muted">当前无有效预约</td></tr>`;
}

function renderAdminUsers() {
  const kw = ($("user-search")?.value || "").trim().toLowerCase();
  const roleFilter = $("user-role-filter")?.value || "all";
  const items = state.adminUsers.filter((u) => {
    if (roleFilter === "admin" && u.role !== "admin") return false;
    if (roleFilter === "user" && u.role !== "user") return false;
    if (roleFilter === "disabled" && !u.disabled) return false;
    if (kw && !`${u.username} ${u.display_name || ""}`.toLowerCase().includes(kw)) return false;
    return true;
  });

  const tb = $("users-tbody");
  if (!items.length) {
    tb.innerHTML = `<tr><td colspan="8" class="muted">没有匹配的账号</td></tr>`;
    return;
  }

  const quotas = state.overview?.quotas || state.publicInfo?.quotas || {};
  const bookedDesc = fmtQuotaDesc(quotas.booked, "16 核 CPU", "100 GB 内存");
  const adminDesc = fmtQuotaDesc(quotas.admin_unbooked, "2 核 CPU", "4 GB 内存");
  const unbookedDesc = fmtQuotaDesc(quotas.user_unbooked, "1 核 CPU", "1 GB 内存");
  const userDefaultSet = new Set(state.groupPolicy?.user_default_groups || ["sparkusers"]);
  const adminExtraSet = new Set(state.groupPolicy?.admin_extra_groups || ["sudo"]);

  tb.innerHTML = items.map((u) => {
    const dq = u.disk_usage || {};
    const sl = u.slice || {};
    const cpuTxt = fmtCpuQuotaSystemd(sl.CPUQuotaPerSecUSec);
    const memMaxTxt = fmtBytesToGiB(sl.MemoryMax);
    const fallbackTxt = u.is_currently_booked ? bookedDesc : (u.role === "admin" ? adminDesc : unbookedDesc);
    const liveLimit = (cpuTxt !== "-" && memMaxTxt !== "-") ? `${cpuTxt} / ${memMaxTxt}` : fallbackTxt;
    const modeTag = u.is_currently_booked ? `<span class="badge active">预约中</span> ` : "";
    const nextRole = u.role === "admin" ? "user" : "admin";
    const onlineTxt = (u.role === "admin" || u.is_currently_booked)
      ? "-"
      : `${fmtHumanMinutes(u.unbooked_elapsed_minutes)} / ${fmtHumanMinutes(state.unbookedMaxMinutes)}`;
    const nextDisabled = u.disabled ? "0" : "1";
    const hasCustomDisp = Boolean(u.display_name && u.display_name !== u.username);
    const disabledBadge = u.disabled ? ' <span class="badge rejected">禁用</span>' : "";
    const userCellHtml = hasCustomDisp
      ? `<strong>${esc(u.display_name)}</strong>${disabledBadge}<div class="muted fine-print">系统账号 ${esc(u.username)} · UID ${esc(u.uid)}</div>`
      : `<strong>${esc(u.username)}</strong>${disabledBadge}<div class="muted fine-print">UID ${esc(u.uid)}</div>`;
    const uGroups = Array.isArray(u.groups) ? u.groups : [];
    const primaryTitle = u.primary_group ? `主组：${u.primary_group}` : "";
    const groupsHtml = uGroups.length
      ? `<div class="group-pill-list" title="${esc(primaryTitle)}">${uGroups.map((gn) => {
        let cls = "group-pill";
        if (adminExtraSet.has(gn)) cls += " group-pill-priv";
        else if (userDefaultSet.has(gn)) cls += " group-pill-base";
        else if (gn === "docker" || gn === "adm") cls += " group-pill-warn";
        return `<span class="${cls}">${esc(gn)}</span>`;
      }).join("")}</div>`
      : `<span class="muted fine-print" title="${esc(primaryTitle)}">仅主组</span>`;
    return `
      <tr>
        <td>${userCellHtml}</td>
        <td><span class="badge ${esc(u.role)}">${u.role === "admin" ? "管理员" : "普通用户"}</span></td>
        <td>${groupsHtml}</td>
        <td>${modeTag}<span class="muted">${esc(liveLimit)}</span></td>
        <td>${esc(dq.used_gb ?? 0)} / ${esc(u.disk_quota_gb)} GB</td>
        <td>${esc(u.booked_hours)}h</td>
        <td>${esc(onlineTxt)}</td>
        <td class="ops">
          <button type="button" class="btn ghost xs" data-action="display-name" data-username="${esc(u.username)}" data-display-name="${esc(u.display_name || "")}">昵称</button>
          <button type="button" class="btn ghost xs" data-action="groups" data-username="${esc(u.username)}">用户组</button>
          <button type="button" class="btn ghost xs" data-action="role" data-username="${esc(u.username)}" data-role="${nextRole}">${nextRole === "admin" ? "设管理员" : "降普通"}</button>
          <button type="button" class="btn ghost xs" data-action="password" data-username="${esc(u.username)}">改密</button>
          <button type="button" class="btn ghost xs" data-action="quota" data-username="${esc(u.username)}" data-quota="${esc(u.disk_quota_gb)}">磁盘</button>
          <button type="button" class="btn ${u.disabled ? "primary" : "danger"} xs" data-action="lock" data-username="${esc(u.username)}" data-disabled="${nextDisabled}">${u.disabled ? "启用" : "禁用"}</button>
        </td>
      </tr>
    `;
  }).join("");
}

async function loadAuditSummary() {
  const r = await api("/api/admin/audit/summary");
  if (r.status === 401) return showLogin();
  if (!r.ok) return;
  const items = r.data.items || [];
  const tb = $("audit-summary-tbody");
  tb.innerHTML = items.length ? items.map((it) => {
    const label = it.display_name && it.display_name !== it.actor ? `${it.display_name} (${it.actor})` : it.actor;
    const roleLabel = it.role === "admin" ? "管理员" : (it.role === "system" ? "系统" : "普通用户");
    const actLabel = AUDIT_ACTION_LABEL[it.last_action] || it.last_action;
    return `
      <tr class="audit-row-clickable" data-action="open-audit-actor" data-actor="${esc(it.actor)}" data-label="${esc(label)}">
        <td><strong>${esc(label)}</strong> <span class="badge ${esc(it.role)}">${esc(roleLabel)}</span></td>
        <td>${fmtDateTime(it.last_ts)}</td>
        <td>${esc(actLabel)}${it.last_target ? ` <span class="muted">· ${esc(it.last_target)}</span>` : ""}</td>
        <td>${esc(it.total_count)} 条</td>
        <td><button type="button" class="link-btn" data-action="open-audit-actor" data-actor="${esc(it.actor)}" data-label="${esc(label)}">查看明细 ›</button></td>
      </tr>
    `;
  }).join("") : `<tr><td colspan="5" class="muted">暂无审计日志</td></tr>`;
}

async function openAuditActorModal(actor, label) {
  $("audit-detail-title").textContent = `${label} 的操作记录`;
  $("audit-detail-tbody").innerHTML = `<tr><td colspan="4" class="muted">加载中…</td></tr>`;
  $("modal-audit-detail").classList.remove("hidden");
  const r = await api(`/api/admin/audit/by-actor/${encodeURIComponent(actor)}?limit=150`);
  if (!r.ok) {
    $("audit-detail-tbody").innerHTML = `<tr><td colspan="4" class="muted">${esc(formatApiError(r.data, "加载失败"))}</td></tr>`;
    return;
  }
  const items = r.data.items || [];
  $("audit-detail-tbody").innerHTML = items.length ? items.map((a) => `
    <tr>
      <td>${fmtDateTime(a.ts)}</td>
      <td title="${esc(a.action)}">${esc(AUDIT_ACTION_LABEL[a.action] || a.action)}</td>
      <td>${esc(a.target || "-")}</td>
      <td class="cell-purpose" title="${esc(a.detail || "")}">${esc(a.detail || "-")}</td>
    </tr>
  `).join("") : `<tr><td colspan="4" class="muted">暂无记录</td></tr>`;
}

async function loadAdmin() {
  const [rp, ru, rg, rn, rnc] = await Promise.all([
    api("/api/admin/pending"),
    api("/api/admin/users"),
    api("/api/admin/groups"),
    api("/api/admin/notifications"),
    api("/api/admin/notify-config"),
  ]);
  if (rp.status === 401 || ru.status === 401) return showLogin();

  if (rg.ok) {
    state.systemGroups = rg.data.groups || [];
    if (rg.data.policy) state.groupPolicy = rg.data.policy;
  }

  if (rp.ok) {
    const items = rp.data.items || [];
    $("admin-pending-title").textContent = `待审批超 ${state.limitHoursNormal} 小时申请`;
    $("pending-tbody").innerHTML = items.length ? items.map((it) => {
      const hrs = ((it.end_ts - it.start_ts) / 3600).toFixed(2);
      const hasCustomDisp = Boolean(it.display_name && it.display_name !== it.username);
      const userHtml = hasCustomDisp
        ? `<strong>${esc(it.display_name)}</strong><div class="muted fine-print">${esc(it.username)}</div>`
        : `<strong>${esc(it.username)}</strong>`;
      return `
        <tr>
          <td>#${esc(it.id)}</td>
          <td>${userHtml}</td>
          <td>${fmtDateTime(it.start_ts)}</td>
          <td>${fmtDateTime(it.end_ts)}</td>
          <td>${hrs}h</td>
          <td>${esc(it.purpose || "-")}</td>
          <td class="ops">
            <button type="button" class="btn primary xs" data-action="approve" data-id="${esc(it.id)}">批准</button>
            <button type="button" class="btn danger xs" data-action="reject" data-id="${esc(it.id)}">驳回</button>
          </td>
        </tr>
      `;
    }).join("") : `<tr><td colspan="7" class="muted">暂无待审批申请</td></tr>`;
  }
  renderAdminUpcoming();
  if (ru.ok) {
    state.adminUsers = ru.data.items || [];
    renderAdminUsers();
  }
  if (rnc.ok) {
    const dt = rnc.data.dingtalk || {};
    $("dingtalk-status").textContent = `状态：${dt.active ? "已启用" : "未启用（仅记录日志）"} · Webhook：${dt.webhook_configured ? "已配置" : "未填写"} · 加签：${dt.secret_configured ? "已配置" : "未填写"}`;
  }
  if (rn.ok) {
    const items = rn.data.items || [];
    $("notif-tbody").innerHTML = items.length ? items.map((n) => `
      <tr>
        <td>${fmtDateTime(n.ts)}</td>
        <td>${esc(EVENT_TYPE_LABEL[n.event_type] || n.event_type)}</td>
        <td>${esc(n.target_user ? fmtUserDisplayWithAccount(n.target_user, n.target_display_name) : "-")}</td>
        <td>${n.sent ? "已发送" : esc(NOTIF_RESP_LABEL[n.response] || n.response)}</td>
        <td>${esc(n.title)}</td>
      </tr>
    `).join("") : `<tr><td colspan="5" class="muted">暂无记录</td></tr>`;
  }
  await Promise.all([loadOnlineUsers(), loadAuditSummary()]);
}

// ---------- Actions ----------

async function cancelRes(id, isActive, extraMsg = "") {
  const msg = extraMsg || (isActive
    ? "该预约正在进行中，提前结束将立即收回 GPU 权限并恢复默认限制。确定吗？"
    : "确定要取消这条预约吗？");
  if (!confirm(msg)) return;
  const r = await api(`/api/reservations/${encodeURIComponent(id)}/cancel`, { method: "POST" });
  if (r.ok) {
    toast(isActive ? "预约已结束并释放资源" : "预约已取消");
    refreshAll();
  } else {
    toast(formatApiError(r.data, "取消失败"));
  }
}

async function submitReservation(payload) {
  const r = await api("/api/reservations", { method: "POST", body: JSON.stringify(payload) });
  if (r.status === 409 && r.data.requires_double_confirm) {
    state.pendingBooking = payload;
    state.pendingConfirmInfo = r.data;
    $("confirm1-title").textContent = `超出 ${r.data.limit_hours} 小时免审批上限（第 1/2 次确认）`;
    $("confirm1-body").innerHTML = `
      <p>当前在约：<strong>${esc(r.data.current_hours)} 小时</strong> · 本次新增：<strong>${esc(r.data.request_hours)} 小时</strong></p>
      <p>累计：<strong style="color:#b91c1c">${esc(r.data.total_hours)} 小时</strong>（超 ${esc(r.data.limit_hours)} 小时免审批上限）</p>
      <p>是否继续申请管理员审批？</p>
    `;
    $("modal-confirm1").classList.remove("hidden");
    return;
  }
  const msgEl = $("book-msg");
  msgEl.classList.remove("hidden", "ok", "err");
  if (r.ok) {
    const st = r.data.reservation.status;
    $("book-purpose").value = "";
    $("modal-day-detail").classList.add("hidden");
    state.openDetailDate = null;
    state.dragState = null;
    setDefaultBookTimes();
    toast(st === "pending_approval" ? "已提交审批，批准后生效。" : `预约成功（${STATUS_LABEL[st] || st}）`);
    refreshAll();
  } else {
    msgEl.classList.add("err");
    msgEl.textContent = formatApiError(r.data, "提交失败");
  }
}

async function approveRes(id) {
  const r = await api(`/api/admin/reservations/${encodeURIComponent(id)}/approve`, { method: "POST" });
  toast(r.ok ? "已批准" : formatApiError(r.data, "操作失败"));
  refreshAll();
}
async function rejectRes(id) {
  const reason = prompt("请输入驳回原因：", "时段紧张，建议调整时间");
  if (reason === null) return;
  const r = await api(`/api/admin/reservations/${encodeURIComponent(id)}/reject`, { method: "POST", body: JSON.stringify({ reason }) });
  toast(r.ok ? "已驳回" : formatApiError(r.data, "操作失败"));
  refreshAll();
}
async function toggleRole(username, role) {
  const baseGroups = (state.groupPolicy?.user_default_groups || ["sparkusers"]).join(", ");
  const adminGroups = (state.groupPolicy?.admin_extra_groups || ["sudo"]).join(", ");
  const tip = role === "admin"
    ? `确认将 ${username} 设为管理员？\n将自动同步加入 ${baseGroups} 与 ${adminGroups} 组（不影响运行中任务，新登录生效）。`
    : `确认将 ${username} 降为普通用户？\n将确保在 ${baseGroups} 组并移出 ${adminGroups} 组（不影响运行中任务，新登录生效）。`;
  if (!confirm(tip)) return;
  const r = await api(`/api/admin/users/${encodeURIComponent(username)}/role`, { method: "POST", body: JSON.stringify({ role }) });
  if (r.ok) {
    const note = r.data.group_note ? `（用户组提示：${r.data.group_note}）` : "";
    toast(`角色与用户组已更新${note}`);
  } else {
    toast(formatApiError(r.data, "操作失败"));
  }
  refreshAll();
}
async function resetPw(username) {
  const pw = prompt(`请输入 ${username} 的新密码（至少 6 位）：`);
  if (pw === null) return;
  if (pw.length < 6) { toast("密码至少 6 位"); return; }
  const r = await api(`/api/admin/users/${encodeURIComponent(username)}/password`, { method: "POST", body: JSON.stringify({ password: pw }) });
  toast(r.ok ? "密码已重置" : formatApiError(r.data, "操作失败"));
}
async function editQuota(username, cur) {
  const v = prompt(`设置 ${username} 的个人磁盘空间上限（GB，1-3500）：`, String(cur));
  if (v === null) return;
  const quotaGb = Number(v.trim());
  if (!Number.isInteger(quotaGb) || quotaGb < 1 || quotaGb > 3500) { toast("须为 1–3500 的整数"); return; }
  const r = await api(`/api/admin/users/${encodeURIComponent(username)}/quota`, { method: "POST", body: JSON.stringify({ disk_quota_gb: quotaGb }) });
  toast(r.ok ? "磁盘上限已更新" : formatApiError(r.data, "操作失败"));
  refreshAll();
}
async function toggleLock(username, disabled) {
  if (disabled && !confirm(`确认禁用 ${username}？将同时取消其预约并退出会话。`)) return;
  const r = await api(`/api/admin/users/${encodeURIComponent(username)}/lock`, { method: "POST", body: JSON.stringify({ disabled }) });
  toast(r.ok ? `账号已${disabled ? "禁用" : "启用"}` : formatApiError(r.data, "操作失败"));
  refreshAll();
}

function switchTab(tabName) {
  state.activeTab = tabName;
  document.body.dataset.activeTab = tabName;
  document.querySelectorAll(".tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === tabName));
  document.querySelectorAll(".tab-panel").forEach((p) => p.classList.add("hidden"));
  $(`tab-${tabName}`).classList.remove("hidden");
  $("chart-tooltip").classList.add("hidden");
  if (tabName === "calendar") {
    requestAnimationFrame(() => {
      if (state.lastMetrics) renderAllCharts(state.lastMetrics);
      loadMetrics();
    });
  }
  if (tabName === "mine") { renderMine(); loadMine(); }
  if (tabName === "admin") loadAdmin();
  syncMonitorLoop();
}

function openEditDisplayNameModal(username, currentDisplayName) {
  $("edn-error").classList.add("hidden");
  $("edn-username").value = username;
  $("edn-username-label").textContent = username;
  const disp = String(currentDisplayName || "").trim();
  $("edn-display").value = disp && disp !== username ? disp : "";
  $("modal-edit-display-name").classList.remove("hidden");
  requestAnimationFrame(() => $("edn-display").focus());
}

async function openEditUserGroupsModal(username) {
  const userObj = state.adminUsers.find((u) => u.username === username);
  if (!userObj) return;
  const errEl = $("eug-error");
  if (errEl) errEl.classList.add("hidden");
  $("eug-username").value = username;
  $("eug-username-label").textContent = username;
  $("eug-primary-group").textContent = userObj.primary_group || username;
  $("eug-role-label").textContent = userObj.role === "admin" ? "管理员" : "普通用户";

  if (!state.systemGroups.length) {
    const rg = await api("/api/admin/groups");
    if (rg.ok) {
      state.systemGroups = rg.data.groups || [];
      if (rg.data.policy) state.groupPolicy = rg.data.policy;
    }
  }

  const curGroups = new Set(Array.isArray(userObj.groups) ? userObj.groups : []);
  const manageableNames = new Set(state.systemGroups.map((g) => g.name));
  const listEl = $("eug-groups-list");

  listEl.innerHTML = state.systemGroups.map((g) => {
    const checked = curGroups.has(g.name) ? " checked" : "";
    let tagHtml = "";
    if (g.is_default_user_group) tagHtml = `<span class="group-tag-base">默认</span>`;
    else if (g.is_default_admin_group) tagHtml = `<span class="group-priv-tag">管理员</span>`;
    else if (g.high_privilege) tagHtml = `<span class="group-warn-tag">高权限</span>`;
    return `
      <label class="group-check-item${g.high_privilege ? " is-high-priv" : ""}">
        <input type="checkbox" name="group" value="${esc(g.name)}"${checked} />
        <div class="group-check-body">
          <div class="group-check-title">
            <code>${esc(g.name)}</code>
            ${tagHtml}
            <span class="group-gid muted">GID ${esc(g.gid)}</span>
          </div>
          <div class="group-check-desc">${esc(g.description || "")}</div>
        </div>
      </label>
    `;
  }).join("") || `<div class="muted fine-print">暂无可管理的用户组</div>`;

  const extraReadonly = [...curGroups].filter((gn) => !manageableNames.has(gn));
  const extraEl = $("eug-extra-readonly");
  if (extraReadonly.length) {
    extraEl.innerHTML = `<span class="muted fine-print">其他保留附加组（不在可编辑列表，保存时保持不变）：</span>${extraReadonly.map((gn) => `<span class="group-pill">${esc(gn)}</span>`).join("")}`;
    extraEl.classList.remove("hidden");
  } else {
    extraEl.classList.add("hidden");
    extraEl.innerHTML = "";
  }

  $("modal-edit-user-groups").classList.remove("hidden");
}

async function submitDisplayNameUpdate(username, displayName) {
  const errEl = $("edn-error");
  const submitBtn = $("edn-submit");
  errEl.classList.add("hidden");
  if (submitBtn) { submitBtn.disabled = true; submitBtn.textContent = "保存中…"; }
  try {
    const r = await api(`/api/admin/users/${encodeURIComponent(username)}/display-name`, {
      method: "POST",
      body: JSON.stringify({ display_name: displayName }),
    });
    if (r.ok) {
      $("modal-edit-display-name").classList.add("hidden");
      const newDisp = r.data.display_name || username;
      if (state.user && state.user.username === username) {
        state.user.display_name = newDisp;
        updateWhoamiBadge();
      }
      toast(newDisp === username ? `已恢复 ${username} 的显示昵称为系统账号名` : `已将 ${username} 的显示昵称更新为 ${newDisp}`);
      refreshAll();
    } else {
      errEl.textContent = formatApiError(r.data, "保存失败");
      errEl.classList.remove("hidden");
    }
  } finally {
    if (submitBtn) { submitBtn.disabled = false; submitBtn.textContent = "保存昵称"; }
  }
}

function closeConfirmModals() {
  $("modal-confirm1").classList.add("hidden");
  $("modal-confirm2").classList.add("hidden");
  state.pendingBooking = null;
}

function openSelfPasswordModal(noticeText = "") {
  const form = $("self-password-form");
  if (form) form.reset();
  const errEl = $("spw-error");
  if (errEl) errEl.classList.add("hidden");
  const mustChange = Boolean(state.user && state.user.must_change_password);
  const cancelBtn = $("spw-cancel");
  if (cancelBtn) cancelBtn.classList.toggle("hidden", mustChange);
  const noticeEl = $("spw-notice");
  if (noticeEl) {
    noticeEl.textContent = noticeText || "修改后将同步更新预约系统、SSH 与 JupyterHub 登录密码。";
  }
  $("modal-self-password").classList.remove("hidden");
  requestAnimationFrame(() => $("spw-old")?.focus());
}

// ---------- Custom 24-Hour Date-Time Picker Popover ----------

let _dtpBackdropGuard = false;

function getDtPickerSelectedDate() {
  if (!state.dtPicker) return new Date(getDefaultBookStartSec() * 1000);
  return parseLocalInputValue($(state.dtPicker.targetId)?.value) || new Date(getDefaultBookStartSec() * 1000);
}

function syncHistDateDisplays() {
  for (const [inputId, dispId] of [["hist-start", "hist-start-display"], ["hist-end", "hist-end-display"]]) {
    const val = $(inputId)?.value || "";
    const out = $(dispId);
    if (!out) continue;
    const m = val.match(/^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2})/);
    out.textContent = m ? `${m[1]} ${m[2]}` : "--";
  }
}

function getDtPickerBounds(dp) {
  const today0 = localMidnight(new Date(getServerNowSec() * 1000));
  if (dp && dp.mode === "history") {
    const retDays = Math.max(1, Number(state.lastHistoryData?.retention_days || 7));
    return {
      minDate0: addDays(today0, -(retDays + 1)),
      maxDate0: today0,
    };
  }
  return {
    minDate0: today0,
    maxDate0: localMidnight(new Date(getMaxAllowedTs() * 1000)),
  };
}

function renderDateTimePickerCalendar() {
  const dp = state.dtPicker;
  if (!dp) return;
  const sel = getDtPickerSelectedDate();
  const today0 = localMidnight(new Date(getServerNowSec() * 1000));
  const { minDate0, maxDate0 } = getDtPickerBounds(dp);
  const p = (n) => String(n).padStart(2, "0");

  $("dtp-month-label").textContent = `${dp.viewYear} 年 ${dp.viewMonth + 1} 月`;
  const firstOfMonth = new Date(dp.viewYear, dp.viewMonth, 1);
  const startOffset = firstOfMonth.getDay();
  const gridStart = new Date(dp.viewYear, dp.viewMonth, 1 - startOffset);

  const cells = [];
  for (let i = 0; i < 42; i++) {
    const dt = new Date(gridStart.getFullYear(), gridStart.getMonth(), gridStart.getDate() + i);
    const d0 = localMidnight(dt);
    const outMonth = dt.getMonth() !== dp.viewMonth;
    const isToday = isSameDay(d0, today0);
    const isSel = isSameDay(d0, sel);
    const disabled = d0 < minDate0 || d0 > maxDate0;
    const cls = [
      "dtp-day",
      outMonth ? "is-out-month" : "",
      isToday ? "is-today" : "",
      isSel ? "is-selected" : "",
    ].filter(Boolean).join(" ");
    const dateVal = `${dt.getFullYear()}-${p(dt.getMonth() + 1)}-${p(dt.getDate())}`;
    cells.push(`<button type="button" class="${cls}" data-date="${dateVal}"${disabled ? " disabled" : ""}>${dt.getDate()}</button>`);
  }
  $("dtp-days").innerHTML = cells.join("");

  // Disable month navigation outside allowed year-month span
  const minYm = minDate0.getFullYear() * 12 + minDate0.getMonth();
  const maxYm = maxDate0.getFullYear() * 12 + maxDate0.getMonth();
  const curYm = dp.viewYear * 12 + dp.viewMonth;
  $("dtp-prev-month").disabled = curYm <= minYm;
  $("dtp-next-month").disabled = curYm >= maxYm;
}

function renderDateTimePickerTimeCols(scrollIntoView = false) {
  const dp = state.dtPicker;
  if (!dp) return;
  const sel = getDtPickerSelectedDate();
  const curH = sel.getHours();
  const curM = sel.getMinutes();
  const p = (n) => String(n).padStart(2, "0");

  $("dtp-preview").textContent = `${sel.getFullYear()}-${p(sel.getMonth() + 1)}-${p(sel.getDate())} ${p(curH)}:${p(curM)}`;
  document.querySelectorAll("#dtp-min-shortcuts .dtp-min-chip").forEach((btn) => {
    btn.classList.toggle("is-selected", Number(btn.dataset.min) === curM);
  });

  const hoursEl = $("dtp-hours");
  const minsEl = $("dtp-minutes");
  if (!hoursEl.childElementCount) {
    hoursEl.innerHTML = Array.from({ length: 24 }, (_, h) => (
      `<button type="button" class="dtp-time-item" role="option" data-hour="${h}">${p(h)}</button>`
    )).join("");
  }
  if (!minsEl.childElementCount) {
    minsEl.innerHTML = Array.from({ length: 60 }, (_, m) => (
      `<button type="button" class="dtp-time-item" role="option" data-minute="${m}">${p(m)}</button>`
    )).join("");
  }

  hoursEl.querySelectorAll(".dtp-time-item").forEach((btn) => {
    const active = Number(btn.dataset.hour) === curH;
    btn.classList.toggle("is-selected", active);
    btn.setAttribute("aria-selected", active ? "true" : "false");
  });
  minsEl.querySelectorAll(".dtp-time-item").forEach((btn) => {
    const active = Number(btn.dataset.minute) === curM;
    btn.classList.toggle("is-selected", active);
    btn.setAttribute("aria-selected", active ? "true" : "false");
  });

  if (scrollIntoView) {
    const hBtn = hoursEl.querySelector(`.dtp-time-item[data-hour="${curH}"]`);
    const mBtn = minsEl.querySelector(`.dtp-time-item[data-minute="${curM}"]`);
    if (hBtn) hoursEl.scrollTop = Math.max(0, hBtn.offsetTop - hoursEl.clientHeight / 2 + hBtn.offsetHeight / 2);
    if (mBtn) minsEl.scrollTop = Math.max(0, mBtn.offsetTop - minsEl.clientHeight / 2 + mBtn.offsetHeight / 2);
  }
}

function positionDateTimePicker(triggerEl) {
  const pop = $("dt-picker-popover");
  if (!pop || !triggerEl) return;
  const tr = triggerEl.getBoundingClientRect();
  const pw = pop.offsetWidth || 382;
  const ph = pop.offsetHeight || 312;
  const pad = 12;

  let left = tr.left;
  if (left + pw > window.innerWidth - pad) left = window.innerWidth - pw - pad;
  if (left < pad) left = pad;

  let top = tr.top - ph - 8;
  if (top < pad) {
    top = tr.bottom + 8;
    if (top + ph > window.innerHeight - pad) {
      top = Math.max(pad, window.innerHeight - ph - pad);
    }
  }
  pop.style.left = `${Math.round(left)}px`;
  pop.style.top = `${Math.round(top)}px`;
}

function openDateTimePicker(targetId, triggerEl) {
  if (state.dtPicker && state.dtPicker.targetId === targetId) {
    closeDateTimePicker({ confirm: true });
    return;
  }
  closeDateTimePicker({ confirm: true });
  const mode = triggerEl?.dataset?.dtMode || "booking";
  const cur = parseLocalInputValue($(targetId)?.value) || new Date((mode === "history" ? getServerMinuteFloorSec() : getDefaultBookStartSec()) * 1000);
  state.dtPicker = {
    targetId,
    mode,
    viewYear: cur.getFullYear(),
    viewMonth: cur.getMonth(),
    prevVal: $(targetId)?.value || "",
    prevStart: $("book-start").value,
    prevEnd: $("book-end").value,
  };
  document.querySelectorAll(".dt-trigger-btn").forEach((b) => {
    const active = b.dataset.dtTarget === targetId;
    b.classList.toggle("is-open", active);
    b.setAttribute("aria-expanded", active ? "true" : "false");
  });
  const titleMap = {
    "book-start": "选择开始时间",
    "book-end": "选择结束时间",
    "hist-start": "选择历史开始时间",
    "hist-end": "选择历史结束时间",
  };
  $("dtp-title").textContent = titleMap[targetId] || "选择时间";
  $("dtp-now-btn").classList.toggle("hidden", targetId !== "book-start" && targetId !== "hist-end");
  $("dt-picker-popover").classList.remove("hidden");
  renderDateTimePickerCalendar();
  renderDateTimePickerTimeCols(true);
  positionDateTimePicker(triggerEl);
}

function applyDateTimePickerValue(dateObj) {
  const dp = state.dtPicker;
  if (!dp) return;
  if (dp.mode === "history") {
    $(dp.targetId).value = toLocalInputValue(dateObj);
    dp.viewYear = dateObj.getFullYear();
    dp.viewMonth = dateObj.getMonth();
    syncHistDateDisplays();
    renderDateTimePickerCalendar();
    renderDateTimePickerTimeCols(false);
    return;
  }
  const maxTs = getMaxAllowedTs();
  const minBookSec = Math.max(15, Number(state.overview?.policy?.min_booking_minutes) || 15) * 60;
  const prevS = parseLocalInputValue($("book-start").value);
  const prevE = parseLocalInputValue($("book-end").value);
  const prevDurSec = (prevS && prevE && prevE > prevS)
    ? Math.max(minBookSec, Math.floor((prevE.getTime() - prevS.getTime()) / 1000))
    : 7200;

  $(dp.targetId).value = toLocalInputValue(dateObj);
  if (dp.targetId === "book-start") {
    const newStartSec = Math.floor(dateObj.getTime() / 1000);
    const curEndSec = prevE ? Math.floor(prevE.getTime() / 1000) : 0;
    if (curEndSec <= newStartSec) {
      const nextEndSec = Math.min(maxTs, newStartSec + prevDurSec);
      $("book-end").value = toLocalInputValue(new Date(nextEndSec * 1000));
    }
  }
  dp.viewYear = dateObj.getFullYear();
  dp.viewMonth = dateObj.getMonth();
  state.bookingFormDirty = true;
  clearBookMsg();
  syncDateTimeDisplays();
  renderTimelineSelection();
  renderDateTimePickerCalendar();
  renderDateTimePickerTimeCols(false);
}

function closeDateTimePicker({ revert = false, confirm = false } = {}) {
  const dp = state.dtPicker;
  if (!dp) return;
  if (dp.mode === "history") {
    if (revert && $(dp.targetId)) {
      $(dp.targetId).value = dp.prevVal || "";
      syncHistDateDisplays();
    }
    $("dt-picker-popover").classList.add("hidden");
    document.querySelectorAll(".dt-trigger-btn").forEach((b) => {
      b.classList.remove("is-open");
      b.setAttribute("aria-expanded", "false");
    });
    state.dtPicker = null;
    return;
  }
  if (revert) {
    $("book-start").value = dp.prevStart;
    $("book-end").value = dp.prevEnd;
    syncDateTimeDisplays();
    renderTimelineSelection();
  } else if (confirm && dp.targetId === "book-start") {
    const chosen = parseLocalInputValue($("book-start").value);
    if (chosen) {
      const today0 = localMidnight(new Date(getServerNowSec() * 1000));
      const lastDay0 = addDays(today0, Math.max(0, (Number(state.maxAdvanceDays) || 14) - 1));
      const chosen0 = localMidnight(chosen);
      const newDateStr = toDateInputValue(chosen0);
      if (chosen0 >= today0 && chosen0 <= lastDay0 && newDateStr !== state.openDetailDate && !$("modal-day-detail").classList.contains("hidden")) {
        state.openDetailDate = newDateStr;
        state.dtPicker = null;
        $("dt-picker-popover").classList.add("hidden");
        document.querySelectorAll(".dt-trigger-btn").forEach((b) => {
          b.classList.remove("is-open");
          b.setAttribute("aria-expanded", "false");
        });
        renderDayDetailModal(newDateStr);
        return;
      }
    }
  }
  $("dt-picker-popover").classList.add("hidden");
  document.querySelectorAll(".dt-trigger-btn").forEach((b) => {
    b.classList.remove("is-open");
    b.setAttribute("aria-expanded", "false");
  });
  state.dtPicker = null;
}

function closeAllModals() {
  closeDateTimePicker();
  document.querySelectorAll(".modal-backdrop").forEach((m) => m.classList.add("hidden"));
  state.pendingBooking = null;
  state.openDetailDate = null;
  state.dragState = null;
}

// ---------- Event Listeners ----------

// Chart hover tooltip delegation
$("charts-grid").addEventListener("mousemove", (e) => {
  const svg = e.target.closest("svg.chart-svg");
  const tip = $("chart-tooltip");
  if (!svg) { tip.classList.add("hidden"); return; }
  const cid = svg.dataset.chartId;
  const cd = state.chartData[cid];
  if (!cd || !cd.points.length) { tip.classList.add("hidden"); return; }
  const rect = svg.getBoundingClientRect();
  const relX = ((e.clientX - rect.left) / Math.max(1, rect.width)) * cd.W;
  const frac = Math.max(0, Math.min(1, (relX - cd.padL) / Math.max(1, cd.plotW)));
  const idx = cd.points.length <= 1 ? 0 : Math.round(frac * (cd.points.length - 1));
  const pt = cd.points[idx];
  const chX = cd.points.length <= 1 ? cd.padL + cd.plotW : cd.padL + (idx / (cd.points.length - 1)) * cd.plotW;
  const ch = svg.querySelector(".chart-crosshair");
  if (ch) {
    ch.setAttribute("x1", chX.toFixed(1));
    ch.setAttribute("x2", chX.toFixed(1));
    ch.classList.remove("hidden");
  }
  const lines = [`<strong>${fmtTimeSec(pt.ts)}</strong>`];
  for (const s of cd.seriesDefs) {
    const v = pt[s.key];
    if (typeof v === "number" && Number.isFinite(v)) {
      lines.push(`${esc(s.label)}：${esc(v)}${esc(cd.unit)}`);
    }
  }
  tip.innerHTML = lines.join("<br/>");
  tip.classList.remove("hidden");
  const tipX = Math.min(window.innerWidth - 180, e.clientX + 14);
  const tipY = Math.max(12, e.clientY - 12);
  tip.style.left = `${tipX}px`;
  tip.style.top = `${tipY}px`;
});
$("charts-grid").addEventListener("mouseleave", () => {
  $("chart-tooltip").classList.add("hidden");
  document.querySelectorAll(".chart-crosshair").forEach((el) => el.classList.add("hidden"));
});

$("monitor-window-bar").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-min]");
  if (!btn) return;
  state.monitorMinutes = Number(btn.dataset.min) || 5;
  loadMetrics();
});
$("btn-monitor-pause").addEventListener("click", () => {
  state.monitorPaused = !state.monitorPaused;
  $("btn-monitor-pause").textContent = state.monitorPaused ? "继续" : "暂停";
  loadMetrics();
  syncMonitorLoop();
});
$("btn-monitor-refresh").addEventListener("click", loadMetrics);

$("admin-subtab-bar").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-subtab]");
  if (!btn) return;
  switchAdminSubtab(btn.dataset.subtab);
});

// History telemetry toolbar & synchronized crosshair + drag zoom
$("history-range-bar").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-hours]");
  if (!btn) return;
  state.historyHours = Number(btn.dataset.hours) || 24;
  state.historyCustomRange = null;
  state.historyZoomStack = [];
  loadHistoryMetrics();
});
$("btn-hist-apply").addEventListener("click", () => {
  const sd = parseLocalInputValue($("hist-start").value);
  const ed = parseLocalInputValue($("hist-end").value);
  if (!sd || !ed || ed <= sd) {
    toast("请选择有效的开始与结束时间");
    return;
  }
  state.historyZoomStack = [];
  state.historyCustomRange = {
    start_ts: Math.floor(sd.getTime() / 1000),
    end_ts: Math.floor(ed.getTime() / 1000),
  };
  loadHistoryMetrics();
});
$("btn-hist-reset-zoom").addEventListener("click", () => {
  if (state.historyZoomStack.length) {
    state.historyCustomRange = state.historyZoomStack.pop();
  } else {
    state.historyCustomRange = null;
  }
  loadHistoryMetrics();
});
$("btn-hist-export").addEventListener("click", exportHistoryCsv);

(function setupHistoryChartInteractions() {
  const grid = $("history-charts-grid");
  if (!grid) return;
  let brush = null;

  const findNearestPoint = (cd, targetTs) => {
    const pts = cd.points || [];
    if (!pts.length) return null;
    let lo = 0;
    let hi = pts.length - 1;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (pts[mid].ts < targetTs) lo = mid + 1;
      else hi = mid;
    }
    if (lo > 0 && Math.abs(pts[lo - 1].ts - targetTs) <= Math.abs(pts[lo].ts - targetTs)) {
      return pts[lo - 1];
    }
    return pts[lo];
  };

  grid.addEventListener("pointerdown", (e) => {
    if (e.button !== 0 && e.pointerType === "mouse") return;
    const svg = e.target.closest("svg.hist-chart-svg");
    if (!svg) return;
    const cd = state.historyChartData[svg.dataset.histChartId];
    if (!cd || !cd.points.length) return;
    const rect = svg.getBoundingClientRect();
    const relX = ((e.clientX - rect.left) / Math.max(1, rect.width)) * cd.W;
    const clampedX = Math.max(cd.padL, Math.min(cd.padL + cd.plotW, relX));
    brush = { svg, cd, startX: clampedX, curX: clampedX, pointerId: e.pointerId };
    try { svg.setPointerCapture(e.pointerId); } catch (_) {}
  });

  grid.addEventListener("pointermove", (e) => {
    const svg = e.target.closest("svg.hist-chart-svg") || (brush ? brush.svg : null);
    const tip = $("chart-tooltip");
    if (!svg) { tip.classList.add("hidden"); return; }
    const cd = state.historyChartData[svg.dataset.histChartId];
    if (!cd || !cd.points.length) { tip.classList.add("hidden"); return; }
    const rect = svg.getBoundingClientRect();
    const relX = ((e.clientX - rect.left) / Math.max(1, rect.width)) * cd.W;
    const clampedX = Math.max(cd.padL, Math.min(cd.padL + cd.plotW, relX));

    if (brush && brush.pointerId === e.pointerId) {
      brush.curX = clampedX;
      const bRect = brush.svg.querySelector(".chart-brush-rect");
      if (bRect) {
        const bx = Math.min(brush.startX, brush.curX);
        const bw = Math.abs(brush.curX - brush.startX);
        bRect.setAttribute("x", bx.toFixed(1));
        bRect.setAttribute("width", bw.toFixed(1));
        bRect.classList.toggle("hidden", bw < 3);
      }
      tip.classList.add("hidden");
      return;
    }

    const frac = Math.max(0, Math.min(1, (clampedX - cd.padL) / Math.max(1, cd.plotW)));
    const hoverTs = cd.startTs + frac * cd.xSpan;
    const pt = findNearestPoint(cd, hoverTs);
    if (!pt) { tip.classList.add("hidden"); return; }

    // Sync crosshair across all 6 history charts
    grid.querySelectorAll("svg.hist-chart-svg").forEach((otherSvg) => {
      const oCd = state.historyChartData[otherSvg.dataset.histChartId];
      const ch = otherSvg.querySelector(".hist-crosshair");
      if (!oCd || !ch) return;
      const ox = oCd.padL + Math.max(0, Math.min(1, (pt.ts - oCd.startTs) / oCd.xSpan)) * oCd.plotW;
      ch.setAttribute("x1", ox.toFixed(1));
      ch.setAttribute("x2", ox.toFixed(1));
      ch.classList.remove("hidden");
    });

    const header = pt.samples > 1 && pt.ts_end > pt.ts_start
      ? `<strong>${fmtShortDateTime(pt.ts_start)} – ${fmtShortTime(pt.ts_end)}</strong> <span style="opacity:.75">(${pt.samples}点)</span>`
      : `<strong>${fmtFullDateTimeSec(pt.ts)}</strong>`;
    const lines = [header];
    for (const s of cd.seriesDefs) {
      const v = pt[s.key];
      if (typeof v === "number" && Number.isFinite(v)) {
        let extra = "";
        if (cd.bucketSec > cd.sampleInterval && s.peakKey && typeof pt[s.peakKey] === "number") {
          extra = `（峰 ${pt[s.peakKey]}${cd.unit}）`;
        } else if (s.key === "mem_pct" && typeof pt.mem_used_gb === "number") {
          extra = `（${pt.mem_used_gb} GB）`;
        }
        lines.push(`${esc(s.label)}：${esc(v)}${esc(cd.unit)}${esc(extra)}`);
      }
    }
    tip.innerHTML = lines.join("<br/>");
    tip.classList.remove("hidden");
    const tipX = Math.min(window.innerWidth - 220, e.clientX + 14);
    const tipY = Math.max(12, e.clientY - 12);
    tip.style.left = `${tipX}px`;
    tip.style.top = `${tipY}px`;
  });

  const finishBrush = (e) => {
    if (!brush) return;
    const { svg, cd, startX, curX, pointerId } = brush;
    brush = null;
    try { svg.releasePointerCapture(pointerId); } catch (_) {}
    const bRect = svg.querySelector(".chart-brush-rect");
    if (bRect) bRect.classList.add("hidden");
    const dx = Math.abs(curX - startX);
    if (dx < 10) return;
    const f0 = Math.max(0, Math.min(1, (Math.min(startX, curX) - cd.padL) / Math.max(1, cd.plotW)));
    const f1 = Math.max(0, Math.min(1, (Math.max(startX, curX) - cd.padL) / Math.max(1, cd.plotW)));
    let ns = Math.floor(cd.startTs + f0 * cd.xSpan);
    let ne = Math.ceil(cd.startTs + f1 * cd.xSpan);
    if (ne - ns < 300) {
      const mid = Math.floor((ns + ne) / 2);
      ns = mid - 150;
      ne = mid + 150;
    }
    state.historyZoomStack.push(state.historyCustomRange ? { ...state.historyCustomRange } : null);
    state.historyCustomRange = { start_ts: ns, end_ts: ne };
    loadHistoryMetrics();
  };
  grid.addEventListener("pointerup", finishBrush);
  grid.addEventListener("pointercancel", finishBrush);
  grid.addEventListener("mouseleave", () => {
    if (brush) return;
    $("chart-tooltip").classList.add("hidden");
    grid.querySelectorAll(".hist-crosshair").forEach((el) => el.classList.add("hidden"));
  });
})();

// Usage distribution listeners
$("usage-range-bar").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-days]");
  if (!btn) return;
  state.usageDays = Number(btn.dataset.days) || 7;
  loadUsageDistribution();
});
$("usage-record-filter").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-usage-filter]");
  if (!btn) return;
  state.usageRecordFilter = btn.dataset.usageFilter || "all";
  renderUsageDistribution();
});
$("usage-daily-timeline").addEventListener("mousemove", (e) => {
  const seg = e.target.closest("[data-tip]");
  const tip = $("chart-tooltip");
  if (!seg) { tip.classList.add("hidden"); return; }
  tip.textContent = seg.dataset.tip || "";
  tip.classList.remove("hidden");
  tip.style.left = `${Math.min(window.innerWidth - 260, e.clientX + 12)}px`;
  tip.style.top = `${Math.max(12, e.clientY - 28)}px`;
});
$("usage-daily-timeline").addEventListener("mouseleave", () => {
  $("chart-tooltip").classList.add("hidden");
});
$("usage-records-tbody").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-action='view-res-curve']");
  if (!btn) return;
  const s = Number(btn.dataset.start);
  const en = Number(btn.dataset.end);
  if (!Number.isFinite(s) || !Number.isFinite(en)) return;
  const nowSec = getServerNowSec();
  const retDays = Number(state.lastUsageData?.retention_days || 7);
  const earliest = nowSec - retDays * 86400;
  const qStart = Math.max(earliest, s - 300);
  const qEnd = Math.min(nowSec, en + 300);
  if (qEnd <= qStart) {
    toast("该时段已超出历史曲线保留范围");
    return;
  }
  state.historyZoomStack = [];
  state.historyCustomRange = { start_ts: qStart, end_ts: qEnd };
  switchAdminSubtab("history");
});
$("online-filter-bar").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-online-filter]");
  if (!btn) return;
  state.onlineFilter = btn.dataset.onlineFilter;
  document.querySelectorAll("#online-filter-bar .seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
  loadOnlineUsers();
});

$("audit-summary-tbody").addEventListener("click", (e) => {
  const target = e.target.closest("[data-action='open-audit-actor']");
  if (!target) return;
  openAuditActorModal(target.dataset.actor, target.dataset.label || target.dataset.actor);
});
$("audit-detail-close").addEventListener("click", () => $("modal-audit-detail").classList.add("hidden"));

$("calendar-list").addEventListener("click", (e) => {
  const triggerEl = e.target.closest("[data-action='open-day-booking']");
  if (!triggerEl || !triggerEl.dataset.date) return;
  e.stopPropagation();
  openDayBookingModal(triggerEl.dataset.date);
});

$("btn-cal-next-free").addEventListener("click", () => {
  const slot = computeEarliestFreeSlot();
  if (!slot) {
    toast(`未来 ${state.maxAdvanceDays} 天内暂无可用空档`);
    return;
  }
  const dateStr = toDateInputValue(new Date(slot[0] * 1000));
  openDayBookingModal(dateStr, {
    startSec: slot[0],
    endSec: slot[1],
    toastMsg: `已定位最近空档：${fmtShortDateTime(slot[0])} – ${fmtShortDateTime(slot[1])}`,
  });
});

function stepModalDay(deltaDays) {
  closeDateTimePicker();
  if (!state.openDetailDate) return;
  const bounds = getModalDayBounds(state.openDetailDate);
  if (!bounds) return;
  const target = addDays(bounds.d0Date, deltaDays);
  const today0 = localMidnight(new Date(getServerNowSec() * 1000));
  const lastDay0 = addDays(today0, Math.max(0, (Number(state.maxAdvanceDays) || 14) - 1));
  if (target < today0 || target > lastDay0) return;
  openDayBookingModal(toDateInputValue(target));
}
$("day-detail-prev").addEventListener("click", () => stepModalDay(-1));
$("day-detail-next").addEventListener("click", () => stepModalDay(1));
$("day-detail-close").addEventListener("click", () => {
  closeDateTimePicker();
  $("modal-day-detail").classList.add("hidden");
  state.openDetailDate = null;
  state.dragState = null;
});
$("day-detail-cancel-btn").addEventListener("click", () => {
  closeDateTimePicker();
  $("modal-day-detail").classList.add("hidden");
  state.openDetailDate = null;
  state.dragState = null;
});

// Interactive Pointer Events Drag Controller for 24h Timeline
(function setupTimelineDrag() {
  const track = $("day-detail-timeline");
  if (!track) return;
  const snapSec = (ts, d0) => Math.round((ts - d0) / 900) * 900 + d0;
  const getFrac = (clientX) => {
    const rect = track.getBoundingClientRect();
    return Math.max(0, Math.min(1, (clientX - rect.left) / Math.max(1, rect.width)));
  };

  track.addEventListener("pointerdown", (e) => {
    if (e.button !== 0 && e.pointerType === "mouse") return;
    closeDateTimePicker({ confirm: true });
    const bounds = getModalDayBounds(state.openDetailDate);
    if (!bounds) return;
    e.preventDefault();
    const { d0, d1, d0Date } = bounds;
    const today0 = localMidnight(new Date(getServerNowSec() * 1000));
    const isToday = isSameDay(d0Date, today0);
    const minBookSec = Math.max(15, Number(state.overview?.policy?.min_booking_minutes) || 15) * 60;
    const minDragStart = isToday ? Math.max(d0, getServerMinuteFloorSec()) : d0;
    const maxTs = getMaxAllowedTs();

    const sd = parseLocalInputValue($("book-start").value);
    const ed = parseLocalInputValue($("book-end").value);
    const curS = sd ? Math.floor(sd.getTime() / 1000) : minDragStart;
    const curE = (sd && ed && ed.getTime() > sd.getTime()) ? Math.floor(ed.getTime() / 1000) : Math.min(minDragStart + 7200, maxTs);

    const frac = getFrac(e.clientX);
    const rawTs = d0 + frac * 86400;
    const handleEl = e.target.closest(".tl-handle");
    const selEl = e.target.closest(".tl-selection");

    if (handleEl && handleEl.dataset.handle === "start") {
      state.dragState = { mode: "start", pointerId: e.pointerId, anchorEnd: curE, d0, d1, minDragStart, maxTs, minBookSec };
    } else if (handleEl && handleEl.dataset.handle === "end") {
      state.dragState = { mode: "end", pointerId: e.pointerId, anchorStart: curS, d0, d1, minDragStart, maxTs, minBookSec };
    } else if (selEl) {
      state.dragState = { mode: "move", pointerId: e.pointerId, offsetSec: rawTs - curS, durationSec: Math.max(minBookSec, curE - curS), d0, d1, minDragStart, maxTs, minBookSec };
    } else {
      const a = Math.max(minDragStart, Math.min(maxTs - minBookSec, snapSec(rawTs, d0)));
      const b = Math.min(maxTs, Math.max(a + minBookSec, a + 3600));
      state.dragState = { mode: "create", pointerId: e.pointerId, anchorStart: a, d0, d1, minDragStart, maxTs, minBookSec };
      setModalBookingRange(a, b, { dirty: true });
    }
    try { track.setPointerCapture(e.pointerId); } catch (_) {}
  });

  track.addEventListener("pointermove", (e) => {
    const ds = state.dragState;
    if (!ds || e.pointerId !== ds.pointerId) return;
    const frac = getFrac(e.clientX);
    const snapped = snapSec(ds.d0 + frac * 86400, ds.d0);
    let newS;
    let newE;
    let bubblePct = frac * 100;
    let bubbleTxt = "";

    if (ds.mode === "start") {
      const hi = Math.min(ds.d1, ds.anchorEnd - ds.minBookSec);
      newS = Math.max(ds.minDragStart, Math.min(hi, snapped));
      newE = ds.anchorEnd;
      bubblePct = ((Math.max(ds.d0, newS) - ds.d0) / 86400) * 100;
      bubbleTxt = fmtShortTime(newS);
    } else if (ds.mode === "end") {
      const lo = Math.max(ds.d0, ds.anchorStart + ds.minBookSec);
      newS = ds.anchorStart;
      newE = Math.max(lo, Math.min(ds.d1, ds.maxTs, snapped));
      bubblePct = ((Math.min(ds.d1, newE) - ds.d0) / 86400) * 100;
      bubbleTxt = newE >= ds.d1 ? "24:00" : fmtShortTime(newE);
    } else if (ds.mode === "move") {
      const maxStart = Math.max(ds.minDragStart, ds.maxTs - ds.durationSec);
      newS = Math.max(ds.minDragStart, Math.min(maxStart, snapSec(ds.d0 + frac * 86400 - ds.offsetSec, ds.d0)));
      newE = newS + ds.durationSec;
      const midClip = (Math.max(ds.d0, newS) + Math.min(ds.d1, newE)) / 2;
      bubblePct = ((midClip - ds.d0) / 86400) * 100;
      bubbleTxt = `${fmtShortTime(newS)}–${fmtShortDateTime(newE)}`;
    } else {
      const clamped = Math.max(ds.minDragStart, Math.min(ds.d1, ds.maxTs, snapped));
      if (clamped >= ds.anchorStart) {
        newS = ds.anchorStart;
        newE = Math.max(newS + ds.minBookSec, Math.min(ds.maxTs, clamped));
        bubblePct = ((Math.min(ds.d1, newE) - ds.d0) / 86400) * 100;
        bubbleTxt = newE >= ds.d1 ? "24:00" : fmtShortTime(newE);
      } else {
        newS = Math.max(ds.minDragStart, Math.min(ds.anchorStart - ds.minBookSec, clamped));
        newE = ds.anchorStart;
        bubblePct = ((Math.max(ds.d0, newS) - ds.d0) / 86400) * 100;
        bubbleTxt = fmtShortTime(newS);
      }
    }

    $("book-start").value = toLocalInputValue(new Date(newS * 1000));
    $("book-end").value = toLocalInputValue(new Date(newE * 1000));
    syncDateTimeDisplays();
    state.bookingFormDirty = true;
    clearBookMsg();
    renderTimelineSelection({ pct: bubblePct, text: bubbleTxt });
  });

  const endDrag = (e) => {
    const ds = state.dragState;
    if (!ds) return;
    state.dragState = null;
    try { track.releasePointerCapture(e.pointerId); } catch (_) {}
    renderTimelineSelection();
  };
  track.addEventListener("pointerup", endDrag);
  track.addEventListener("pointercancel", endDrag);
})();

$("day-detail-free-gaps").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-action='pick-gap']");
  if (!btn) return;
  const gs = Number(btn.dataset.start);
  const ge = Number(btn.dataset.end);
  if (!Number.isFinite(gs) || !Number.isFinite(ge)) return;
  const slotEnd = Math.min(gs + 7200, ge, getMaxAllowedTs());
  setModalBookingRange(gs, slotEnd, { dirty: true });
});
$("day-detail-list").addEventListener("click", (e) => {
  const afterBtn = e.target.closest("button[data-action='detail-after']");
  if (afterBtn) {
    const endTs = Number(afterBtn.dataset.endTs);
    if (Number.isFinite(endTs)) {
      const slotEnd = Math.min(endTs + 7200, getMaxAllowedTs());
      const targetDate = toDateInputValue(new Date(endTs * 1000));
      if (targetDate !== state.openDetailDate) {
        openDayBookingModal(targetDate, { startSec: endTs, endSec: slotEnd, toastMsg: "已接档填入预约时段" });
      } else {
        setModalBookingRange(endTs, slotEnd, { dirty: true });
        toast("已接档填入预约时段");
      }
    }
    return;
  }
  const cancelBtn = e.target.closest("button[data-action='detail-cancel']");
  if (cancelBtn) {
    cancelRes(cancelBtn.dataset.id, cancelBtn.dataset.active === "1");
    return;
  }
  const forceBtn = e.target.closest("button[data-action='detail-force-cancel']");
  if (forceBtn) {
    const isAct = forceBtn.dataset.active === "1";
    const label = forceBtn.dataset.userLabel || forceBtn.dataset.user;
    cancelRes(forceBtn.dataset.id, isAct, `确认强制取消 ${label} 的${isAct ? "进行中" : ""}预约？`);
  }
});

$("mine-tbody").addEventListener("click", (e) => {
  const extBtn = e.target.closest("button[data-action='extend']");
  if (extBtn) {
    const endTs = Number(extBtn.dataset.endTs);
    const minGapSec = Math.max(15, Number(state.overview?.policy?.min_booking_minutes) || 15) * 60;
    const maxTs = getMaxAllowedTs();
    if (Number.isFinite(endTs)) {
      if (endTs + minGapSec > maxTs) {
        toast(`该预约已接近 ${state.maxAdvanceDays} 天上限，暂无法继续续约`);
        return;
      }
      const rawEnd = endTs + 7200;
      const clampedEnd = Math.min(rawEnd, maxTs);
      switchTab("calendar");
      openDayBookingModal(toDateInputValue(new Date(endTs * 1000)), {
        startSec: endTs,
        endSec: clampedEnd,
        toastMsg: clampedEnd < rawEnd
          ? `已填入续约时段（已自动截断至 ${state.maxAdvanceDays} 天上限）`
          : "已填入续约开始时间",
      });
    }
    return;
  }
  const btn = e.target.closest("button[data-action='cancel']");
  if (btn) cancelRes(btn.dataset.id, btn.dataset.active === "1");
});

$("pending-tbody").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-action]");
  if (!btn) return;
  if (btn.dataset.action === "approve") approveRes(btn.dataset.id);
  if (btn.dataset.action === "reject") rejectRes(btn.dataset.id);
});
$("admin-upcoming-tbody").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-action='force-cancel']");
  if (!btn) return;
  const isAct = btn.dataset.active === "1";
  const label = btn.dataset.userLabel || btn.dataset.user;
  cancelRes(btn.dataset.id, isAct, `确认强制取消 ${label} 的${isAct ? "进行中" : ""}预约？`);
});
$("users-tbody").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-action]");
  if (!btn) return;
  const { action, username } = btn.dataset;
  if (action === "display-name") openEditDisplayNameModal(username, btn.dataset.displayName || "");
  if (action === "groups") openEditUserGroupsModal(username);
  if (action === "role") toggleRole(username, btn.dataset.role);
  if (action === "password") resetPw(username);
  if (action === "quota") editQuota(username, btn.dataset.quota);
  if (action === "lock") toggleLock(username, btn.dataset.disabled === "1");
});

$("login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  $("login-error").classList.add("hidden");
  const r = await api("/api/login", {
    method: "POST",
    body: JSON.stringify({ username: $("login-user").value.trim(), password: $("login-pass").value }),
  });
  if (r.ok) { state.user = r.data.user; showApp(); }
  else {
    $("login-error").textContent = formatApiError(r.data, "登录失败");
    $("login-error").classList.remove("hidden");
  }
});

$("btn-logout").addEventListener("click", async () => { await api("/api/logout", { method: "POST" }); showLogin(); });
$("btn-doc-download").addEventListener("click", async () => {
  const meta = await loadManualMeta();
  if (!meta) {
    toast("暂时无法获取文档信息，请稍后再试");
    return;
  }
  if (!meta.exists) {
    toast("管理员暂未上传使用文档");
    return;
  }
  triggerManualDownload();
});

// Admin manual upload / update / delete
(function setupAdminManualUI() {
  const dropzone = $("admin-manual-dropzone");
  const fileInput = $("admin-manual-file");
  const selectedEl = $("admin-manual-selected");
  const errEl = $("admin-manual-error");
  const uploadBtn = $("btn-admin-manual-upload");
  const clearBtn = $("btn-admin-manual-clear");
  const statusBox = $("admin-manual-status");
  if (!dropzone || !fileInput || !uploadBtn) return;

  let chosenFile = null;
  const setChosenFile = (f) => {
    chosenFile = f || null;
    if (errEl) errEl.classList.add("hidden");
    if (chosenFile) {
      selectedEl.textContent = `已选择：${chosenFile.name}（${fmtBytesCompact(chosenFile.size)}）`;
      selectedEl.classList.remove("hidden");
      clearBtn.classList.remove("hidden");
      uploadBtn.disabled = false;
    } else {
      fileInput.value = "";
      selectedEl.textContent = "";
      selectedEl.classList.add("hidden");
      clearBtn.classList.add("hidden");
      uploadBtn.disabled = true;
    }
  };

  dropzone.addEventListener("click", () => fileInput.click());
  dropzone.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      fileInput.click();
    }
  });
  fileInput.addEventListener("change", () => setChosenFile(fileInput.files?.[0] || null));
  dropzone.addEventListener("dragover", (e) => {
    e.preventDefault();
    dropzone.classList.add("is-dragover");
  });
  dropzone.addEventListener("dragleave", () => dropzone.classList.remove("is-dragover"));
  dropzone.addEventListener("drop", (e) => {
    e.preventDefault();
    dropzone.classList.remove("is-dragover");
    const f = e.dataTransfer?.files?.[0];
    if (f) setChosenFile(f);
  });
  clearBtn.addEventListener("click", () => setChosenFile(null));

  uploadBtn.addEventListener("click", async () => {
    if (!chosenFile) return;
    if (errEl) errEl.classList.add("hidden");
    const origText = uploadBtn.textContent;
    uploadBtn.disabled = true;
    uploadBtn.textContent = "上传中…";
    try {
      const fd = new FormData();
      fd.append("file", chosenFile);
      const r = await api("/api/admin/manual", { method: "POST", body: fd });
      if (r.status === 401) return showLogin();
      if (r.ok) {
        setChosenFile(null);
        await loadManualMeta();
        toast(r.data.replaced ? "文档已更新" : "文档已上传");
      } else {
        if (errEl) {
          errEl.textContent = formatApiError(r.data, "上传失败");
          errEl.classList.remove("hidden");
        }
        uploadBtn.disabled = false;
      }
    } finally {
      if (chosenFile) uploadBtn.textContent = origText;
    }
  });

  if (statusBox) {
    statusBox.addEventListener("click", async (e) => {
      if (e.target.closest("#btn-admin-manual-dl")) {
        triggerManualDownload();
        return;
      }
      if (e.target.closest("#btn-admin-manual-del")) {
        const name = state.manualMeta?.filename || "当前文档";
        if (!confirm(`确认删除使用文档「${name}」？删除后用户将无法下载。`)) return;
        const r = await api("/api/admin/manual", { method: "DELETE" });
        if (r.status === 401) return showLogin();
        if (r.ok) {
          await loadManualMeta();
          toast("已删除使用文档");
        } else {
          toast(formatApiError(r.data, "删除失败"));
        }
      }
    });
  }
})();
$("btn-self-password").addEventListener("click", () => openSelfPasswordModal());
$("spw-cancel").addEventListener("click", () => {
  if (state.user && state.user.must_change_password) return;
  $("modal-self-password").classList.add("hidden");
});
$("self-password-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const errEl = $("spw-error");
  const submitBtn = $("spw-submit");
  errEl.classList.add("hidden");
  const oldPassword = $("spw-old").value;
  const newPassword = $("spw-new").value;
  const confirmPassword = $("spw-confirm").value;
  if (newPassword.length < 6) {
    errEl.textContent = "新密码长度至少为 6 位";
    errEl.classList.remove("hidden");
    return;
  }
  if (newPassword !== confirmPassword) {
    errEl.textContent = "两次输入的新密码不一致";
    errEl.classList.remove("hidden");
    return;
  }
  if (submitBtn) { submitBtn.disabled = true; submitBtn.textContent = "保存中…"; }
  try {
    const r = await api("/api/me/password", {
      method: "POST",
      body: JSON.stringify({ old_password: oldPassword, new_password: newPassword }),
    });
    if (r.ok) {
      if (state.user) state.user.must_change_password = false;
      $("modal-self-password").classList.add("hidden");
      $("self-password-form").reset();
      toast("密码已更新，网页、SSH 与 JupyterHub 已同步生效");
    } else {
      errEl.textContent = formatApiError(r.data, "修改失败");
      errEl.classList.remove("hidden");
    }
  } finally {
    if (submitBtn) { submitBtn.disabled = false; submitBtn.textContent = "保存新密码"; }
  }
});
document.querySelectorAll(".tab").forEach((btn) => btn.addEventListener("click", () => switchTab(btn.dataset.tab)));

$("cal-refresh").addEventListener("click", () => { loadCalendar(); loadOverview(); loadUpcomingForChecks(); });

document.querySelectorAll("#mine-filter-bar .seg-btn").forEach((btn) => {
  btn.addEventListener("click", () => { state.mineFilter = btn.dataset.mineFilter; renderMine(); });
});
$("mine-refresh").addEventListener("click", loadMine);
const mineNewBtn = $("btn-mine-new-booking");
if (mineNewBtn) {
  mineNewBtn.addEventListener("click", () => {
    switchTab("calendar");
    const slot = computeEarliestFreeSlot();
    if (slot) {
      openDayBookingModal(toDateInputValue(new Date(slot[0] * 1000)), { startSec: slot[0], endSec: slot[1] });
    } else {
      openDayBookingModal(toDateInputValue(new Date(getServerNowSec() * 1000)));
    }
  });
}
$("admin-refresh").addEventListener("click", () => {
  loadUpcomingForChecks();
  loadAdmin();
  if (state.adminSubtab === "history") loadHistoryMetrics();
  if (state.adminSubtab === "usage") loadUsageDistribution();
  if (state.adminSubtab === "manual") loadManualMeta();
});
$("user-search").addEventListener("input", renderAdminUsers);
$("user-role-filter").addEventListener("change", renderAdminUsers);

$("start-quick-btns").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-start-mode]");
  if (!btn) return;
  const sd = parseLocalInputValue($("book-start").value);
  const ed = parseLocalInputValue($("book-end").value);
  const durMs = (sd && ed && ed.getTime() > sd.getTime()) ? (ed.getTime() - sd.getTime()) : 7200000;
  const maxMs = getMaxAllowedTs() * 1000;
  let start;
  if (btn.dataset.startMode === "now") start = new Date(getServerMinuteFloorSec() * 1000);
  else if (btn.dataset.startMode === "after_active") {
    const endTs = Number(btn.dataset.endTs);
    if (!Number.isFinite(endTs)) return;
    start = new Date(Math.max(getServerMinuteFloorSec(), endTs) * 1000);
  } else if (btn.dataset.startMode === "tomorrow_9") {
    const now = new Date(getServerNowSec() * 1000);
    start = new Date(now.getFullYear(), now.getMonth(), now.getDate() + 1, 9, 0, 0, 0);
  } else return;
  const end = new Date(Math.min(start.getTime() + durMs, maxMs));
  setModalBookingRange(Math.floor(start.getTime() / 1000), Math.floor(end.getTime() / 1000), { dirty: true });
});
$("dur-quick-btns").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-dur]");
  if (!btn) return;
  const base = parseLocalInputValue($("book-start").value) || new Date(getDefaultBookStartSec() * 1000);
  if (isNaN(base.getTime())) return;
  const rawEndMs = base.getTime() + Number(btn.dataset.dur) * 3600000;
  const maxMs = getMaxAllowedTs() * 1000;
  const endMs = Math.min(rawEndMs, maxMs);
  setModalBookingRange(Math.floor(base.getTime() / 1000), Math.floor(endMs / 1000), { dirty: true });
  if (rawEndMs > maxMs) toast(`已自动截断至 ${state.maxAdvanceDays} 天预约上限`);
});
// Custom 24-hour Date-Time Picker Popover Events
["book-start-trigger", "book-end-trigger", "hist-start-trigger", "hist-end-trigger"].forEach((id) => {
  const el = $(id);
  if (!el) return;
  el.addEventListener("click", (e) => {
    const btn = e.currentTarget;
    openDateTimePicker(btn.dataset.dtTarget, btn);
  });
});
$("dtp-prev-month").addEventListener("click", () => {
  if (!state.dtPicker) return;
  state.dtPicker.viewMonth -= 1;
  if (state.dtPicker.viewMonth < 0) {
    state.dtPicker.viewMonth = 11;
    state.dtPicker.viewYear -= 1;
  }
  renderDateTimePickerCalendar();
});
$("dtp-next-month").addEventListener("click", () => {
  if (!state.dtPicker) return;
  state.dtPicker.viewMonth += 1;
  if (state.dtPicker.viewMonth > 11) {
    state.dtPicker.viewMonth = 0;
    state.dtPicker.viewYear += 1;
  }
  renderDateTimePickerCalendar();
});
$("dtp-days").addEventListener("click", (e) => {
  const btn = e.target.closest("button.dtp-day");
  if (!btn || btn.disabled) return;
  const [y, m, d] = btn.dataset.date.split("-").map(Number);
  const sel = getDtPickerSelectedDate();
  applyDateTimePickerValue(new Date(y, m - 1, d, sel.getHours(), sel.getMinutes(), 0, 0));
});
$("dtp-hours").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-hour]");
  if (!btn) return;
  const sel = getDtPickerSelectedDate();
  applyDateTimePickerValue(new Date(sel.getFullYear(), sel.getMonth(), sel.getDate(), Number(btn.dataset.hour), sel.getMinutes(), 0, 0));
});
$("dtp-minutes").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-minute]");
  if (!btn) return;
  const sel = getDtPickerSelectedDate();
  applyDateTimePickerValue(new Date(sel.getFullYear(), sel.getMonth(), sel.getDate(), sel.getHours(), Number(btn.dataset.minute), 0, 0));
});
$("dtp-min-shortcuts").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-min]");
  if (!btn) return;
  const sel = getDtPickerSelectedDate();
  const minVal = Number(btn.dataset.min);
  applyDateTimePickerValue(new Date(sel.getFullYear(), sel.getMonth(), sel.getDate(), sel.getHours(), minVal, 0, 0));
  const mBtn = $("dtp-minutes").querySelector(`.dtp-time-item[data-minute="${minVal}"]`);
  if (mBtn) $("dtp-minutes").scrollTop = Math.max(0, mBtn.offsetTop - $("dtp-minutes").clientHeight / 2 + mBtn.offsetHeight / 2);
});
$("dtp-now-btn").addEventListener("click", () => {
  applyDateTimePickerValue(new Date(getServerMinuteFloorSec() * 1000));
  renderDateTimePickerTimeCols(true);
});
$("dt-picker-confirm").addEventListener("click", () => closeDateTimePicker({ confirm: true }));
$("dt-picker-cancel").addEventListener("click", () => closeDateTimePicker({ revert: true }));
document.addEventListener("mousedown", (e) => {
  if (!state.dtPicker) return;
  if (e.target.closest("#dt-picker-popover") || e.target.closest(".dt-trigger-btn")) return;
  _dtpBackdropGuard = true;
  closeDateTimePicker({ confirm: true });
  setTimeout(() => { _dtpBackdropGuard = false; }, 0);
});

$("book-purpose").addEventListener("input", () => {
  state.bookingFormDirty = true;
  clearBookMsg();
});

$("book-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  closeDateTimePicker({ confirm: true });
  const sd = parseLocalInputValue($("book-start").value);
  const ed = parseLocalInputValue($("book-end").value);
  const sMs = sd ? sd.getTime() : NaN;
  const eMs = ed ? ed.getTime() : NaN;
  const msgEl = $("book-msg");
  const startSec = Math.floor(sMs / 1000);
  const endSec = Math.floor(eMs / 1000);
  const minStartSec = getMinAllowedStartSec();
  const maxTs = getMaxAllowedTs();
  if (!Number.isFinite(sMs) || !Number.isFinite(eMs) || eMs <= sMs) {
    msgEl.classList.remove("hidden", "ok");
    msgEl.classList.add("err");
    msgEl.textContent = "结束时间须晚于开始时间";
    return;
  }
  if (startSec < minStartSec) {
    msgEl.classList.remove("hidden", "ok");
    msgEl.classList.add("err");
    msgEl.textContent = "不允许预约当前系统时间之前的时间段";
    return;
  }
  if (startSec > maxTs || endSec > maxTs) {
    msgEl.classList.remove("hidden", "ok");
    msgEl.classList.add("err");
    msgEl.textContent = `最多只可以预约未来 ${state.maxAdvanceDays} 天内的时段（最晚至 ${fmtDateTime(maxTs)}）`;
    return;
  }
  const btn = $("btn-book-submit");
  btn.disabled = true;
  btn.textContent = "提交中…";
  try {
    await submitReservation({
      start_ts: Math.floor(sMs / 1000),
      end_ts: Math.floor(eMs / 1000),
      purpose: $("book-purpose").value.trim(),
      confirm_step1: false,
      confirm_step2: false,
    });
  } finally {
    btn.textContent = "提交预约";
    updateDurationPreview();
  }
});

$("confirm1-cancel").addEventListener("click", closeConfirmModals);
$("confirm1-ok").addEventListener("click", () => {
  $("modal-confirm1").classList.add("hidden");
  const info = state.pendingConfirmInfo || {};
  $("confirm2-body").innerHTML = `
    <p>累计 <strong>${esc(info.total_hours)} 小时</strong>（超 ${esc(info.limit_hours)} 小时免审上限），提交后标记为「待审批」。</p>
    <p>管理员批准前暂不解锁 GPU，确认提交吗？</p>
  `;
  $("modal-confirm2").classList.remove("hidden");
});
$("confirm2-cancel").addEventListener("click", closeConfirmModals);
$("confirm2-ok").addEventListener("click", async () => {
  $("modal-confirm2").classList.add("hidden");
  if (!state.pendingBooking) return;
  const payload = { ...state.pendingBooking, confirm_step1: true, confirm_step2: true };
  state.pendingBooking = null;
  await submitReservation(payload);
});
document.querySelectorAll(".modal-backdrop").forEach((backdrop) => {
  backdrop.addEventListener("click", (e) => {
    if (e.target !== backdrop) return;
    if (_dtpBackdropGuard) {
      _dtpBackdropGuard = false;
      return;
    }
    if (backdrop.id === "modal-self-password" && state.user && state.user.must_change_password) {
      return;
    }
    if (backdrop.id === "modal-confirm1" || backdrop.id === "modal-confirm2") {
      closeConfirmModals();
    } else {
      closeAllModals();
    }
  });
});
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  if (state.dtPicker) {
    closeDateTimePicker({ revert: true });
  } else if (!$("modal-self-password").classList.contains("hidden") && state.user && state.user.must_change_password) {
    return;
  } else if (!$("modal-confirm1").classList.contains("hidden") || !$("modal-confirm2").classList.contains("hidden")) {
    closeConfirmModals();
  } else {
    closeAllModals();
  }
});
document.addEventListener("visibilitychange", syncMonitorLoop);
let _resizeTimer = null;
window.addEventListener("resize", () => {
  clearTimeout(_resizeTimer);
  _resizeTimer = setTimeout(() => {
    if (state.activeTab === "calendar" && state.lastMetrics) renderAllCharts(state.lastMetrics);
    if (state.activeTab === "admin" && state.adminSubtab === "history" && state.lastHistoryData) renderAllHistoryCharts(state.lastHistoryData);
  }, 150);
});

$("btn-open-create-user").addEventListener("click", () => {
  $("nu-error").classList.add("hidden");
  $("create-user-form").reset();
  $("nu-quota").value = Number(state.publicInfo?.quotas?.default_disk_quota_gb) || 300;
  $("modal-create-user").classList.remove("hidden");
});
$("nu-cancel").addEventListener("click", () => $("modal-create-user").classList.add("hidden"));
$("create-user-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const submitBtn = e.currentTarget.querySelector("button[type='submit']");
  $("nu-error").classList.add("hidden");
  const quotaGb = Number($("nu-quota").value);
  if (!Number.isInteger(quotaGb) || quotaGb < 1 || quotaGb > 3500) {
    $("nu-error").textContent = "磁盘空间须为 1–3500 之间的整数";
    $("nu-error").classList.remove("hidden");
    return;
  }
  if (submitBtn) { submitBtn.disabled = true; submitBtn.textContent = "创建中…"; }
  try {
    const r = await api("/api/admin/users", {
      method: "POST",
      body: JSON.stringify({
        username: $("nu-username").value.trim(),
        password: $("nu-password").value,
        display_name: $("nu-display").value.trim(),
        disk_quota_gb: quotaGb,
        dingtalk_mobile: $("nu-mobile").value.trim(),
        force_change_pw: $("nu-force-pw").checked,
      }),
    });
    if (r.ok) {
      $("modal-create-user").classList.add("hidden");
      const createdLabel = fmtUserDisplayWithAccount(r.data.username, r.data.display_name);
      const note = r.data.note && r.data.note !== "ok" ? `（${r.data.note}）` : "";
      toast(`已创建账号 ${createdLabel}，现在即可直接登录预约系统${note}`);
      loadAdmin();
    } else {
      $("nu-error").textContent = formatApiError(r.data, "创建失败");
      $("nu-error").classList.remove("hidden");
    }
  } finally {
    if (submitBtn) { submitBtn.disabled = false; submitBtn.textContent = "创建账号"; }
  }
});

$("edn-cancel").addEventListener("click", () => $("modal-edit-display-name").classList.add("hidden"));
$("edn-reset").addEventListener("click", async () => {
  const uname = $("edn-username").value;
  if (!uname) return;
  $("edn-display").value = "";
  await submitDisplayNameUpdate(uname, "");
});
$("edit-display-name-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const uname = $("edn-username").value;
  if (!uname) return;
  await submitDisplayNameUpdate(uname, $("edn-display").value.trim());
});

$("eug-close").addEventListener("click", () => $("modal-edit-user-groups").classList.add("hidden"));
$("eug-cancel").addEventListener("click", () => $("modal-edit-user-groups").classList.add("hidden"));
$("eug-apply-role-default").addEventListener("click", () => {
  const uname = $("eug-username").value;
  const userObj = state.adminUsers.find((u) => u.username === uname);
  if (!userObj) return;
  const defaults = new Set(state.groupPolicy?.user_default_groups || ["sparkusers"]);
  if (userObj.role === "admin") {
    for (const g of (state.groupPolicy?.admin_extra_groups || ["sudo"])) defaults.add(g);
  }
  document.querySelectorAll("#eug-groups-list input[type='checkbox'][name='group']").forEach((cb) => {
    cb.checked = defaults.has(cb.value);
  });
});
$("edit-user-groups-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const uname = $("eug-username").value;
  if (!uname) return;
  const errEl = $("eug-error");
  const submitBtn = $("eug-submit");
  errEl.classList.add("hidden");
  const selected = [...document.querySelectorAll("#eug-groups-list input[type='checkbox'][name='group']:checked")].map((cb) => cb.value);
  if (submitBtn) { submitBtn.disabled = true; submitBtn.textContent = "保存中…"; }
  try {
    const r = await api(`/api/admin/users/${encodeURIComponent(uname)}/groups`, {
      method: "POST",
      body: JSON.stringify({ groups: selected }),
    });
    if (r.ok) {
      $("modal-edit-user-groups").classList.add("hidden");
      const added = r.data.added || [];
      const removed = r.data.removed || [];
      const changes = [];
      if (added.length) changes.push(`加入 ${added.join(", ")}`);
      if (removed.length) changes.push(`移出 ${removed.join(", ")}`);
      toast(changes.length ? `已更新 ${uname} 用户组：${changes.join("，")}（新登录后生效）` : `${uname} 用户组无变化`);
      loadAdmin();
    } else {
      errEl.textContent = formatApiError(r.data, "保存用户组失败");
      errEl.classList.remove("hidden");
    }
  } finally {
    if (submitBtn) { submitBtn.disabled = false; submitBtn.textContent = "保存用户组"; }
  }
});

$("btn-test-dingtalk").addEventListener("click", async () => {
  const r = await api("/api/admin/notify-test", { method: "POST" });
  const respText = r.data.sent ? "已送达" : (NOTIF_RESP_LABEL[r.data.response] || r.data.response);
  toast(r.ok ? `已记录测试消息（${respText}）` : formatApiError(r.data, "测试失败"));
  loadAdmin();
});

// Boot
(async function init() {
  const jhLink = $("btn-jupyterhub");
  if (jhLink) {
    const jhPort = window.location.port === "18080" ? "18000" : "8000";
    jhLink.href = `${window.location.protocol}//${window.location.hostname}:${jhPort}`;
  }
  loadPublicInfo();
  const r = await api("/api/me");
  if (r.ok && r.data.user) { state.user = r.data.user; showApp(); }
  else showLogin();
  setInterval(() => {
    if (state.user && document.visibilityState === "visible") {
      loadOverview();
      const modalOpen = !$("modal-day-detail").classList.contains("hidden");
      if (!state.bookingFormDirty && !modalOpen && !state.dtPicker) {
        const sd = parseLocalInputValue($("book-start").value);
        const curStartSec = sd ? Math.floor(sd.getTime() / 1000) : NaN;
        if (!Number.isFinite(curStartSec) || curStartSec < getServerMinuteFloorSec()) {
          setDefaultBookTimes();
        }
      }
      if (state.activeTab === "calendar") {
        loadCalendar();
        loadUpcomingForChecks();
      } else if (state.activeTab === "admin" && state.adminSubtab === "history" && !state.historyCustomRange) {
        loadHistoryMetrics();
      }
    }
  }, 30000);
})();
