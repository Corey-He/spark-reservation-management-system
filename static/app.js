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
  chartData: {},
  calView: "week",
  calAnchor: null,
  calendarItems: [],
  upcomingReservations: [],
  mineItems: [],
  mineFilter: "all",
  adminUsers: [],
  pendingBooking: null,
  pendingConfirmInfo: null,
  unbookedMaxMinutes: 360,
  limitHoursNormal: 48,
  maxAdvanceDays: 7,
  clockOffsetSec: 0,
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
  user_disk_quota_update: "调整磁盘上限",
  user_lock_toggle: "禁用/启用账号",
  booking_activated: "预约自动生效",
  booking_expired: "预约到期结束",
  auto_reject_expired: "过期自动驳回",
  cancelled_gpu_idle: "GPU 空闲取消",
  cancelled_user_disabled: "禁用自动取消",
  hard_reclaim: "到期资源回收",
  unbooked_6h_evict: "未预约超时退出",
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
  const now = new Date();
  const p = (n) => String(n).padStart(2, "0");
  if (d.getFullYear() === now.getFullYear() && d.getMonth() === now.getMonth() && d.getDate() === now.getDate()) {
    return `${p(d.getHours())}:${p(d.getMinutes())}`;
  }
  return `${d.getMonth() + 1}/${d.getDate()} ${p(d.getHours())}:${p(d.getMinutes())}`;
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
function getMaxAllowedTs() {
  return getServerNowSec() + (Number(state.maxAdvanceDays) || 7) * 86400;
}
function syncBookingInputBounds() {
  const startEl = $("book-start");
  const endEl = $("book-end");
  if (!startEl || !endEl) return;
  const minVal = toLocalInputValue(new Date(getServerMinuteFloorSec() * 1000));
  const maxVal = toLocalInputValue(new Date(getMaxAllowedTs() * 1000));
  startEl.min = minVal;
  startEl.max = maxVal;
  endEl.min = minVal;
  endEl.max = maxVal;
}
function getMonday(d) {
  const m = localMidnight(d);
  const day = m.getDay();
  return addDays(m, day === 0 ? -6 : 1 - day);
}

