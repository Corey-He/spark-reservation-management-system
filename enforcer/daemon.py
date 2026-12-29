import json
import os
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from common.config import (
    get_config_mtime_ns,
    get_enforcer_pid_path,
    get_run_dir,
    get_slurm_default_account,
    get_status_json_path,
    get_web_public_url,
    load_config,
)
from common.db import (
    db_session,
    get_active_reservation,
    init_db,
    log_audit,
    sync_existing_human_users,
)
from common.sysops import (
    apply_gpu_acls,
    apply_slice_limits,
    ensure_slurm_account_user,
    evict_unbooked_user,
    get_active_loginctl_users,
    get_all_disk_quotas,
    get_gpu_status,
    get_uid,
    get_user_pids,
    hard_reclaim_user,
    notify_user_ttys,
    set_disk_quota,
    slurm_available,
    sync_slurm_partition,
    write_slurm_active_env,
)
from notify.dingtalk import NotificationService


def _fmt_ts(ts: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


class EnforcerDaemon:
    def __init__(self) -> None:
        self.cfg = load_config(force_reload=True)
        self.cfg_mtime_ns = get_config_mtime_ns()
        init_db(self.cfg)
        self.notifier = NotificationService(self.cfg)
        self.stop_event = threading.Event()
        self.wake_event = threading.Event()
        self.last_poll_ts = int(time.time())
        self.last_active_user: Optional[str] = self._read_last_active_user()
        self.last_active_res_id: Optional[int] = None
        self.last_slice_applied: Dict[int, str] = {}
        self.synced_slurm_users: Dict[str, str] = {}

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
        self._reload_config_if_changed(force=True)
        self.wake_event.set()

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
    ) -> None:
        run_dir = get_run_dir()
        status_path = get_status_json_path()
        run_dir.mkdir(parents=True, exist_ok=True)
        pol = self.cfg.get("policy", {})
        payload = {
            "updated_at": now,
            "web_url": get_web_public_url(self.cfg),
            "active_username": active_res["username"] if active_res else None,
            "active_reservation_id": active_res["id"] if active_res else None,
            "active_start_ts": active_res["start_ts"] if active_res else None,
            "active_end_ts": active_res["end_ts"] if active_res else None,
            "active_remaining_sec": max(0, active_res["end_ts"] - now) if active_res else 0,
            "active_purpose": active_res["purpose"] if active_res else "",
            "gpu_idle_seconds": active_res["idle_seconds"] if active_res else 0,
            "gpu_idle_cancel_seconds": int(pol.get("gpu_idle_cancel_minutes", 360)) * 60,
            "gpu_util_percent": gpu.get("util_percent", 0),
            "gpu_name": gpu.get("name", "NVIDIA GB10"),
            "gpu": gpu,
            "next_username": next_res["username"] if next_res else None,
            "next_start_ts": next_res["start_ts"] if next_res else None,
            "next_end_ts": next_res["end_ts"] if next_res else None,
            "unbooked_max_login_hours": round(int(pol.get("unbooked_login_max_minutes", 360)) / 60, 1),
            "disk_quota_gb": int(self.cfg.get("quotas", {}).get("default_disk_quota_gb", 300)),
            "slurm_enabled": slurm_available(),
        }
        tmp = status_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.chmod(tmp, 0o644)
        tmp.replace(status_path)

    def _reclaim_user(self, username: str, reason: str, next_active_username: Optional[str]) -> None:
        quotas = self.cfg.get("quotas", {})
        with db_session(immediate=True) as conn:
            row = conn.execute("SELECT * FROM users_meta WHERE username=?", (username,)).fetchone()
            if not row:
                return
            is_admin = row["role"] == "admin"
            uid = int(row["uid"])
            target_quota = quotas["admin_unbooked"] if is_admin else quotas["user_unbooked"]
            res = hard_reclaim_user(
                username=username,
                uid=uid,
                is_admin=is_admin,
                unbooked_quota=target_quota,
                next_active_username=next_active_username,
                reason=reason,
            )
            log_audit(
                conn,
                "enforcer",
                "hard_reclaim",
                username,
                json.dumps({"reason": reason, **res}, ensure_ascii=False),
            )
            self.last_slice_applied[uid] = "admin_unbooked" if is_admin else "user_unbooked"
        gpu_cleaned = len(res.get("gpu_termed", [])) + len(res.get("gpu_killed", []))
        self.notifier.notify(
            event_type="hard_reclaim",
            title=f"已执行硬回收：{username}",
            content=(
                f"用户：`{username}`\n\n原因：{reason}\n\n"
                f"已撤销 GPU 权限并降回未预约配额；清理 GPU 进程数：{gpu_cleaned}。"
            ),
            target_user=username,
            at_users=[username],
        )

    def run_once(self) -> None:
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
        unbooked_warn_sec = int(pol.get("unbooked_login_warn_minutes", 330)) * 60
        unbooked_max_sec = int(pol.get("unbooked_login_max_minutes", 360)) * 60
        pre_start_sec = int(pol.get("pre_start_remind_minutes", 10)) * 60
        pre_end_sec = int(pol.get("pre_end_remind_minutes", 15)) * 60

        reclaim_queue = []
        notify_queue = []

        gpu = get_gpu_status()
        gpu_available = bool(gpu.get("available"))
        # Re-lock /dev/nvidia* immediately because nvidia-smi/nvidia-modprobe may reset device modes to 0666.
        pre_acl_ok, pre_acl_msg = apply_gpu_acls(self.last_active_user)
        if not pre_acl_ok:
            print(f"[enforcer] immediate post-nvidia-smi apply_gpu_acls failed: {pre_acl_msg}", flush=True)

        with db_session(immediate=True) as conn:
            sync_existing_human_users(conn, default_disk_gb)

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
                    "UPDATE reservations SET status='completed', updated_at=? WHERE id=?",
                    (now, r["id"]),
                )
                log_audit(conn, "enforcer", "booking_expired", r["username"], f"res#{r['id']}")
                reclaim_queue.append((r["username"], f"预约 #{r['id']} 已到期"))

            # 2b. Cancel active reservation if its owner was disabled
            active_chk = get_active_reservation(conn)
            if active_chk:
                owner_row = conn.execute(
                    "SELECT disabled FROM users_meta WHERE username=?",
                    (active_chk["username"],),
                ).fetchone()
                if not owner_row or int(owner_row["disabled"]) == 1:
                    conn.execute(
                        "UPDATE reservations SET status='cancelled', updated_at=? WHERE id=?",
                        (now, active_chk["id"]),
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
                        f"预约 #{active_chk['id']}（用户 `{active_chk['username']}`）因账号被禁用已自动取消并硬回收。",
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
                    conn.execute(
                        "UPDATE reservations SET status='active', idle_seconds=0, warned_5h=0, updated_at=? WHERE id=?",
                        (now, r["id"]),
                    )
                    log_audit(conn, "enforcer", "booking_activated", r["username"], f"res#{r['id']}")
                    notify_queue.append((
                        "booking_started",
                        f"预约已生效：{r['username']}",
                        (
                            f"用户：`{r['username']}`\n\n"
                            f"时段：`{_fmt_ts(r['start_ts'])}` ~ `{_fmt_ts(r['end_ts'])}`\n\n"
                            "已解锁 **16 核 / 100G 内存 / 独占 GPU**。若 GPU 连续空闲超过 6 小时将自动取消预约。"
                        ),
                        r["username"],
                    ))
                    notify_user_ttys(
                        r["username"],
                        f"你的预约 #{r['id']} 已生效（至 {_fmt_ts(r['end_ts'])}），已解锁 16 核 / 100G / 独占 GPU。",
                    )

            # 4. Pre-start and pre-end reminders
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
                    conn.execute("UPDATE reservations SET warned_pre_start=1 WHERE id=?", (r["id"],))
                    notify_user_ttys(
                        r["username"],
                        f"你的预约 #{r['id']} 将于 {_fmt_ts(r['start_ts'])} 开始。",
                    )
                    notify_queue.append((
                        "pre_start_remind",
                        f"预约即将开始：{r['username']}",
                        f"预约 #{r['id']} 将于 `{_fmt_ts(r['start_ts'])}` 开始，请准备上线。",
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
                    conn.execute("UPDATE reservations SET warned_pre_end=1 WHERE id=?", (r["id"],))
                    notify_user_ttys(
                        r["username"],
                        f"注意：你的预约 #{r['id']} 将于 {_fmt_ts(r['end_ts'])} 到期，届时将严格硬回收 GPU 和超额资源！请及时保存结果。",
                    )
                    notify_queue.append((
                        "pre_end_remind",
                        f"预约即将到期：{r['username']}",
                        f"预约 #{r['id']} 将于 `{_fmt_ts(r['end_ts'])}` 到期，届时将严格硬回收资源。",
                        r["username"],
                    ))

            # 5. GPU idle tracking for current active reservation
            active_res = get_active_reservation(conn, now=now)
            if active_res:
                act_user = active_res["username"]
                cur_idle = int(active_res["idle_seconds"])
                if not gpu_available:
                    print("[enforcer] warning: nvidia-smi unavailable; pausing GPU idle counter", flush=True)
                    new_idle = cur_idle
                    new_warned = int(active_res["warned_5h"])
                else:
                    has_user_gpu_app = any(
                        app.get("username") == act_user for app in gpu.get("compute_apps", [])
                    )
                    is_idle = (not has_user_gpu_app) and (int(gpu.get("util_percent", 0)) < idle_util_thresh)
                    if self.last_active_res_id == active_res["id"]:
                        new_idle = cur_idle + delta if is_idle else 0
                    else:
                        new_idle = cur_idle if is_idle else 0
                    new_warned = int(active_res["warned_5h"]) if is_idle else 0

                if gpu_available and new_idle >= idle_cancel_sec:
                    conn.execute(
                        "UPDATE reservations SET status='cancelled_idle', idle_seconds=?, updated_at=? WHERE id=?",
                        (new_idle, now, active_res["id"]),
                    )
                    log_audit(
                        conn,
                        "enforcer",
                        "cancelled_gpu_idle",
                        act_user,
                        f"res#{active_res['id']} idle_seconds={new_idle}",
                    )
                    notify_queue.append((
                        "gpu_idle_cancelled",
                        f"GPU 空闲超 6 小时，预约已自动取消：{act_user}",
                        (
                            f"预约 #{active_res['id']}（用户 `{act_user}`）连续空闲达到 "
                            f"{round(new_idle / 3600, 2)} 小时，已自动取消并执行严格硬回收。"
                        ),
                        act_user,
                    ))
                    reclaim_queue.append((act_user, f"GPU 连续空闲超过 {idle_cancel_sec // 3600} 小时，自动取消预约 #{active_res['id']}"))
                    active_res = None
                else:
                    if new_idle >= idle_warn_sec and new_warned == 0:
                        new_warned = 1
                        notify_user_ttys(
                            act_user,
                            f"警告：你的预约 #{active_res['id']} GPU 已连续空闲 {new_idle // 60} 分钟，满 6 小时将自动取消并硬回收！",
                        )
                        notify_queue.append((
                            "gpu_idle_warn",
                            f"GPU 空闲预警（5 小时）：{act_user}",
                            f"预约 #{active_res['id']} GPU 已连续空闲超过 5 小时，满 6 小时将自动取消并回收资源。",
                            act_user,
                        ))
                    conn.execute(
                        "UPDATE reservations SET idle_seconds=?, warned_5h=? WHERE id=?",
                        (new_idle, new_warned, active_res["id"]),
                    )
                    active_res["idle_seconds"] = new_idle
                    active_res["warned_5h"] = new_warned

            current_active_user = active_res["username"] if active_res else None
            self.last_active_res_id = active_res["id"] if active_res else None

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

        # Update Slurm active state BEFORE hard reclaims so job_submit.lua locks immediately
        write_slurm_active_env(
            active_username=current_active_user,
            active_uid=get_uid(current_active_user) if current_active_user else None,
            active_end_ts=int(active_res["end_ts"]) if active_res else None,
            web_url=get_web_public_url(self.cfg),
        )
        for uname, reason in reclaim_queue:
            self._reclaim_user(uname, reason, next_active_username=current_active_user)

        for evt, title, content, target in notify_queue:
            self.notifier.notify(evt, title, content, target_user=target, at_users=[target])

        acl_ok, acl_msg = apply_gpu_acls(current_active_user)
        if not acl_ok:
            print(f"[enforcer] apply_gpu_acls failed: {acl_msg}", flush=True)
        sync_slurm_partition(current_active_user)
        self.last_active_user = current_active_user

        # Reconcile slices, disk quotas, and unbooked 6h login eviction
        disk_quotas = get_all_disk_quotas(disk_mount)
        sessions_by_user = get_active_loginctl_users()

        with db_session(immediate=True) as conn:
            users = [dict(r) for r in conn.execute("SELECT * FROM users_meta").fetchall()]
            evict_queue = []
            warn_notify_queue = []
            for u in users:
                uname = u["username"]
                uid = int(u["uid"])
                is_admin = u["role"] == "admin"
                if uname == current_active_user:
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

                if is_admin or uname == current_active_user:
                    conn.execute("DELETE FROM unbooked_sessions WHERE username=?", (uname,))
                    continue

                has_session = bool(sessions_by_user.get(uname))
                has_procs = bool(get_user_pids(uid))
                if not (has_session or has_procs):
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
                            notify_user_ttys(
                                uname,
                                f"警告：你当前为非预约登录，已连续在线 {elapsed // 60} 分钟，满 6 小时将自动清退并清理所有程序！",
                            )
                            warn_notify_queue.append((
                                "unbooked_login_warn",
                                f"非预约登录超时预警：{uname}",
                                f"非预约用户 `{uname}` 已连续登录约 {elapsed // 60} 分钟，满 6 小时将清退登录并清理所有程序。",
                                uname,
                            ))
                        conn.execute(
                            "UPDATE unbooked_sessions SET warned_5h30m=?, last_seen_ts=? WHERE username=?",
                            (warned, now, uname),
                        )

        for evt, title, content, target in warn_notify_queue:
            self.notifier.notify(evt, title, content, target_user=target, at_users=[target])

        for uname, uid, elapsed in evict_queue:
            res = evict_unbooked_user(uname, uid)
            self.notifier.notify(
                event_type="unbooked_evicted",
                title=f"已清退非预约超时用户：{uname}",
                content=(
                    f"非预约用户 `{uname}` 连续登录达到 {round(elapsed / 3600, 2)} 小时，"
                    f"已清退全部登录并终止进程（剩余进程数：{res.get('leftover_count', 0)}）。"
                ),
                target_user=uname,
                at_users=[uname],
            )

        self._write_status_json(active_res, next_res, gpu, now)

    def run_forever(self) -> None:
        self._write_pid()
        signal.signal(signal.SIGTERM, self._handle_stop)
        signal.signal(signal.SIGINT, self._handle_stop)
        signal.signal(signal.SIGUSR1, self._handle_sync)
        print("[enforcer] started", flush=True)
        try:
            while not self.stop_event.is_set():
                try:
                    self.run_once()
                except Exception as e:
                    print(f"[enforcer] tick error: {e}", flush=True)
                interval = max(5, int(self.cfg.get("policy", {}).get("poll_interval_seconds", 30)))
                self.wake_event.wait(timeout=interval)
                self.wake_event.clear()
        finally:
            try:
                pid_path = get_enforcer_pid_path()
                if pid_path.exists():
                    pid_path.unlink()
            except OSError:
                pass
            print("[enforcer] stopped", flush=True)


if __name__ == "__main__":
    EnforcerDaemon().run_forever()
