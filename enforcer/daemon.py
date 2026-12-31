import json
import os
import re
import signal
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Deque, Dict, Optional, Tuple

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from common.config import (
    format_ts,
    get_admin_jupyter_idle_seconds,
    get_config_mtime_ns,
    get_contiguous_gap_seconds,
    get_enforcer_pid_path,
    get_metrics_json_path,
    get_metrics_touch_path,
    get_run_dir,
    get_slurm_default_account,
    get_slurm_state_path,
    get_status_json_path,
    get_telemetry_config,
    get_user_jupyter_idle_seconds,
    get_web_public_url,
    load_config,
)
from common.db import (
    checkpoint_wal,
    db_session,
    find_recent_completed_for_continuation,
    find_recent_ended_for_idle_carry,
    get_active_reservation,
    get_bridged_continuation,
    get_contiguous_chain_end_ts,
    get_effective_active_reservation,
    init_db,
    log_audit,
    run_db_maintenance,
    sync_existing_human_users_detailed,
    update_bridged_idle_seconds,
)
from common.metrics_store import (
    init_metrics_db,
    load_recent_metrics_samples,
    prune_metrics_history,
    record_metrics_sample,
)
from common.sysops import (
    apply_gpu_acls,
    apply_slice_limits,
    cancel_slurm_user_jobs,
    conda_provisioning_available,
    ensure_slurm_account_user,
    evict_unbooked_user,
    extend_slurm_user_jobs,
    get_active_loginctl_users,
    get_all_disk_quotas,
    get_all_user_slice_usage,
    get_clk_tck,
    get_cpu_freq_ghz,
    get_gpu_status,
    get_host_sensors,
    get_running_jupyter_units_cpu,
    get_slurm_queue,
    get_system_boot_time,
    get_system_stats,
    get_uid,
    get_user_pids,
    get_user_slice_memory_current_mb,
    hard_reclaim_user,
    has_stale_conda_provisioning,
    notify_user_ttys,
    provision_user_conda,
    read_pid_cpu_ticks,
    read_proc_stat_totals,
    reclaim_rogue_gpu_processes,
    reset_slice_limits,
    seat0_gui_users_from_sessions,
    set_disk_quota,
    slurm_available,
    stop_user_jupyter_units,
    summarize_slurm_user_allocations,
    sync_slurm_partition,
    write_slurm_active_env,
)
from notify.dingtalk import NotificationService, notify_async


def _fmt_ts(ts: int, cfg: Optional[Dict[str, Any]] = None) -> str:
    return format_ts(ts, cfg=cfg)


def _parse_cpu_pct(raw: Any, default_pct: int = 1600) -> int:
    s = str(raw or "").strip()
    if s.endswith("%"):
        try:
            return max(100, int(round(float(s[:-1]))))
        except ValueError:
            return default_pct
    return default_pct


def _parse_mem_mb(raw: Any, default_mb: int = 102400) -> int:
    s = str(raw or "").strip().upper()
    try:
        if s.endswith("T"):
            return max(512, int(round(float(s[:-1]) * 1024 * 1024)))
        if s.endswith("G"):
            return max(512, int(round(float(s[:-1]) * 1024)))
        if s.endswith("M"):
            return max(512, int(round(float(s[:-1]))))
        if s.endswith("K"):
            return max(512, int(round(float(s[:-1]) / 1024)))
    except ValueError:
        pass
    return default_mb


def _has_active_gpu_slurm_job(slurm_jobs: list, username: str) -> bool:
    for job in slurm_jobs or []:
        if str(job.get("user") or "").strip() != username:
            continue
        state = str(job.get("state") or "").strip().upper()
        if state not in ("RUNNING", "COMPLETING"):
            continue
        gres = str(job.get("gres") or "").strip().lower()
        if "gpu" in gres and not re.search(r"gpu(?::[a-z0-9_.-]+)*[:=]0(?:\b|\()", gres):
            return True
    return False