function toast(msg, ms = 2600) {
  const el = $("toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(toast._t);
  toast._t = setTimeout(() => el.classList.add("hidden"), ms);
}

async function api(url, opts = {}) {
  const res = await fetch(url, {
    credentials: "same-origin",
    headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
    ...opts,
  });
  let data = {};
  try { data = await res.json(); } catch (_) {}
  return { ok: res.ok, status: res.status, data };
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
  const maxAdvDays = Math.max(1, Number(pol.max_advance_days) || 7);
  state.maxAdvanceDays = maxAdvDays;
  syncBookingInputBounds();

  const tipsEl = $("login-tips");
  if (tipsEl) {
    tipsEl.innerHTML = `
      <div class="utility-card rule-card">
        <div class="rule-card-label">预约生效期间</div>
        <div class="rule-card-value">独占 GPU</div>
        <div class="rule-card-desc">解锁 <strong>${esc(bookedDesc)}</strong>，支持交互式运行与后台任务。</div>
      </div>
      <div class="utility-card rule-card">
        <div class="rule-card-label">未预约登录期间</div>
        <div class="rule-card-value">${esc(unbookedDesc)}</div>
        <div class="rule-card-desc">暂不可用 GPU，适合编辑代码与传输文件，单次连续在线不超过 <strong>${esc(maxLoginH)} 小时</strong>。</div>
      </div>
      <div class="utility-card rule-card">
        <div class="rule-card-label">个人磁盘空间</div>
        <div class="rule-card-value">默认 ${esc(defaultDisk)} GB</div>
        <div class="rule-card-desc">独立个人目录（<code>/home/用户名</code>），与他人相互隔离、无法查看。</div>
      </div>
    `;
  }

  const rulesMini = $("rules-mini");
  if (rulesMini) {
    rulesMini.innerHTML = `
      <div>• 最多仅可预约当前时间起未来 <strong>${esc(maxAdvDays)} 天内</strong>的时段，不允许预约过去时间。</div>
      <div>• 预约生效后独占 GPU，可使用 <code>sbatch</code>/<code>srun</code> 提交后台任务。</div>
      <div>• GPU 连续空闲 <strong>${esc(idleWarnH)} 小时</strong>提醒，满 <strong>${esc(idleCancelH)} 小时</strong>自动释放并收回权限。</div>
      <div>• 到期或提前结束时，自动停止运行中的任务并恢复默认限制。</div>
      <div>• 未预约普通用户暂不可用 GPU，单次连续在线不超过 <strong>${esc(maxLoginH)} 小时</strong>。</div>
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
  if (state.activeTab === "monitor") return true;
  if (state.activeTab === "admin" && state.adminSubtab === "online") return true;
  return false;
}

function syncMonitorLoop() {
  stopMonitorLoop();
  if (!shouldPollLive()) return;
  state.monitorTimer = setInterval(() => {
    if (!shouldPollLive()) return;
    if (state.activeTab === "monitor") loadMetrics();
    if (state.activeTab === "admin" && state.adminSubtab === "online") loadOnlineUsers();
  }, 3000);
}

function showLogin() {
  stopMonitorLoop();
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
  const isAdmin = state.user.role === "admin";
  $("whoami-badge").textContent = `${state.user.username}（${isAdmin ? "管理员" : "普通用户"}）`;
  $("tab-btn-admin").classList.toggle("hidden", !isAdmin);
  if (!state.calAnchor) state.calAnchor = localMidnight(new Date());
  $("cal-jump-date").value = toDateInputValue(state.calAnchor);
  setDefaultBookTimes();
  refreshAll();
  syncMonitorLoop();
}

function setDefaultBookTimes() {
  syncBookingInputBounds();
  const startSec = getServerMinuteFloorSec();
  const endSec = Math.min(startSec + 2 * 3600, getMaxAllowedTs());
  $("book-start").value = toLocalInputValue(new Date(startSec * 1000));
  $("book-end").value = toLocalInputValue(new Date(endSec * 1000));
  highlightDurationChip(2);
  updateDurationPreview();
}

function highlightDurationChip(hours) {
  document.querySelectorAll("#dur-quick-btns button").forEach((btn) => {
    btn.classList.toggle("active-chip", Number(btn.dataset.dur) === Number(hours));
  });
}

function syncDurationChipFromInputs() {
  const s = new Date($("book-start").value).getTime();
  const e = new Date($("book-end").value).getTime();
  if (!Number.isFinite(s) || !Number.isFinite(e) || e <= s) {
    highlightDurationChip(-1);
    return;
  }
  const h = (e - s) / 3600000;
  let matched = -1;
  document.querySelectorAll("#dur-quick-btns button").forEach((btn) => {
    if (Math.abs(Number(btn.dataset.dur) - h) < 0.01) matched = Number(btn.dataset.dur);
  });
  highlightDurationChip(matched);
}

function findLocalConflict(startSec, endSec) {
  const pool = new Map();
  for (const it of state.upcomingReservations) pool.set(it.id, it);
  for (const it of state.calendarItems) pool.set(it.id, it);
  const nowSec = Math.floor(Date.now() / 1000);
  for (const it of pool.values()) {
    if (!["active", "approved"].includes(it.status)) continue;
    if (it.end_ts <= nowSec) continue;
    if (it.start_ts < endSec && it.end_ts > startSec) return it;
  }
  return null;
}

function updateDurationPreview() {
  syncBookingInputBounds();
  syncDurationChipFromInputs();
  const box = $("book-duration-preview");
  const sMs = new Date($("book-start").value).getTime();
  const eMs = new Date($("book-end").value).getTime();
  box.classList.remove("hidden", "preview-ok", "preview-info", "preview-warn", "preview-err");

  if (!Number.isFinite(sMs) || !Number.isFinite(eMs)) {
    box.classList.add("hidden");
    return;
  }
  const nowSec = getServerNowSec();
  const nowMinSec = getServerMinuteFloorSec();
  const maxTs = getMaxAllowedTs();
  const startSec = Math.floor(sMs / 1000);
  const endSec = Math.floor(eMs / 1000);
  if (startSec < nowMinSec) {
    box.classList.add("preview-err");
    box.textContent = "不允许预约当前系统时间之前的时间段。";
    return;
  }
  if (eMs <= sMs) {
    box.classList.add("preview-err");
    box.textContent = "结束时间必须晚于开始时间。";
    return;
  }
  if (startSec > maxTs || endSec > maxTs) {
    box.classList.add("preview-err");
    box.textContent = `最多只可以预约未来 ${state.maxAdvanceDays} 天内的时段（最晚至 ${fmtDateTime(maxTs)}）。`;
    return;
  }
  if (endSec <= nowSec + 60) {
    box.classList.add("preview-err");
    box.textContent = "结束时间须至少晚于当前时间 1 分钟。";
    return;
  }
  const effStart = Math.max(startSec, nowSec);
  const durMin = Math.round((endSec - effStart) / 60);
  const durH = Number(((endSec - effStart) / 3600).toFixed(2));
  const minBookMin = Number(state.overview?.policy?.min_booking_minutes) || 15;

  if (endSec - startSec < minBookMin * 60) {
    box.classList.add("preview-err");
    box.textContent = `单次预约至少 ${minBookMin} 分钟。`;
    return;
  }
  const conflict = findLocalConflict(effStart, endSec);
  if (conflict) {
    box.classList.add("preview-err");
    box.textContent = `与 ${conflict.username}（${fmtShortDateTime(conflict.start_ts)} - ${fmtShortDateTime(conflict.end_ts)}）冲突。`;
    return;
  }
  const me = state.overview?.me;
  const limitH = Number(state.limitHoursNormal) || 48;
  if (me && me.role !== "admin") {
    const totalH = Number(((Number(me.booked_hours) || 0) + durH).toFixed(2));
    if (totalH > limitH) {
      box.classList.add("preview-warn");
      box.textContent = `本次 ${fmtHumanMinutes(durMin)}，累计 ${totalH}h（超 ${limitH}h 需管理员审批）。`;
      return;
    }
  }
  if (startSec <= nowSec + 300) {
    box.classList.add("preview-ok");
    box.textContent = `本次 ${fmtHumanMinutes(durMin)} · 提交后立即生效。`;
  } else {
    box.classList.add("preview-info");
    box.textContent = `本次 ${fmtHumanMinutes(durMin)} · 时段可用。`;
  }
}

async function refreshAll() {
  await Promise.all([loadOverview(), loadCalendar(), loadUpcomingForChecks(), loadMine()]);
  if (state.activeTab === "monitor") await loadMetrics();
  if (state.user && state.user.role === "admin") {
    await loadAdmin();
  }
}

async function loadUpcomingForChecks() {
  const nowSec = Math.floor(Date.now() / 1000);
  const r = await api(`/api/reservations?start_ts=${nowSec - 86400}&end_ts=${nowSec + 60 * 86400}`);
  if (r.status === 401) return showLogin();
  if (!r.ok) return;
  state.upcomingReservations = r.data.items || [];
  updateDurationPreview();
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
  state.maxAdvanceDays = Math.max(1, Number(policy.max_advance_days) || 7);
  applyPublicInfo({ policy, quotas });

  const bookedDesc = fmtQuotaDesc(quotas?.booked, "16 核 CPU", "100 GB 内存");
  const adminDesc = fmtQuotaDesc(quotas?.admin_unbooked, "2 核 CPU", "4 GB 内存");
  const unbookedDesc = fmtQuotaDesc(quotas?.user_unbooked, "1 核 CPU", "1 GB 内存");

  const hwTag = $("hardware-tag");
  if (hwTag && gpu && system) {
    hwTag.textContent = `${gpu.name || "GPU"} · ${system.cpu_count || "-"} 核 · ${system.mem_total_gb || "-"} GB`;
  }

  // KPI 1: 当前预约人员
  const afterBtn = $("btn-start-after-active");
  if (act) {
    $("stat-owner").textContent = act.username;
    const remMin = Math.max(0, Math.round((act.end_ts - r.data.server_time) / 60));
    $("stat-owner-sub").textContent = `至 ${fmtShortDateTime(act.end_ts)} · 剩 ${fmtHumanMinutes(remMin)}`;
    if (afterBtn) {
      afterBtn.classList.remove("hidden");
      afterBtn.textContent = `接档 ${fmtShortDateTime(act.end_ts)}`;
      afterBtn.dataset.endTs = String(act.end_ts);
    }
  } else {
    $("stat-owner").textContent = "当前空闲";
    $("stat-owner-sub").textContent = "可立即预约使用 GPU";
    if (afterBtn) afterBtn.classList.add("hidden");
  }

  // KPI 2: GPU 实时状态
  const appsCount = Array.isArray(gpu.compute_apps) ? gpu.compute_apps.length : 0;
  if (gpu.available === false) {
    $("stat-gpu").textContent = "异常";
    $("stat-gpu-sub").textContent = "暂无法读取状态";
  } else {
    $("stat-gpu").textContent = `${gpu.util_percent ?? 0}%`;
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
  const emptyLine = $("slurm-empty-line");
  const tableSec = $("slurm-table-section");
  const stb = $("slurm-tbody");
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
      return `
        <tr>
          <td><strong>#${esc(j.job_id)}</strong></td>
          <td>${esc(j.user)}</td>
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
}

// ---------- Calendar ----------

function getCalendarRange() {
  if (!state.calAnchor) state.calAnchor = localMidnight(new Date());
  if (state.calView === "week") {
    const start = localMidnight(state.calAnchor);
    const last = addDays(start, 6);
    return { fetchStart: start, fetchEnd: addDays(start, 7), label: `${start.getMonth() + 1}/${start.getDate()} - ${last.getMonth() + 1}/${last.getDate()}`, days: 7 };
  }
  if (state.calView === "twoWeeks") {
    const start = localMidnight(state.calAnchor);
    const last = addDays(start, 13);
    return { fetchStart: start, fetchEnd: addDays(start, 14), label: `${start.getMonth() + 1}/${start.getDate()} - ${last.getMonth() + 1}/${last.getDate()}`, days: 14 };
  }
  const first = new Date(state.calAnchor.getFullYear(), state.calAnchor.getMonth(), 1, 0, 0, 0, 0);
  const last = new Date(state.calAnchor.getFullYear(), state.calAnchor.getMonth() + 1, 0, 0, 0, 0, 0);
  return {
    fetchStart: getMonday(first),
    fetchEnd: addDays(getMonday(last), 7),
    monthIndex: first.getMonth(),
    label: `${first.getFullYear()} 年 ${first.getMonth() + 1} 月`,
  };
}

function buildOccBarHtml(dayItems, d0, d1) {
  const segs = dayItems.map((it) => {
    const s = Math.max(d0, it.start_ts);
    const e = Math.min(d1, it.end_ts);
    const leftPct = Math.max(0, Math.min(100, ((s - d0) / 86400) * 100));
    const widthPct = Math.max(1.5, Math.min(100 - leftPct, ((e - s) / 86400) * 100));
    return `<span class="occ-seg ${esc(it.status)}" style="left:${leftPct.toFixed(2)}%;width:${widthPct.toFixed(2)}%"></span>`;
  }).join("");
  return `<div class="occ-bar">${segs}</div>`;
}

function fillSmartFreeSlotForDay(year, month, day) {
  const d0 = new Date(year, month, day, 0, 0, 0, 0);
  const d1 = addDays(d0, 1);
  const d0Sec = Math.floor(d0.getTime() / 1000);
  const d1Sec = Math.floor(d1.getTime() / 1000);
  const nowMinSec = getServerMinuteFloorSec();
  const maxTs = getMaxAllowedTs();
  const today0 = localMidnight(new Date(getServerNowSec() * 1000));
  if (d0 < today0) {
    toast("不允许预约当前系统时间之前的日期");
    return;
  }
  if (d0Sec >= maxTs) {
    toast(`最多只可以预约未来 ${state.maxAdvanceDays} 天内的时段`);
    return;
  }

  const windowEndSec = Math.min(d1Sec, maxTs);
  const candidateSec = isSameDay(d0, today0)
    ? nowMinSec
    : Math.max(nowMinSec, Math.floor(new Date(year, month, day, 9, 0, 0, 0).getTime() / 1000));

  const busy = [];
  const seen = new Set();
  for (const it of [...state.upcomingReservations, ...state.calendarItems]) {
    if (seen.has(it.id)) continue;
    seen.add(it.id);
    if (!["active", "approved"].includes(it.status)) continue;
    if (it.start_ts < windowEndSec && it.end_ts > d0Sec) {
      busy.push([Math.max(d0Sec, it.start_ts), Math.min(windowEndSec, it.end_ts)]);
    }
  }
  busy.sort((a, b) => a[0] - b[0]);

  const minGapSec = Math.max(15, Number(state.overview?.policy?.min_booking_minutes) || 15) * 60;
  const findGapFrom = (fromSec) => {
    let cur = Math.max(nowMinSec, fromSec);
    for (const [bs, be] of busy) {
      if (be <= cur) continue;
      if (bs >= cur + minGapSec) return [cur, Math.min(cur + 7200, bs, maxTs)];
      cur = Math.max(cur, be);
      if (cur >= windowEndSec) return null;
    }
    if (cur + minGapSec <= windowEndSec) return [cur, Math.min(cur + 7200, windowEndSec, maxTs)];
    return null;
  };

  let picked = findGapFrom(candidateSec);
  if (!picked && !isSameDay(d0, today0)) picked = findGapFrom(d0Sec);
  let slotStart = Math.max(nowMinSec, Math.min(candidateSec, maxTs - minGapSec));
  let slotEnd = Math.min(slotStart + 7200, maxTs);
  if (picked) {
    [slotStart, slotEnd] = picked;
  } else if (busy.length) {
    const tail = busy[busy.length - 1][1];
    if (tail + minGapSec <= maxTs) {
      slotStart = Math.max(nowMinSec, tail);
      slotEnd = Math.min(slotStart + 7200, maxTs);
      toast("当天已满，已接档至末尾预约之后");
    } else {
      toast(`该时段至 ${state.maxAdvanceDays} 天上限已排满`);
      return;
    }
  }

  $("book-start").value = toLocalInputValue(new Date(slotStart * 1000));
  $("book-end").value = toLocalInputValue(new Date(slotEnd * 1000));
  updateDurationPreview();

  const box = $("booking-box");
  box.classList.remove("flash");
  void box.offsetWidth;
  box.classList.add("flash");
  clearTimeout(box._flashTimer);
  box._flashTimer = setTimeout(() => box.classList.remove("flash"), 1200);
  if (window.innerWidth <= 1068) box.scrollIntoView({ behavior: "smooth", block: "start" });
}

async function loadCalendar() {
  const rng = getCalendarRange();
  const startTs = Math.floor(rng.fetchStart.getTime() / 1000);
  const endTs = Math.floor(rng.fetchEnd.getTime() / 1000);
  $("cal-range").textContent = rng.label;
  if ($("cal-jump-date") && state.calAnchor) $("cal-jump-date").value = toDateInputValue(state.calAnchor);

  document.querySelectorAll(".seg-btn[data-view]").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.view === state.calView);
  });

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
  const maxTs = getMaxAllowedTs();
  const weekDays = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"];

  if (state.calView === "month") {
    wrap.classList.add("month-grid");
    wrap.innerHTML = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
      .map((h) => `<div class="cal-weekday-head">${h}</div>`).join("");
    let cursor = new Date(rng.fetchStart.getTime());
    while (cursor < rng.fetchEnd) {
      const d0 = Math.floor(cursor.getTime() / 1000);
      const nextD = addDays(cursor, 1);
      const d1 = Math.floor(nextD.getTime() / 1000);
      const isToday = isSameDay(cursor, today0);
      const isPast = cursor < today0;
      const isBeyond = d0 >= maxTs;
      const canPick = !isPast && !isBeyond;
      const inMonth = cursor.getMonth() === rng.monthIndex;
      const dayItems = items.filter((it) => it.start_ts < d1 && it.end_ts > d0);
      const dateAttr = toDateInputValue(cursor);

      const cell = document.createElement("div");
      cell.className = "month-cell" + (inMonth ? "" : " other-month") + (isToday ? " is-today" : "") + (isBeyond ? " is-out-of-range" : "") + (canPick ? " clickable" : "");
      if (canPick) {
        cell.dataset.action = "pick-day";
        cell.dataset.date = dateAttr;
      }
      const shown = dayItems.slice(0, 2).map((it) => {
        const sShow = it.start_ts < d0 ? "00:00" : fmtShortTime(it.start_ts);
        return `<div class="month-pill ${esc(it.status)}">${sShow} ${esc(it.username)}</div>`;
      }).join("");
      const more = dayItems.length > 2 ? `<div class="month-more">+${dayItems.length - 2}</div>` : "";
      cell.innerHTML = `
        <div class="month-cell-head">
          <span class="month-cell-num">${cursor.getDate()}${isToday ? '<span class="today-pill">今天</span>' : ""}</span>
          <button type="button" class="month-detail-btn" data-action="view-week-of" data-date="${dateAttr}">周</button>
        </div>
        ${buildOccBarHtml(dayItems, d0, d1)}
        ${shown}${more}
      `;
      wrap.appendChild(cell);
      cursor = nextD;
    }
  } else {
    wrap.classList.remove("month-grid");
    const count = rng.days || 7;
    for (let i = 0; i < count; i++) {
      const dt = addDays(rng.fetchStart, i);
      const d0 = Math.floor(dt.getTime() / 1000);
      const d1 = Math.floor(addDays(dt, 1).getTime() / 1000);
      const isToday = isSameDay(dt, today0);
      const isPast = dt < today0;
      const isBeyond = d0 >= maxTs;
      const canPick = !isPast && !isBeyond;
      const dayItems = items.filter((it) => it.start_ts < d1 && it.end_ts > d0);
      const dateAttr = toDateInputValue(dt);

      const col = document.createElement("div");
      col.className = "day-col" + (isToday ? " is-today" : "") + (isPast ? " is-past" : (isBeyond ? " is-out-of-range" : " clickable"));
      if (canPick) {
        col.dataset.action = "pick-day";
        col.dataset.date = dateAttr;
      }

      const itemsHtml = dayItems.length
        ? `<div class="day-items">` + dayItems.map((it) => {
            const sShow = it.start_ts < d0 ? "00:00" : fmtShortTime(it.start_ts);
            const eShow = it.end_ts > d1 ? "24:00" : fmtShortTime(it.end_ts);
            return `
              <div class="day-item ${esc(it.status)}">
                <div class="di-time">${sShow}–${eShow}</div>
                <div>${esc(it.username)}</div>
                ${it.purpose ? `<div class="di-purpose" title="${esc(it.purpose)}">${esc(it.purpose)}</div>` : ""}
              </div>
            `;
          }).join("") + `</div>`
        : `<div class="day-empty-quiet">${isPast ? "已过" : (isBeyond ? "超 7 天" : "空闲")}</div>`;

      col.innerHTML = `
        <div class="day-title">
          <div class="day-title-left">
            <span>${dt.getMonth() + 1}/${dt.getDate()}</span>
            <span class="muted">${weekDays[dt.getDay()]}</span>
            ${isToday ? '<span class="today-pill">今天</span>' : ""}
          </div>
          ${canPick ? `<button type="button" class="day-add-icon" data-action="pick-day" data-date="${dateAttr}" title="预约当天空闲时段">+</button>` : ""}
        </div>
        ${buildOccBarHtml(dayItems, d0, d1)}
        ${itemsHtml}
      `;
      wrap.appendChild(col);
    }
  }
  updateDurationPreview();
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
  const W = 560;
  const H = 152;
  const padL = 38;
  const padR = 10;
  const padT = 10;
  const padB = 22;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;

  const validPoints = hist.filter((pt) => seriesDefs.some((s) => typeof pt[s.key] === "number" && Number.isFinite(pt[s.key])));
  if (!validPoints.length) {
    box.innerHTML = `<div class="day-empty-quiet" style="padding-top:54px">等待采集数据…</div>`;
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
    gridHtml += `<line x1="${padL}" y1="${y}" x2="${W - padR}" y2="${y}" stroke="#f0f0f0" stroke-width="1" />`;
    gridHtml += `<text x="${padL - 6}" y="${Number(y) + 3.5}" text-anchor="end" fill="#7a7a7a" font-size="10">${lbl}</text>`;
  }

  const tFirst = fmtShortTime(validPoints[0].ts);
  const tLast = fmtShortTime(validPoints[validPoints.length - 1].ts);
  gridHtml += `<text x="${padL}" y="${H - 5}" text-anchor="start" fill="#7a7a7a" font-size="10">${tFirst}</text>`;
  if (validPoints.length > 1) {
    gridHtml += `<text x="${W - padR}" y="${H - 5}" text-anchor="end" fill="#7a7a7a" font-size="10">${tLast}</text>`;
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
        seriesHtml += `<path d="${areaPath}" fill="${s.color}" fill-opacity="0.08" stroke="none" />`;
      }
      seriesHtml += `<path d="${linePath}" fill="none" stroke="${s.color}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round" />`;
    }
    const last = coords[coords.length - 1];
    seriesHtml += `<circle cx="${last.x.toFixed(1)}" cy="${last.y.toFixed(1)}" r="3" fill="${s.color}" />`;
  });

  box.innerHTML = `
    <svg class="chart-svg" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" data-chart-id="${esc(chartId)}">
      ${gridHtml}
      ${seriesHtml}
      <line class="chart-crosshair hidden" x1="0" y1="${padT}" x2="0" y2="${padT + plotH}" stroke="#c7c7cc" stroke-width="1" stroke-dasharray="3,3" />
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

async function loadMetrics() {
  const r = await api(`/api/metrics?minutes=${state.monitorMinutes}`);
  if (r.status === 401) return showLogin();
  if (!r.ok) return;
  const { latest = {}, history = [], hardware = {}, degraded, updated_at } = r.data;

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
  renderSvgChart("cpu", "chart-box-cpu", history, [{ key: "cpu_pct", label: "CPU", color: "#0066cc", area: true }], { fixedMax: 100, unit: "%" });

  // 2. GPU
  $("chart-val-gpu").textContent = typeof latest.gpu_util === "number" ? `${latest.gpu_util}%` : "--";
  const gpuSub = [];
  if (hardware.gpu_name) gpuSub.push(hardware.gpu_name);
  if (typeof latest.gpu_mem_util === "number") gpuSub.push(`显存控制器 ${latest.gpu_mem_util}%`);
  if (latest.gpu_clock_mhz) gpuSub.push(`${latest.gpu_clock_mhz} MHz`);
  $("chart-sub-gpu").textContent = gpuSub.join(" · ") || "--";
  renderSvgChart("gpu", "chart-box-gpu", history, [{ key: "gpu_util", label: "GPU", color: "#34c759", area: true }], { fixedMax: 100, unit: "%" });

  // 3. Temp (dual series)
  const tempParts = [];
  if (typeof latest.cpu_temp === "number") tempParts.push(`CPU ${latest.cpu_temp}°C`);
  if (typeof latest.gpu_temp === "number") tempParts.push(`GPU ${latest.gpu_temp}°C`);
  $("chart-val-temp").textContent = tempParts.length ? tempParts.join(" / ") : "--";
  $("chart-sub-temp").textContent = typeof latest.nvme_temp === "number" ? `NVMe 固态硬盘 ${latest.nvme_temp}°C` : "板载温度传感器";
  const tempDefs = [
    { key: "cpu_temp", label: "CPU 温度", color: "#0066cc", area: false },
    { key: "gpu_temp", label: "GPU 温度", color: "#d97706", area: false },
  ];
  renderSvgChart("temp", "chart-box-temp", history, tempDefs, { yMin: 20, fallbackMax: 90, minStep: 20, unit: "°C" });
  renderLegend("chart-leg-temp", tempDefs);

  // 4. Power (only show real CPU power if supported)
  const powerDefs = [{ key: "gpu_power", label: "GPU 功耗", color: "#0066cc", area: true }];
  if (hardware.cpu_power_supported) {
    powerDefs.push({ key: "cpu_power", label: "CPU 功耗", color: "#34c759", area: false });
  }
  $("chart-val-power").textContent = typeof latest.gpu_power === "number" ? `${latest.gpu_power} W` : "--";
  $("chart-sub-power").textContent = hardware.cpu_power_supported ? "GPU / CPU 实时功耗" : "GPU 实时功耗（GB10 统一封装）";
  renderSvgChart("power", "chart-box-power", history, powerDefs, { fallbackMax: 40, minStep: 10, unit: " W" });
  renderLegend("chart-leg-power", powerDefs);

  // 5. Unified memory
  $("chart-val-mem").textContent = typeof latest.mem_pct === "number" ? `${latest.mem_pct.toFixed(1)}%` : "--";
  $("chart-sub-mem").textContent = `${latest.mem_used_gb ?? 0} / ${hardware.mem_total_gb ?? 0} GB`;
  renderSvgChart("mem", "chart-box-mem", history, [{ key: "mem_pct", label: "内存", color: "#5856d6", area: true }], { fixedMax: 100, unit: "%" });

  // 6. Fan RPM
  $("chart-val-fan").textContent = typeof latest.fan_rpm === "number" ? `${latest.fan_rpm} RPM` : "--";
  $("chart-sub-fan").textContent = typeof latest.fan_rpm === "number" ? "主板风扇平均转速" : "当前未检测到转速传感器";
  renderSvgChart("fan", "chart-box-fan", history, [{ key: "fan_rpm", label: "风扇转速", color: "#6e6e73", area: true }], { fallbackMax: 4000, minStep: 500, unit: " RPM" });
}

// ---------- Mine ----------

function renderMine() {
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
  const nowSec = Math.floor(Date.now() / 1000);
  tb.innerHTML = items.map((it) => {
    const hrs = ((it.end_ts - it.start_ts) / 3600).toFixed(2);
    const remTxt = it.status === "active" ? `<div class="muted fine-print">剩 ${fmtHumanMinutes(Math.max(0, (it.end_ts - nowSec) / 60))}</div>` : "";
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
        <td><span class="badge ${esc(it.status)}">${esc(STATUS_LABEL[it.status] || it.status)}</span></td>
        <td>${noteTxt}</td>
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
  if (sub === "online") loadOnlineUsers();
  if (sub === "audit") loadAuditSummary();
  syncMonitorLoop();
}

async function loadOnlineUsers() {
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
    const displaySub = (u.display_name && u.display_name !== u.username)
      ? `<div class="muted fine-print">${esc(u.display_name)}</div>` : "";
    const badges = [
      `<span class="badge ${esc(u.role)}">${u.role === "admin" ? "管理员" : "普通"}</span>`,
      u.is_booked ? `<span class="badge active">预约中</span>` : "",
    ].join(" ");
    return `
      <tr>
        <td><strong>${esc(u.username)}</strong> ${badges}${displaySub}</td>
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
}

