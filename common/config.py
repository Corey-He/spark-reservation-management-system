import copy
import datetime
import os
import re
import secrets
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore

import yaml

GROUPNAME_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
DEFAULT_USER_GROUPS = ["sparkusers"]
DEFAULT_ADMIN_EXTRA_GROUPS = ["sudo"]

CONFIG_PATH = Path(os.environ.get("SPARK_BOOKING_CONFIG", "/etc/spark-booking/config.yaml"))
SESSION_KEY_PATH = Path(os.environ.get("SPARK_BOOKING_SESSION_KEY", "/etc/spark-booking/session.key"))
DB_PATH = Path(os.environ.get("SPARK_BOOKING_DB", "/var/lib/spark-booking/booking.db"))
RUN_DIR = Path(os.environ.get("SPARK_BOOKING_RUN_DIR", "/run/spark-booking"))
STATUS_JSON_PATH = RUN_DIR / "status.json"
ENFORCER_PID_PATH = RUN_DIR / "enforcer.pid"
SLURM_STATE_PATH = RUN_DIR / "slurm_active.env"

_CFG_LOCK = threading.Lock()
_CFG_CACHE: Optional[Tuple[str, Optional[int], Dict[str, Any]]] = None
_KEY_LOCK = threading.Lock()
_KEY_CACHE: Optional[Tuple[str, Optional[int], bytes]] = None
_EPHEMERAL_FALLBACK_KEY: Optional[bytes] = None


def get_config_path() -> Path:
    return Path(os.environ.get("SPARK_BOOKING_CONFIG", str(CONFIG_PATH)))


def get_session_key_path() -> Path:
    return Path(os.environ.get("SPARK_BOOKING_SESSION_KEY", str(SESSION_KEY_PATH)))


def get_db_path() -> Path:
    return Path(os.environ.get("SPARK_BOOKING_DB", str(DB_PATH)))


def get_metrics_db_path() -> Path:
    override = os.environ.get("SPARK_BOOKING_METRICS_DB")
    if override:
        return Path(override)
    db_override = os.environ.get("SPARK_BOOKING_DB")
    if db_override:
        return Path(db_override).with_name("metrics.db")
    return DB_PATH.with_name("metrics.db")


def get_manual_dir() -> Path:
    override = os.environ.get("SPARK_BOOKING_MANUAL_DIR")
    if override:
        return Path(override)
    db_override = os.environ.get("SPARK_BOOKING_DB")
    if db_override:
        return Path(db_override).parent / "manual"
    return DB_PATH.parent / "manual"


def get_provisioning_dir() -> Path:
    override = os.environ.get("SPARK_BOOKING_PROVISION_DIR")
    if override:
        return Path(override)
    db_override = os.environ.get("SPARK_BOOKING_DB")
    if db_override:
        return Path(db_override).parent / "provisioning"
    return DB_PATH.parent / "provisioning"


def get_run_dir() -> Path:
    return Path(os.environ.get("SPARK_BOOKING_RUN_DIR", str(RUN_DIR)))


def get_status_json_path() -> Path:
    override = os.environ.get("SPARK_BOOKING_STATUS_JSON")
    if override:
        return Path(override)
    return get_run_dir() / "status.json"


def get_metrics_json_path() -> Path:
    override = os.environ.get("SPARK_BOOKING_METRICS_JSON")
    if override:
        return Path(override)
    return get_run_dir() / "metrics.json"


def get_metrics_touch_path() -> Path:
    override = os.environ.get("SPARK_BOOKING_METRICS_TOUCH")
    if override:
        return Path(override)
    return get_run_dir() / "metrics.touch"


def get_enforcer_pid_path() -> Path:
    override = os.environ.get("SPARK_BOOKING_ENFORCER_PID")
    if override:
        return Path(override)
    return get_run_dir() / "enforcer.pid"


def get_slurm_state_path() -> Path:
    override = os.environ.get("SPARK_BOOKING_SLURM_STATE")
    if override:
        return Path(override)
    return get_run_dir() / "slurm_active.env"


def get_config_mtime_ns() -> Optional[int]:
    path = get_config_path()
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return None