def _effective_booked_quota(
    booked_cfg: Dict[str, Any],
    alloc_info: Optional[Dict[str, Any]],
    current_slice_mem_mb: int = 0,
) -> Tuple[str, Dict[str, Any]]:
    if not alloc_info or (int(alloc_info.get("mem_mb") or 0) <= 0 and int(alloc_info.get("cpus") or 0) <= 0):
        return "booked", booked_cfg
    base_cpu = _parse_cpu_pct(booked_cfg.get("cpu_quota"), 1600)
    base_mem_mb = _parse_mem_mb(booked_cfg.get("memory_max"), 102400)
    eff_cpu = max(200, base_cpu - int(alloc_info.get("cpus") or 0) * 100)
    if int(current_slice_mem_mb) > 0:
        raw_floor_mb = max(4096, ((int(current_slice_mem_mb) + 2048 + 511) // 512) * 512)
    else:
        raw_floor_mb = 4096
    min_safe_mem_mb = min(base_mem_mb, raw_floor_mb)
    eff_mem_mb = max(min_safe_mem_mb, base_mem_mb - int(alloc_info.get("mem_mb") or 0))
    eff_high_mb = max(3600, eff_mem_mb - 512)
    eff_cfg = dict(booked_cfg)
    eff_cfg["cpu_quota"] = f"{eff_cpu}%"
    eff_cfg["memory_max"] = f"{eff_mem_mb}M"
    eff_cfg["memory_high"] = f"{eff_high_mb}M"
    return f"booked:{eff_cpu}%:{eff_mem_mb}M", eff_cfg


def _fmt_hours(sec: int) -> str:
    hrs = round(sec / 3600.0, 1)
    if hrs.is_integer():
        return str(int(hrs))
    return f"{hrs:g}"


def _format_cpu_mem_desc(quota_cfg: Optional[Dict[str, Any]]) -> str:
    q = quota_cfg or {}
    cpu_raw = str(q.get("cpu_quota", "")).strip()
    cpu_txt = "-"
    if cpu_raw.endswith("%"):
        try:
            cores = float(cpu_raw[:-1]) / 100.0
            cpu_txt = f"{int(cores)} 核 CPU" if cores.is_integer() else f"{cores:g} 核 CPU"
        except ValueError:
            cpu_txt = cpu_raw
    elif cpu_raw:
        cpu_txt = cpu_raw

    mem_raw = str(q.get("memory_max", "")).strip().upper()
    mem_txt = mem_raw or "-"
    for suffix, unit in (("G", "GB"), ("M", "MB"), ("T", "TB"), ("K", "KB")):
        if mem_raw.endswith(suffix):
            num = mem_raw[:-1].strip()
            mem_txt = f"{num} {unit}"
            break
    return f"{cpu_txt} / {mem_txt} 内存"


class EnforcerDaemon:
    def __init__(self) -> None:
        self.cfg = load_config(force_reload=True)
        self.cfg_mtime_ns = get_config_mtime_ns()
        init_db(self.cfg)
        try:
            init_metrics_db()
            warm_samples = load_recent_metrics_samples(int(time.time()) - 900, limit=360)
        except Exception as e:
            print(f"[enforcer] metrics store init/warm error: {e}", flush=True)
            warm_samples = []
        self.notifier = NotificationService(self.cfg)
        self.stop_event = threading.Event()
        self.wake_event = threading.Event()
        self._gpu_lock = threading.Lock()
        self.last_poll_ts = int(time.time())
        self.last_active_user: Optional[str] = self._read_last_active_user()
        self._desired_acl_user: Optional[str] = self.last_active_user
        self._force_reload_config: bool = False
        self._last_maintenance_ts: int = 0
        self._last_slice_refresh_ts: int = 0
        self._last_slurm_jobs: list = []
        self.last_active_res_id: Optional[int] = None
        self.last_slice_applied: Dict[int, str] = {}
        self.synced_slurm_users: Dict[str, str] = {}
        self._last_slurm_chain: Tuple[Optional[str], Optional[int]] = self._read_last_slurm_chain()
        self._admin_jh_idle: Dict[str, Tuple[int, int]] = {}
        self._conda_recovery_started: set = set()
        self._prev_cpu_totals: Optional[Tuple[int, int]] = None
        self._prev_user_cpu: Dict[int, Tuple[int, float]] = {}
        self._prev_gpu_app_ticks: Dict[int, Tuple[int, int]] = {}
        self._metrics_history: Deque[Dict[str, Any]] = deque(warm_samples, maxlen=360)
        self._last_history_bucket: Optional[int] = None

    def _refresh_gpu_app_cpu_activity(self, gpu: Dict[str, Any], now: int) -> set:
        active_users = set()
        cur_ticks: Dict[int, Tuple[int, int]] = {}
        clk_tck = max(1, get_clk_tck())
        for app in gpu.get("compute_apps") or []:
            try:
                pid = int(app.get("pid") or 0)
            except (TypeError, ValueError):
                continue
            if pid <= 0:
                continue
            uname = str(app.get("username") or "").strip()
            ticks = read_pid_cpu_ticks(pid)
            if ticks is None:
                continue
            cur_ticks[pid] = (ticks, now)
            prev = self._prev_gpu_app_ticks.get(pid)
            if prev is not None:
                prev_ticks, prev_ts = prev
                if now > prev_ts and ticks >= prev_ticks:
                    cores = (ticks - prev_ticks) / ((now - prev_ts) * clk_tck)
                    if cores >= 0.10 and uname:
                        active_users.add(uname)
        self._prev_gpu_app_ticks = cur_ticks
        return active_users

    def _read_last_slurm_chain(self) -> Tuple[Optional[str], Optional[int]]:
        state_path = get_slurm_state_path()
        try:
            if not state_path.exists():
                return None, None
            user = ""
            end_ts = 0
            for line in state_path.read_text(encoding="utf-8").splitlines():
                if line.startswith("ACTIVE_USER="):
                    user = line.split("=", 1)[1].strip()
                elif line.startswith("ACTIVE_END_TS="):
                    val = line.split("=", 1)[1].strip()
                    if val.isdigit():
                        end_ts = int(val)
            return (user or None), (end_ts if end_ts > 0 else None)
        except OSError:
            return None, None

    def _get_metrics_touch_mtime(self) -> Optional[float]:
        try:
            return get_metrics_touch_path().stat().st_mtime
        except OSError:
            return None

    def _current_telemetry_interval(self, now: Optional[float] = None) -> int:
        tc = get_telemetry_config(self.cfg)
        ts = time.time() if now is None else float(now)
        mtime = self._get_metrics_touch_mtime()
        if mtime is not None and (ts - mtime) <= tc["active_window"]:
            return tc["active_interval"]
        return min(tc["idle_interval"], tc["history_interval"])

    def _reload_config_if_changed(self, force: bool = False) -> None:
        cur_mtime = get_config_mtime_ns()
        if not force and cur_mtime == self.cfg_mtime_ns:
            return
        try:
            self.cfg = load_config(force_reload=True)
            self.cfg_mtime_ns = cur_mtime
            self.notifier = NotificationService(self.cfg)
            self.last_slice_applied.clear()
            self.synced_slurm_users.clear()
        except Exception as e:
            print(f"[enforcer] config reload error: {e}", flush=True)

    def _read_last_active_user(self) -> Optional[str]:
        status_path = get_status_json_path()
        try:
            if status_path.exists():
                data = json.loads(status_path.read_text(encoding="utf-8"))
                u = data.get("active_username")
                return str(u) if u else None
        except Exception:
            pass
        return None

    def _handle_stop(self, signum: int, frame: Any) -> None:
        self.stop_event.set()
        self.wake_event.set()

    def _handle_sync(self, signum: int, frame: Any) -> None:
        self._force_reload_config = True
        self.wake_event.set()

    def _safe_notify(
        self,
        event_type: str,
        title: str,
        content: str,
        target_user: str = "",
        at_users: Optional[list] = None,
    ) -> None:
        try:
            notify_async(
                self.cfg,
                event_type=event_type,
                title=title,
                content=content,
                target_user=target_user,
                at_users=at_users,
            )
        except Exception as e:
            print(f"[enforcer] notify error ({event_type}): {e}", flush=True)

    def _write_pid(self) -> None:
        run_dir = get_run_dir()
        pid_path = get_enforcer_pid_path()
        run_dir.mkdir(parents=True, exist_ok=True)
        pid_path.write_text(str(os.getpid()), encoding="utf-8")
        os.chmod(pid_path, 0o644)

    def _write_status_json(
        self,
        active_res: Optional[Dict[str, Any]],
        next_res: Optional[Dict[str, Any]],
        gpu: Dict[str, Any],
        now: int,
        disk_quotas: Optional[Dict[str, Any]] = None,
        slurm_jobs: Optional[list] = None,
    ) -> None:
        run_dir = get_run_dir()
        status_path = get_status_json_path()
        run_dir.mkdir(parents=True, exist_ok=True)
        pol = self.cfg.get("policy", {})
        quotas = self.cfg.get("quotas", {})
        chain_end_ts = int(active_res.get("chain_end_ts") or active_res["end_ts"]) if active_res else None
        payload = {
            "updated_at": now,
            "web_url": get_web_public_url(self.cfg),
            "active_username": active_res["username"] if active_res else None,
            "active_display_name": (active_res.get("display_name") or active_res["username"]) if active_res else None,
            "active_reservation_id": active_res["id"] if active_res else None,
            "active_start_ts": active_res["start_ts"] if active_res else None,
            "active_end_ts": active_res["end_ts"] if active_res else None,
            "active_chain_end_ts": chain_end_ts,
            "active_is_bridged": bool(active_res.get("is_bridged", False)) if active_res else False,
            "active_remaining_sec": max(0, chain_end_ts - now) if chain_end_ts else 0,
            "active_purpose": active_res["purpose"] if active_res else "",
            "contiguous_gap_minutes": get_contiguous_gap_seconds(self.cfg) // 60,
            "gpu_idle_seconds": active_res["idle_seconds"] if active_res else 0,
            "gpu_idle_warn_seconds": int(pol.get("gpu_idle_warn_minutes", 300)) * 60,
            "gpu_idle_cancel_seconds": int(pol.get("gpu_idle_cancel_minutes", 360)) * 60,
            "gpu_util_percent": gpu.get("util_percent", 0),
            "gpu_name": gpu.get("name", "NVIDIA GB10"),
            "gpu": gpu,
            "next_username": next_res["username"] if next_res else None,
            "next_start_ts": next_res["start_ts"] if next_res else None,
            "next_end_ts": next_res["end_ts"] if next_res else None,
            "unbooked_max_login_hours": round(int(pol.get("unbooked_login_max_minutes", 360)) / 60, 1),
            "disk_quota_gb": int(quotas.get("default_disk_quota_gb", 300)),
            "booked_resource_desc": _format_cpu_mem_desc(quotas.get("booked")),
            "unbooked_resource_desc": _format_cpu_mem_desc(quotas.get("user_unbooked")),
            "admin_unbooked_resource_desc": _format_cpu_mem_desc(quotas.get("admin_unbooked")),
            "slurm_enabled": slurm_available(),
        }
        if disk_quotas is not None:
            payload["disk_quotas"] = disk_quotas
        if slurm_jobs is not None:
            payload["slurm_jobs"] = slurm_jobs
        tmp = status_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.chmod(tmp, 0o644)
        tmp.replace(status_path)

    def _reclaim_user(self, username: str, reason: str, next_active_username: Optional[str]) -> None:
        quotas = self.cfg.get("quotas", {})
        with db_session() as conn:
            row = conn.execute("SELECT * FROM users_meta WHERE username=?", (username,)).fetchone()
            meta = dict(row) if row else None

        if not meta:
            slurm_res = cancel_slurm_user_jobs(username, wait_seconds=10.0)
            with self._gpu_lock:
                self._desired_acl_user = next_active_username
                acl_ok, acl_msg = apply_gpu_acls(next_active_username)
            with db_session(immediate=True) as conn:
                log_audit(
                    conn,
                    "enforcer",
                    "hard_reclaim",
                    username,
                    json.dumps(
                        {
                            "reason": reason,
                            "user_missing_from_meta": True,
                            "slurm_cancelled_jobs": slurm_res.get("cancelled", []),
                            "slurm_remaining_jobs": slurm_res.get("remaining", 0),
                            "acl_ok": acl_ok,
                            "acl_msg": acl_msg,
                        },
                        ensure_ascii=False,
                    ),
                )
            self._safe_notify(
                event_type="hard_reclaim",
                title=f"已释放资源：{username}",
                content=(
                    f"预约人员：`{username}`\n\n原因：{reason}\n\n"
                    f"账号已从托管表移除，已取消 Slurm 作业并收回 GPU 权限。"
                ),
                target_user=username,
                at_users=[username],
            )
            return

        is_admin = meta["role"] == "admin"
        uid = int(meta["uid"])
        target_quota = quotas["admin_unbooked"] if is_admin else quotas["user_unbooked"]
        with self._gpu_lock:
            self._desired_acl_user = next_active_username
        res = hard_reclaim_user(
            username=username,
            uid=uid,
            is_admin=is_admin,
            unbooked_quota=target_quota,
            next_active_username=next_active_username,
            reason=reason,
            gpu_lock=self._gpu_lock,
        )
        with db_session(immediate=True) as conn:
            log_audit(
                conn,
                "enforcer",
                "hard_reclaim",
                username,
                json.dumps({"reason": reason, **res}, ensure_ascii=False),
            )
        if res.get("slice_ok", True):
            self.last_slice_applied[uid] = "admin_unbooked" if is_admin else "user_unbooked"
        else:
            self.last_slice_applied.pop(uid, None)
        gpu_cleaned = len(res.get("gpu_termed", [])) + len(res.get("gpu_killed", []))
        self._safe_notify(
            event_type="hard_reclaim",
            title=f"已释放资源：{username}",
            content=(
                f"预约人员：`{username}`\n\n原因：{reason}\n\n"
                f"已收回 GPU 使用权限并恢复默认资源限制；清理 GPU 进程数：{gpu_cleaned}。"
            ),
            target_user=username,
            at_users=[username],
        )

    def run_once(self) -> None:
        if self._force_reload_config:
            self._force_reload_config = False
            self._reload_config_if_changed(force=True)
        else:
            self._reload_config_if_changed()
        now = int(time.time())
        delta = max(0, min(120, now - self.last_poll_ts))
        self.last_poll_ts = now

        pol = self.cfg.get("policy", {})
        quotas = self.cfg.get("quotas", {})
        default_disk_gb = int(quotas.get("default_disk_quota_gb", 300))
        disk_soft_ratio = float(quotas.get("disk_soft_ratio", 0.95))
        disk_mount = str(quotas.get("disk_mount", "/"))
        slurm_default_acct = get_slurm_default_account(self.cfg)
        idle_warn_sec = int(pol.get("gpu_idle_warn_minutes", 300)) * 60
        idle_cancel_sec = int(pol.get("gpu_idle_cancel_minutes", 360)) * 60
        idle_util_thresh = int(pol.get("gpu_idle_util_threshold", 5))
        ignore_ctx_only = bool(pol.get("gpu_idle_ignore_context_only", True))
        share_slurm_quota = bool(pol.get("share_booked_quota_with_slurm", True))
        unbooked_warn_sec = int(pol.get("unbooked_login_warn_minutes", 330)) * 60
        unbooked_max_sec = int(pol.get("unbooked_login_max_minutes", 360)) * 60
        pre_start_sec = int(pol.get("pre_start_remind_minutes", 10)) * 60
        pre_end_sec = int(pol.get("pre_end_remind_minutes", 15)) * 60
        contiguous_gap_sec = get_contiguous_gap_seconds(self.cfg)
        booked_desc = _format_cpu_mem_desc(quotas.get("booked"))
        idle_warn_h = _fmt_hours(idle_warn_sec)
        idle_cancel_h = _fmt_hours(idle_cancel_sec)
        unbooked_max_h = _fmt_hours(unbooked_max_sec)

        reclaim_queue = []
        expired_active_list = []
        notify_queue = []
        tty_notify_queue = []
        stale_uids = []

        gpu: Dict[str, Any]
        with self._gpu_lock:
            gpu = get_gpu_status()
            # Re-lock /dev/nvidia* immediately because nvidia-smi/nvidia-modprobe may reset device modes to 0666.
            pre_acl_ok, pre_acl_msg = apply_gpu_acls(self._desired_acl_user)
            if not pre_acl_ok:
                print(f"[enforcer] immediate post-nvidia-smi apply_gpu_acls failed: {pre_acl_msg}", flush=True)
        gpu_available = bool(gpu.get("available"))
        slurm_jobs = get_slurm_queue() if slurm_available() else []
        cpu_active_gpu_users = self._refresh_gpu_app_cpu_activity(gpu, now) if gpu_available else set()

        with db_session(immediate=True) as conn:
            _, _, stale_uids = sync_existing_human_users_detailed(conn, default_disk_gb)

            # 1. Expire stale pending_approval
            expired_pending = conn.execute(
                "SELECT * FROM reservations WHERE status='pending_approval' AND end_ts <= ?",
                (now,),
            ).fetchall()
            for r in expired_pending:
                conn.execute(
                    "UPDATE reservations SET status='rejected', reject_reason='审批前时段已过期', updated_at=? WHERE id=?",
                    (now, r["id"]),
                )
                log_audit(conn, "enforcer", "auto_reject_expired", r["username"], f"res#{r['id']}")

            # 2. Complete expired active/approved reservations
            expired_approved = conn.execute(
                "SELECT * FROM reservations WHERE status='approved' AND end_ts <= ?",
                (now,),
            ).fetchall()
            for r in expired_approved:
                conn.execute(
                    "UPDATE reservations SET status='completed', updated_at=? WHERE id=?",
                    (now, r["id"]),
                )

            expired_active = conn.execute(
                "SELECT * FROM reservations WHERE status='active' AND end_ts <= ?",
                (now,),
            ).fetchall()
            for r in expired_active:
                conn.execute(
                    """
                    UPDATE reservations
                    SET status='completed',
                        actual_start_ts=COALESCE(actual_start_ts, start_ts),
                        actual_end_ts=end_ts,
                        end_reason='completed',
                        updated_at=?
                    WHERE id=?
                    """,
                    (now, r["id"]),
                )
                log_audit(conn, "enforcer", "booking_expired", r["username"], f"res#{r['id']}")
                expired_active_list.append((r["username"], int(r["id"]), int(r["end_ts"])))

            # 2b. Cancel active reservation if its owner was disabled
            active_chk = get_active_reservation(conn)
            if active_chk:
                owner_row = conn.execute(
                    "SELECT disabled FROM users_meta WHERE username=?",
                    (active_chk["username"],),
                ).fetchone()
                if not owner_row or int(owner_row["disabled"]) == 1:
                    act_s = int(active_chk["actual_start_ts"] if active_chk.get("actual_start_ts") is not None else active_chk["start_ts"])
                    act_e = min(int(active_chk["end_ts"]), max(act_s, now))
                    conn.execute(
                        """
                        UPDATE reservations
                        SET status='cancelled', actual_start_ts=?, actual_end_ts=?, end_reason='user_disabled', updated_at=?
                        WHERE id=?
                        """,
                        (act_s, act_e, now, active_chk["id"]),
                    )
                    log_audit(
                        conn,
                        "enforcer",
                        "cancelled_user_disabled",
                        active_chk["username"],
                        f"res#{active_chk['id']}",
                    )
                    notify_queue.append((
                        "booking_cancelled",
                        f"账号已禁用，预约自动取消：{active_chk['username']}",
                        f"预约 #{active_chk['id']}（用户 `{active_chk['username']}`）因账号被禁用已自动取消，已收回 GPU 使用权限并恢复默认资源限制。",
                        active_chk["username"],
                    ))
                    reclaim_queue.append((active_chk["username"], f"账号已被禁用，自动取消预约 #{active_chk['id']}"))

            # 3. Activate approved reservations whose window has started
            due_start = conn.execute(
                """
                SELECT * FROM reservations
                WHERE status='approved' AND start_ts <= ? AND end_ts > ?
                ORDER BY start_ts ASC
                """,
                (now, now),
            ).fetchall()
            for r in due_start:
                owner_row = conn.execute(
                    "SELECT disabled FROM users_meta WHERE username=?",
                    (r["username"],),
                ).fetchone()
                if not owner_row or int(owner_row["disabled"]) == 1:
                    conn.execute(
                        "UPDATE reservations SET status='cancelled', updated_at=? WHERE id=?",
                        (now, r["id"]),
                    )
                    log_audit(conn, "enforcer", "cancelled_user_disabled", r["username"], f"res#{r['id']}")
                    continue
                existing_act = get_active_reservation(conn, now=now)
                if existing_act is None:
                    prev_cont = find_recent_completed_for_continuation(
                        conn,
                        r["username"],
                        int(r["start_ts"]),
                        max_gap_sec=contiguous_gap_sec,
                    )
                    prev_idle = (
                        prev_cont
                        if prev_cont is not None
                        else find_recent_ended_for_idle_carry(
                            conn,
                            r["username"],
                            int(r["start_ts"]),
                            max_gap_sec=contiguous_gap_sec,
                            exclude_id=int(r["id"]),
                        )
                    )
                    carry_idle = int(prev_idle.get("idle_seconds") or 0) if prev_idle is not None else 0
                    carry_warned = int(prev_idle.get("warned_5h") or 0) if prev_idle is not None else 0
                    if prev_cont is not None:
                        act_start_val = min(int(r["end_ts"]), now)
                        conn.execute(
                            """
                            UPDATE reservations
                            SET status='active', idle_seconds=?, warned_5h=?,
                                actual_start_ts=?, actual_end_ts=NULL, end_reason='', updated_at=?
                            WHERE id=?
                            """,
                            (carry_idle, carry_warned, act_start_val, now, r["id"]),
                        )
                        log_audit(conn, "enforcer", "booking_activated", r["username"], f"res#{r['id']} continued_from=res#{prev_cont['id']}")
                        notify_queue.append((
                            "booking_started",
                            f"连续预约已无缝衔接：{r['username']}",
                            (
                                f"预约人员：`{r['username']}`\n\n"
                                f"续接时段：`{_fmt_ts(r['start_ts'], self.cfg)}` ~ `{_fmt_ts(r['end_ts'], self.cfg)}`\n\n"
                                f"已保留 GPU 使用权限与运行中任务（**{booked_desc} / 独占 GPU**），不会中断当前计算。若 GPU 连续空闲超过 {idle_cancel_h} 小时将自动释放预约。"
                            ),
                            r["username"],
                        ))
                        tty_notify_queue.append((
                            r["username"],
                            f"连续预约 #{r['id']} 已无缝衔接（至 {_fmt_ts(r['end_ts'], self.cfg)}），GPU 与运行中任务已持续保留。",
                        ))
                    else:
                        act_start_val = min(int(r["end_ts"]), now)
                        conn.execute(
                            """
                            UPDATE reservations
                            SET status='active', idle_seconds=?, warned_5h=?,
                                actual_start_ts=?, actual_end_ts=NULL, end_reason='', updated_at=?
                            WHERE id=?
                            """,
                            (carry_idle, carry_warned, act_start_val, now, r["id"]),
                        )
                        log_audit(conn, "enforcer", "booking_activated", r["username"], f"res#{r['id']}")
                        notify_queue.append((
                            "booking_started",
                            f"预约已生效：{r['username']}",
                            (
                                f"预约人员：`{r['username']}`\n\n"
                                f"时段：`{_fmt_ts(r['start_ts'], self.cfg)}` ~ `{_fmt_ts(r['end_ts'], self.cfg)}`\n\n"
                                f"已解锁 **{booked_desc} / 独占 GPU**。若 GPU 连续空闲超过 {idle_cancel_h} 小时将自动释放预约。"
                            ),
                            r["username"],
                        ))
                        tty_notify_queue.append((
                            r["username"],
                            f"你的预约 #{r['id']} 已生效（至 {_fmt_ts(r['end_ts'], self.cfg)}），已解锁 {booked_desc} / 独占 GPU。",
                        ))

            # 5. GPU idle tracking for current active reservation
            idle_cancelled = False
            active_res = get_active_reservation(conn, now=now)
            if active_res:
                act_user = active_res["username"]
                cur_idle = int(active_res["idle_seconds"])
                cur_warned = int(active_res["warned_5h"])
                if (
                    self.last_active_res_id != active_res["id"]
                    and cur_idle == 0
                    and (now - int(active_res.get("created_at") or 0)) <= 120
                ):
                    prev_idle = find_recent_ended_for_idle_carry(
                        conn,
                        act_user,
                        int(active_res["start_ts"]),
                        max_gap_sec=contiguous_gap_sec,
                        exclude_id=int(active_res["id"]),
                    )
                    if prev_idle is not None:
                        cur_idle = max(cur_idle, int(prev_idle.get("idle_seconds") or 0))
                        cur_warned = max(cur_warned, int(prev_idle.get("warned_5h") or 0))
                if not gpu_available:
                    print("[enforcer] warning: nvidia-smi unavailable; pausing GPU idle counter", flush=True)
                    new_idle = cur_idle
                    new_warned = cur_warned
                else:
                    gpu_util = int(gpu.get("util_percent", 0))
                    gpu_mem_util = int(gpu.get("mem_util_percent", 0))
                    if ignore_ctx_only:
                        has_active_gpu_workload = (
                            _has_active_gpu_slurm_job(slurm_jobs, act_user)
                            or (act_user in cpu_active_gpu_users)
                        )
                        is_idle = (
                            (gpu_util < idle_util_thresh)
                            and (gpu_mem_util < idle_util_thresh)
                            and (not has_active_gpu_workload)
                        )
                    else:
                        has_user_gpu_app = any(
                            app.get("username") == act_user for app in gpu.get("compute_apps", [])
                        )
                        is_idle = (not has_user_gpu_app) and (gpu_util < idle_util_thresh)
                    if self.last_active_res_id == active_res["id"]:
                        new_idle = cur_idle + delta if is_idle else 0
                    else:
                        new_idle = cur_idle if is_idle else 0
                    new_warned = cur_warned if is_idle else 0

                if gpu_available and new_idle >= idle_cancel_sec:
                    act_s = int(active_res["actual_start_ts"] if active_res.get("actual_start_ts") is not None else active_res["start_ts"])
                    act_e = min(int(active_res["end_ts"]), max(act_s, now))
                    conn.execute(
                        """
                        UPDATE reservations
                        SET status='cancelled_idle', idle_seconds=?,
                            actual_start_ts=?, actual_end_ts=?, end_reason='gpu_idle_reclaim', updated_at=?
                        WHERE id=?
                        """,
                        (new_idle, act_s, act_e, now, active_res["id"]),
                    )
                    log_audit(
                        conn,
                        "enforcer",
                        "cancelled_gpu_idle",
                        act_user,
                        f"res#{active_res['id']} idle_seconds={new_idle}",
                    )
                    act_disp = (active_res.get("display_name") or "").strip()
                    act_label = f"{act_disp} ({act_user})" if (act_disp and act_disp != act_user) else act_user
                    notify_queue.append((
                        "gpu_idle_cancelled",
                        f"GPU 空闲超 {idle_cancel_h} 小时，预约已自动释放：{act_label}",
                        (
                            f"预约 #{active_res['id']}（预约人员 `{act_label}`）连续空闲达到 "
                            f"{round(new_idle / 3600, 2)} 小时，已自动取消并收回 GPU 使用权限、恢复默认资源限制。"
                        ),
                        act_user,
                    ))
                    reclaim_queue.append((act_user, f"GPU 连续空闲超过 {idle_cancel_h} 小时，自动取消预约 #{active_res['id']}"))
                    active_res = None
                    idle_cancelled = True
                else:
                    if new_idle >= idle_warn_sec and new_warned == 0:
                        new_warned = 1
                        tty_notify_queue.append((
                            act_user,
                            f"提醒：你的预约 #{active_res['id']} 中 GPU 已连续空闲 {new_idle // 60} 分钟，满 {idle_cancel_h} 小时将自动释放并收回 GPU 权限。",
                        ))
                        notify_queue.append((
                            "gpu_idle_warn",
                            f"GPU 空闲提醒（已满 {idle_warn_h} 小时）：{act_user}",
                            f"预约 #{active_res['id']} 中 GPU 已连续空闲超过 {idle_warn_h} 小时，满 {idle_cancel_h} 小时将自动释放并收回 GPU 权限。",
                            act_user,
                        ))
                    conn.execute(
                        "UPDATE reservations SET idle_seconds=?, warned_5h=? WHERE id=?",
                        (new_idle, new_warned, active_res["id"]),
                    )
                    active_res["idle_seconds"] = new_idle
                    active_res["warned_5h"] = new_warned

            # Resolve effective active holder (preserving ownership across same-user contiguous / short-gap chains)
            if active_res is not None:
                chain_end_ts, next_chained = get_contiguous_chain_end_ts(
                    conn,
                    active_res["username"],
                    int(active_res["end_ts"]),
                    max_gap_sec=contiguous_gap_sec,
                    exclude_id=int(active_res["id"]),
                )
                active_res["chain_end_ts"] = int(chain_end_ts)
                active_res["is_bridged"] = False
                active_res["continued_to_id"] = int(next_chained["id"]) if next_chained else None
                effective_res = active_res
            elif not idle_cancelled:
                effective_res = get_bridged_continuation(conn, now=now, max_gap_sec=contiguous_gap_sec)
                if effective_res is not None and gpu_available:
                    gpu_util = int(gpu.get("util_percent", 0))
                    gpu_mem_util = int(gpu.get("mem_util_percent", 0))
                    if ignore_ctx_only:
                        br_user = effective_res["username"]
                        br_has_active_gpu_workload = (
                            _has_active_gpu_slurm_job(slurm_jobs, br_user)
                            or (br_user in cpu_active_gpu_users)
                        )
                        br_idle = (
                            (gpu_util < idle_util_thresh)
                            and (gpu_mem_util < idle_util_thresh)
                            and (not br_has_active_gpu_workload)
                        )
                    else:
                        has_br_app = any(
                            app.get("username") == effective_res["username"] for app in gpu.get("compute_apps", [])
                        )
                        br_idle = (not has_br_app) and (gpu_util < idle_util_thresh)
                    br_new_idle = (int(effective_res.get("idle_seconds") or 0) + delta) if br_idle else 0
                    br_new_warned = int(effective_res.get("warned_5h") or 0) if br_idle else 0
                    update_bridged_idle_seconds(conn, int(effective_res["prev_id"]), br_new_idle, br_new_warned)
                    effective_res["idle_seconds"] = br_new_idle
                    effective_res["warned_5h"] = br_new_warned
            else:
                effective_res = None

            current_active_user = effective_res["username"] if effective_res else None
            effective_end_ts = int(effective_res["chain_end_ts"]) if effective_res else None
            self.last_active_res_id = active_res["id"] if active_res else None

            # Decide whether expired active reservations seamlessly continued or must be reclaimed
            for uname, rid, end_ts in expired_active_list:
                if uname == current_active_user and effective_res is not None:
                    if effective_res.get("is_bridged"):
                        gap_sec = max(0, int(effective_res["bridge_until_ts"]) - end_ts)
                        detail = f"res#{rid} -> bridge({gap_sec}s) -> res#{effective_res['next_id']}"
                    else:
                        detail = f"res#{rid} -> res#{effective_res['id']}"
                    log_audit(conn, "enforcer", "booking_continued", uname, detail)
                else:
                    reclaim_queue.append((uname, f"预约 #{rid} 已到期"))

            # 4. Pre-start and pre-end reminders (suppressed for internal segments of a contiguous same-user chain)
            if pre_start_sec > 0:
                rows = conn.execute(
                    """
                    SELECT * FROM reservations
                    WHERE status='approved' AND warned_pre_start=0
                      AND start_ts > ? AND start_ts <= ?
                    """,
                    (now, now + pre_start_sec),
                ).fetchall()
                for r in rows:
                    if (
                        effective_res is not None
                        and effective_res["username"] == r["username"]
                        and int(r["start_ts"]) <= int(effective_res["chain_end_ts"])
                    ):
                        continue
                    conn.execute("UPDATE reservations SET warned_pre_start=1 WHERE id=?", (r["id"],))
                    tty_notify_queue.append((
                        r["username"],
                        f"你的预约 #{r['id']} 将于 {_fmt_ts(r['start_ts'], self.cfg)} 开始。",
                    ))
                    notify_queue.append((
                        "pre_start_remind",
                        f"预约即将开始：{r['username']}",
                        f"预约 #{r['id']} 将于 `{_fmt_ts(r['start_ts'], self.cfg)}` 开始，请准备上线。",
                        r["username"],
                    ))

            if pre_end_sec > 0:
                rows = conn.execute(
                    """
                    SELECT * FROM reservations
                    WHERE status='active' AND warned_pre_end=0
                      AND end_ts > ? AND end_ts <= ?
                    """,
                    (now, now + pre_end_sec),
                ).fetchall()
                for r in rows:
                    c_end, _ = get_contiguous_chain_end_ts(
                        conn,
                        r["username"],
                        int(r["end_ts"]),
                        max_gap_sec=contiguous_gap_sec,
                        exclude_id=int(r["id"]),
                    )
                    if c_end > int(r["end_ts"]):
                        continue
                    conn.execute("UPDATE reservations SET warned_pre_end=1 WHERE id=?", (r["id"],))
                    tty_notify_queue.append((
                        r["username"],
                        f"注意：你的预约 #{r['id']} 将于 {_fmt_ts(r['end_ts'], self.cfg)} 到期，届时将收回 GPU 使用权限并清理运行中的计算任务，请及时保存结果。",
                    ))
                    notify_queue.append((
                        "pre_end_remind",
                        f"预约即将到期：{r['username']}",
                        f"预约 #{r['id']} 将于 `{_fmt_ts(r['end_ts'], self.cfg)}` 到期，届时将收回 GPU 使用权限并恢复默认资源限制，请及时保存结果。",
                        r["username"],
                    ))

            # Detect external cancellation of a previously active user
            if self.last_active_user and self.last_active_user != current_active_user:
                already_queued = any(u == self.last_active_user for u, _ in reclaim_queue)
                if not already_queued:
                    reclaim_queue.append((self.last_active_user, "预约已结束或被取消"))

            next_res_row = conn.execute(
                """
                SELECT * FROM reservations
                WHERE status='approved' AND start_ts > ?
                ORDER BY start_ts ASC LIMIT 1
                """,
                (now,),
            ).fetchone()
            next_res = dict(next_res_row) if next_res_row else None

        # Update desired ACL owner BEFORE hard reclaims so telemetry thread never re-grants old user
        with self._gpu_lock:
            self._desired_acl_user = current_active_user

        # Update Slurm active state BEFORE hard reclaims so job_submit.lua locks immediately
        prev_slurm_user, prev_slurm_end = self._last_slurm_chain
        write_slurm_active_env(
            active_username=current_active_user,
            active_uid=get_uid(current_active_user) if current_active_user else None,
            active_end_ts=effective_end_ts,
            web_url=get_web_public_url(self.cfg),
        )
        if (
            current_active_user
            and prev_slurm_user == current_active_user
            and prev_slurm_end
            and effective_end_ts
            and effective_end_ts > prev_slurm_end
        ):
            ext_res = extend_slurm_user_jobs(
                current_active_user,
                prev_end_ts=prev_slurm_end,
                new_end_ts=effective_end_ts,
                now=now,
            )
            if ext_res.get("extended"):
                with db_session(immediate=True) as conn:
                    log_audit(
                        conn,
                        "enforcer",
                        "slurm_job_extended",
                        current_active_user,
                        json.dumps(ext_res, ensure_ascii=False),
                    )
                job_ids = ", ".join(f"#{j['job_id']}" for j in ext_res["extended"])
                tty_notify_queue.append((
                    current_active_user,
                    f"已自动将你连续预约内的 Slurm 作业（{job_ids}）最大运行时长延长至 {_fmt_ts(effective_end_ts, self.cfg)}。",
                ))
            if ext_res.get("errors"):
                print(f"[enforcer] extend_slurm_user_jobs errors: {ext_res['errors']}", flush=True)
        self._last_slurm_chain = (current_active_user, effective_end_ts)
        for stale_uid in stale_uids:
            reset_slice_limits(stale_uid)
        for uname, msg in tty_notify_queue:
            notify_user_ttys(uname, msg)
        for uname, reason in reclaim_queue:
            self._reclaim_user(uname, reason, next_active_username=current_active_user)

        for evt, title, content, target in notify_queue:
            self._safe_notify(evt, title, content, target_user=target, at_users=[target])

        with self._gpu_lock:
            self._desired_acl_user = current_active_user
            acl_ok, acl_msg = apply_gpu_acls(current_active_user)
            if not acl_ok:
                print(f"[enforcer] apply_gpu_acls failed: {acl_msg}", flush=True)
        sync_slurm_partition(current_active_user)
        self.last_active_user = current_active_user

        # Periodically invalidate cached slice modes to heal external drift
        if now - self._last_slice_refresh_ts >= 600:
            self._last_slice_refresh_ts = now
            self.last_slice_applied.clear()

        # Reconcile slices, disk quotas, Slurm steady-state patrol, and unbooked 6h login eviction
        disk_quotas = get_all_disk_quotas(disk_mount)
        sessions_by_user = get_active_loginctl_users()
        boot_ts = get_system_boot_time()

        with db_session() as conn:
            users = [dict(r) for r in conn.execute("SELECT * FROM users_meta").fetchall()]

        active_usernames = {u["username"] for u in users}
        active_uids = {int(u["uid"]) for u in users}
        reclaimed_set = {u for u, _ in reclaim_queue}

        # Steady-state patrol: cancel stray Slurm jobs & rogue GPU processes of non-booked users
        stray_slurm_users = {
            str(j.get("user") or "").strip()
            for j in slurm_jobs
            if str(j.get("user") or "").strip() in active_usernames
            and str(j.get("user") or "").strip() != current_active_user
            and str(j.get("user") or "").strip() not in reclaimed_set
        }
        for stray_u in sorted(stray_slurm_users):
            cancel_slurm_user_jobs(stray_u, wait_seconds=5.0)
        if gpu_available:
            reclaim_rogue_gpu_processes(gpu, current_active_user, skip_users=reclaimed_set)

        cancelled_slurm_users = reclaimed_set | stray_slurm_users
        live_slurm_jobs = [
            j for j in slurm_jobs
            if str(j.get("user") or "").strip() not in cancelled_slurm_users
        ]
        self._last_slurm_jobs = list(live_slurm_jobs)
        slurm_alloc_map = summarize_slurm_user_allocations(live_slurm_jobs)
        for stale_uid in [k for k in self.last_slice_applied if k not in active_uids]:
            self.last_slice_applied.pop(stale_uid, None)
        for stale_uid in [k for k in self._prev_user_cpu if k not in active_uids]:
            self._prev_user_cpu.pop(stale_uid, None)
        for stale_uname in [k for k in self.synced_slurm_users if k not in active_usernames]:
            self.synced_slurm_users.pop(stale_uname, None)
        for stale_uname in [k for k in self._admin_jh_idle if k not in active_usernames]:
            self._admin_jh_idle.pop(stale_uname, None)

        admin_jh_idle_sec = get_admin_jupyter_idle_seconds(self.cfg)
        user_jh_idle_sec = get_user_jupyter_idle_seconds(self.cfg)
        jh_cpu_map = (
            get_running_jupyter_units_cpu()
            if (admin_jh_idle_sec > 0 or user_jh_idle_sec > 0)
            else {}
        )
        gpu_active_users = {app.get("username") for app in (gpu.get("compute_apps") or []) if app.get("username")}
        conda_avail = conda_provisioning_available()

        unbooked_presence: Dict[str, bool] = {}
        for u in users:
            uname = u["username"]
            uid = int(u["uid"])
            is_admin = u["role"] == "admin"
            if uname == current_active_user:
                if share_slurm_quota:
                    alloc_u = slurm_alloc_map.get(uname)
                    cur_slice_mb = get_user_slice_memory_current_mb(uid) if alloc_u else 0
                    mode, q_cfg = _effective_booked_quota(
                        quotas["booked"],
                        alloc_u,
                        current_slice_mem_mb=cur_slice_mb,
                    )
                else:
                    mode = "booked"
                    q_cfg = quotas["booked"]
            elif is_admin:
                mode = "admin_unbooked"
                q_cfg = quotas["admin_unbooked"]
            else:
                mode = "user_unbooked"
                q_cfg = quotas["user_unbooked"]

            if self.last_slice_applied.get(uid) != mode:
                ok_s, msg_s = apply_slice_limits(uid, q_cfg)
                if ok_s:
                    self.last_slice_applied[uid] = mode
                else:
                    print(f"[enforcer] slice {uname} ({uid}) failed: {msg_s}", flush=True)

            dq_gb = int(u["disk_quota_gb"] or default_disk_gb)
            cur_dq = disk_quotas.get(uname)
            if cur_dq is None or cur_dq.get("hard_kb", 0) == 0:
                set_disk_quota(uname, dq_gb, disk_soft_ratio, disk_mount)

            if self.synced_slurm_users.get(uname) != u["role"]:
                ok_sl, msg_sl = ensure_slurm_account_user(
                    uname,
                    is_admin=is_admin,
                    default_account=slurm_default_acct,
                )
                if ok_sl:
                    self.synced_slurm_users[uname] = u["role"]
                else:
                    print(f"[enforcer] sacctmgr sync {uname} failed: {msg_sl}", flush=True)

            if conda_avail and uname not in self._conda_recovery_started and has_stale_conda_provisioning(uname):
                self._conda_recovery_started.add(uname)

                def _recover_conda(target_user: str) -> None:
                    try:
                        ok_cd, msg_cd = provision_user_conda(target_user)
                        if not ok_cd:
                            print(f"[enforcer] conda recovery failed for {target_user}: {msg_cd}", flush=True)
                    except Exception as e:
                        print(f"[enforcer] conda recovery error for {target_user}: {e}", flush=True)

                threading.Thread(
                    target=_recover_conda,
                    args=(uname,),
                    name=f"conda-recover-{uname}",
                    daemon=True,
                ).start()

            jh_idle_limit = admin_jh_idle_sec if is_admin else user_jh_idle_sec
            if jh_idle_limit > 0 and uname != current_active_user and uname in jh_cpu_map:
                _, cur_cpu_ns = jh_cpu_map[uname]
                if uname in gpu_active_users:
                    self._admin_jh_idle[uname] = (cur_cpu_ns, 0)
                else:
                    prev_jh = self._admin_jh_idle.get(uname)
                    if prev_jh is None or cur_cpu_ns < prev_jh[0]:
                        new_jh_idle = 0
                    else:
                        cpu_cores = (cur_cpu_ns - prev_jh[0]) / (max(1, delta) * 1e9)
                        new_jh_idle = (prev_jh[1] + delta) if cpu_cores < 0.02 else 0
                    if new_jh_idle >= jh_idle_limit:
                        stopped = stop_user_jupyter_units(uname, uid)
                        self._admin_jh_idle.pop(uname, None)
                        if stopped:
                            idle_h = _fmt_hours(new_jh_idle)
                            audit_action = "admin_jupyter_idle_stopped" if is_admin else "user_jupyter_idle_stopped"
                            role_label = "管理员" if is_admin else "普通用户"
                            with db_session(immediate=True) as conn:
                                log_audit(
                                    conn,
                                    "enforcer",
                                    audit_action,
                                    uname,
                                    f"idle_seconds={new_jh_idle}",
                                )
                            self._safe_notify(
                                event_type=audit_action,
                                title=f"已自动停止空闲 JupyterLab：{uname}",
                                content=(
                                    f"{role_label} `{uname}` 未预约期间的 JupyterLab 实例已连续空闲约 {idle_h} 小时，"
                                    f"已自动释放内存（SSH 会话与本地桌面不受影响，需要时可重新打开 JupyterHub）。"
                                ),
                                target_user=uname,
                                at_users=[uname],
                            )
                    else:
                        self._admin_jh_idle[uname] = (cur_cpu_ns, new_jh_idle)
            else:
                self._admin_jh_idle.pop(uname, None)

            if not (is_admin or uname == current_active_user):
                has_session = bool(sessions_by_user.get(uname))
                has_procs = bool(get_user_pids(uid))
                unbooked_presence[uname] = has_session or has_procs

        evict_queue = []
        warn_notify_queue = []
        warn_tty_queue = []
        with db_session(immediate=True) as conn:
            if boot_ts is not None:
                conn.execute("DELETE FROM unbooked_sessions WHERE last_seen_ts < ?", (boot_ts,))
            for u in users:
                uname = u["username"]
                uid = int(u["uid"])
                is_admin = u["role"] == "admin"
                if is_admin or uname == current_active_user:
                    conn.execute("DELETE FROM unbooked_sessions WHERE username=?", (uname,))
                    continue
                if not unbooked_presence.get(uname):
                    conn.execute("DELETE FROM unbooked_sessions WHERE username=?", (uname,))
                    continue

                srow = conn.execute(
                    "SELECT * FROM unbooked_sessions WHERE username=?", (uname,)
                ).fetchone()
                if not srow:
                    conn.execute(
                        "INSERT INTO unbooked_sessions (username, first_seen_ts, warned_5h30m, last_seen_ts) VALUES (?, ?, 0, ?)",
                        (uname, now, now),
                    )
                else:
                    first_ts = int(srow["first_seen_ts"])
                    warned = int(srow["warned_5h30m"])
                    elapsed = max(0, now - first_ts)
                    if elapsed >= unbooked_max_sec:
                        conn.execute("DELETE FROM unbooked_sessions WHERE username=?", (uname,))
                        log_audit(
                            conn,
                            "enforcer",
                            "unbooked_6h_evict",
                            uname,
                            f"elapsed_seconds={elapsed}",
                        )
                        evict_queue.append((uname, uid, elapsed))
                    else:
                        if elapsed >= unbooked_warn_sec and warned == 0:
                            warned = 1
                            warn_tty_queue.append((
                                uname,
                                f"提醒：你当前未预约登录，已连续在线 {elapsed // 60} 分钟，满 {unbooked_max_h} 小时将自动退出并清理运行中的程序。",
                            ))
                            warn_notify_queue.append((
                                "unbooked_login_warn",
                                f"未预约在线时长提醒：{uname}",
                                f"未预约用户 `{uname}` 已连续登录约 {elapsed // 60} 分钟，满 {unbooked_max_h} 小时将自动退出登录并清理程序。",
                                uname,
                            ))
                        conn.execute(
                            "UPDATE unbooked_sessions SET warned_5h30m=?, last_seen_ts=? WHERE username=?",
                            (warned, now, uname),
                        )

        for uname, msg in warn_tty_queue:
            notify_user_ttys(uname, msg)
        for evt, title, content, target in warn_notify_queue:
            self._safe_notify(evt, title, content, target_user=target, at_users=[target])

        for uname, uid, elapsed in evict_queue:
            res = evict_unbooked_user(uname, uid)
            self._safe_notify(
                event_type="unbooked_evicted",
                title=f"已自动退出未预约超时用户：{uname}",
                content=(
                    f"未预约用户 `{uname}` 连续登录达到 {round(elapsed / 3600, 2)} 小时（上限 {unbooked_max_h} 小时），"
                    f"已自动退出登录并清理运行中程序（剩余进程数：{res.get('leftover_count', 0)}）。"
                ),
                target_user=uname,
                at_users=[uname],
            )

        self._write_status_json(
            effective_res,
            next_res,
            gpu,
            now,
            disk_quotas=disk_quotas,
            slurm_jobs=live_slurm_jobs,
        )

        # Periodic lightweight DB retention & WAL checkpoint (every 6 hours)
        if now - self._last_maintenance_ts >= 6 * 3600:
            self._last_maintenance_ts = now
            try:
                notif_days = int(pol.get("notification_retention_days", 180))
                audit_days = int(pol.get("audit_retention_days", 0))
                with db_session(immediate=True) as conn:
                    run_db_maintenance(
                        conn,
                        now=now,
                        notification_retention_days=notif_days,
                        audit_retention_days=audit_days,
                    )
                checkpoint_wal()
                hist_days = get_telemetry_config(self.cfg)["history_retention_days"]
                prune_metrics_history(now=now, retention_days=hist_days)
            except Exception as e:
                print(f"[enforcer] db maintenance error: {e}", flush=True)

    def collect_metrics_sample(self, now: Optional[int] = None) -> Dict[str, Any]:
        ts = int(time.time()) if now is None else int(now)
        mono = time.monotonic()

        sessions_by_user = get_active_loginctl_users()
        gui_users = seat0_gui_users_from_sessions(sessions_by_user)

        with self._gpu_lock:
            gpu = get_gpu_status()
            pre_acl_ok, pre_acl_msg = apply_gpu_acls(self._desired_acl_user, gui_users=gui_users)
            if not pre_acl_ok:
                print(f"[telemetry] post-nvidia-smi apply_gpu_acls failed: {pre_acl_msg}", flush=True)

        total_ticks, idle_ticks = read_proc_stat_totals()
        cpu_pct = 0.0
        if self._prev_cpu_totals is not None and total_ticks > self._prev_cpu_totals[0]:
            dt = total_ticks - self._prev_cpu_totals[0]
            di = max(0, idle_ticks - self._prev_cpu_totals[1])
            cpu_pct = round(max(0.0, min(100.0, (1.0 - di / dt) * 100.0)), 1)
        if total_ticks > 0:
            self._prev_cpu_totals = (total_ticks, idle_ticks)

        sys_stats = get_system_stats()
        cpu_count = int(sys_stats.get("cpu_count") or 1)
        mem_total_gb = float(sys_stats.get("mem_total_gb") or 0.0)
        mem_used_gb = float(sys_stats.get("mem_used_gb") or 0.0)
        mem_pct = round((mem_used_gb / mem_total_gb) * 100.0, 1) if mem_total_gb > 0 else 0.0
        cpu_freq_ghz = get_cpu_freq_ghz()
        sensors = get_host_sensors()

        with db_session() as conn:
            users = [
                dict(r)
                for r in conn.execute("SELECT username, uid, role, display_name, disabled FROM users_meta").fetchall()
            ]
            active_res = get_effective_active_reservation(
                conn,
                now=ts,
                max_gap_sec=get_contiguous_gap_seconds(self.cfg),
            )
            active_user = active_res["username"] if active_res else None

        slurm_jobs_live = list(self._last_slurm_jobs)
        usage_map = get_all_user_slice_usage(
            users,
            sessions_by_user=sessions_by_user,
            slurm_jobs=slurm_jobs_live,
        )
        gpu_apps = gpu.get("compute_apps", []) or []
        users_live = []
        for u in users:
            uname = u["username"]
            uid = int(u["uid"])
            uu = usage_map.get(uname, {})
            cur_cpu_ns = int(uu.get("cpu_usage_ns") or 0)
            prev_pair = self._prev_user_cpu.get(uid)
            cpu_cores = 0.0
            if prev_pair is not None:
                prev_ns, prev_mono = prev_pair
                wall_dt = mono - prev_mono
                if wall_dt > 0.2 and cur_cpu_ns >= prev_ns:
                    cpu_cores = round((cur_cpu_ns - prev_ns) / (wall_dt * 1e9), 2)
            self._prev_user_cpu[uid] = (cur_cpu_ns, mono)
            u_cpu_pct = round(min(100.0, (cpu_cores / max(1, cpu_count)) * 100.0), 1)
            gpu_procs = sum(1 for app in gpu_apps if app.get("username") == uname or app.get("uid") == uid)
            tasks = int(uu.get("tasks") or 0)
            channels = list(uu.get("channels") or [])
            online = bool(uu.get("has_session")) or tasks > 0 or gpu_procs > 0
            users_live.append({
                "username": uname,
                "uid": uid,
                "role": u["role"],
                "display_name": u.get("display_name") or uname,
                "disabled": bool(u.get("disabled")),
                "online": online,
                "is_booked": uname == active_user,
                "channels": channels,
                "cpu_cores": cpu_cores,
                "cpu_pct": u_cpu_pct,
                "mem_gb": float(uu.get("mem_gb") or 0.0),
                "mem_max_gb": uu.get("mem_max_gb"),
                "tasks": tasks,
                "gpu_procs": gpu_procs,
            })

        users_live.sort(
            key=lambda x: (
                0 if x["online"] else 1,
                -x["cpu_cores"],
                -x["mem_gb"],
                x["username"],
            )
        )

        sample: Dict[str, Any] = {
            "ts": ts,
            "cpu_pct": cpu_pct,
            "cpu_freq_ghz": cpu_freq_ghz,
            "load1": float(sys_stats.get("load1") or 0.0),
            "mem_pct": mem_pct,
            "mem_used_gb": mem_used_gb,
            "cpu_temp": sensors.get("cpu_temp_c"),
            "nvme_temp": sensors.get("nvme_temp_c"),
            "cpu_power": sensors.get("cpu_power_w"),
            "fan_rpm": sensors.get("fan_rpm"),
            "gpu_util": int(gpu.get("util_percent", 0)),
            "gpu_mem_util": int(gpu.get("mem_util_percent", 0)),
            "gpu_temp": gpu.get("temp_c"),
            "gpu_power": gpu.get("power_w"),
            "gpu_clock_mhz": gpu.get("clock_mhz"),
        }
        self._metrics_history.append(sample)
        hist_interval = get_telemetry_config(self.cfg)["history_interval"]
        hist_bucket = ts // hist_interval
        if self._last_history_bucket is None or hist_bucket > self._last_history_bucket:
            try:
                record_metrics_sample(sample)
                self._last_history_bucket = hist_bucket
            except Exception as e:
                print(f"[enforcer] metrics persist error: {e}", flush=True)

        payload: Dict[str, Any] = {
            "updated_at": ts,
            "interval_seconds": self._current_telemetry_interval(ts),
            "hardware": {
                "cpu_count": cpu_count,
                "mem_total_gb": mem_total_gb,
                "gpu_name": gpu.get("name", "NVIDIA GB10"),
                "cpu_power_supported": sensors.get("cpu_power_w") is not None,
            },
            "latest": sample,
            "history": list(self._metrics_history),
            "users_live": users_live,
        }
        run_dir = get_run_dir()
        metrics_path = get_metrics_json_path()
        run_dir.mkdir(parents=True, exist_ok=True)
        tmp = metrics_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.chmod(tmp, 0o644)
        tmp.replace(metrics_path)
        return payload

    def _telemetry_loop(self) -> None:
        total, idle = read_proc_stat_totals()
        if total > 0:
            self._prev_cpu_totals = (total, idle)
        if self.stop_event.wait(timeout=0.4):
            return
        while not self.stop_event.is_set():
            t0 = time.monotonic()
            try:
                self.collect_metrics_sample()
            except Exception as e:
                print(f"[enforcer] telemetry error: {e}", flush=True)
            tc = get_telemetry_config(self.cfg)
            target_interval = self._current_telemetry_interval()
            remaining = max(0.5, target_interval - (time.monotonic() - t0))
            last_touch = self._get_metrics_touch_mtime()
            while remaining > 0 and not self.stop_event.is_set():
                step = min(remaining, float(tc["active_interval"]))
                if self.stop_event.wait(timeout=step):
                    return
                remaining -= step
                if remaining > 0 and target_interval > tc["active_interval"]:
                    cur_touch = self._get_metrics_touch_mtime()
                    if cur_touch != last_touch:
                        break

    def run_forever(self) -> None:
        self._write_pid()
        signal.signal(signal.SIGTERM, self._handle_stop)
        signal.signal(signal.SIGINT, self._handle_stop)
        if hasattr(signal, "SIGUSR1"):
            signal.signal(signal.SIGUSR1, self._handle_sync)
        telemetry_thread = threading.Thread(
            target=self._telemetry_loop,
            name="spark-telemetry",
            daemon=True,
        )
        telemetry_thread.start()
        print("[enforcer] started", flush=True)
        try:
            while not self.stop_event.is_set():
                self.wake_event.clear()
                try:
                    self.run_once()
                except Exception as e:
                    print(f"[enforcer] tick error: {e}", flush=True)
                interval = max(5, int(self.cfg.get("policy", {}).get("poll_interval_seconds", 30)))
                self.wake_event.wait(timeout=interval)
        finally:
            self.stop_event.set()
            telemetry_thread.join(timeout=2.0)
            try:
                pid_path = get_enforcer_pid_path()
                if pid_path.exists():
                    pid_path.unlink()
            except OSError:
                pass
            print("[enforcer] stopped", flush=True)


if __name__ == "__main__":
    EnforcerDaemon().run_forever()
