import base64
from collections import deque
import hashlib
import hmac
import json
import queue
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Deque, Dict, List, Optional, Tuple

from common.db import db_session

_USER_THROTTLED_EVENTS = {
    "booking_created",
    "booking_cancelled",
    "over48h_pending",
}


class _WebhookRateLimiter:
    """Thread-safe sliding-window guard preventing DingTalk webhook rate-limit bans."""

    def __init__(self, window_sec: int = 60, max_global: int = 15, max_per_user: int = 4) -> None:
        self.window_sec = window_sec
        self.max_global = max_global
        self.max_per_user = max_per_user
        self._lock = threading.Lock()
        self._global_hits: Deque[float] = deque()
        self._user_hits: Dict[str, Deque[float]] = {}

    def _prune(self, dq: Deque[float], now: float) -> None:
        cutoff = now - self.window_sec
        while dq and dq[0] <= cutoff:
            dq.popleft()

    def allow_and_record(self, event_type: str, target_user: str) -> bool:
        now = time.monotonic()
        with self._lock:
            self._prune(self._global_hits, now)
            if len(self._global_hits) >= self.max_global:
                return False
            if event_type in _USER_THROTTLED_EVENTS and target_user:
                udq = self._user_hits.setdefault(target_user, deque())
                self._prune(udq, now)
                if len(udq) >= self.max_per_user:
                    return False
                udq.append(now)
            self._global_hits.append(now)
            return True


_WEBHOOK_LIMITER = _WebhookRateLimiter()

_ASYNC_LOCK = threading.Lock()
_ASYNC_QUEUE: "queue.Queue[Tuple[Dict[str, Any], str, str, str, str, Optional[List[str]]]]" = queue.Queue(maxsize=256)
_ASYNC_STARTED = False


def _async_worker() -> None:
    while True:
        cfg, event_type, title, content, target_user, at_users = _ASYNC_QUEUE.get()
        try:
            NotificationService(cfg).notify(
                event_type=event_type,
                title=title,
                content=content,
                target_user=target_user,
                at_users=at_users,
            )
        except Exception as e:
            print(f"[notify] async error ({event_type}): {e}", flush=True)
        finally:
            _ASYNC_QUEUE.task_done()


def _ensure_async_worker() -> None:
    global _ASYNC_STARTED
    with _ASYNC_LOCK:
        if _ASYNC_STARTED:
            return
        t = threading.Thread(target=_async_worker, name="spark-notify-async", daemon=True)
        t.start()
        _ASYNC_STARTED = True


def notify_async(
    cfg: Dict[str, Any],
    event_type: str,
    title: str,
    content: str,
    target_user: str = "",
    at_users: Optional[List[str]] = None,
) -> None:
    """Dispatch DingTalk notifications asynchronously when active, else log synchronously."""
    svc = NotificationService(cfg)
    if not svc.status()["active"]:
        svc.notify(
            event_type=event_type,
            title=title,
            content=content,
            target_user=target_user,
            at_users=at_users,
        )
        return
    _ensure_async_worker()
    try:
        _ASYNC_QUEUE.put_nowait((cfg, event_type, title, content, target_user, list(at_users) if at_users else None))
    except queue.Full:
        print(f"[notify] async queue full; dropping {event_type} for {target_user}", flush=True)