function renderAdminUpcoming() {
  const tb = $("admin-upcoming-tbody");
  if (!tb) return;
  const nowSec = Math.floor(Date.now() / 1000);
  const items = state.upcomingReservations.filter((it) => (it.status === "active" || it.status === "approved") && it.end_ts > nowSec);
  tb.innerHTML = items.length ? items.map((it) => {
    const hrs = ((it.end_ts - it.start_ts) / 3600).toFixed(2);
    return `
      <tr>
        <td>#${esc(it.id)}</td>
        <td><strong>${esc(it.username)}</strong></td>
        <td>${fmtDateTime(it.start_ts)}</td>
        <td>${fmtDateTime(it.end_ts)}</td>
        <td>${hrs}h</td>
        <td><span class="badge ${esc(it.status)}">${esc(STATUS_LABEL[it.status] || it.status)}</span></td>
        <td title="${esc(it.purpose || "")}">${esc(String(it.purpose || "-").slice(0, 32))}</td>
        <td><button type="button" class="btn danger xs" data-action="force-cancel" data-id="${esc(it.id)}" data-user="${esc(it.username)}" data-active="${it.status === "active" ? "1" : "0"}">强制取消</button></td>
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
    tb.innerHTML = `<tr><td colspan="7" class="muted">没有匹配的账号</td></tr>`;
    return;
  }

  const quotas = state.overview?.quotas || state.publicInfo?.quotas || {};
  const bookedDesc = fmtQuotaDesc(quotas.booked, "16 核 CPU", "100 GB 内存");
  const adminDesc = fmtQuotaDesc(quotas.admin_unbooked, "2 核 CPU", "4 GB 内存");
  const unbookedDesc = fmtQuotaDesc(quotas.user_unbooked, "1 核 CPU", "1 GB 内存");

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
    const displaySub = (u.display_name && u.display_name !== u.username) ? ` · ${esc(u.display_name)}` : "";
    return `
      <tr>
        <td><strong>${esc(u.username)}</strong>${u.disabled ? ' <span class="badge rejected">禁用</span>' : ""}<div class="muted fine-print">UID ${esc(u.uid)}${displaySub}</div></td>
        <td><span class="badge ${esc(u.role)}">${u.role === "admin" ? "管理员" : "普通用户"}</span></td>
        <td>${modeTag}<span class="muted">${esc(liveLimit)}</span></td>
        <td>${esc(dq.used_gb ?? 0)} / ${esc(u.disk_quota_gb)} GB</td>
        <td>${esc(u.booked_hours)}h</td>
        <td>${esc(onlineTxt)}</td>
        <td class="ops">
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
      <td title="${esc(a.detail || "")}">${esc(String(a.detail || "-").slice(0, 72))}</td>
    </tr>
  `).join("") : `<tr><td colspan="4" class="muted">暂无记录</td></tr>`;
}

async function loadAdmin() {
  const [rp, ru, rn, rnc] = await Promise.all([
    api("/api/admin/pending"),
    api("/api/admin/users"),
    api("/api/admin/notifications"),
    api("/api/admin/notify-config"),
  ]);
  if (rp.status === 401 || ru.status === 401) return showLogin();

  if (rp.ok) {
    const items = rp.data.items || [];
    $("admin-pending-title").textContent = `待审批超 ${state.limitHoursNormal} 小时申请`;
    $("pending-tbody").innerHTML = items.length ? items.map((it) => {
      const hrs = ((it.end_ts - it.start_ts) / 3600).toFixed(2);
      return `
        <tr>
          <td>#${esc(it.id)}</td>
          <td><strong>${esc(it.username)}</strong></td>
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
        <td>${esc(n.target_user || "-")}</td>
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
    msgEl.classList.add("ok");
    msgEl.textContent = st === "pending_approval" ? "已提交审批，批准后生效。" : `预约成功（${STATUS_LABEL[st] || st}）。`;
    $("book-purpose").value = "";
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
  if (!confirm(`确认将 ${username} ${role === "admin" ? "设为管理员" : "降为普通用户"}？`)) return;
  const r = await api(`/api/admin/users/${encodeURIComponent(username)}/role`, { method: "POST", body: JSON.stringify({ role }) });
  toast(r.ok ? "角色已更新" : formatApiError(r.data, "操作失败"));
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
  document.querySelectorAll(".tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === tabName));
  document.querySelectorAll(".tab-panel").forEach((p) => p.classList.add("hidden"));
  $(`tab-${tabName}`).classList.remove("hidden");
  $("chart-tooltip").classList.add("hidden");
  if (tabName === "mine") loadMine();
  if (tabName === "monitor") loadMetrics();
  if (tabName === "admin") loadAdmin();
  syncMonitorLoop();
}

function closeAllModals() {
  document.querySelectorAll(".modal-backdrop").forEach((m) => m.classList.add("hidden"));
  state.pendingBooking = null;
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
  const detailBtn = e.target.closest("button[data-action='view-week-of']");
  if (detailBtn) {
    e.stopPropagation();
    const parts = String(detailBtn.dataset.date || "").split("-").map(Number);
    if (parts.length === 3) {
      state.calView = "week";
      state.calAnchor = getMonday(new Date(parts[0], parts[1] - 1, parts[2]));
      loadCalendar();
    }
    return;
  }
  const pickEl = e.target.closest("[data-action='pick-day']");
  if (pickEl) {
    const parts = String(pickEl.dataset.date || "").split("-").map(Number);
    if (parts.length === 3) fillSmartFreeSlotForDay(parts[0], parts[1] - 1, parts[2]);
  }
});

$("mine-tbody").addEventListener("click", (e) => {
  const extBtn = e.target.closest("button[data-action='extend']");
  if (extBtn) {
    const endTs = Number(extBtn.dataset.endTs);
    if (Number.isFinite(endTs)) {
      $("book-start").value = toLocalInputValue(new Date(endTs * 1000));
      $("book-end").value = toLocalInputValue(new Date((endTs + 7200) * 1000));
      switchTab("calendar");
      updateDurationPreview();
      const box = $("booking-box");
      box.classList.remove("flash");
      void box.offsetWidth;
      box.classList.add("flash");
      clearTimeout(box._flashTimer);
      box._flashTimer = setTimeout(() => box.classList.remove("flash"), 1200);
      toast("已填入续约开始时间");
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
  cancelRes(btn.dataset.id, isAct, `确认强制取消 ${btn.dataset.user} 的${isAct ? "进行中" : ""}预约？`);
});
$("users-tbody").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-action]");
  if (!btn) return;
  const { action, username } = btn.dataset;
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
document.querySelectorAll(".tab").forEach((btn) => btn.addEventListener("click", () => switchTab(btn.dataset.tab)));

document.querySelectorAll(".seg-btn[data-view]").forEach((btn) => {
  btn.addEventListener("click", () => {
    state.calView = btn.dataset.view;
    if (!state.calAnchor) state.calAnchor = localMidnight(new Date());
    loadCalendar();
  });
});
$("cal-today").addEventListener("click", () => { state.calAnchor = localMidnight(new Date()); loadCalendar(); });
$("cal-prev").addEventListener("click", () => {
  if (!state.calAnchor) state.calAnchor = localMidnight(new Date());
  if (state.calView === "week") state.calAnchor = addDays(state.calAnchor, -7);
  else if (state.calView === "twoWeeks") state.calAnchor = addDays(state.calAnchor, -14);
  else state.calAnchor = new Date(state.calAnchor.getFullYear(), state.calAnchor.getMonth() - 1, 1);
  loadCalendar();
});
$("cal-next").addEventListener("click", () => {
  if (!state.calAnchor) state.calAnchor = localMidnight(new Date());
  if (state.calView === "week") state.calAnchor = addDays(state.calAnchor, 7);
  else if (state.calView === "twoWeeks") state.calAnchor = addDays(state.calAnchor, 14);
  else state.calAnchor = new Date(state.calAnchor.getFullYear(), state.calAnchor.getMonth() + 1, 1);
  loadCalendar();
});
$("cal-jump-date").addEventListener("change", (e) => {
  const parts = String(e.target.value || "").split("-").map(Number);
  if (parts.length !== 3) return;
  state.calAnchor = new Date(parts[0], parts[1] - 1, parts[2], 0, 0, 0, 0);
  loadCalendar();
});
$("cal-refresh").addEventListener("click", () => { loadCalendar(); loadOverview(); loadUpcomingForChecks(); });

document.querySelectorAll("#mine-filter-bar .seg-btn").forEach((btn) => {
  btn.addEventListener("click", () => { state.mineFilter = btn.dataset.mineFilter; renderMine(); });
});
$("mine-refresh").addEventListener("click", loadMine);
$("admin-refresh").addEventListener("click", () => { loadUpcomingForChecks(); loadAdmin(); });
$("user-search").addEventListener("input", renderAdminUsers);
$("user-role-filter").addEventListener("change", renderAdminUsers);

$("start-quick-btns").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-start-mode]");
  if (!btn) return;
  const curS = new Date($("book-start").value).getTime();
  const curE = new Date($("book-end").value).getTime();
  const durMs = (Number.isFinite(curS) && Number.isFinite(curE) && curE > curS) ? (curE - curS) : 7200000;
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
  $("book-start").value = toLocalInputValue(start);
  $("book-end").value = toLocalInputValue(end);
  updateDurationPreview();
});
$("dur-quick-btns").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-dur]");
  if (!btn) return;
  const base = $("book-start").value ? new Date($("book-start").value) : new Date(getServerMinuteFloorSec() * 1000);
  if (isNaN(base.getTime())) return;
  const endMs = Math.min(base.getTime() + Number(btn.dataset.dur) * 3600000, getMaxAllowedTs() * 1000);
  $("book-end").value = toLocalInputValue(new Date(endMs));
  updateDurationPreview();
});
$("book-start").addEventListener("change", updateDurationPreview);
$("book-end").addEventListener("change", updateDurationPreview);

