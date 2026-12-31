import base64
import datetime
import hashlib
import hmac
import json
import os
import re
import sys
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple
from urllib.parse import quote, urlsplit

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from fastapi import Depends, FastAPI, File, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from common.config import (
    format_ts,
    get_contiguous_gap_seconds,
    get_group_policy,
    get_manual_dir,
    get_metrics_json_path,
    get_metrics_touch_path,
    get_slurm_default_account,
    get_status_json_path,
    get_telemetry_config,
    get_timezone,
    get_timezone_name,
    get_web_public_url,
    load_config,
    load_session_key,
)
from common.db import (
    bump_user_token_version,
    calc_user_booked_seconds,
    cancel_user_reservations,
    complete_expired_active,
    db_session,
    enrich_reservation_display_bounds,
    find_recent_ended_for_idle_carry,
    find_slot_conflict,
    find_user_pending_overlap,
    get_effective_active_reservation,
    get_user_meta,
    init_db,
    list_admins,
    log_audit,
    sync_existing_human_users,
    upsert_user_meta,
)
from common.metrics_store import query_metrics_history
from common.sysops import (
    apply_slice_limits,
    check_admin_demote_or_lock_safe,
    conda_provisioning_available,
    create_linux_user,
    ensure_slurm_account_user,
    get_all_disk_quotas,
    get_all_user_slice_usage,
    get_all_users_groups,
    get_slice_status,
    get_slice_statuses_batch,
    get_slurm_queue,
    get_system_stats,
    get_user_groups,
    is_password_expired,
    list_manageable_system_groups,
    pam_authenticate_user,
    provision_user_conda,
    set_disk_quota,
    set_user_locked,
    set_user_password,
    set_user_supplementary_groups,
    sync_user_role_groups,
    trigger_enforcer_sync,
    user_exists,
    validate_username,
)
from notify.dingtalk import NotificationService, notify_async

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
    """In-memory sliding-window login failure limiter with loopback separation and GC."""

    _LOOPBACK_IPS = {"127.0.0.1", "::1"}
    _MAX_TRACKED_KEYS = 4096

    def __init__(
        self,
        window_sec: int = 300,
        max_user_fails: int = 10,
        max_ip_fails: int = 25,
        max_loopback_ip_fails: int = 200,
        max_global_user_fails: int = 20,
    ) -> None:
        self.window_sec = window_sec
        self.max_user_fails = max_user_fails
        self.max_ip_fails = max_ip_fails
        self.max_loopback_ip_fails = max_loopback_ip_fails
        self.max_global_user_fails = max_global_user_fails
        self._lock = threading.Lock()
        self._by_pair: Dict[Tuple[str, str], Deque[float]] = {}
        self._by_ip: Dict[str, Deque[float]] = {}
        self._by_user: Dict[str, Deque[float]] = {}
        self._last_gc: float = 0.0

    def _prune(self, dq: Deque[float], now: float) -> None:
        cutoff = now - self.window_sec
        while dq and dq[0] <= cutoff:
            dq.popleft()

    def _gc_locked(self, now: float, force: bool = False) -> None:
        if not force and (now - self._last_gc) < 60.0:
            return
        self._last_gc = now
        for mapping in (self._by_pair, self._by_ip, self._by_user):
            for key in list(mapping.keys()):
                dq = mapping[key]
                self._prune(dq, now)
                if not dq:
                    mapping.pop(key, None)
            if len(mapping) > self._MAX_TRACKED_KEYS:
                ordered = sorted(mapping.items(), key=lambda kv: kv[1][-1] if kv[1] else 0.0)
                drop_count = len(mapping) - self._MAX_TRACKED_KEYS
                for key, _ in ordered[:drop_count]:
                    mapping.pop(key, None)

    def _ip_limit(self, ip: str) -> int:
        return self.max_loopback_ip_fails if ip in self._LOOPBACK_IPS else self.max_ip_fails

    def is_allowed(self, ip: str, username: str) -> bool:
        now = time.monotonic()
        with self._lock:
            self._gc_locked(now)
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
                if len(ip_dq) >= self._ip_limit(ip):
                    return False
                if not ip_dq:
                    self._by_ip.pop(ip, None)
            if ip not in self._LOOPBACK_IPS:
                user_dq = self._by_user.get(username)
                if user_dq is not None:
                    self._prune(user_dq, now)
                    if len(user_dq) >= self.max_global_user_fails:
                        return False
                    if not user_dq:
                        self._by_user.pop(username, None)
            return True

    def record_failure(self, ip: str, username: str) -> None:
        now = time.monotonic()
        with self._lock:
            self._gc_locked(now)
            pair_dq = self._by_pair.setdefault((ip, username), deque())
            self._prune(pair_dq, now)
            pair_dq.append(now)
            ip_dq = self._by_ip.setdefault(ip, deque())
            self._prune(ip_dq, now)
            ip_dq.append(now)
            if ip not in self._LOOPBACK_IPS:
                user_dq = self._by_user.setdefault(username, deque())
                self._prune(user_dq, now)
                user_dq.append(now)

    def clear(self, ip: str, username: str) -> None:
        with self._lock:
            self._by_pair.pop((ip, username), None)
            self._by_user.pop(username, None)

    def clear_user(self, username: str) -> None:
        with self._lock:
            self._by_user.pop(username, None)
            for pair in [k for k in self._by_pair if k[1] == username]:
                self._by_pair.pop(pair, None)


_login_limiter = _LoginRateLimiter()


def _normalize_host_port(scheme: str, netloc: str) -> str:
    nl = (netloc or "").strip().lower()
    if not nl:
        return ""
    if scheme == "http" and nl.endswith(":80"):
        return nl[:-3]
    if scheme == "https" and nl.endswith(":443"):
        return nl[:-4]
    return nl


def _extract_session_tokens(request: Request) -> List[str]:
    """Return all COOKIE_NAME values in header order (most-specific Path comes first per RFC 6265)."""
    tokens: List[str] = []
    prefix = f"{COOKIE_NAME}="
    raw_cookie = request.headers.get("cookie") or ""
    if raw_cookie:
        for chunk in raw_cookie.split(";"):
            part = chunk.strip()
            if part.startswith(prefix):
                val = part[len(prefix):].strip()
                if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
                    val = val[1:-1]
                if val:
                    tokens.append(val)
    if not tokens:
        fallback = request.cookies.get(COOKIE_NAME, "")
        if fallback:
            tokens.append(fallback)
    return tokens


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db(load_config())
    yield


app = FastAPI(title="spark-booking", docs_url=None, redoc_url=None, lifespan=lifespan)

_MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
_MULTIPART_ALLOWED_PATHS = {"/api/admin/manual"}

_MANUAL_ALLOWED_EXTS = {
    ".pdf", ".md", ".txt", ".doc", ".docx",
    ".ppt", ".pptx", ".xls", ".xlsx", ".zip", ".html",
}
_MANUAL_MAX_BYTES = 50 * 1024 * 1024
_MANUAL_BIN_NAME = "current.bin"
_MANUAL_META_NAME = "meta.json"


def _sanitize_manual_filename(raw: Optional[str]) -> Tuple[str, str]:
    name = str(raw or "").strip()
    name = name.replace("\\", "/").rsplit("/", 1)[-1]
    name = re.sub(r'[\x00-\x1f\x7f"<>|:*?]+', "", name)
    name = " ".join(name.split())
    if not name or name in (".", ".."):
        raise HTTPException(status_code=400, detail="无效的文件名")
    ext = Path(name).suffix.lower()
    if ext not in _MANUAL_ALLOWED_EXTS:
        allowed_txt = "、".join(sorted(e.lstrip(".") for e in _MANUAL_ALLOWED_EXTS))
        raise HTTPException(status_code=400, detail=f"不支持的文件类型（仅支持：{allowed_txt}）")
    if len(name) > 180:
        stem = Path(name).stem[: 180 - len(ext)]
        name = f"{stem}{ext}"
    return name, ext