def load_config(force_reload: bool = False) -> Dict[str, Any]:
    global _CFG_CACHE
    path = get_config_path()
    path_str = str(path)
    try:
        mtime_ns: Optional[int] = path.stat().st_mtime_ns
    except OSError:
        mtime_ns = None

    with _CFG_LOCK:
        if (
            not force_reload
            and _CFG_CACHE is not None
            and _CFG_CACHE[0] == path_str
            and _CFG_CACHE[1] == mtime_ns
        ):
            return copy.deepcopy(_CFG_CACHE[2])
        with path.open("r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        if not isinstance(data, dict):
            data = {}
        _CFG_CACHE = (path_str, mtime_ns, copy.deepcopy(data))
        return copy.deepcopy(data)


def load_session_key() -> bytes:
    global _KEY_CACHE, _EPHEMERAL_FALLBACK_KEY
    path = get_session_key_path()
    path_str = str(path)
    try:
        mtime_ns: Optional[int] = path.stat().st_mtime_ns
    except OSError:
        mtime_ns = None

    with _KEY_LOCK:
        if (
            _KEY_CACHE is not None
            and _KEY_CACHE[0] == path_str
            and _KEY_CACHE[1] == mtime_ns
        ):
            return _KEY_CACHE[2]
        key_bytes: Optional[bytes] = None
        if mtime_ns is not None:
            try:
                raw = path.read_text(encoding="utf-8").strip()
                if raw:
                    key_bytes = raw.encode("utf-8")
            except OSError:
                key_bytes = None
        if key_bytes is None:
            env_secret = os.environ.get("SPARK_BOOKING_SECRET", "").strip()
            if env_secret:
                key_bytes = env_secret.encode("utf-8")
            else:
                if _EPHEMERAL_FALLBACK_KEY is None:
                    _EPHEMERAL_FALLBACK_KEY = secrets.token_bytes(32)
                    print(
                        "[security] session.key missing/empty; using ephemeral random key",
                        file=sys.stderr,
                        flush=True,
                    )
                key_bytes = _EPHEMERAL_FALLBACK_KEY
        _KEY_CACHE = (path_str, mtime_ns, key_bytes)
        return key_bytes


def get_web_public_url(cfg: Dict[str, Any]) -> str:
    web = (cfg or {}).get("web", {}) or {}
    public_url = str(web.get("public_url") or "").strip()
    if public_url:
        return public_url
    port = int(web.get("port", 8080))
    return f"http://127.0.0.1:{port}"


def get_slurm_default_account(cfg: Dict[str, Any]) -> str:
    slurm_cfg = (cfg or {}).get("slurm", {}) or {}
    acct = str(slurm_cfg.get("default_account") or "users").strip()
    return acct or "users"


def get_contiguous_gap_seconds(cfg: Dict[str, Any]) -> int:
    pol = (cfg or {}).get("policy", {}) or {}
    try:
        mins = int(pol.get("contiguous_gap_minutes", 5))
    except (TypeError, ValueError):
        mins = 5
    return max(0, mins) * 60


def get_telemetry_config(cfg: Dict[str, Any]) -> Dict[str, int]:
    pol = (cfg or {}).get("policy", {}) or {}
    try:
        active_interval = int(pol.get("telemetry_active_interval_seconds", 3))
    except (TypeError, ValueError):
        active_interval = 3
    active_interval = max(2, min(30, active_interval))
    try:
        history_interval = int(pol.get("telemetry_history_interval_seconds", 10))
    except (TypeError, ValueError):
        history_interval = 10
    history_interval = max(5, min(300, history_interval))
    try:
        idle_interval = int(pol.get("telemetry_idle_interval_seconds", 10))
    except (TypeError, ValueError):
        idle_interval = 10
    idle_interval = max(active_interval, min(60, idle_interval))
    try:
        history_retention_days = int(pol.get("telemetry_history_retention_days", 7))
    except (TypeError, ValueError):
        history_retention_days = 7
    history_retention_days = max(1, min(30, history_retention_days))
    try:
        active_window = int(pol.get("telemetry_active_window_seconds", 60))
    except (TypeError, ValueError):
        active_window = 60
    active_window = max(15, min(600, active_window))
    return {
        "active_interval": active_interval,
        "idle_interval": idle_interval,
        "active_window": active_window,
        "history_interval": history_interval,
        "history_retention_days": history_retention_days,
    }


def get_admin_jupyter_idle_seconds(cfg: Dict[str, Any]) -> int:
    pol = (cfg or {}).get("policy", {}) or {}
    try:
        mins = int(pol.get("admin_jupyter_idle_minutes", 360))
    except (TypeError, ValueError):
        mins = 360
    return max(0, mins) * 60


def get_user_jupyter_idle_seconds(cfg: Dict[str, Any]) -> int:
    pol = (cfg or {}).get("policy", {}) or {}
    try:
        mins = int(pol.get("user_jupyter_idle_minutes", 60))
    except (TypeError, ValueError):
        mins = 60
    return max(0, mins) * 60


def get_timezone_name(cfg: Optional[Dict[str, Any]] = None) -> str:
    data = cfg if cfg is not None else {}
    pol = data.get("policy", {}) or {}
    tz_name = str(pol.get("timezone") or "Asia/Shanghai").strip()
    return tz_name or "Asia/Shanghai"


def get_timezone(cfg: Optional[Dict[str, Any]] = None) -> datetime.tzinfo:
    tz_name = get_timezone_name(cfg)
    if ZoneInfo is not None:
        try:
            return ZoneInfo(tz_name)
        except Exception:
            pass
    if tz_name == "Asia/Shanghai":
        return datetime.timezone(datetime.timedelta(hours=8), name="CST")
    if tz_name.upper() == "UTC":
        return datetime.timezone.utc
    local_tz = datetime.datetime.now().astimezone().tzinfo
    return local_tz or datetime.timezone.utc


def format_ts(ts: int, fmt: str = "%Y-%m-%d %H:%M", cfg: Optional[Dict[str, Any]] = None) -> str:
    tz = get_timezone(cfg)
    return datetime.datetime.fromtimestamp(int(ts), tz=tz).strftime(fmt)


def _clean_group_list(raw: Any, defaults: List[str]) -> List[str]:
    if raw is None:
        return list(defaults)
    items = raw if isinstance(raw, (list, tuple, set)) else [raw]
    out: List[str] = []
    seen = set()
    for it in items:
        name = str(it or "").strip()
        if not name or not GROUPNAME_RE.match(name) or name in seen:
            continue
        seen.add(name)
        out.append(name)
    return out


def get_group_policy(cfg: Dict[str, Any]) -> Dict[str, List[str]]:
    pol = (cfg or {}).get("policy", {}) or {}
    user_groups = _clean_group_list(pol.get("user_default_groups"), DEFAULT_USER_GROUPS)
    admin_extras = _clean_group_list(pol.get("admin_extra_groups"), DEFAULT_ADMIN_EXTRA_GROUPS)
    return {
        "user_default_groups": user_groups,
        "admin_extra_groups": admin_extras,
    }
