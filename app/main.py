import base64
import hashlib
import hmac
import json
import sys
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Deque, Dict, Optional, Tuple

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from common.config import (
    get_metrics_json_path,
    get_slurm_default_account,
    get_status_json_path,
    get_web_public_url,
    load_config,
    load_session_key,
)
from common.db import (
    calc_user_booked_seconds,
    cancel_user_reservations,
    complete_expired_active,
    db_session,
    find_slot_conflict,
    find_user_pending_overlap,
    get_active_reservation,
    get_user_meta,
    init_db,
    list_admins,
    log_audit,
    sync_existing_human_users,
    upsert_user_meta,
)
from common.sysops import (
    apply_slice_limits,
    create_linux_user,
    ensure_slurm_account_user,
    get_all_disk_quotas,
    get_all_user_slice_usage,
    get_gpu_status,
    get_slice_status,
    get_slurm_queue,
    get_system_stats,
    pam_authenticate_user,
    set_disk_quota,
    set_user_locked,
    set_user_password,
    trigger_enforcer_sync,
    validate_username,
)
from notify.dingtalk import NotificationService

STATIC_DIR = BASE_DIR / "static"
COOKIE_NAME = "spark_booking_session"

STATUS_LABEL_CN = {
    "pending_approval": "待管理员审批",
    "approved": "已预约",
    "active": "进行中",
    "completed": "已完成",
    "cancelled": "已取消",
    "cancelled_idle": "GPU 空闲自动释放",
    "rejected": "已驳回",
}


class _LoginRateLimiter:
    """In-memory sliding-window login failure limiter."""

    def __init__(self, window_sec: int = 300, max_user_fails: int = 10, max_ip_fails: int = 25) -> None:
        self.window_sec = window_sec
        self.max_user_fails = max_user_fails
        self.max_ip_fails = max_ip_fails
        self._lock = threading.Lock()
        self._by_pair: Dict[Tuple[str, str], Deque[float]] = {}
        self._by_ip: Dict[str, Deque[float]] = {}

    def _prune(self, dq: Deque[float], now: float) -> None:
        cutoff = now - self.window_sec
        while dq and dq[0] <= cutoff:
            dq.popleft()

    def is_allowed(self, ip: str, username: str) -> bool:
        now = time.monotonic()
        with self._lock:
            pair_dq = self._by_pair.get((ip, username))
            if pair_dq is not None:
                self._prune(pair_dq, now)
                if len(pair_dq) >= self.max_user_fails:
                    return False
                if not pair_dq:
                    self._by_pair.pop((ip, username), None)
            ip_dq = self._by_ip.get(ip)
            if ip_dq is not None:
                self._prune(ip_dq, now)
                if len(ip_dq) >= self.max_ip_fails:
                    return False
                if not ip_dq:
                    self._by_ip.pop(ip, None)
            return True

    def record_failure(self, ip: str, username: str) -> None:
        now = time.monotonic()
        with self._lock:
            pair_dq = self._by_pair.setdefault((ip, username), deque())
            self._prune(pair_dq, now)
            pair_dq.append(now)
            ip_dq = self._by_ip.setdefault(ip, deque())
            self._prune(ip_dq, now)
            ip_dq.append(now)

    def clear(self, ip: str, username: str) -> None:
        with self._lock:
            self._by_pair.pop((ip, username), None)


_login_limiter = _LoginRateLimiter()


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db(load_config())
    yield