def _read_manual_meta() -> Optional[Dict[str, Any]]:
    manual_dir = get_manual_dir()
    meta_path = manual_dir / _MANUAL_META_NAME
    bin_path = manual_dir / _MANUAL_BIN_NAME
    try:
        if not meta_path.is_file() or not bin_path.is_file():
            return None
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not data.get("filename"):
            return None
        return data
    except (OSError, ValueError, TypeError):
        return None


def _build_content_disposition(filename: str) -> str:
    ext = Path(filename).suffix.lower()
    ascii_stem = "".join(c if (32 <= ord(c) < 127 and c not in '"\\;') else "_" for c in Path(filename).stem).strip("._ ")
    fallback = f"{ascii_stem or 'manual'}{ext}"
    encoded = quote(filename, safe="")
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{encoded}"


@app.middleware("http")
async def security_and_csrf_middleware(request: Request, call_next):
    if request.method in _MUTATING_METHODS:
        host = (request.headers.get("host") or "").strip().lower()
        origin = (request.headers.get("origin") or "").strip()
        if origin:
            parsed_origin = urlsplit(origin)
            norm_origin = _normalize_host_port(parsed_origin.scheme, parsed_origin.netloc)
            norm_host = _normalize_host_port(parsed_origin.scheme, host)
            if not host or parsed_origin.scheme not in ("http", "https") or norm_origin != norm_host:
                return JSONResponse(status_code=403, content={"detail": "跨站或跨源请求已被拒绝"})
        sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
        if sec_fetch_site and sec_fetch_site not in ("same-origin", "none"):
            return JSONResponse(status_code=403, content={"detail": "跨站或跨源请求已被拒绝"})
        if not origin:
            referer = (request.headers.get("referer") or "").strip()
            if referer:
                parsed_ref = urlsplit(referer)
                norm_ref = _normalize_host_port(parsed_ref.scheme, parsed_ref.netloc)
                norm_host = _normalize_host_port(parsed_ref.scheme, host)
                if not host or parsed_ref.scheme not in ("http", "https") or norm_ref != norm_host:
                    return JSONResponse(status_code=403, content={"detail": "跨站或跨源请求已被拒绝"})
        content_length_raw = (request.headers.get("content-length") or "").strip()
        has_body = bool(request.headers.get("transfer-encoding")) or (
            content_length_raw.isdigit() and int(content_length_raw) > 0
        )
        content_type = (request.headers.get("content-type") or "").strip()
        if has_body and content_type:
            media_type = content_type.split(";", 1)[0].strip().lower()
            allowed_media = (
                ("application/json", "multipart/form-data")
                if request.method == "POST" and request.url.path in _MULTIPART_ALLOWED_PATHS
                else ("application/json",)
            )
            if media_type not in allowed_media:
                return JSONResponse(status_code=415, content={"detail": "仅接受 application/json 请求体"})

    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    return response


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def _get_notifier() -> NotificationService:
    return NotificationService(load_config())


def _safe_notify(
    event_type: str,
    title: str,
    content: str,
    target_user: str = "",
    at_users: Optional[List[str]] = None,
) -> None:
    try:
        notify_async(
            load_config(),
            event_type=event_type,
            title=title,
            content=content,
            target_user=target_user,
            at_users=at_users,
        )
    except Exception as e:
        print(f"[web] notify error ({event_type}): {e}", flush=True)


def _is_https_request(request: Request) -> bool:
    xfp = (request.headers.get("x-forwarded-proto") or "").split(",", 1)[0].strip().lower()
    if xfp == "https":
        return True
    return request.url.scheme.lower() == "https"