$("book-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const sMs = new Date($("book-start").value).getTime();
  const eMs = new Date($("book-end").value).getTime();
  const msgEl = $("book-msg");
  const startSec = Math.floor(sMs / 1000);
  const endSec = Math.floor(eMs / 1000);
  const nowMinSec = getServerMinuteFloorSec();
  const maxTs = getMaxAllowedTs();
  if (!Number.isFinite(sMs) || !Number.isFinite(eMs) || eMs <= sMs) {
    msgEl.classList.remove("hidden", "ok");
    msgEl.classList.add("err");
    msgEl.textContent = "结束时间须晚于开始时间";
    return;
  }
  if (startSec < nowMinSec) {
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
    btn.disabled = false;
    btn.textContent = "提交预约";
  }
});

$("confirm1-cancel").addEventListener("click", closeAllModals);
$("confirm1-ok").addEventListener("click", () => {
  $("modal-confirm1").classList.add("hidden");
  const info = state.pendingConfirmInfo || {};
  $("confirm2-body").innerHTML = `
    <p>累计 <strong>${esc(info.total_hours)} 小时</strong>（超 ${esc(info.limit_hours)} 小时免审上限），提交后标记为「待审批」。</p>
    <p>管理员批准前暂不解锁 GPU，确认提交吗？</p>
  `;
  $("modal-confirm2").classList.remove("hidden");
});
$("confirm2-cancel").addEventListener("click", closeAllModals);
$("confirm2-ok").addEventListener("click", async () => {
  $("modal-confirm2").classList.add("hidden");
  if (!state.pendingBooking) return;
  const payload = { ...state.pendingBooking, confirm_step1: true, confirm_step2: true };
  state.pendingBooking = null;
  await submitReservation(payload);
});
document.querySelectorAll(".modal-backdrop").forEach((backdrop) => {
  backdrop.addEventListener("click", (e) => { if (e.target === backdrop) closeAllModals(); });
});
document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeAllModals(); });
document.addEventListener("visibilitychange", syncMonitorLoop);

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
      toast(`已创建账号 ${r.data.username}`);
      loadAdmin();
    } else {
      $("nu-error").textContent = formatApiError(r.data, "创建失败");
      $("nu-error").classList.remove("hidden");
    }
  } finally {
    if (submitBtn) { submitBtn.disabled = false; submitBtn.textContent = "创建账号"; }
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
      if (state.activeTab === "calendar") {
        loadCalendar();
        loadUpcomingForChecks();
      }
    }
  }, 30000);
})();
