const state = {
  user: null,
  overview: null,
  calOffsetDays: 0,
  pendingBooking: null,
  pendingConfirmInfo: null,
  unbookedMaxMinutes: 360,
};

const STATUS_LABEL = {
  pending_approval: "待管理员审批",
  approved: "已预约",
  active: "进行中",
  completed: "已完成",
  cancelled: "已取消",
  cancelled_idle: "GPU空闲取消",
  rejected: "已驳回",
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
  if (raw === undefined || raw === null || raw === "" || raw === "infinity" || raw === "[not set]") {
    return "-";
  }
  const n = Number(raw);
  if (!Number.isFinite(n) || n < 0) return "-";
  return `${(n / (1024 ** 3)).toFixed(1)}G`;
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

function toLocalInputValue(d) {
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}`;
}

function toast(msg, ms = 2800) {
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

function showLogin() {
  state.user = null;
  state.overview = null;
  state.pendingBooking = null;
  state.pendingConfirmInfo = null;
  $("login-view").classList.remove("hidden");
  $("app-view").classList.add("hidden");
}

function showApp() {
  $("login-view").classList.add("hidden");
  $("app-view").classList.remove("hidden");
  const isAdmin = state.user.role === "admin";
  $("whoami-badge").textContent = `${state.user.username}（${isAdmin ? "管理员" : "普通用户"}）`;
  $("tab-btn-admin").classList.toggle("hidden", !isAdmin);
  setDefaultBookTimes();
  refreshAll();
}

function setDefaultBookTimes() {
  const now = new Date();
  now.setSeconds(0, 0);
  const end = new Date(now.getTime() + 2 * 3600 * 1000);
  $("book-start").value = toLocalInputValue(now);
  $("book-end").value = toLocalInputValue(end);
  updateDurationPreview();
}

function updateDurationPreview() {
  const s = new Date($("book-start").value).getTime();
  const e = new Date($("book-end").value).getTime();
  if (!isNaN(s) && !isNaN(e) && e > s) {
    const h = ((e - s) / 3600000).toFixed(2);
    $("book-duration-preview").textContent = `本次申请时长：${h} 小时`;
  } else {
    $("book-duration-preview").textContent = "";
  }
}

async function refreshAll() {
  await Promise.all([loadOverview(), loadCalendar(), loadMine()]);
  if (state.user && state.user.role === "admin") {
    await loadAdmin();
  }
}

async function loadOverview() {
  const r = await api("/api/overview");
  if (r.status === 401) return showLogin();
  if (!r.ok) return;
  state.overview = r.data;
  const { active_reservation: act, gpu, me, system, pending_approval_count, policy } = r.data;
  state.unbookedMaxMinutes = Number(policy.unbooked_login_max_minutes) || 360;

  const hwTag = $("hardware-tag");
  if (hwTag && gpu && system) {
    hwTag.textContent = `${gpu.name || "GPU"} · ${system.cpu_count || "-"}核 · ${system.mem_total_gb || "-"}G内存`;
  }

  if (act) {
    $("stat-owner").textContent = act.username;
    const remMin = Math.max(0, Math.round((act.end_ts - r.data.server_time) / 60));
    $("stat-owner-sub").textContent = `至 ${fmtDateTime(act.end_ts)}（剩余 ${(remMin / 60).toFixed(1)}h）`;
  } else {
    $("stat-owner").textContent = "当前空闲";
    $("stat-owner-sub").textContent = "未预约者默认 1核 / 1G + 512M Swap / 无GPU";
  }

  $("stat-gpu").textContent = `${gpu.util_percent ?? 0}% 利用率`;
  if (act) {
    const idleMin = Math.round((act.idle_seconds || 0) / 60);
    $("stat-gpu-sub").textContent = `计算进程 ${gpu.compute_apps.length} 个 · 已空闲 ${idleMin}/${policy.gpu_idle_cancel_minutes} 分钟`;
  } else {
    $("stat-gpu-sub").textContent = `${gpu.name} · 计算进程 ${gpu.compute_apps.length} 个`;
  }

  if (me.role === "admin") {
    $("stat-budget").textContent = `豁免上限（在约 ${me.booked_hours}h）`;
    $("stat-budget-sub").textContent = "管理员未预约默认 2核 / 4G 内存";
  } else {
    $("stat-budget").textContent = `${me.booked_hours} / ${policy.max_booking_hours_normal} 小时`;
    $("stat-budget-sub").textContent = me.is_currently_booked
      ? "当前已解锁：16核 / 100G / 独占GPU"
      : `剩余自动通过额度 ${me.remaining_48h_budget}h · 已在线 ${me.unbooked_elapsed_minutes}/${state.unbookedMaxMinutes} 分钟`;
  }

  const dq = me.disk_usage || {};
  $("stat-disk").textContent = `${dq.used_gb ?? 0} / ${me.disk_quota_gb} GB`;
  $("stat-sys-sub").textContent = `整机内存 ${system.mem_used_gb}/${system.mem_total_gb}G · 负载 ${system.load1}`;

  const badge = $("pending-badge");
  if (pending_approval_count > 0) {
    badge.textContent = pending_approval_count;
    badge.classList.remove("hidden");
  } else {
    badge.classList.add("hidden");
  }

  const stb = $("slurm-tbody");
  if (stb) {
    const jobs = r.data.slurm_jobs || [];
    stb.innerHTML = jobs.length ? jobs.map((j) => `
      <tr>
        <td><strong>${esc(j.job_id)}</strong></td>
        <td>${esc(j.user)}</td>
        <td>${esc(j.name)}</td>
        <td><span class="badge ${j.state === "RUNNING" ? "active" : "pending_approval"}">${esc(j.state)}</span></td>
        <td>${esc(j.time_used)} / ${esc(j.time_limit)}</td>
        <td>${esc(j.cpus)}c / ${esc(j.mem)} / ${esc(j.gres || "-")}</td>
        <td>${esc(j.reason_or_node)}</td>
      </tr>
    `).join("") : `<tr><td colspan="7" class="muted">当前无运行或排队中的 Slurm 作业</td></tr>`;
  }
}

async function loadCalendar() {
  const base = new Date();
  base.setHours(0, 0, 0, 0);
  base.setDate(base.getDate() + state.calOffsetDays);
  const startTs = Math.floor(base.getTime() / 1000);
  const endTs = startTs + 7 * 86400;
  const endDate = new Date((endTs - 86400) * 1000);
  $("cal-range").textContent = `${base.getMonth() + 1}/${base.getDate()} - ${endDate.getMonth() + 1}/${endDate.getDate()}`;

  const r = await api(`/api/reservations?start_ts=${startTs}&end_ts=${endTs}`);
  if (r.status === 401) return showLogin();
  if (!r.ok) return;
  const items = r.data.items || [];
  const wrap = $("calendar-list");
  wrap.innerHTML = "";
  const weekDays = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"];

  for (let i = 0; i < 7; i++) {
    const d0 = startTs + i * 86400;
    const d1 = d0 + 86400;
    const dt = new Date(d0 * 1000);
    const col = document.createElement("div");
    col.className = "day-col";
    const dayItems = items.filter((it) => it.start_ts < d1 && it.end_ts > d0);
    col.innerHTML = `<div class="day-title"><span>${dt.getMonth() + 1}/${dt.getDate()}</span><span class="muted">${weekDays[dt.getDay()]}</span></div>`;
    if (dayItems.length === 0) {
      col.innerHTML += `<div class="day-empty">全天可约</div>`;
    } else {
      for (const it of dayItems) {
        const sShow = it.start_ts < d0 ? "00:00" : fmtShortTime(it.start_ts);
        const eShow = it.end_ts > d1 ? "24:00" : fmtShortTime(it.end_ts);
        col.innerHTML += `
          <div class="day-item ${esc(it.status)}">
            <div class="di-time">${sShow} - ${eShow}</div>
            <div>${esc(it.username)} · ${esc(STATUS_LABEL[it.status] || it.status)}</div>
            ${it.purpose ? `<div style="opacity:.9">${esc(it.purpose.slice(0, 20))}</div>` : ""}
          </div>
        `;
      }
    }
    wrap.appendChild(col);
  }
}

async function loadMine() {
  const r = await api("/api/reservations?mine_only=true");
  if (r.status === 401) return showLogin();
  if (!r.ok) return;
  const tb = $("mine-tbody");
  const items = r.data.items || [];
  if (items.length === 0) {
    tb.innerHTML = `<tr><td colspan="7" class="muted">暂无预约记录</td></tr>`;
    return;
  }
  tb.innerHTML = items.map((it) => {
    const hrs = ((it.end_ts - it.start_ts) / 3600).toFixed(2);
    const canCancel = ["pending_approval", "approved", "active"].includes(it.status);
    return `
      <tr>
        <td>#${esc(it.id)}</td>
        <td>${fmtDateTime(it.start_ts)}</td>
        <td>${fmtDateTime(it.end_ts)}</td>
        <td>${hrs}h</td>
        <td><span class="badge ${esc(it.status)}">${esc(STATUS_LABEL[it.status] || it.status)}</span></td>
        <td>${esc(it.purpose || it.reject_reason || "-")}</td>
        <td>${canCancel ? `<button type="button" class="btn danger xs" data-action="cancel" data-id="${esc(it.id)}" data-active="${it.status === "active" ? "1" : "0"}">取消</button>` : "-"}</td>
      </tr>
    `;
  }).join("");
}

async function cancelRes(id, isActive) {
  const msg = isActive
    ? "该预约正在进行中，取消将立即执行严格硬回收（撤销 GPU 并降回未预约配额）。确定取消吗？"
    : "确定要取消这条预约吗？";
  if (!confirm(msg)) return;
  const r = await api(`/api/reservations/${encodeURIComponent(id)}/cancel`, { method: "POST" });
  if (r.ok) {
    toast("预约已取消");
    refreshAll();
  } else {
    toast(formatApiError(r.data, "取消失败"));
  }
}

async function submitReservation(payload) {
  const r = await api("/api/reservations", {
    method: "POST",
    body: JSON.stringify(payload),
  });
  if (r.status === 409 && r.data.requires_double_confirm) {
    state.pendingBooking = payload;
    state.pendingConfirmInfo = r.data;
    $("confirm1-body").innerHTML = `
      <p>你当前在约时长（进行中剩余 + 未来已约/待审）：<strong>${esc(r.data.current_hours)} 小时</strong></p>
      <p>本次新增预约时长：<strong>${esc(r.data.request_hours)} 小时</strong></p>
      <p>合计在约时长：<strong style="color:#dc2626">${esc(r.data.total_hours)} 小时</strong>（超过普通用户上限 <strong>${esc(r.data.limit_hours)} 小时</strong>）</p>
      <p>是否继续申请超额预约并进入下一步确认？</p>
    `;
    $("modal-confirm1").classList.remove("hidden");
    return;
  }
  const msgEl = $("book-msg");
  msgEl.classList.remove("hidden", "ok", "err");
  if (r.ok) {
    const st = r.data.reservation.status;
    msgEl.classList.add("ok");
    msgEl.textContent = st === "pending_approval"
      ? "已提交管理员审批，当前标记为“待管理员审批”，批准后生效。"
      : `预约成功（状态：${STATUS_LABEL[st] || st}）！`;
    $("book-purpose").value = "";
    refreshAll();
  } else {
    msgEl.classList.add("err");
    msgEl.textContent = formatApiError(r.data, "提交失败");
  }
}

async function loadAdmin() {
  const [rp, ru, ra, rn, rnc] = await Promise.all([
    api("/api/admin/pending"),
    api("/api/admin/users"),
    api("/api/admin/audit"),
    api("/api/admin/notifications"),
    api("/api/admin/notify-config"),
  ]);

  if (rp.status === 401 || ru.status === 401) return showLogin();

  if (rp.ok) {
    const items = rp.data.items || [];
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

  if (ru.ok) {
    const items = ru.data.items || [];
    $("users-tbody").innerHTML = items.map((u) => {
      const dq = u.disk_usage || {};
      const sl = u.slice || {};
      const modeText = u.is_currently_booked
        ? `<span class="badge active">重度 16核/100G+GPU</span>`
        : u.role === "admin"
          ? `<span class="badge admin">管理豁免 2核/4G</span>`
          : `<span class="badge user">受限 1核/1G+512M</span>`;
      const memMaxTxt = fmtBytesToGiB(sl.MemoryMax);
      const nextRole = u.role === "admin" ? "user" : "admin";
      const onlineTxt = (u.role === "admin" || u.is_currently_booked)
        ? "-"
        : `${esc(u.unbooked_elapsed_minutes)}/${state.unbookedMaxMinutes} 分钟`;
      const nextDisabled = u.disabled ? "0" : "1";
      return `
        <tr>
          <td><strong>${esc(u.username)}</strong>${u.disabled ? ' <span class="badge rejected">禁用</span>' : ""}</td>
          <td>${esc(u.uid)}</td>
          <td><span class="badge ${esc(u.role)}">${u.role === "admin" ? "管理员" : "普通用户"}</span></td>
          <td>${modeText} <span class="muted">(${esc(sl.CPUQuotaPerSecUSec || "-")}/${memMaxTxt})</span></td>
          <td>${esc(dq.used_gb ?? 0)} / ${esc(u.disk_quota_gb)} GB</td>
          <td>${esc(u.booked_hours)}h</td>
          <td>${onlineTxt}</td>
          <td class="ops">
            <button type="button" class="btn ghost xs" data-action="role" data-username="${esc(u.username)}" data-role="${nextRole}">${nextRole === "admin" ? "设为管理员" : "降为普通"}</button>
            <button type="button" class="btn ghost xs" data-action="password" data-username="${esc(u.username)}">改密</button>
            <button type="button" class="btn ghost xs" data-action="quota" data-username="${esc(u.username)}" data-quota="${esc(u.disk_quota_gb)}">配额</button>
            <button type="button" class="btn ${u.disabled ? "primary" : "danger"} xs" data-action="lock" data-username="${esc(u.username)}" data-disabled="${nextDisabled}">${u.disabled ? "启用" : "禁用"}</button>
          </td>
        </tr>
      `;
    }).join("");
  }

  if (rnc.ok) {
    const dt = rnc.data.dingtalk || {};
    $("dingtalk-status").innerHTML =
      `接口状态：<strong>${dt.active ? "已启用" : "预留未启用（仅记录日志）"}</strong> · Webhook：${dt.webhook_configured ? "已配置" : "未填写"} · 加签 Secret：${dt.secret_configured ? "已配置" : "未填写"}<br/>配置路径：<code>/etc/spark-booking/config.yaml</code> → <code>notifications.dingtalk</code>`;
  }

  if (rn.ok) {
    const items = rn.data.items || [];
    $("notif-tbody").innerHTML = items.length ? items.map((n) => `
      <tr>
        <td>${fmtDateTime(n.ts)}</td>
        <td>${esc(n.event_type)}</td>
        <td>${esc(n.target_user || "-")}</td>
        <td>${n.sent ? "已发送" : esc(n.response)}</td>
        <td>${esc(n.title)}</td>
      </tr>
    `).join("") : `<tr><td colspan="5" class="muted">暂无记录</td></tr>`;
  }

  if (ra.ok) {
    const items = ra.data.items || [];
    $("audit-tbody").innerHTML = items.length ? items.map((a) => `
      <tr>
        <td>${fmtDateTime(a.ts)}</td>
        <td>${esc(a.actor)}</td>
        <td>${esc(a.action)}</td>
        <td>${esc(a.target)}</td>
        <td title="${esc(a.detail)}">${esc(String(a.detail || "").slice(0, 60))}</td>
      </tr>
    `).join("") : `<tr><td colspan="5" class="muted">暂无审计日志</td></tr>`;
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
  const r = await api(`/api/admin/reservations/${encodeURIComponent(id)}/reject`, {
    method: "POST",
    body: JSON.stringify({ reason }),
  });
  toast(r.ok ? "已驳回" : formatApiError(r.data, "操作失败"));
  refreshAll();
}

async function toggleRole(username, role) {
  const label = role === "admin" ? "设为管理员" : "降级为普通用户";
  if (!confirm(`确认将 ${username} ${label}？`)) return;
  const r = await api(`/api/admin/users/${encodeURIComponent(username)}/role`, {
    method: "POST",
    body: JSON.stringify({ role }),
  });
  toast(r.ok ? "角色已更新" : formatApiError(r.data, "操作失败"));
  refreshAll();
}

async function resetPw(username) {
  const pw = prompt(`请输入 ${username} 的新密码（至少 6 位）：`);
  if (pw === null) return;
  if (pw.length < 6) {
    toast("密码长度至少为 6 位");
    return;
  }
  const r = await api(`/api/admin/users/${encodeURIComponent(username)}/password`, {
    method: "POST",
    body: JSON.stringify({ password: pw }),
  });
  toast(r.ok ? "密码已重置" : formatApiError(r.data, "操作失败"));
}

async function editQuota(username, cur) {
  const v = prompt(`设置 ${username} 的磁盘配额（GB，1-3500）：`, String(cur));
  if (v === null) return;
  const quotaGb = Number(v.trim());
  if (!Number.isInteger(quotaGb) || quotaGb < 1 || quotaGb > 3500) {
    toast("磁盘配额须为 1 - 3500 之间的整数");
    return;
  }
  const r = await api(`/api/admin/users/${encodeURIComponent(username)}/quota`, {
    method: "POST",
    body: JSON.stringify({ disk_quota_gb: quotaGb }),
  });
  toast(r.ok ? "磁盘配额已更新" : formatApiError(r.data, "操作失败"));
  refreshAll();
}

async function toggleLock(username, disabled) {
  const actionLabel = disabled ? "禁用" : "启用";
  if (disabled && !confirm(`确认禁用账号 ${username}？将同时取消其当前与未来预约并清退登录。`)) return;
  const r = await api(`/api/admin/users/${encodeURIComponent(username)}/lock`, {
    method: "POST",
    body: JSON.stringify({ disabled }),
  });
  toast(r.ok ? `账号已${actionLabel}` : formatApiError(r.data, "操作失败"));
  refreshAll();
}

// Delegated table action handlers
$("mine-tbody").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-action='cancel']");
  if (!btn) return;
  cancelRes(btn.dataset.id, btn.dataset.active === "1");
});

$("pending-tbody").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-action]");
  if (!btn) return;
  if (btn.dataset.action === "approve") approveRes(btn.dataset.id);
  if (btn.dataset.action === "reject") rejectRes(btn.dataset.id);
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

// Event bindings
$("login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  $("login-error").classList.add("hidden");
  const r = await api("/api/login", {
    method: "POST",
    body: JSON.stringify({
      username: $("login-user").value.trim(),
      password: $("login-pass").value,
    }),
  });
  if (r.ok) {
    state.user = r.data.user;
    showApp();
  } else {
    $("login-error").textContent = formatApiError(r.data, "登录失败");
    $("login-error").classList.remove("hidden");
  }
});

$("btn-logout").addEventListener("click", async () => {
  await api("/api/logout", { method: "POST" });
  showLogin();
});

document.querySelectorAll(".tab").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".tab").forEach((b) => b.classList.remove("active"));
    document.querySelectorAll(".tab-panel").forEach((p) => p.classList.add("hidden"));
    btn.classList.add("active");
    $("tab-" + btn.dataset.tab).classList.remove("hidden");
    if (btn.dataset.tab === "mine") loadMine();
    if (btn.dataset.tab === "admin") loadAdmin();
  });
});

document.querySelectorAll(".quick-btns button").forEach((btn) => {
  btn.addEventListener("click", () => {
    const startVal = $("book-start").value;
    const base = startVal ? new Date(startVal) : new Date();
    if (isNaN(base.getTime())) return;
    const end = new Date(base.getTime() + Number(btn.dataset.dur) * 3600 * 1000);
    $("book-end").value = toLocalInputValue(end);
    updateDurationPreview();
  });
});
$("book-start").addEventListener("change", updateDurationPreview);
$("book-end").addEventListener("change", updateDurationPreview);

$("book-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const sMs = new Date($("book-start").value).getTime();
  const eMs = new Date($("book-end").value).getTime();
  const msgEl = $("book-msg");
  if (!Number.isFinite(sMs) || !Number.isFinite(eMs) || eMs <= sMs) {
    msgEl.classList.remove("hidden", "ok");
    msgEl.classList.add("err");
    msgEl.textContent = "请选择有效的开始和结束时间（结束时间须晚于开始时间）";
    return;
  }
  await submitReservation({
    start_ts: Math.floor(sMs / 1000),
    end_ts: Math.floor(eMs / 1000),
    purpose: $("book-purpose").value.trim(),
    confirm_step1: false,
    confirm_step2: false,
  });
});

// Two-step confirmation modals
$("confirm1-cancel").addEventListener("click", () => {
  $("modal-confirm1").classList.add("hidden");
  state.pendingBooking = null;
});
$("confirm1-ok").addEventListener("click", () => {
  $("modal-confirm1").classList.add("hidden");
  const info = state.pendingConfirmInfo || {};
  $("confirm2-body").innerHTML = `
    <p>这是提交前的<strong>最终确认</strong>：本次申请合计 <strong>${esc(info.total_hours)} 小时</strong>（超出 ${esc(info.limit_hours)} 小时上限）。</p>
    <p>提交后该时段将标记为 <strong style="color:#d97706">“待管理员审批”</strong>，在管理员批准前<strong>不会生效</strong>且不解锁 GPU。</p>
    <p>确认要将此申请提交给管理员审批吗？</p>
  `;
  $("modal-confirm2").classList.remove("hidden");
});
$("confirm2-cancel").addEventListener("click", () => {
  $("modal-confirm2").classList.add("hidden");
  state.pendingBooking = null;
});
$("confirm2-ok").addEventListener("click", async () => {
  $("modal-confirm2").classList.add("hidden");
  if (!state.pendingBooking) return;
  const payload = { ...state.pendingBooking, confirm_step1: true, confirm_step2: true };
  state.pendingBooking = null;
  await submitReservation(payload);
});

$("cal-prev").addEventListener("click", () => { state.calOffsetDays -= 7; loadCalendar(); });
$("cal-next").addEventListener("click", () => { state.calOffsetDays += 7; loadCalendar(); });
$("cal-refresh").addEventListener("click", () => { loadCalendar(); loadOverview(); });
$("mine-refresh").addEventListener("click", loadMine);
$("admin-refresh").addEventListener("click", loadAdmin);

$("btn-open-create-user").addEventListener("click", () => {
  $("nu-error").classList.add("hidden");
  $("create-user-form").reset();
  $("nu-quota").value = 300;
  $("modal-create-user").classList.remove("hidden");
});
$("nu-cancel").addEventListener("click", () => $("modal-create-user").classList.add("hidden"));
$("create-user-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const submitBtn = e.currentTarget.querySelector("button[type='submit']");
  const origText = submitBtn ? submitBtn.textContent : "";
  $("nu-error").classList.add("hidden");
  const quotaGb = Number($("nu-quota").value);
  if (!Number.isInteger(quotaGb) || quotaGb < 1 || quotaGb > 3500) {
    $("nu-error").textContent = "磁盘配额须为 1 - 3500 之间的整数";
    $("nu-error").classList.remove("hidden");
    return;
  }
  if (submitBtn) {
    submitBtn.disabled = true;
    submitBtn.textContent = "创建中...";
  }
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
      toast(`已创建隔离账号 ${r.data.username}`);
      loadAdmin();
    } else {
      $("nu-error").textContent = formatApiError(r.data, "创建失败");
      $("nu-error").classList.remove("hidden");
    }
  } finally {
    if (submitBtn) {
      submitBtn.disabled = false;
      submitBtn.textContent = origText;
    }
  }
});

$("btn-test-dingtalk").addEventListener("click", async () => {
  const r = await api("/api/admin/notify-test", { method: "POST" });
  toast(r.ok ? `已记录测试消息（发送状态：${r.data.sent ? "已送达" : r.data.response}）` : formatApiError(r.data, "测试失败"));
  loadAdmin();
});

// Boot
(async function init() {
  const jhLink = $("btn-jupyterhub");
  if (jhLink) {
    jhLink.href = `${window.location.protocol}//${window.location.hostname}:8000`;
  }
  const r = await api("/api/me");
  if (r.ok && r.data.user) {
    state.user = r.data.user;
    showApp();
  } else {
    showLogin();
  }
  setInterval(() => {
    if (state.user) loadOverview();
  }, 30000);
})();