def _read_cached_status_snapshot(max_age_sec: int = 120) -> Optional[Dict[str, Any]]:
    """Read full status snapshot maintained by enforcer without spawning external commands."""
    status_path = get_status_json_path()
    try:
        if status_path.exists():
            data = json.loads(status_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                updated_at = int(data.get("updated_at") or 0)
                if (int(time.time()) - updated_at) <= max_age_sec:
                    return data
    except (OSError, ValueError, TypeError):
        pass
    return None


def _read_cached_gpu_snapshot(max_age_sec: int = 120) -> Dict[str, Any]:
    """Read GPU status snapshot maintained by enforcer without ever invoking nvidia-smi."""
    snap = _read_cached_status_snapshot(max_age_sec=max_age_sec)
    if snap and isinstance(snap.get("gpu"), dict):
        return snap["gpu"]
    return {
        "available": False,
        "name": "NVIDIA GB10",
        "util_percent": 0,
        "mem_util_percent": 0,
        "temp_c": None,
        "power_w": None,
        "clock_mhz": None,
        "compute_apps": [],
    }


def _touch_metrics_activity() -> None:
    try:
        touch_path = get_metrics_touch_path()
        touch_path.parent.mkdir(parents=True, exist_ok=True)
        touch_path.touch(exist_ok=True)
    except OSError:
        pass


def _sign_token(username: str, ttl_hours: int = 24, token_version: int = 1) -> str:
    exp = int(time.time()) + ttl_hours * 3600
    payload = base64.urlsafe_b64encode(
        json.dumps({"u": username, "e": exp, "v": int(token_version)}).encode("utf-8")
    ).decode("ascii")
    sig = hmac.new(load_session_key(), payload.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def _verify_token(token: str) -> Optional[Tuple[str, int]]:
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
        username = str(data.get("u") or "")
        if not username:
            return None
        token_ver = int(data.get("v", 1))
        return username, token_ver
    except Exception:
        return None


def get_current_user(request: Request) -> Dict[str, Any]:
    tokens = _extract_session_tokens(request)
    if not tokens:
        raise HTTPException(status_code=401, detail="请先登录")
    verified_list: List[Tuple[str, int]] = []
    for tok in tokens:
        verified = _verify_token(tok)
        if verified:
            verified_list.append(verified)
    if not verified_list:
        raise HTTPException(status_code=401, detail="请先登录")
    saw_disabled = False
    saw_mismatch = False
    with db_session() as conn:
        for username, token_ver in verified_list:
            user = get_user_meta(conn, username)
            if not user:
                continue
            if user["disabled"]:
                saw_disabled = True
                continue
            if int(user.get("token_version", 1)) != token_ver:
                saw_mismatch = True
                continue
            if (
                request.method in _MUTATING_METHODS
                and request.url.path not in ("/api/me/password", "/api/logout")
                and is_password_expired(user["username"])
            ):
                raise HTTPException(
                    status_code=403,
                    detail="请先修改初始或已过期密码后再执行此操作",
                )
            return user
    if saw_disabled:
        raise HTTPException(status_code=401, detail="账号不存在或已禁用")
    if saw_mismatch:
        raise HTTPException(status_code=401, detail="登录状态已失效，请重新登录")
    raise HTTPException(status_code=401, detail="请先登录")


def require_admin(user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="仅管理员可执行此操作")
    return user


def _fmt_ts(ts: int, cfg: Optional[Dict[str, Any]] = None) -> str:
    return format_ts(ts, cfg=cfg if cfg is not None else load_config())


def _sanitize_display_name(raw: Optional[str], fallback: str) -> str:
    cleaned = " ".join(str(raw or "").split())
    if len(cleaned) > 64:
        raise HTTPException(status_code=400, detail="显示昵称不能超过 64 个字符")
    return cleaned or fallback


def _user_label(username: str, display_name: Optional[str] = "") -> str:
    disp = " ".join(str(display_name or "").split())
    return disp or username


def _user_label_with_account(username: str, display_name: Optional[str] = "") -> str:
    disp = " ".join(str(display_name or "").split())
    if disp and disp != username:
        return f"{disp} ({username})"
    return username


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


class SelfPasswordReq(BaseModel):
    old_password: str
    new_password: str


class QuotaReq(BaseModel):
    disk_quota_gb: int = Field(ge=1, le=3500)


class LockReq(BaseModel):
    disabled: bool


class DisplayNameReq(BaseModel):
    display_name: str = ""


class UserGroupsReq(BaseModel):
    groups: List[str] = Field(default_factory=list)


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
            "timezone": get_timezone_name(c),
            "max_booking_hours_normal": int(pol.get("max_booking_hours_normal", 48)),
            "max_advance_days": max(1, int(pol.get("max_advance_days", 14))),
            "min_booking_minutes": int(pol.get("min_booking_minutes", 15)),
            "gpu_idle_warn_minutes": int(pol.get("gpu_idle_warn_minutes", 300)),
            "gpu_idle_cancel_minutes": int(pol.get("gpu_idle_cancel_minutes", 360)),
            "unbooked_login_max_minutes": int(pol.get("unbooked_login_max_minutes", 360)),
            "contiguous_gap_minutes": get_contiguous_gap_seconds(c) // 60,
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
    with db_session() as conn:
        user = get_user_meta(conn, username)
    if not user:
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
    token = _sign_token(username, ttl, token_version=int(user.get("token_version", 1)))
    if COOKIE_NAME in request.cookies:
        response.delete_cookie(COOKIE_NAME, path="/")
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        max_age=ttl * 3600,
        path="/api",
        httponly=True,
        samesite="lax",
        secure=_is_https_request(request),
    )
    must_change_pw = is_password_expired(username)
    with db_session(immediate=True) as conn:
        log_audit(conn, username, "web_login", username, "must_change_pw=1" if must_change_pw else "")
    user_payload = {**user, "must_change_password": must_change_pw}
    return {"ok": True, "user": user_payload}


@app.post("/api/logout")
def logout(request: Request, response: Response):
    revoked_users = set()
    for tok in _extract_session_tokens(request):
        verified = _verify_token(tok)
        if verified:
            revoked_users.add(verified[0])
    if revoked_users:
        with db_session(immediate=True) as conn:
            for uname in revoked_users:
                bump_user_token_version(conn, uname)
    response.delete_cookie(COOKIE_NAME, path="/api")
    response.delete_cookie(COOKIE_NAME, path="/")
    return {"ok": True}


@app.get("/api/me")
def me(user: Dict[str, Any] = Depends(get_current_user)):
    return {"user": {**user, "must_change_password": is_password_expired(user["username"])}}


@app.post("/api/me/password")
def self_change_password(
    body: SelfPasswordReq,
    request: Request,
    response: Response,
    user: Dict[str, Any] = Depends(get_current_user),
):
    username = user["username"]
    client_ip = request.client.host if request.client else "unknown"
    if not _login_limiter.is_allowed(client_ip, username):
        raise HTTPException(status_code=429, detail="验证尝试过于频繁，请 5 分钟后再试")
    if not pam_authenticate_user(username, body.old_password):
        _login_limiter.record_failure(client_ip, username)
        raise HTTPException(status_code=400, detail="当前密码不正确")
    if body.new_password == body.old_password:
        raise HTTPException(status_code=400, detail="新密码不能与当前密码相同")
    ok, msg = set_user_password(username, body.new_password)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    with db_session(immediate=True) as conn:
        bump_user_token_version(conn, username)
        row = get_user_meta(conn, username)
        new_tv = int((row or {}).get("token_version", 1))
        log_audit(conn, username, "user_self_password_change", username, "")
    _login_limiter.clear_user(username)
    ttl = int(load_config().get("web", {}).get("session_ttl_hours", 24))
    token = _sign_token(username, ttl, token_version=new_tv)
    if COOKIE_NAME in request.cookies:
        response.delete_cookie(COOKIE_NAME, path="/")
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        max_age=ttl * 3600,
        path="/api",
        httponly=True,
        samesite="lax",
        secure=_is_https_request(request),
    )
    return {"ok": True, "must_change_password": False}