app = FastAPI(title="spark-booking", docs_url=None, redoc_url=None, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def _get_notifier() -> NotificationService:
    return NotificationService(load_config())


def _get_cached_gpu_status(max_age_sec: int = 90) -> Dict[str, Any]:
    """Read GPU status snapshot maintained by enforcer to avoid invoking nvidia-smi on web polls."""
    status_path = get_status_json_path()
    try:
        if status_path.exists():
            data = json.loads(status_path.read_text(encoding="utf-8"))
            updated_at = int(data.get("updated_at") or 0)
            gpu = data.get("gpu")
            if isinstance(gpu, dict) and (int(time.time()) - updated_at) <= max_age_sec:
                return gpu
    except (OSError, ValueError, TypeError):
        pass
    return get_gpu_status()


def _sign_token(username: str, ttl_hours: int = 24) -> str:
    exp = int(time.time()) + ttl_hours * 3600
    payload = base64.urlsafe_b64encode(
        json.dumps({"u": username, "e": exp}).encode("utf-8")
    ).decode("ascii")
    sig = hmac.new(load_session_key(), payload.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def _verify_token(token: str) -> Optional[str]:
    if not token or "." not in token:
        return None
    payload, sig = token.rsplit(".", 1)
    expected = hmac.new(load_session_key(), payload.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(payload.encode("ascii")).decode("utf-8"))
        if int(data.get("e", 0)) < int(time.time()):
            return None
        return str(data.get("u") or "")
    except Exception:
        return None


def get_current_user(request: Request) -> Dict[str, Any]:
    token = request.cookies.get(COOKIE_NAME, "")
    username = _verify_token(token)
    if not username:
        raise HTTPException(status_code=401, detail="请先登录")
    with db_session() as conn:
        user = get_user_meta(conn, username)
        if not user or user["disabled"]:
            raise HTTPException(status_code=401, detail="账号不存在或已禁用")
        return user


def require_admin(user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="仅管理员可执行此操作")
    return user


def _fmt_ts(ts: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


# ---------- Schemas ----------

class LoginReq(BaseModel):
    username: str
    password: str


class CreateReservationReq(BaseModel):
    start_ts: int
    end_ts: int
    purpose: str = ""
    confirm_step1: bool = False
    confirm_step2: bool = False


class RejectReq(BaseModel):
    reason: str = ""


class CreateUserReq(BaseModel):
    username: str
    password: str
    display_name: str = ""
    disk_quota_gb: int = Field(default=300, ge=1, le=3500)
    dingtalk_mobile: str = ""
    force_change_pw: bool = False


class RoleReq(BaseModel):
    role: str


class PasswordReq(BaseModel):
    password: str


class QuotaReq(BaseModel):
    disk_quota_gb: int = Field(ge=1, le=3500)


class LockReq(BaseModel):
    disabled: bool


# ---------- Routes ----------

@app.get("/")
def index():
    return FileResponse(
        str(STATIC_DIR / "index.html"),
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/api/health")
def health():
    return {"ok": True}


@app.get("/api/public-info")
def public_info():
    c = load_config()
    pol = c.get("policy", {}) or {}
    quotas = c.get("quotas", {}) or {}

    def _pick_quota(key: str, default_cpu: str, default_mem: str) -> Dict[str, str]:
        q = quotas.get(key, {}) or {}
        return {
            "cpu_quota": str(q.get("cpu_quota", default_cpu)),
            "memory_max": str(q.get("memory_max", default_mem)),
        }

    return {
        "policy": {
            "max_booking_hours_normal": int(pol.get("max_booking_hours_normal", 48)),
            "max_advance_days": max(1, int(pol.get("max_advance_days", 7))),
            "min_booking_minutes": int(pol.get("min_booking_minutes", 15)),
            "gpu_idle_warn_minutes": int(pol.get("gpu_idle_warn_minutes", 300)),
            "gpu_idle_cancel_minutes": int(pol.get("gpu_idle_cancel_minutes", 360)),
            "unbooked_login_max_minutes": int(pol.get("unbooked_login_max_minutes", 360)),
        },
        "quotas": {
            "booked": _pick_quota("booked", "1600%", "100G"),
            "admin_unbooked": _pick_quota("admin_unbooked", "200%", "4G"),
            "user_unbooked": _pick_quota("user_unbooked", "100%", "1G"),
            "default_disk_quota_gb": int(quotas.get("default_disk_quota_gb", 300)),
        },
    }


@app.post("/api/login")
def login(body: LoginReq, request: Request, response: Response):
    username = body.username.strip()
    client_ip = request.client.host if request.client else "unknown"
    if not _login_limiter.is_allowed(client_ip, username):
        raise HTTPException(status_code=429, detail="登录尝试过于频繁，请 5 分钟后再试")

    if not validate_username(username):
        _login_limiter.record_failure(client_ip, username)
        raise HTTPException(status_code=401, detail="用户名或密码错误")

    cfg = load_config()
    with db_session(immediate=True) as conn:
        sync_existing_human_users(conn, int(cfg.get("quotas", {}).get("default_disk_quota_gb", 300)))
        user = get_user_meta(conn, username)
        if not user:
            _login_limiter.record_failure(client_ip, username)
            raise HTTPException(status_code=401, detail="用户名或密码错误")
        if user["disabled"]:
            _login_limiter.record_failure(client_ip, username)
            raise HTTPException(status_code=403, detail="账号已被管理员禁用")

    if not pam_authenticate_user(username, body.password):
        _login_limiter.record_failure(client_ip, username)
        raise HTTPException(status_code=401, detail="用户名或密码错误")

    _login_limiter.clear(client_ip, username)
    ttl = int(cfg.get("web", {}).get("session_ttl_hours", 24))
    token = _sign_token(username, ttl)
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        max_age=ttl * 3600,
        httponly=True,
        samesite="lax",
    )
    with db_session(immediate=True) as conn:
        log_audit(conn, username, "web_login", username, "")
    return {"ok": True, "user": user}


@app.post("/api/logout")
def logout(response: Response):
    response.delete_cookie(COOKIE_NAME)
    return {"ok": True}


@app.get("/api/me")
def me(user: Dict[str, Any] = Depends(get_current_user)):
    return {"user": user}


@app.get("/api/overview")
def overview(user: Dict[str, Any] = Depends(get_current_user)):
    c = load_config()
    pol = c.get("policy", {})
    quotas = c.get("quotas", {})
    now = int(time.time())
    disk_mount = str(quotas.get("disk_mount", "/"))
    all_dq = get_all_disk_quotas(disk_mount)
    my_dq = all_dq.get(user["username"], {
        "used_gb": 0.0,
        "soft_gb": round(int(user["disk_quota_gb"]) * 0.95, 1),
        "hard_gb": float(user["disk_quota_gb"]),
        "status": "ok",
    })
    with db_session() as conn:
        active_res = get_active_reservation(conn, now=now)
        booked_sec = calc_user_booked_seconds(conn, user["username"], now)
        pending_cnt = conn.execute(
            "SELECT COUNT(*) AS c FROM reservations WHERE status='pending_approval' AND end_ts > ?",
            (now,),
        ).fetchone()["c"]
        sess_row = conn.execute(
            "SELECT * FROM unbooked_sessions WHERE username=?", (user["username"],)
        ).fetchone()
        unbooked_elapsed_sec = max(0, now - int(sess_row["first_seen_ts"])) if sess_row else 0

    limit_h = int(pol.get("max_booking_hours_normal", 48))
    return {
        "server_time": now,
        "system": get_system_stats(),
        "gpu": _get_cached_gpu_status(),
        "slurm_jobs": get_slurm_queue(),
        "active_reservation": active_res,
        "policy": {
            "max_booking_hours_normal": limit_h,
            "max_advance_days": max(1, int(pol.get("max_advance_days", 7))),
            "gpu_idle_warn_minutes": int(pol.get("gpu_idle_warn_minutes", 300)),
            "gpu_idle_cancel_minutes": int(pol.get("gpu_idle_cancel_minutes", 360)),
            "unbooked_login_max_minutes": int(pol.get("unbooked_login_max_minutes", 360)),
            "min_booking_minutes": int(pol.get("min_booking_minutes", 15)),
        },
        "quotas": quotas,
        "me": {
            "username": user["username"],
            "role": user["role"],
            "display_name": user["display_name"],
            "disk_quota_gb": user["disk_quota_gb"],
            "disk_usage": my_dq,
            "booked_hours": round(booked_sec / 3600, 2),
            "remaining_48h_budget": round(max(0.0, limit_h - booked_sec / 3600), 2),
            "is_currently_booked": bool(active_res and active_res["username"] == user["username"]),
            "unbooked_elapsed_minutes": round(unbooked_elapsed_sec / 60, 1),
        },
        "pending_approval_count": pending_cnt if user["role"] == "admin" else 0,
        "web_url": get_web_public_url(c),
    }


@app.get("/api/reservations")
def list_reservations(
    start_ts: Optional[int] = None,
    end_ts: Optional[int] = None,
    mine_only: bool = False,
    user: Dict[str, Any] = Depends(get_current_user),
):
    now = int(time.time())
    if start_ts is None:
        start_ts = now - 24 * 3600
    if end_ts is None:
        end_ts = now + 14 * 24 * 3600
    with db_session() as conn:
        if mine_only:
            rows = conn.execute(
                """
                SELECT * FROM reservations
                WHERE username=?
                ORDER BY start_ts DESC LIMIT 200
                """,
                (user["username"],),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT * FROM reservations
                WHERE start_ts < ? AND end_ts > ?
                  AND status IN ('active', 'approved', 'pending_approval', 'completed', 'cancelled_idle')
                ORDER BY start_ts ASC
                """,
                (end_ts, start_ts),
            ).fetchall()
    return {"items": [dict(r) for r in rows]}


@app.post("/api/reservations")
def create_reservation(body: CreateReservationReq, user: Dict[str, Any] = Depends(get_current_user)):
    c = load_config()
    pol = c.get("policy", {})
    now = int(time.time())
    min_sec = int(pol.get("min_booking_minutes", 15)) * 60
    limit_h = int(pol.get("max_booking_hours_normal", 48))
    max_advance_days = max(1, int(pol.get("max_advance_days", 7)))
    now_minute = now - (now % 60)
    max_allowed_ts = now + max_advance_days * 86400

    start_ts = int(body.start_ts)
    end_ts = int(body.end_ts)
    if start_ts < now_minute:
        raise HTTPException(status_code=400, detail="不允许预约当前系统时间之前的时间段")
    if end_ts <= start_ts:
        raise HTTPException(status_code=400, detail="结束时间必须晚于开始时间")
    if start_ts > max_allowed_ts or end_ts > max_allowed_ts:
        raise HTTPException(
            status_code=400,
            detail=f"最多只可以预约未来 {max_advance_days} 天内的时段（最晚结束时间：{_fmt_ts(max_allowed_ts)}）",
        )
    if end_ts <= now + 60:
        raise HTTPException(status_code=400, detail="结束时间须至少晚于当前时间 1 分钟")
    if end_ts - start_ts < min_sec:
        raise HTTPException(status_code=400, detail=f"单次预约时长至少为 {min_sec // 60} 分钟")

    eff_start = max(start_ts, now)
    req_sec = max(0, end_ts - eff_start)
    purpose = (body.purpose or "").strip()[:300]
    expired_active_any = False

    with db_session(immediate=True) as conn:
        expired_active_any = bool(complete_expired_active(conn, now))
        conflict = find_slot_conflict(conn, eff_start, end_ts, now=now)
        if conflict:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"该时段已被 {conflict['username']} 预约"
                    f"（{_fmt_ts(conflict['start_ts'])} ~ {_fmt_ts(conflict['end_ts'])}）"
                ),
            )

        is_admin = user["role"] == "admin"
        current_sec = calc_user_booked_seconds(conn, user["username"], now)
        total_sec = current_sec + req_sec
        exceeds_48h = (not is_admin) and (total_sec > limit_h * 3600)

        if exceeds_48h and not (body.confirm_step1 and body.confirm_step2):
            return JSONResponse(
                status_code=409,
                content={
                    "requires_double_confirm": True,
                    "detail": (
                        f"本次预约将使你的累计在约时长达到 {round(total_sec / 3600, 2)} 小时，"
                        f"超过普通用户 {limit_h} 小时免审批上限，需经两次确认后提交管理员审批。"
                    ),
                    "current_hours": round(current_sec / 3600, 2),
                    "request_hours": round(req_sec / 3600, 2),
                    "total_hours": round(total_sec / 3600, 2),
                    "limit_hours": limit_h,
                },
            )

        if exceeds_48h:
            pending_ov = find_user_pending_overlap(conn, user["username"], eff_start, end_ts, now)
            if pending_ov:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"你已有重叠的待审批申请 #{pending_ov['id']}"
                        f"（{_fmt_ts(pending_ov['start_ts'])} ~ {_fmt_ts(pending_ov['end_ts'])}），请勿重复提交"
                    ),
                )
            status = "pending_approval"
            requires_over = 1
            approved_by = None
        else:
            status = "active" if eff_start <= now < end_ts else "approved"
            requires_over = 0
            approved_by = "auto"

        cur = conn.execute(
            """
            INSERT INTO reservations
            (username, start_ts, end_ts, purpose, status, requires_over48h, approved_by, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (user["username"], eff_start, end_ts, purpose, status, requires_over, approved_by, now, now),
        )
        res_id = cur.lastrowid
        log_audit(
            conn,
            user["username"],
            "reservation_create",
            f"res#{res_id}",
            f"status={status} over48h={requires_over} {_fmt_ts(eff_start)}~{_fmt_ts(end_ts)}",
        )
        admins = [a["username"] for a in list_admins(conn)]
        row = dict(conn.execute("SELECT * FROM reservations WHERE id=?", (res_id,)).fetchone())

    notifier = _get_notifier()
    status_cn = STATUS_LABEL_CN.get(status, status)
    if status == "pending_approval":
        notifier.notify(
            event_type="over48h_pending",
            title=f"超 {limit_h} 小时预约待审批：{user['username']}",
            content=(
                f"申请单：`#{res_id}`\n\n预约人员：`{user['username']}`\n\n"
                f"时段：`{_fmt_ts(eff_start)}` ~ `{_fmt_ts(end_ts)}`\n\n"
                f"累计在约：`{round(total_sec / 3600, 2)} 小时`（超过 {limit_h} 小时免审批上限）\n\n"
                f"备注：{purpose or '无'}"
            ),
            target_user=user["username"],
            at_users=admins,
        )
        if expired_active_any:
            trigger_enforcer_sync()
    else:
        notifier.notify(
            event_type="booking_created",
            title=f"新预约已登记（{status_cn}）：{user['username']}",
            content=(
                f"预约单：`#{res_id}`\n\n预约人员：`{user['username']}`\n\n"
                f"时段：`{_fmt_ts(eff_start)}` ~ `{_fmt_ts(end_ts)}`\n\n"
                f"状态：{status_cn}\n\n备注：{purpose or '无'}"
            ),
            target_user=user["username"],
            at_users=[user["username"]],
        )
        trigger_enforcer_sync()

    return {"ok": True, "reservation": row}


@app.post("/api/reservations/{res_id}/cancel")
def cancel_reservation(res_id: int, user: Dict[str, Any] = Depends(get_current_user)):
    now = int(time.time())
    with db_session(immediate=True) as conn:
        row = conn.execute("SELECT * FROM reservations WHERE id=?", (res_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="预约不存在")
        if row["username"] != user["username"] and user["role"] != "admin":
            raise HTTPException(status_code=403, detail="无权取消他人预约")
        if row["status"] not in ("pending_approval", "approved", "active"):
            raise HTTPException(status_code=400, detail="当前状态无法取消")
        was_active = row["status"] == "active"
        conn.execute(
            "UPDATE reservations SET status='cancelled', updated_at=? WHERE id=?",
            (now, res_id),
        )
        log_audit(conn, user["username"], "reservation_cancel", f"res#{res_id}", f"owner={row['username']} was_active={was_active}")
        owner = row["username"]

    _get_notifier().notify(
        event_type="booking_cancelled",
        title=f"预约已取消：#{res_id}",
        content=f"预约单：`#{res_id}`（原用户 `{owner}`）已由 `{user['username']}` 取消。",
        target_user=owner,
        at_users=[owner],
    )
    trigger_enforcer_sync()
    return {"ok": True, "was_active": was_active}


# ---------- Admin endpoints ----------

@app.get("/api/admin/pending")
def admin_pending(admin: Dict[str, Any] = Depends(require_admin)):
    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT * FROM reservations
            WHERE status='pending_approval'
            ORDER BY created_at ASC
            """
        ).fetchall()
    return {"items": [dict(r) for r in rows]}


@app.post("/api/admin/reservations/{res_id}/approve")
def admin_approve(res_id: int, admin: Dict[str, Any] = Depends(require_admin)):
    now = int(time.time())
    with db_session(immediate=True) as conn:
        complete_expired_active(conn, now)
        row = conn.execute("SELECT * FROM reservations WHERE id=?", (res_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="预约不存在")
        if row["status"] != "pending_approval":
            raise HTTPException(status_code=400, detail="该申请不是待审批状态")
        if row["end_ts"] <= now:
            raise HTTPException(status_code=400, detail="该预约时段已过期")
        applicant = get_user_meta(conn, row["username"])
        if not applicant or applicant["disabled"]:
            raise HTTPException(status_code=400, detail="申请人账号不存在或已禁用，无法批准")
        conflict = find_slot_conflict(conn, int(row["start_ts"]), int(row["end_ts"]), exclude_id=res_id, now=now)
        if conflict:
            raise HTTPException(
                status_code=409,
                detail=f"审批冲突：时段已被 {conflict['username']} 预约（{_fmt_ts(conflict['start_ts'])} ~ {_fmt_ts(conflict['end_ts'])}）",
            )
        new_status = "active" if int(row["start_ts"]) <= now < int(row["end_ts"]) else "approved"
        conn.execute(
            "UPDATE reservations SET status=?, approved_by=?, updated_at=? WHERE id=?",
            (new_status, admin["username"], now, res_id),
        )
        log_audit(conn, admin["username"], "reservation_approve", f"res#{res_id}", f"owner={row['username']} status={new_status}")
        owner = row["username"]
        st = int(row["start_ts"])
        et = int(row["end_ts"])

    limit_h = int(load_config().get("policy", {}).get("max_booking_hours_normal", 48))
    status_cn = STATUS_LABEL_CN.get(new_status, new_status)
    _get_notifier().notify(
        event_type="over48h_approved",
        title=f"超 {limit_h} 小时预约已批准：{owner}",
        content=f"申请单：`#{res_id}`\n\n审批人：`{admin['username']}`\n\n时段：`{_fmt_ts(st)}` ~ `{_fmt_ts(et)}`\n\n状态：{status_cn}",
        target_user=owner,
        at_users=[owner],
    )
    trigger_enforcer_sync()
    return {"ok": True, "status": new_status}


@app.post("/api/admin/reservations/{res_id}/reject")
def admin_reject(res_id: int, body: RejectReq, admin: Dict[str, Any] = Depends(require_admin)):
    now = int(time.time())
    reason = (body.reason or "").strip()[:200] or "管理员驳回"
    with db_session(immediate=True) as conn:
        row = conn.execute("SELECT * FROM reservations WHERE id=?", (res_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="预约不存在")
        if row["status"] != "pending_approval":
            raise HTTPException(status_code=400, detail="该申请不是待审批状态")
        conn.execute(
            "UPDATE reservations SET status='rejected', approved_by=?, reject_reason=?, updated_at=? WHERE id=?",
            (admin["username"], reason, now, res_id),
        )
        log_audit(conn, admin["username"], "reservation_reject", f"res#{res_id}", f"owner={row['username']} reason={reason}")
        owner = row["username"]

    limit_h = int(load_config().get("policy", {}).get("max_booking_hours_normal", 48))
    _get_notifier().notify(
        event_type="over48h_rejected",
        title=f"超 {limit_h} 小时预约已驳回：{owner}",
        content=f"申请单：`#{res_id}`\n\n审批人：`{admin['username']}`\n\n原因：{reason}",
        target_user=owner,
        at_users=[owner],
    )
    return {"ok": True}


@app.get("/api/admin/users")
def admin_list_users(admin: Dict[str, Any] = Depends(require_admin)):
    c = load_config()
    now = int(time.time())
    disk_mount = str(c.get("quotas", {}).get("disk_mount", "/"))
    all_dq = get_all_disk_quotas(disk_mount)
    with db_session(immediate=True) as conn:
        sync_existing_human_users(conn, int(c.get("quotas", {}).get("default_disk_quota_gb", 300)))
        active_res = get_active_reservation(conn, now=now)
        users = [dict(r) for r in conn.execute("SELECT * FROM users_meta ORDER BY role ASC, username ASC").fetchall()]
        sessions = {
            r["username"]: dict(r)
            for r in conn.execute("SELECT * FROM unbooked_sessions").fetchall()
        }
        result = []
        for u in users:
            uname = u["username"]
            dq = all_dq.get(uname, {"used_gb": 0.0, "soft_gb": 0.0, "hard_gb": float(u["disk_quota_gb"]), "status": "ok"})
            sl = get_slice_status(int(u["uid"]))
            sr = sessions.get(uname)
            u["disk_usage"] = dq
            u["slice"] = sl
            u["is_currently_booked"] = bool(active_res and active_res["username"] == uname)
            u["booked_hours"] = round(calc_user_booked_seconds(conn, uname, now) / 3600, 2)
            u["unbooked_elapsed_minutes"] = round(max(0, now - int(sr["first_seen_ts"])) / 60, 1) if sr else 0
            result.append(u)
    return {"items": result}


@app.post("/api/admin/users")
def admin_create_user(body: CreateUserReq, admin: Dict[str, Any] = Depends(require_admin)):
    c = load_config()
    quotas = c.get("quotas", {})
    uname = body.username.strip()
    ok, msg, uid = create_linux_user(
        username=uname,
        password=body.password,
        disk_quota_gb=body.disk_quota_gb,
        disk_soft_ratio=float(quotas.get("disk_soft_ratio", 0.95)),
        mount=str(quotas.get("disk_mount", "/")),
        force_change_pw=body.force_change_pw,
        slurm_default_account=get_slurm_default_account(c),
    )
    if not ok or uid is None:
        raise HTTPException(status_code=400, detail=msg)
    now = int(time.time())
    with db_session(immediate=True) as conn:
        upsert_user_meta(
            conn=conn,
            username=uname,
            uid=int(uid),
            role="user",
            display_name=body.display_name or uname,
            disk_quota_gb=body.disk_quota_gb,
            dingtalk_mobile=body.dingtalk_mobile,
            created_by=admin["username"],
            now=now,
        )
        log_audit(conn, admin["username"], "user_create", uname, f"uid={uid} quota={body.disk_quota_gb}G")
    apply_slice_limits(int(uid), quotas["user_unbooked"])
    trigger_enforcer_sync()
    return {"ok": True, "username": uname, "uid": uid, "note": msg}


@app.post("/api/admin/users/{username}/role")
def admin_set_role(username: str, body: RoleReq, admin: Dict[str, Any] = Depends(require_admin)):
    if not validate_username(username):
        raise HTTPException(status_code=404, detail="用户不存在")
    new_role = body.role.strip()
    if new_role not in ("admin", "user"):
        raise HTTPException(status_code=400, detail="角色仅支持 admin 或 user")
    with db_session(immediate=True) as conn:
        target = get_user_meta(conn, username)
        if not target:
            raise HTTPException(status_code=404, detail="用户不存在")
        if target["role"] == "admin" and new_role == "user":
            admins = list_admins(conn)
            if len(admins) <= 1 and admins[0]["username"] == username:
                raise HTTPException(status_code=400, detail="不能移除最后一名管理员")
        conn.execute("UPDATE users_meta SET role=? WHERE username=?", (new_role, username))
        log_audit(conn, admin["username"], "user_role_change", username, f"{target['role']} -> {new_role}")
    ensure_slurm_account_user(
        username,
        is_admin=(new_role == "admin"),
        default_account=get_slurm_default_account(load_config()),
    )
    trigger_enforcer_sync()
    return {"ok": True, "username": username, "role": new_role}


@app.post("/api/admin/users/{username}/password")
def admin_reset_password(username: str, body: PasswordReq, admin: Dict[str, Any] = Depends(require_admin)):
    if not validate_username(username):
        raise HTTPException(status_code=404, detail="用户不存在")
    with db_session() as conn:
        target = get_user_meta(conn, username)
        if not target:
            raise HTTPException(status_code=404, detail="用户不存在")
    ok, msg = set_user_password(username, body.password)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    with db_session(immediate=True) as conn:
        log_audit(conn, admin["username"], "user_password_reset", username, "")
    return {"ok": True}


@app.post("/api/admin/users/{username}/quota")
def admin_set_quota(username: str, body: QuotaReq, admin: Dict[str, Any] = Depends(require_admin)):
    if not validate_username(username):
        raise HTTPException(status_code=404, detail="用户不存在")
    with db_session() as conn:
        target = get_user_meta(conn, username)
        if not target:
            raise HTTPException(status_code=404, detail="用户不存在")
    c = load_config()
    quotas = c.get("quotas", {})
    ok, msg = set_disk_quota(
        username,
        body.disk_quota_gb,
        soft_ratio=float(quotas.get("disk_soft_ratio", 0.95)),
        mount=str(quotas.get("disk_mount", "/")),
    )
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    with db_session(immediate=True) as conn:
        conn.execute("UPDATE users_meta SET disk_quota_gb=? WHERE username=?", (body.disk_quota_gb, username))
        log_audit(conn, admin["username"], "user_disk_quota_update", username, f"{body.disk_quota_gb}G")
    return {"ok": True}


@app.post("/api/admin/users/{username}/lock")
def admin_set_lock(username: str, body: LockReq, admin: Dict[str, Any] = Depends(require_admin)):
    if not validate_username(username):
        raise HTTPException(status_code=404, detail="用户不存在")
    now = int(time.time())
    with db_session(immediate=True) as conn:
        target = get_user_meta(conn, username)
        if not target:
            raise HTTPException(status_code=404, detail="用户不存在")
        if body.disabled and target["role"] == "admin":
            admins = list_admins(conn)
            if len(admins) <= 1 and admins[0]["username"] == username:
                raise HTTPException(status_code=400, detail="不能禁用最后一名管理员")
        ok, msg = set_user_locked(username, body.disabled)
        if not ok:
            raise HTTPException(status_code=400, detail=msg)
        was_active = False
        if body.disabled:
            was_active = cancel_user_reservations(conn, username, admin["username"], "账号已被管理员禁用", now)
        conn.execute("UPDATE users_meta SET disabled=? WHERE username=?", (1 if body.disabled else 0, username))
        log_audit(
            conn,
            admin["username"],
            "user_lock_toggle",
            username,
            f"disabled={body.disabled} was_active={was_active}",
        )
    trigger_enforcer_sync()
    return {"ok": True, "was_active": was_active}


def _read_metrics_snapshot(max_age_sec: int = 60) -> Optional[Dict[str, Any]]:
    metrics_path = get_metrics_json_path()
    try:
        if metrics_path.exists():
            data = json.loads(metrics_path.read_text(encoding="utf-8"))
            updated_at = int(data.get("updated_at") or 0)
            if isinstance(data, dict) and (int(time.time()) - updated_at) <= max_age_sec:
                return data
    except (OSError, ValueError, TypeError):
        pass
    return None


def _parse_mem_cfg_gb(raw: Any) -> Optional[float]:
    s = str(raw or "").strip().upper()
    if not s:
        return None
    try:
        if s.endswith("G"):
            return round(float(s[:-1]), 2)
        if s.endswith("M"):
            return round(float(s[:-1]) / 1024.0, 2)
        if s.endswith("T"):
            return round(float(s[:-1]) * 1024.0, 2)
    except ValueError:
        return None
    return None


@app.get("/api/metrics")
def get_metrics(minutes: int = 15, user: Dict[str, Any] = Depends(get_current_user)):
    win_min = max(1, min(60, int(minutes)))
    now = int(time.time())
    cutoff = now - win_min * 60
    snap = _read_metrics_snapshot(max_age_sec=60)
    if snap is not None:
        raw_hist = snap.get("history") or []
        hist = [pt for pt in raw_hist if isinstance(pt, dict) and int(pt.get("ts") or 0) >= cutoff]
        resp: Dict[str, Any] = {
            "updated_at": int(snap.get("updated_at") or now),
            "interval_seconds": int(snap.get("interval_seconds") or 3),
            "degraded": False,
            "hardware": snap.get("hardware") or {},
            "latest": snap.get("latest") or (hist[-1] if hist else {}),
            "history": hist,
        }
        if user["role"] == "admin":
            resp["users_live"] = snap.get("users_live") or []
        return resp

    # Safe fallback without calling nvidia-smi from web workers
    sys_stats = get_system_stats()
    gpu = _get_cached_gpu_status(max_age_sec=120)
    mem_total = float(sys_stats.get("mem_total_gb") or 0.0)
    mem_used = float(sys_stats.get("mem_used_gb") or 0.0)
    mem_pct = round((mem_used / mem_total) * 100.0, 1) if mem_total > 0 else 0.0
    fallback_pt = {
        "ts": now,
        "cpu_pct": round(min(100.0, (float(sys_stats.get("load1") or 0.0) / max(1, int(sys_stats.get("cpu_count") or 1))) * 100.0), 1),
        "cpu_freq_ghz": None,
        "load1": float(sys_stats.get("load1") or 0.0),
        "mem_pct": mem_pct,
        "mem_used_gb": mem_used,
        "cpu_temp": None,
        "nvme_temp": None,
        "cpu_power": None,
        "fan_rpm": None,
        "gpu_util": int(gpu.get("util_percent", 0)),
        "gpu_mem_util": int(gpu.get("mem_util_percent", 0)),
        "gpu_temp": gpu.get("temp_c"),
        "gpu_power": gpu.get("power_w"),
        "gpu_clock_mhz": gpu.get("clock_mhz"),
    }
    resp = {
        "updated_at": now,
        "interval_seconds": 3,
        "degraded": True,
        "hardware": {
            "cpu_count": int(sys_stats.get("cpu_count") or 1),
            "mem_total_gb": mem_total,
            "gpu_name": gpu.get("name", "NVIDIA GB10"),
            "cpu_power_supported": False,
        },
        "latest": fallback_pt,
        "history": [fallback_pt],
    }
    if user["role"] == "admin":
        resp["users_live"] = []
    return resp


@app.get("/api/admin/online-users")
def admin_online_users(admin: Dict[str, Any] = Depends(require_admin)):
    c = load_config()
    quotas = c.get("quotas", {}) or {}
    now = int(time.time())
    snap = _read_metrics_snapshot(max_age_sec=60)
    with db_session() as conn:
        active_res = get_active_reservation(conn, now=now)
        active_user = active_res["username"] if active_res else None
        users = [
            dict(r)
            for r in conn.execute("SELECT username, uid, role, display_name, disabled, disk_quota_gb FROM users_meta").fetchall()
        ]
    meta_map = {u["username"]: u for u in users}

    if snap and isinstance(snap.get("users_live"), list):
        raw_items = snap["users_live"]
        updated_at = int(snap.get("updated_at") or now)
        hardware = snap.get("hardware") or {}
    else:
        usage_map = get_all_user_slice_usage(users)
        raw_items = []
        for u in users:
            uname = u["username"]
            uu = usage_map.get(uname, {})
            tasks = int(uu.get("tasks") or 0)
            raw_items.append({
                "username": uname,
                "uid": int(u["uid"]),
                "role": u["role"],
                "display_name": u.get("display_name") or uname,
                "disabled": bool(u.get("disabled")),
                "online": bool(uu.get("has_session")) or tasks > 0,
                "is_booked": uname == active_user,
                "channels": list(uu.get("channels") or []),
                "cpu_cores": 0.0,
                "cpu_pct": 0.0,
                "mem_gb": float(uu.get("mem_gb") or 0.0),
                "mem_max_gb": uu.get("mem_max_gb"),
                "tasks": tasks,
                "gpu_procs": 0,
            })
        sys_stats = get_system_stats()
        updated_at = now
        hardware = {
            "cpu_count": int(sys_stats.get("cpu_count") or 1),
            "mem_total_gb": float(sys_stats.get("mem_total_gb") or 0.0),
        }

    items = []
    for it in raw_items:
        uname = it.get("username", "")
        meta = meta_map.get(uname)
        if not meta:
            continue
        is_booked = uname == active_user
        q_key = "booked" if is_booked else ("admin_unbooked" if meta["role"] == "admin" else "user_unbooked")
        fallback_mem_max = _parse_mem_cfg_gb((quotas.get(q_key) or {}).get("memory_max"))
        enriched = dict(it)
        enriched["is_booked"] = is_booked
        enriched["role"] = meta["role"]
        enriched["display_name"] = meta.get("display_name") or uname
        enriched["disabled"] = bool(meta.get("disabled"))
        enriched["disk_quota_gb"] = meta.get("disk_quota_gb", 300)
        if enriched.get("mem_max_gb") is None:
            enriched["mem_max_gb"] = fallback_mem_max
        items.append(enriched)

    items.sort(key=lambda x: (0 if x.get("online") else 1, -float(x.get("cpu_cores") or 0), -float(x.get("mem_gb") or 0), x["username"]))
    online_items = [x for x in items if x.get("online")]
    return {
        "updated_at": updated_at,
        "hardware": hardware,
        "summary": {
            "online_count": len(online_items),
            "total_count": len(items),
            "total_cpu_cores": round(sum(float(x.get("cpu_cores") or 0) for x in online_items), 2),
            "total_mem_gb": round(sum(float(x.get("mem_gb") or 0) for x in online_items), 2),
        },
        "items": items,
    }


@app.get("/api/admin/audit")
def admin_audit(admin: Dict[str, Any] = Depends(require_admin)):
    with db_session() as conn:
        rows = conn.execute("SELECT * FROM audit_logs ORDER BY id DESC LIMIT 200").fetchall()
    return {"items": [dict(r) for r in rows]}


_SYSTEM_ACTOR_LABELS = {
    "enforcer": "系统守护进程",
    "cli": "命令行工具",
    "system": "系统",
}


@app.get("/api/admin/audit/summary")
def admin_audit_summary(admin: Dict[str, Any] = Depends(require_admin)):
    with db_session() as conn:
        users = {
            r["username"]: dict(r)
            for r in conn.execute("SELECT username, role, display_name FROM users_meta").fetchall()
        }
        rows = conn.execute(
            """
            SELECT
                a.actor,
                a.ts AS last_ts,
                a.action AS last_action,
                a.target AS last_target,
                a.detail AS last_detail,
                g.total_count,
                g.max_id
            FROM audit_logs a
            INNER JOIN (
                SELECT actor, MAX(id) AS max_id, COUNT(*) AS total_count
                FROM audit_logs
                GROUP BY actor
            ) g ON a.id = g.max_id
            ORDER BY a.ts DESC, g.max_id DESC
            """
        ).fetchall()
    items = []
    for r in rows:
        actor = r["actor"]
        u = users.get(actor)
        if u:
            display_name = u.get("display_name") or actor
            role = u.get("role") or "user"
        else:
            display_name = _SYSTEM_ACTOR_LABELS.get(actor, actor)
            role = "system"
        items.append({
            "actor": actor,
            "display_name": display_name,
            "role": role,
            "last_ts": int(r["last_ts"]),
            "total_count": int(r["total_count"]),
            "last_action": r["last_action"],
            "last_target": r["last_target"],
            "last_detail": r["last_detail"],
        })
    return {"items": items}


@app.get("/api/admin/audit/by-actor/{actor}")
def admin_audit_by_actor(actor: str, limit: int = 100, admin: Dict[str, Any] = Depends(require_admin)):
    actor_clean = actor.strip()
    if not actor_clean or len(actor_clean) > 64:
        raise HTTPException(status_code=400, detail="操作人参数无效")
    lim = max(1, min(500, int(limit)))
    with db_session() as conn:
        rows = conn.execute(
            "SELECT * FROM audit_logs WHERE actor=? ORDER BY id DESC LIMIT ?",
            (actor_clean, lim),
        ).fetchall()
    return {"actor": actor_clean, "items": [dict(r) for r in rows]}


@app.get("/api/admin/notifications")
def admin_notifications(admin: Dict[str, Any] = Depends(require_admin)):
    with db_session() as conn:
        rows = conn.execute("SELECT * FROM notification_logs ORDER BY id DESC LIMIT 200").fetchall()
    return {"items": [dict(r) for r in rows]}


@app.get("/api/admin/notify-config")
def admin_notify_config(admin: Dict[str, Any] = Depends(require_admin)):
    return {"dingtalk": _get_notifier().status()}


@app.post("/api/admin/notify-test")
def admin_notify_test(admin: Dict[str, Any] = Depends(require_admin)):
    sent, resp = _get_notifier().send_test(admin["username"])
    return {"ok": True, "sent": sent, "response": resp}