class NotificationService:
    """Unified notification dispatcher with reserved DingTalk webhook (HMAC-SHA256)."""

    def __init__(self, cfg: Dict[str, Any]):
        self.cfg = cfg or {}

    def _dingtalk_cfg(self) -> Dict[str, Any]:
        notif = self.cfg.get("notifications", {}) or {}
        dt = notif.get("dingtalk", {}) or {}
        return {
            "global_enabled": bool(notif.get("enabled", False)),
            "enabled": bool(dt.get("enabled", False)),
            "webhook_url": str(dt.get("webhook_url", "") or "").strip(),
            "secret": str(dt.get("secret", "") or "").strip(),
            "at_mobiles": dict(dt.get("at_mobiles", {}) or {}),
        }

    def status(self) -> Dict[str, Any]:
        dt = self._dingtalk_cfg()
        return {
            "global_enabled": dt["global_enabled"],
            "dingtalk_enabled": dt["enabled"],
            "webhook_configured": bool(dt["webhook_url"]),
            "secret_configured": bool(dt["secret"]),
            "at_mobiles_count": len(dt["at_mobiles"]),
            "active": dt["global_enabled"] and dt["enabled"] and bool(dt["webhook_url"]),
        }

    def _build_signed_url(self, webhook_url: str, secret: str) -> str:
        if not secret:
            return webhook_url
        timestamp = str(round(time.time() * 1000))
        string_to_sign = f"{timestamp}\n{secret}".encode("utf-8")
        hmac_code = hmac.new(secret.encode("utf-8"), string_to_sign, digestmod=hashlib.sha256).digest()
        sign = urllib.parse.quote_plus(base64.b64encode(hmac_code))
        sep = "&" if "?" in webhook_url else "?"
        return f"{webhook_url}{sep}timestamp={timestamp}&sign={sign}"

    def _send_dingtalk(
        self,
        title: str,
        content: str,
        at_mobiles: Optional[List[str]] = None,
        event_type: str = "",
        target_user: str = "",
    ) -> Tuple[bool, str]:
        dt = self._dingtalk_cfg()
        if not (dt["global_enabled"] and dt["enabled"] and dt["webhook_url"]):
            return False, "reserved_disabled"
        parsed_url = urllib.parse.urlsplit(dt["webhook_url"])
        if parsed_url.scheme.lower() not in ("http", "https") or not parsed_url.netloc:
            return False, "invalid_webhook_scheme"
        if not _WEBHOOK_LIMITER.allow_and_record(event_type, target_user):
            return False, "rate_limited_local"
        url = self._build_signed_url(dt["webhook_url"], dt["secret"])
        md_text = f"### {title}\n\n{content}"
        if at_mobiles:
            md_text += "\n\n" + " ".join(f"@{m}" for m in at_mobiles)
        payload: Dict[str, Any] = {
            "msgtype": "markdown",
            "markdown": {
                "title": title,
                "text": md_text,
            },
        }
        if at_mobiles:
            payload["at"] = {
                "atMobiles": at_mobiles,
                "isAtAll": False,
            }
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                body = resp.read().decode("utf-8", errors="replace")
                parsed: Dict[str, Any] = {}
                try:
                    raw = json.loads(body)
                    if isinstance(raw, dict):
                        parsed = raw
                except Exception:
                    return False, body[:500]
                ok = resp.status == 200 and parsed.get("errcode") == 0
                return ok, body[:500]
        except urllib.error.HTTPError as e:
            try:
                err_body = e.read().decode("utf-8", errors="replace")[:500]
            except Exception:
                err_body = ""
            finally:
                try:
                    e.close()
                except Exception:
                    pass
            return False, f"http {e.code}: {err_body}" if err_body else f"http {e.code}: {e.reason}"
        except Exception as e:
            return False, f"error: {e}"

    def notify(
        self,
        event_type: str,
        title: str,
        content: str,
        target_user: str = "",
        at_users: Optional[List[str]] = None,
    ) -> Tuple[bool, str]:
        dt = self._dingtalk_cfg()
        mobiles: List[str] = []
        if at_users:
            with db_session() as conn:
                for u in at_users:
                    if u in dt["at_mobiles"] and dt["at_mobiles"][u]:
                        mobiles.append(str(dt["at_mobiles"][u]))
                    else:
                        row = conn.execute(
                            "SELECT dingtalk_mobile FROM users_meta WHERE username=?", (u,)
                        ).fetchone()
                        if row and row["dingtalk_mobile"]:
                            mobiles.append(str(row["dingtalk_mobile"]))
        mobiles = list(dict.fromkeys(mobiles))

        sent, resp = self._send_dingtalk(
            title,
            content,
            mobiles or None,
            event_type=event_type,
            target_user=target_user,
        )
        with db_session(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO notification_logs
                (ts, event_type, target_user, title, content, channel, sent, response)
                VALUES (?, ?, ?, ?, ?, 'dingtalk', ?, ?)
                """,
                (int(time.time()), event_type, target_user, title, content, 1 if sent else 0, resp),
            )
        return sent, resp

    def send_test(self, actor: str) -> Tuple[bool, str]:
        now_str = time.strftime("%Y-%m-%d %H:%M:%S")
        return self.notify(
            event_type="dingtalk_test",
            title="spark-booking 钉钉接口测试",
            content=f"触发人：`{actor}`\n\n时间：`{now_str}`\n\n这是一条预约系统预留钉钉接口的测试消息。",
            target_user=actor,
            at_users=[actor],
        )