@app.get("/api/overview")
def overview(user: Dict[str, Any] = Depends(get_current_user)):
    c = load_config()
    pol = c.get("policy", {})
    quotas = c.get("quotas", {})
    now = int(time.time())
    disk_mount = str(quotas.get("disk_mount", "/"))
    status_snap = _read_cached_status_snapshot(max_age_sec=120)
    if status_snap and isinstance(status_snap.get("disk_quotas"), dict):
        all_dq = status_snap["disk_quotas"]
    else:
        all_dq = get_all_disk_quotas(disk_mount)
    my_dq = all_dq.get(user["username"], {
        "used_gb": 0.0,
        "soft_gb": round(int(user["disk_quota_gb"]) * 0.95, 1),
        "hard_gb": float(user["disk_quota_gb"]),
        "status": "ok",
    })
    with db_session() as conn:
        active_res = get_effective_active_reservation(
            conn,
            now=now,
            max_gap_sec=get_contiguous_gap_seconds(c),
        )
        booked_sec = calc_user_booked_seconds(conn, user["username"], now)
        pending_cnt = conn.execute(
            "SELECT COUNT(*) AS c FROM reservations WHERE status='pending_approval' AND end_ts > ?",
            (now,),
        ).fetchone()["c"]
        sess_row = conn.execute(
            "SELECT * FROM unbooked_sessions WHERE username=?", (user["username"],)
        ).fetchone()
        unbooked_elapsed_sec = max(0, now - int(sess_row["first_seen_ts"])) if sess_row else 0
        display_map = {
            r["username"]: (r["display_name"] or "")
            for r in conn.execute("SELECT username, display_name FROM users_meta").fetchall()
        }

    if status_snap and isinstance(status_snap.get("slurm_jobs"), list):
        slurm_jobs = [dict(j) for j in status_snap["slurm_jobs"] if isinstance(j, dict)]
    else:
        slurm_jobs = get_slurm_queue()
    for job in slurm_jobs:
        job["display_name"] = display_map.get(job.get("user", ""), "")

    gpu_snap = (
        status_snap["gpu"]
        if (status_snap and isinstance(status_snap.get("gpu"), dict))
        else {
            "available": False,
            "name": "NVIDIA GB10",
            "util_percent": 0,
            "mem_util_percent": 0,
            "temp_c": None,
            "power_w": None,
            "clock_mhz": None,
            "compute_apps": [],
        }
    )

    limit_h = int(pol.get("max_booking_hours_normal", 48))
    return {
        "server_time": now,
        "system": get_system_stats(disk_mount),
        "gpu": gpu_snap,
        "slurm_jobs": slurm_jobs,
        "active_reservation": active_res,
        "policy": {
            "timezone": get_timezone_name(c),
            "max_booking_hours_normal": limit_h,
            "max_advance_days": max(1, int(pol.get("max_advance_days", 14))),
            "gpu_idle_warn_minutes": int(pol.get("gpu_idle_warn_minutes", 300)),
            "gpu_idle_cancel_minutes": int(pol.get("gpu_idle_cancel_minutes", 360)),
            "unbooked_login_max_minutes": int(pol.get("unbooked_login_max_minutes", 360)),
            "min_booking_minutes": int(pol.get("min_booking_minutes", 15)),
            "contiguous_gap_minutes": get_contiguous_gap_seconds(c) // 60,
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
                SELECT r.*, COALESCE(u.display_name, '') AS display_name
                FROM reservations r
                LEFT JOIN users_meta u ON u.username = r.username
                WHERE r.username=?
                ORDER BY r.start_ts DESC LIMIT 200
                """,
                (user["username"],),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT r.*, COALESCE(u.display_name, '') AS display_name
                FROM reservations r
                LEFT JOIN users_meta u ON u.username = r.username
                WHERE (
                    r.status IN ('active', 'approved', 'pending_approval', 'completed', 'cancelled_idle')
                    OR (
                        r.status='cancelled'
                        AND r.actual_start_ts IS NOT NULL
                        AND r.actual_end_ts IS NOT NULL
                        AND r.actual_end_ts > r.actual_start_ts
                    )
                )
                AND COALESCE(r.actual_start_ts, r.start_ts) < ?
                AND (
                    CASE
                        WHEN r.status IN ('completed', 'cancelled_idle', 'cancelled')
                             AND r.actual_start_ts IS NOT NULL
                             AND r.actual_end_ts IS NOT NULL
                             AND r.actual_end_ts > r.actual_start_ts
                        THEN r.actual_end_ts
                        ELSE r.end_ts
                    END
                ) > ?
                ORDER BY COALESCE(r.actual_start_ts, r.start_ts) ASC LIMIT 2000
                """,
                (end_ts, start_ts),
            ).fetchall()
    return {"items": [enrich_reservation_display_bounds(dict(r)) for r in rows]}


@app.post("/api/reservations")
def create_reservation(body: CreateReservationReq, user: Dict[str, Any] = Depends(get_current_user)):
    c = load_config()
    pol = c.get("policy", {})
    now = int(time.time())
    min_sec = int(pol.get("min_booking_minutes", 15)) * 60
    limit_h = int(pol.get("max_booking_hours_normal", 48))
    max_advance_days = max(1, int(pol.get("max_advance_days", 14)))
    min_allowed_start = now - 120
    max_allowed_ts = now + max_advance_days * 86400

    start_ts = int(body.start_ts)
    end_ts = int(body.end_ts)
    if start_ts < min_allowed_start:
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
            conflict_label = _user_label(conflict["username"], conflict.get("display_name"))
            raise HTTPException(
                status_code=409,
                detail=(
                    f"该时段已被 {conflict_label} 预约"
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

        actual_start_val = eff_start if status == "active" else None
        carry_idle = 0
        carry_warned = 0
        if status == "active":
            prev_idle = find_recent_ended_for_idle_carry(
                conn,
                user["username"],
                eff_start,
                max_gap_sec=get_contiguous_gap_seconds(c),
            )
            if prev_idle is not None:
                carry_idle = int(prev_idle.get("idle_seconds") or 0)
                carry_warned = int(prev_idle.get("warned_5h") or 0)
        cur = conn.execute(
            """
            INSERT INTO reservations
            (username, start_ts, end_ts, purpose, status, requires_over48h, approved_by,
             idle_seconds, warned_5h, actual_start_ts, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                user["username"], eff_start, end_ts, purpose, status, requires_over, approved_by,
                carry_idle, carry_warned, actual_start_val, now, now,
            ),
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

    status_cn = STATUS_LABEL_CN.get(status, status)
    actor_label = _user_label_with_account(user["username"], user.get("display_name"))
    if status == "pending_approval":
        _safe_notify(
            event_type="over48h_pending",
            title=f"超 {limit_h} 小时预约待审批：{actor_label}",
            content=(
                f"申请单：`#{res_id}`\n\n预约人员：`{actor_label}`\n\n"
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
        _safe_notify(
            event_type="booking_created",
            title=f"新预约已登记（{status_cn}）：{actor_label}",
            content=(
                f"预约单：`#{res_id}`\n\n预约人员：`{actor_label}`\n\n"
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
        if was_active:
            act_s = int(row["actual_start_ts"] if row["actual_start_ts"] is not None else row["start_ts"])
            act_e = min(int(row["end_ts"]), max(act_s, now))
            end_reason = "user_early_end" if row["username"] == user["username"] else "admin_force_cancel"
            conn.execute(
                """
                UPDATE reservations
                SET status='cancelled', actual_start_ts=?, actual_end_ts=?, end_reason=?, updated_at=?
                WHERE id=?
                """,
                (act_s, act_e, end_reason, now, res_id),
            )
        else:
            conn.execute(
                "UPDATE reservations SET status='cancelled', end_reason='cancelled_before_start', updated_at=? WHERE id=?",
                (now, res_id),
            )
        log_audit(conn, user["username"], "reservation_cancel", f"res#{res_id}", f"owner={row['username']} was_active={was_active}")
        owner = row["username"]

    _safe_notify(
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
            SELECT r.*, COALESCE(u.display_name, '') AS display_name
            FROM reservations r
            LEFT JOIN users_meta u ON u.username = r.username
            WHERE r.status='pending_approval'
            ORDER BY r.created_at ASC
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
            conflict_label = _user_label(conflict["username"], conflict.get("display_name"))
            raise HTTPException(
                status_code=409,
                detail=f"审批冲突：时段已被 {conflict_label} 预约（{_fmt_ts(conflict['start_ts'])} ~ {_fmt_ts(conflict['end_ts'])}）",
            )
        new_status = "active" if int(row["start_ts"]) <= now < int(row["end_ts"]) else "approved"
        if new_status == "active":
            act_start_val = min(int(row["end_ts"]), now)
            prev_idle = find_recent_ended_for_idle_carry(
                conn,
                row["username"],
                int(row["start_ts"]),
                max_gap_sec=get_contiguous_gap_seconds(load_config()),
                exclude_id=res_id,
            )
            carry_idle = int(prev_idle.get("idle_seconds") or 0) if prev_idle is not None else 0
            carry_warned = int(prev_idle.get("warned_5h") or 0) if prev_idle is not None else 0
            conn.execute(
                """
                UPDATE reservations
                SET status=?, approved_by=?, idle_seconds=?, warned_5h=?,
                    actual_start_ts=?, actual_end_ts=NULL, end_reason='', updated_at=?
                WHERE id=?
                """,
                (new_status, admin["username"], carry_idle, carry_warned, act_start_val, now, res_id),
            )
        else:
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
    _safe_notify(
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
    _safe_notify(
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
        active_res = get_effective_active_reservation(
            conn,
            now=now,
            max_gap_sec=get_contiguous_gap_seconds(c),
        )
        users = [dict(r) for r in conn.execute("SELECT * FROM users_meta ORDER BY role ASC, username ASC").fetchall()]
        sessions = {
            r["username"]: dict(r)
            for r in conn.execute("SELECT * FROM unbooked_sessions").fetchall()
        }
        booked_hours_map = {
            u["username"]: round(calc_user_booked_seconds(conn, u["username"], now) / 3600, 2)
            for u in users
        }
    slices_map = get_slice_statuses_batch([int(u["uid"]) for u in users])
    groups_map = get_all_users_groups([u["username"] for u in users], cfg=c)
    result = []
    for u in users:
        uname = u["username"]
        dq = all_dq.get(uname, {"used_gb": 0.0, "soft_gb": 0.0, "hard_gb": float(u["disk_quota_gb"]), "status": "ok"})
        sr = sessions.get(uname)
        ug = groups_map.get(uname, {"primary_group": "", "supplementary_groups": []})
        u["disk_usage"] = dq
        u["slice"] = slices_map.get(int(u["uid"]), {})
        u["primary_group"] = ug["primary_group"]
        u["groups"] = ug["supplementary_groups"]
        u["is_currently_booked"] = bool(active_res and active_res["username"] == uname)
        u["booked_hours"] = booked_hours_map.get(uname, 0.0)
        u["unbooked_elapsed_minutes"] = round(max(0, now - int(sr["first_seen_ts"])) / 60, 1) if sr else 0
        result.append(u)
    return {"items": result}


@app.get("/api/admin/groups")
def admin_list_groups(admin: Dict[str, Any] = Depends(require_admin)):
    c = load_config()
    return {
        "groups": list_manageable_system_groups(c),
        "policy": get_group_policy(c),
    }


def _run_conda_provision_bg(username: str) -> None:
    try:
        ok_cd, msg_cd = provision_user_conda(username)
        if not ok_cd:
            print(f"[web] async conda provision failed for {username}: {msg_cd}", file=sys.stderr, flush=True)
    except Exception as e:
        print(f"[web] async conda provision error for {username}: {e}", file=sys.stderr, flush=True)


@app.post("/api/admin/users")
def admin_create_user(body: CreateUserReq, admin: Dict[str, Any] = Depends(require_admin)):
    c = load_config()
    quotas = c.get("quotas", {})
    uname = body.username.strip()
    clean_disp = _sanitize_display_name(body.display_name, uname)
    default_groups = get_group_policy(c)["user_default_groups"]
    ok, msg, uid = create_linux_user(
        username=uname,
        password=body.password,
        disk_quota_gb=body.disk_quota_gb,
        disk_soft_ratio=float(quotas.get("disk_soft_ratio", 0.95)),
        mount=str(quotas.get("disk_mount", "/")),
        force_change_pw=body.force_change_pw,
        slurm_default_account=get_slurm_default_account(c),
        provision_conda=False,
        extra_groups=default_groups,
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
            display_name=clean_disp,
            disk_quota_gb=body.disk_quota_gb,
            dingtalk_mobile=body.dingtalk_mobile,
            created_by=admin["username"],
            now=now,
        )
        log_audit(
            conn,
            admin["username"],
            "user_create",
            uname,
            f"uid={uid} display_name={clean_disp} quota={body.disk_quota_gb}G groups={','.join(default_groups)} force_change_pw={bool(body.force_change_pw)}",
        )
    _login_limiter.clear_user(uname)
    apply_slice_limits(int(uid), quotas["user_unbooked"])
    trigger_enforcer_sync()
    conda_async = False
    if conda_provisioning_available() and user_exists(uname):
        conda_async = True
        threading.Thread(
            target=_run_conda_provision_bg,
            args=(uname,),
            name=f"conda-provision-{uname}",
            daemon=True,
        ).start()
    created_groups = get_user_groups(uname, cfg=c)["supplementary_groups"]
    return {
        "ok": True,
        "username": uname,
        "display_name": clean_disp,
        "uid": uid,
        "groups": created_groups,
        "note": msg,
        "conda_async": conda_async,
        "force_change_pw": bool(body.force_change_pw),
        "ready_to_login": True,
    }


@app.post("/api/admin/users/{username}/display-name")
def admin_set_display_name(username: str, body: DisplayNameReq, admin: Dict[str, Any] = Depends(require_admin)):
    if not validate_username(username):
        raise HTTPException(status_code=404, detail="用户不存在")
    new_disp = _sanitize_display_name(body.display_name, username)
    with db_session(immediate=True) as conn:
        target = get_user_meta(conn, username)
        if not target:
            raise HTTPException(status_code=404, detail="用户不存在")
        old_disp = target.get("display_name") or username
        conn.execute("UPDATE users_meta SET display_name=? WHERE username=?", (new_disp, username))
        log_audit(conn, admin["username"], "user_display_name_update", username, f"{old_disp} -> {new_disp}")
    trigger_enforcer_sync()
    return {"ok": True, "username": username, "display_name": new_disp}


@app.post("/api/admin/users/{username}/role")
def admin_set_role(username: str, body: RoleReq, admin: Dict[str, Any] = Depends(require_admin)):
    if not validate_username(username):
        raise HTTPException(status_code=404, detail="用户不存在")
    new_role = body.role.strip()
    if new_role not in ("admin", "user"):
        raise HTTPException(status_code=400, detail="角色仅支持 admin 或 user")
    c = load_config()
    with db_session(immediate=True) as conn:
        target = get_user_meta(conn, username)
        if not target:
            raise HTTPException(status_code=404, detail="用户不存在")
        old_role = target["role"]
        if old_role == "admin" and new_role == "user":
            remaining_admins = [a["username"] for a in list_admins(conn) if a["username"] != username]
            ok_safe, msg_safe = check_admin_demote_or_lock_safe(username, remaining_admins, cfg=c)
            if not ok_safe:
                raise HTTPException(status_code=400, detail=msg_safe)
        conn.execute("UPDATE users_meta SET role=? WHERE username=?", (new_role, username))
        if old_role == "admin" and new_role == "user":
            bump_user_token_version(conn, username)
    ok_g, msg_g, group_diff = sync_user_role_groups(
        username,
        is_admin=(new_role == "admin"),
        cfg=c,
        remove_admin_extras_for_user=True,
    )
    ensure_slurm_account_user(
        username,
        is_admin=(new_role == "admin"),
        default_account=get_slurm_default_account(c),
    )
    detail_parts = [f"{old_role} -> {new_role}"]
    if group_diff.get("added"):
        detail_parts.append(f"+groups={','.join(group_diff['added'])}")
    if group_diff.get("removed"):
        detail_parts.append(f"-groups={','.join(group_diff['removed'])}")
    if not ok_g:
        detail_parts.append(f"group_warn={msg_g}")
    with db_session(immediate=True) as conn:
        log_audit(conn, admin["username"], "user_role_change", username, " ".join(detail_parts))
    trigger_enforcer_sync()
    cur_groups = get_user_groups(username, cfg=c)["supplementary_groups"]
    return {
        "ok": True,
        "username": username,
        "role": new_role,
        "groups": cur_groups,
        "group_sync": group_diff,
        "group_note": "" if ok_g else msg_g,
    }


@app.post("/api/admin/users/{username}/groups")
def admin_set_user_groups(username: str, body: UserGroupsReq, admin: Dict[str, Any] = Depends(require_admin)):
    if not validate_username(username):
        raise HTTPException(status_code=404, detail="用户不存在")
    c = load_config()
    with db_session() as conn:
        target = get_user_meta(conn, username)
        if not target:
            raise HTTPException(status_code=404, detail="用户不存在")
        active_admins = [a["username"] for a in list_admins(conn)]

    manageable = list_manageable_system_groups(c)
    allowed_set = {g["name"] for g in manageable}
    cur_info = get_user_groups(username, cfg=c)
    primary_group = cur_info["primary_group"]
    cur_supp = set(cur_info["supplementary_groups"])

    req_groups: List[str] = []
    invalid_groups: List[str] = []
    seen = set()
    for raw in body.groups or []:
        gname = str(raw or "").strip()
        if not gname or gname == primary_group or gname in seen:
            continue
        seen.add(gname)
        if gname not in allowed_set:
            invalid_groups.append(gname)
        else:
            req_groups.append(gname)
    if invalid_groups:
        raise HTTPException(
            status_code=400,
            detail=f"包含不支持或受保护的用户组：{', '.join(invalid_groups)}",
        )

    # Anti-lockout: never strip sudo from the last active admin holding sudo
    if "sudo" in cur_supp and "sudo" not in req_groups:
        other_admins = [a for a in active_admins if a != username]
        other_groups_map = get_all_users_groups(other_admins, cfg=c) if other_admins else {}
        other_has_sudo = any(
            "sudo" in (other_groups_map.get(a, {}).get("supplementary_groups") or [])
            for a in other_admins
        )
        if not other_has_sudo:
            raise HTTPException(status_code=400, detail="不能移除最后一名具有 sudo 权限的管理员的 sudo 组")

    ok, msg, diff = set_user_supplementary_groups(username, req_groups, allowed_set)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    after_groups = get_user_groups(username, cfg=c)["supplementary_groups"]
    detail_parts = []
    if diff.get("added"):
        detail_parts.append(f"added={','.join(diff['added'])}")
    if diff.get("removed"):
        detail_parts.append(f"removed={','.join(diff['removed'])}")
    detail_parts.append(f"groups={','.join(after_groups) if after_groups else '-'}")
    with db_session(immediate=True) as conn:
        log_audit(conn, admin["username"], "user_groups_update", username, " ".join(detail_parts))
    return {
        "ok": True,
        "username": username,
        "primary_group": primary_group,
        "groups": after_groups,
        "added": diff.get("added", []),
        "removed": diff.get("removed", []),
    }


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
        bump_user_token_version(conn, username)
        log_audit(conn, admin["username"], "user_password_reset", username, "")
    _login_limiter.clear_user(username)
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
    c_lock = load_config()
    with db_session() as conn:
        target = get_user_meta(conn, username)
        if not target:
            raise HTTPException(status_code=404, detail="用户不存在")
        if body.disabled and target["role"] == "admin":
            remaining_admins = [a["username"] for a in list_admins(conn) if a["username"] != username]
            ok_safe, msg_safe = check_admin_demote_or_lock_safe(username, remaining_admins, cfg=c_lock)
            if not ok_safe:
                raise HTTPException(status_code=400, detail=msg_safe)

    ok, msg = set_user_locked(username, body.disabled)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)

    need_unlock_rollback = False
    rollback_detail = "不能禁用最后一名管理员"
    was_active = False
    with db_session(immediate=True) as conn:
        target = get_user_meta(conn, username)
        if not target:
            raise HTTPException(status_code=404, detail="用户不存在")
        if body.disabled and target["role"] == "admin":
            remaining_admins = [a["username"] for a in list_admins(conn) if a["username"] != username]
            ok_safe, msg_safe = check_admin_demote_or_lock_safe(username, remaining_admins, cfg=c_lock)
            if not ok_safe:
                need_unlock_rollback = True
                rollback_detail = msg_safe
        if not need_unlock_rollback:
            if body.disabled:
                was_active = cancel_user_reservations(conn, username, admin["username"], "账号已被管理员禁用", now)
                bump_user_token_version(conn, username)
            conn.execute("UPDATE users_meta SET disabled=? WHERE username=?", (1 if body.disabled else 0, username))
            log_audit(
                conn,
                admin["username"],
                "user_lock_toggle",
                username,
                f"disabled={body.disabled} was_active={was_active}",
            )
    if need_unlock_rollback:
        set_user_locked(username, False)
        raise HTTPException(status_code=400, detail=rollback_detail)
    if not body.disabled:
        _login_limiter.clear_user(username)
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
    _touch_metrics_activity()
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
    disk_mount = str((load_config().get("quotas") or {}).get("disk_mount", "/"))
    sys_stats = get_system_stats(disk_mount)
    gpu = _read_cached_gpu_snapshot(max_age_sec=120)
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
    _touch_metrics_activity()
    c = load_config()
    quotas = c.get("quotas", {}) or {}
    now = int(time.time())
    snap = _read_metrics_snapshot(max_age_sec=60)
    with db_session() as conn:
        active_res = get_effective_active_reservation(
            conn,
            now=now,
            max_gap_sec=get_contiguous_gap_seconds(c),
        )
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
        display_map = {
            r["username"]: (r["display_name"] or "")
            for r in conn.execute("SELECT username, display_name FROM users_meta").fetchall()
        }
        rows = conn.execute("SELECT * FROM notification_logs ORDER BY id DESC LIMIT 200").fetchall()
    items = []
    for r in rows:
        d = dict(r)
        d["target_display_name"] = display_map.get(d.get("target_user") or "", "")
        items.append(d)
    return {"items": items}


@app.get("/api/admin/notify-config")
def admin_notify_config(admin: Dict[str, Any] = Depends(require_admin)):
    return {"dingtalk": _get_notifier().status()}


@app.post("/api/admin/notify-test")
def admin_notify_test(admin: Dict[str, Any] = Depends(require_admin)):
    sent, resp = _get_notifier().send_test(admin["username"])
    return {"ok": True, "sent": sent, "response": resp}


@app.get("/api/manual")
def get_manual_info(user: Dict[str, Any] = Depends(get_current_user)):
    meta = _read_manual_meta()
    if not meta:
        return {"exists": False}
    return {"exists": True, **meta}


@app.get("/api/manual/download")
def download_manual(user: Dict[str, Any] = Depends(get_current_user)):
    meta = _read_manual_meta()
    if not meta:
        raise HTTPException(status_code=404, detail="管理员暂未上传使用文档")
    bin_path = get_manual_dir() / _MANUAL_BIN_NAME
    return FileResponse(
        str(bin_path),
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": _build_content_disposition(str(meta["filename"])),
            "Cache-Control": "no-store",
        },
    )


@app.post("/api/admin/manual")
async def admin_upload_manual(
    file: UploadFile = File(...),
    admin: Dict[str, Any] = Depends(require_admin),
):
    safe_name, _ = _sanitize_manual_filename(file.filename)
    manual_dir = get_manual_dir()
    manual_dir.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        try:
            os.chmod(manual_dir, 0o750)
        except OSError:
            pass

    bin_path = manual_dir / _MANUAL_BIN_NAME
    meta_path = manual_dir / _MANUAL_META_NAME
    tmp_bin = manual_dir / f"{_MANUAL_BIN_NAME}.tmp"
    tmp_meta = manual_dir / f"{_MANUAL_META_NAME}.tmp"

    hasher = hashlib.sha256()
    total_size = 0
    chunk_size = 256 * 1024
    try:
        with tmp_bin.open("wb") as out_f:
            while True:
                chunk = await file.read(chunk_size)
                if not chunk:
                    break
                total_size += len(chunk)
                if total_size > _MANUAL_MAX_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=f"文件过大，最大支持 {max(1, _MANUAL_MAX_BYTES // (1024 * 1024))} MB",
                    )
                hasher.update(chunk)
                out_f.write(chunk)
        if total_size == 0:
            raise HTTPException(status_code=400, detail="上传文件不能为空")

        if os.name == "posix":
            try:
                os.chmod(tmp_bin, 0o600)
            except OSError:
                pass

        replaced = _read_manual_meta() is not None
        digest = hasher.hexdigest()
        now = int(time.time())
        meta = {
            "filename": safe_name,
            "size_bytes": total_size,
            "sha256": digest,
            "uploaded_by": admin["username"],
            "uploaded_by_display": _user_label(admin["username"], admin.get("display_name")),
            "uploaded_at": now,
        }
        tmp_meta.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        if os.name == "posix":
            try:
                os.chmod(tmp_meta, 0o600)
            except OSError:
                pass
        os.replace(tmp_bin, bin_path)
        os.replace(tmp_meta, meta_path)
    except HTTPException:
        for p in (tmp_bin, tmp_meta):
            try:
                if p.exists():
                    p.unlink()
            except OSError:
                pass
        raise
    except Exception as e:
        for p in (tmp_bin, tmp_meta):
            try:
                if p.exists():
                    p.unlink()
            except OSError:
                pass
        raise HTTPException(status_code=500, detail=f"保存文档失败：{e}")
    finally:
        await file.close()

    with db_session(immediate=True) as conn:
        log_audit(
            conn,
            admin["username"],
            "manual_update" if replaced else "manual_upload",
            safe_name,
            f"size={total_size} sha256={digest[:12]}",
        )
    return {"ok": True, "replaced": replaced, "manual": meta}


@app.delete("/api/admin/manual")
def admin_delete_manual(admin: Dict[str, Any] = Depends(require_admin)):
    meta = _read_manual_meta()
    if not meta:
        raise HTTPException(status_code=404, detail="当前没有可删除的文档")
    manual_dir = get_manual_dir()
    for name in (_MANUAL_META_NAME, _MANUAL_BIN_NAME, f"{_MANUAL_META_NAME}.tmp", f"{_MANUAL_BIN_NAME}.tmp"):
        p = manual_dir / name
        try:
            if p.exists():
                p.unlink()
        except OSError:
            pass
    with db_session(immediate=True) as conn:
        log_audit(conn, admin["username"], "manual_delete", str(meta["filename"]), "")
    return {"ok": True, "deleted": True, "filename": meta["filename"]}


def _merge_intervals(intervals: List[Tuple[int, int]]) -> List[Tuple[int, int]]:
    valid = sorted((int(s), int(e)) for s, e in intervals if e > s)
    if not valid:
        return []
    merged = [valid[0]]
    for s, e in valid[1:]:
        ps, pe = merged[-1]
        if s <= pe:
            merged[-1] = (ps, max(pe, e))
        else:
            merged.append((s, e))
    return merged


def _classify_reservation_outcome(row: Dict[str, Any], is_early_ended: bool) -> str:
    status = str(row.get("status") or "")
    reason = str(row.get("end_reason") or "")
    if status == "active":
        return "active"
    if status == "completed":
        return "early_end" if is_early_ended else "completed"
    if status == "cancelled_idle":
        return "idle_reclaim"
    if status == "cancelled":
        if row.get("actual_start_ts") is not None and row.get("actual_end_ts") is not None and int(row["actual_end_ts"]) > int(row["actual_start_ts"]):
            if reason == "admin_force_cancel":
                return "force_cancel"
            if reason in ("user_disabled", "user_deleted"):
                return "disabled_stop"
            return "early_end"
        return "cancelled_unused"
    return status or "unknown"


@app.get("/api/admin/metrics/history")
def admin_metrics_history(
    hours: Optional[float] = None,
    start_ts: Optional[int] = None,
    end_ts: Optional[int] = None,
    max_points: int = 720,
    admin: Dict[str, Any] = Depends(require_admin),
):
    c = load_config()
    tc = get_telemetry_config(c)
    retention_days = int(tc["history_retention_days"])
    sample_interval = int(tc["history_interval"])
    now = int(time.time())

    if start_ts is not None or end_ts is not None:
        if start_ts is None or end_ts is None:
            raise HTTPException(status_code=400, detail="请同时指定 start_ts 与 end_ts")
        q_start = int(start_ts)
        q_end = int(end_ts)
        if q_end <= q_start:
            raise HTTPException(status_code=400, detail="结束时间必须晚于开始时间")
        max_span = (retention_days + 1) * 86400
        if (q_end - q_start) > max_span:
            q_start = q_end - max_span
    else:
        hrs = 24.0 if hours is None else float(hours)
        hrs = max(1.0 / 60.0, min(float(retention_days * 24), hrs))
        q_end = now
        q_start = int(now - hrs * 3600)

    lim = max(60, min(2000, int(max_points)))
    res = query_metrics_history(
        q_start,
        q_end,
        max_points=lim,
        sample_interval_sec=sample_interval,
    )

    snap = _read_metrics_snapshot(max_age_sec=3600)
    if snap and isinstance(snap.get("hardware"), dict):
        hardware = snap["hardware"]
    else:
        disk_mount = str((c.get("quotas") or {}).get("disk_mount", "/"))
        sys_stats = get_system_stats(disk_mount)
        gpu = _read_cached_gpu_snapshot(max_age_sec=120)
        hardware = {
            "cpu_count": int(sys_stats.get("cpu_count") or 1),
            "mem_total_gb": float(sys_stats.get("mem_total_gb") or 0.0),
            "gpu_name": gpu.get("name", "NVIDIA GB10"),
            "cpu_power_supported": False,
        }

    res["hardware"] = hardware
    res["retention_days"] = retention_days
    res["sample_interval_seconds"] = sample_interval
    res["updated_at"] = now
    return res


@app.get("/api/admin/usage-distribution")
def admin_usage_distribution(
    days: int = 7,
    start_ts: Optional[int] = None,
    end_ts: Optional[int] = None,
    admin: Dict[str, Any] = Depends(require_admin),
):
    c = load_config()
    tc = get_telemetry_config(c)
    retention_days = int(tc["history_retention_days"])
    now = int(time.time())
    hist_earliest = now - retention_days * 86400

    if start_ts is not None or end_ts is not None:
        if start_ts is None or end_ts is None:
            raise HTTPException(status_code=400, detail="请同时指定 start_ts 与 end_ts")
        win_start = int(start_ts)
        win_end = int(end_ts)
        if win_end <= win_start:
            raise HTTPException(status_code=400, detail="结束时间必须晚于开始时间")
        if (win_end - win_start) > 90 * 86400:
            win_start = win_end - 90 * 86400
    else:
        d_clamped = max(1, min(90, int(days)))
        win_end = now
        win_start = now - d_clamped * 86400

    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT r.*,
                   COALESCE(u.display_name, '') AS display_name,
                   COALESCE(u.role, 'user') AS user_role
            FROM reservations r
            LEFT JOIN users_meta u ON u.username = r.username
            WHERE r.status IN ('active', 'completed', 'cancelled_idle', 'cancelled')
              AND r.start_ts < ?
              AND r.end_ts > ?
            ORDER BY COALESCE(r.actual_start_ts, r.start_ts) DESC, r.id DESC
            """,
            (win_end, win_start),
        ).fetchall()

    actual_intervals: List[Tuple[int, int]] = []
    total_planned_sec_occupied = 0
    total_released_early_sec = 0
    early_ended_count = 0
    idle_reclaim_count = 0
    cancelled_unused_count = 0
    occupied_count = 0

    user_agg: Dict[str, Dict[str, Any]] = {}
    records: List[Dict[str, Any]] = []
    occ_segments_for_days: List[Dict[str, Any]] = []
    rel_segments_for_days: List[Dict[str, Any]] = []

    for raw_r in rows:
        r = enrich_reservation_display_bounds(dict(raw_r))
        status = r["status"]
        plan_s = int(r["start_ts"])
        plan_e = int(r["end_ts"])
        act_s_raw = r.get("actual_start_ts")
        act_e_raw = r.get("actual_end_ts")
        has_ended_actual = (
            status in ("completed", "cancelled_idle", "cancelled")
            and act_s_raw is not None
            and act_e_raw is not None
            and int(act_e_raw) > int(act_s_raw)
        )
        is_active = status == "active"
        is_occupied = has_ended_actual or is_active
        outcome = _classify_reservation_outcome(r, bool(r["is_early_ended"]))

        if has_ended_actual:
            eff_s = int(act_s_raw)
            eff_e = int(act_e_raw)
        elif is_active:
            eff_s = int(act_s_raw) if act_s_raw is not None else plan_s
            eff_e = min(plan_e, max(eff_s, now))
        else:
            eff_s = None
            eff_e = None

        clipped_plan = max(0, min(plan_e, win_end) - max(plan_s, win_start))
        clipped_actual = 0
        clipped_released = 0
        if eff_s is not None and eff_e is not None and eff_e > eff_s:
            cs = max(eff_s, win_start)
            ce = min(eff_e, win_end)
            if ce > cs:
                clipped_actual = ce - cs
                actual_intervals.append((cs, ce))
                occ_segments_for_days.append({
                    "id": int(r["id"]),
                    "username": r["username"],
                    "display_name": r.get("display_name") or r["username"],
                    "start_ts": cs,
                    "end_ts": ce,
                    "outcome": outcome,
                })
            if has_ended_actual and eff_e < plan_e - 60:
                rs = max(eff_e, win_start)
                re_ = min(plan_e, win_end)
                if re_ > rs:
                    clipped_released = re_ - rs
                    rel_segments_for_days.append({
                        "id": int(r["id"]),
                        "username": r["username"],
                        "display_name": r.get("display_name") or r["username"],
                        "start_ts": rs,
                        "end_ts": re_,
                        "outcome": outcome,
                    })

        if is_occupied:
            occupied_count += 1
            if is_active:
                total_planned_sec_occupied += clipped_actual
            else:
                total_planned_sec_occupied += clipped_plan
            total_released_early_sec += clipped_released
            if outcome in ("early_end", "force_cancel", "disabled_stop"):
                early_ended_count += 1
            elif outcome == "idle_reclaim":
                idle_reclaim_count += 1
        elif outcome == "cancelled_unused":
            cancelled_unused_count += 1

        uname = r["username"]
        ua = user_agg.setdefault(
            uname,
            {
                "username": uname,
                "display_name": r.get("display_name") or uname,
                "role": r.get("user_role") or "user",
                "actual_sec": 0,
                "planned_sec": 0,
                "released_early_sec": 0,
                "booking_count": 0,
                "early_ended_count": 0,
                "idle_reclaim_count": 0,
                "cancelled_unused_count": 0,
            },
        )
        if is_occupied:
            ua["booking_count"] += 1
            ua["actual_sec"] += clipped_actual
            ua["planned_sec"] += clipped_actual if is_active else clipped_plan
            ua["released_early_sec"] += clipped_released
            if outcome in ("early_end", "force_cancel", "disabled_stop"):
                ua["early_ended_count"] += 1
            elif outcome == "idle_reclaim":
                ua["idle_reclaim_count"] += 1
        elif outcome == "cancelled_unused":
            ua["cancelled_unused_count"] += 1

        plan_hours = round(max(0, plan_e - plan_s) / 3600.0, 2)
        if has_ended_actual:
            rec_actual_h: Optional[float] = round(max(0, int(act_e_raw) - int(act_s_raw)) / 3600.0, 2)
            rec_released_h = round(max(0, plan_e - int(act_e_raw)) / 3600.0, 2) if int(act_e_raw) < plan_e - 60 else 0.0
        elif is_active and eff_s is not None and eff_e is not None:
            rec_actual_h = round(max(0, eff_e - eff_s) / 3600.0, 2)
            rec_released_h = 0.0
        else:
            rec_actual_h = None
            rec_released_h = 0.0

        can_view_metrics = (
            is_occupied
            and eff_s is not None
            and eff_e is not None
            and eff_e >= hist_earliest
            and eff_s <= now
        )
        records.append({
            "id": int(r["id"]),
            "username": uname,
            "display_name": r.get("display_name") or uname,
            "status": status,
            "outcome": outcome,
            "end_reason": r.get("end_reason") or "",
            "start_ts": plan_s,
            "end_ts": plan_e,
            "actual_start_ts": int(act_s_raw) if act_s_raw is not None else None,
            "actual_end_ts": int(act_e_raw) if act_e_raw is not None else None,
            "display_start_ts": r["display_start_ts"],
            "display_end_ts": r["display_end_ts"],
            "planned_hours": plan_hours,
            "actual_hours": rec_actual_h,
            "released_early_hours": rec_released_h,
            "idle_minutes": round(int(r.get("idle_seconds") or 0) / 60.0, 1),
            "purpose": r.get("purpose") or "",
            "can_view_metrics": can_view_metrics,
        })

    merged_actual = _merge_intervals(actual_intervals)
    total_actual_sec = sum(e - s for s, e in merged_actual)
    window_span_sec = max(1, win_end - win_start)
    utilization_pct = round(min(100.0, (total_actual_sec / window_span_sec) * 100.0), 1)
    fulfillment_pct = (
        round(min(100.0, (total_actual_sec / total_planned_sec_occupied) * 100.0), 1)
        if total_planned_sec_occupied > 0
        else None
    )

    by_user = []
    for ua in user_agg.values():
        if ua["booking_count"] == 0 and ua["cancelled_unused_count"] == 0:
            continue
        act_h = round(ua["actual_sec"] / 3600.0, 2)
        plan_h = round(ua["planned_sec"] / 3600.0, 2)
        share_pct = round((ua["actual_sec"] / total_actual_sec) * 100.0, 1) if total_actual_sec > 0 else 0.0
        by_user.append({
            "username": ua["username"],
            "display_name": ua["display_name"],
            "role": ua["role"],
            "actual_hours": act_h,
            "planned_hours": plan_h,
            "released_early_hours": round(ua["released_early_sec"] / 3600.0, 2),
            "share_pct": share_pct,
            "booking_count": ua["booking_count"],
            "early_ended_count": ua["early_ended_count"],
            "idle_reclaim_count": ua["idle_reclaim_count"],
            "cancelled_unused_count": ua["cancelled_unused_count"],
        })
    by_user.sort(key=lambda x: (-x["actual_hours"], -x["booking_count"], x["username"]))

    # Build calendar day buckets in configured policy timezone
    tz = get_timezone(c)
    start_dt = datetime.datetime.fromtimestamp(win_start, tz=tz)
    day_dt = start_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    end_dt = datetime.datetime.fromtimestamp(win_end - 1 if win_end > win_start else win_start, tz=tz)
    last_day_dt = end_dt.replace(hour=0, minute=0, second=0, microsecond=0)

    daily_buckets: List[Dict[str, Any]] = []
    while day_dt <= last_day_dt and len(daily_buckets) < 92:
        next_day_dt = day_dt + datetime.timedelta(days=1)
        d0 = int(day_dt.timestamp())
        d1 = int(next_day_dt.timestamp())
        d_occ = []
        d_occ_intervals = []
        for seg in occ_segments_for_days:
            if seg["start_ts"] < d1 and seg["end_ts"] > d0:
                s = max(d0, seg["start_ts"])
                e = min(d1, seg["end_ts"])
                d_occ.append({**seg, "start_ts": s, "end_ts": e})
                d_occ_intervals.append((s, e))
        d_rel = []
        for seg in rel_segments_for_days:
            if seg["start_ts"] < d1 and seg["end_ts"] > d0:
                d_rel.append({**seg, "start_ts": max(d0, seg["start_ts"]), "end_ts": min(d1, seg["end_ts"])})
        d_actual_sec = sum(e - s for s, e in _merge_intervals(d_occ_intervals))
        daily_buckets.append({
            "date": day_dt.strftime("%Y-%m-%d"),
            "label": day_dt.strftime("%m/%d"),
            "day_start_ts": d0,
            "day_end_ts": d1,
            "actual_hours": round(d_actual_sec / 3600.0, 2),
            "segments": d_occ,
            "released_segments": d_rel,
        })
        day_dt = next_day_dt

    return {
        "start_ts": win_start,
        "end_ts": win_end,
        "retention_days": retention_days,
        "summary": {
            "total_actual_hours": round(total_actual_sec / 3600.0, 2),
            "total_planned_hours": round(total_planned_sec_occupied / 3600.0, 2),
            "utilization_pct": utilization_pct,
            "fulfillment_pct": fulfillment_pct,
            "occupied_count": occupied_count,
            "early_ended_count": early_ended_count,
            "idle_reclaim_count": idle_reclaim_count,
            "released_early_hours": round(total_released_early_sec / 3600.0, 2),
            "cancelled_unused_count": cancelled_unused_count,
            "active_users_count": sum(1 for u in by_user if u["actual_hours"] > 0),
        },
        "by_user": by_user,
        "daily_buckets": daily_buckets,
        "records": records[:200],
    }
