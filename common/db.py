import os
import common._posix_compat  # noqa: F401
import pwd
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from common.config import get_db_path

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS users_meta (
    username TEXT PRIMARY KEY,
    uid INTEGER NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('admin', 'user')) DEFAULT 'user',
    display_name TEXT NOT NULL DEFAULT '',
    disk_quota_gb INTEGER NOT NULL DEFAULT 300,
    disabled INTEGER NOT NULL DEFAULT 0,
    dingtalk_mobile TEXT NOT NULL DEFAULT '',
    token_version INTEGER NOT NULL DEFAULT 1,
    created_by TEXT NOT NULL DEFAULT 'system',
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS reservations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL,
    start_ts INTEGER NOT NULL,
    end_ts INTEGER NOT NULL,
    purpose TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL CHECK(status IN (
        'pending_approval', 'approved', 'active',
        'completed', 'cancelled', 'cancelled_idle', 'rejected'
    )),
    requires_over48h INTEGER NOT NULL DEFAULT 0,
    approved_by TEXT,
    reject_reason TEXT NOT NULL DEFAULT '',
    idle_seconds INTEGER NOT NULL DEFAULT 0,
    warned_5h INTEGER NOT NULL DEFAULT 0,
    warned_pre_start INTEGER NOT NULL DEFAULT 0,
    warned_pre_end INTEGER NOT NULL DEFAULT 0,
    actual_start_ts INTEGER,
    actual_end_ts INTEGER,
    end_reason TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_res_status_time ON reservations(status, start_ts, end_ts);
CREATE INDEX IF NOT EXISTS idx_res_status_end ON reservations(status, end_ts);
CREATE INDEX IF NOT EXISTS idx_res_user ON reservations(username);

CREATE TABLE IF NOT EXISTS unbooked_sessions (
    username TEXT PRIMARY KEY,
    first_seen_ts INTEGER NOT NULL,
    warned_5h30m INTEGER NOT NULL DEFAULT 0,
    last_seen_ts INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    target TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_audit_actor_id ON audit_logs(actor, id DESC);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_logs(ts);

CREATE TABLE IF NOT EXISTS notification_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    target_user TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    channel TEXT NOT NULL DEFAULT 'dingtalk',
    sent INTEGER NOT NULL DEFAULT 0,
    response TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_notif_ts ON notification_logs(ts);
"""

NON_LOGIN_SHELL_NAMES = {"nologin", "false", "sync", "halt", "shutdown"}
EXCLUDED_SYSTEM_USERS = {"nobody", "slurm", "munge"}


def get_conn() -> sqlite3.Connection:
    db_path = get_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    existed = db_path.exists()
    conn = sqlite3.connect(str(db_path), timeout=15.0, isolation_level=None)
    if not existed and os.name == "posix":
        try:
            os.chmod(db_path, 0o600)
        except OSError:
            pass
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=10000;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


@contextmanager
def db_session(immediate: bool = False) -> Iterable[sqlite3.Connection]:
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
        yield conn
        if conn.in_transaction:
            conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def _is_human_user(entry: pwd.struct_passwd) -> bool:
    shell_name = Path(entry.pw_shell or "").name
    return (
        1000 <= entry.pw_uid < 60000
        and entry.pw_name not in EXCLUDED_SYSTEM_USERS
        and shell_name not in NON_LOGIN_SHELL_NAMES
    )


def upsert_user_meta(
    conn: sqlite3.Connection,
    username: str,
    uid: int,
    role: str = "user",
    display_name: Optional[str] = None,
    disk_quota_gb: int = 300,
    dingtalk_mobile: str = "",
    created_by: str = "system",
    now: Optional[int] = None,
) -> None:
    ts = int(time.time()) if now is None else int(now)
    disp = " ".join(str(display_name if display_name is not None else username).split())[:64] or username
    conn.execute(
        """
        INSERT INTO users_meta
        (username, uid, role, display_name, disk_quota_gb, disabled, dingtalk_mobile, created_by, created_at)
        VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?)
        ON CONFLICT(username) DO UPDATE SET
            uid = excluded.uid,
            role = excluded.role,
            display_name = excluded.display_name,
            disk_quota_gb = excluded.disk_quota_gb,
            disabled = 0,
            dingtalk_mobile = excluded.dingtalk_mobile,
            created_by = excluded.created_by
        """,
        (username, int(uid), role, disp, int(disk_quota_gb), dingtalk_mobile.strip()[:32], created_by, ts),
    )


def init_db(cfg: Dict[str, Any]) -> None:
    initial_admins = set(cfg.get("policy", {}).get("initial_admins", ["admin"]))
    default_quota = int(cfg.get("quotas", {}).get("default_disk_quota_gb", 300))
    now = int(time.time())
    conn = get_conn()
    try:
        conn.executescript(SCHEMA_SQL)
    finally:
        conn.close()

    with db_session(immediate=True) as conn:
        # Idempotent migration for existing databases missing token_version
        cols = {
            r["name"]
            for r in conn.execute("PRAGMA table_info(users_meta)").fetchall()
        }
        if "token_version" not in cols:
            conn.execute(
                "ALTER TABLE users_meta ADD COLUMN token_version INTEGER NOT NULL DEFAULT 1"
            )
        # Idempotent migration for actual usage columns on reservations
        res_cols = {
            r["name"]
            for r in conn.execute("PRAGMA table_info(reservations)").fetchall()
        }
        if "actual_start_ts" not in res_cols:
            conn.execute("ALTER TABLE reservations ADD COLUMN actual_start_ts INTEGER")
        if "actual_end_ts" not in res_cols:
            conn.execute("ALTER TABLE reservations ADD COLUMN actual_end_ts INTEGER")
        if "end_reason" not in res_cols:
            conn.execute("ALTER TABLE reservations ADD COLUMN end_reason TEXT NOT NULL DEFAULT ''")
        # One-time idempotent backfill for pre-existing reservations missing actual bounds
        conn.execute(
            "UPDATE reservations SET actual_start_ts = start_ts WHERE status='active' AND actual_start_ts IS NULL"
        )
        conn.execute(
            """
            UPDATE reservations
            SET actual_start_ts = start_ts,
                actual_end_ts = end_ts,
                end_reason = CASE WHEN end_reason='' THEN 'completed' ELSE end_reason END
            WHERE status='completed' AND actual_start_ts IS NULL
            """
        )
        conn.execute(
            """
            UPDATE reservations
            SET actual_start_ts = start_ts,
                actual_end_ts = MIN(end_ts, MAX(start_ts, updated_at)),
                end_reason = CASE WHEN end_reason='' THEN 'gpu_idle_reclaim' ELSE end_reason END
            WHERE status='cancelled_idle' AND actual_start_ts IS NULL
            """
        )
        legacy_cancelled = conn.execute(
            "SELECT id, username, start_ts, end_ts, updated_at, end_reason FROM reservations WHERE status='cancelled' AND actual_start_ts IS NULL"
        ).fetchall()
        for r in legacy_cancelled:
            rid = int(r["id"])
            res_tag = f"res#{rid}"
            cancel_log = conn.execute(
                """
                SELECT actor, detail FROM audit_logs
                WHERE action='reservation_cancel' AND target=?
                ORDER BY id DESC LIMIT 1
                """,
                (res_tag,),
            ).fetchone()
            disabled_log = conn.execute(
                """
                SELECT actor, detail FROM audit_logs
                WHERE action='cancelled_user_disabled' AND detail LIKE ?
                ORDER BY id DESC LIMIT 1
                """,
                (f"%{res_tag}%",),
            ).fetchone()
            was_active_legacy = False
            reason = ""
            if disabled_log is not None:
                was_active_legacy = True
                reason = "user_disabled"
            elif cancel_log is not None and "was_active=True" in str(cancel_log["detail"] or ""):
                was_active_legacy = True
                reason = "user_early_end" if cancel_log["actor"] == r["username"] else "admin_force_cancel"
            if was_active_legacy:
                act_s = int(r["start_ts"])
                act_e = min(int(r["end_ts"]), max(act_s, int(r["updated_at"])))
                conn.execute(
                    """
                    UPDATE reservations
                    SET actual_start_ts=?,
                        actual_end_ts=?,
                        end_reason=CASE WHEN end_reason='' THEN ? ELSE end_reason END
                    WHERE id=?
                    """,
                    (act_s, act_e, reason, rid),
                )
        # Sync human Linux accounts into users_meta without clobbering existing roles
        existing_rows = {
            r["username"]: dict(r)
            for r in conn.execute("SELECT * FROM users_meta").fetchall()
        }
        human_users = [entry for entry in pwd.getpwall() if _is_human_user(entry)]
        for entry in human_users:
            if entry.pw_name not in existing_rows:
                role = "admin" if entry.pw_name in initial_admins else "user"
                conn.execute(
                    """
                    INSERT INTO users_meta
                    (username, uid, role, display_name, disk_quota_gb, disabled, dingtalk_mobile, created_by, created_at)
                    VALUES (?, ?, ?, ?, ?, 0, '', 'system', ?)
                    ON CONFLICT(username) DO NOTHING
                    """,
                    (entry.pw_name, entry.pw_uid, role, entry.pw_name, default_quota, now),
                )
            elif existing_rows[entry.pw_name]["uid"] != entry.pw_uid:
                conn.execute(
                    "UPDATE users_meta SET uid=? WHERE username=?",
                    (entry.pw_uid, entry.pw_name),
                )
        # Guarantee at least one admin exists
        admin_cnt = conn.execute(
            "SELECT COUNT(*) AS c FROM users_meta WHERE role='admin' AND disabled=0"
        ).fetchone()["c"]
        if admin_cnt == 0:
            for uname in sorted(initial_admins):
                row = conn.execute(
                    "SELECT username FROM users_meta WHERE username=?", (uname,)
                ).fetchone()
                if row:
                    conn.execute(
                        "UPDATE users_meta SET role='admin', disabled=0 WHERE username=?",
                        (uname,),
                    )


def log_audit(conn: sqlite3.Connection, actor: str, action: str, target: str = "", detail: str = "") -> None:
    conn.execute(
        "INSERT INTO audit_logs (ts, actor, action, target, detail) VALUES (?, ?, ?, ?, ?)",
        (int(time.time()), actor, action, target, detail),
    )


def calc_user_booked_seconds(conn: sqlite3.Connection, username: str, now: Optional[int] = None) -> int:
    if now is None:
        now = int(time.time())
    rows = conn.execute(
        """
        SELECT start_ts, end_ts, status FROM reservations
        WHERE username=?
          AND status IN ('active', 'approved', 'pending_approval')
          AND end_ts > ?
        """,
        (username, now),
    ).fetchall()
    total = 0
    for r in rows:
        effective_start = max(int(r["start_ts"]), now)
        total += max(0, int(r["end_ts"]) - effective_start)
    return total


def complete_expired_active(conn: sqlite3.Connection, now: Optional[int] = None) -> List[Dict[str, Any]]:
    ts = int(time.time()) if now is None else int(now)
    rows = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM reservations WHERE status='active' AND end_ts <= ?",
            (ts,),
        ).fetchall()
    ]
    for r in rows:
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
            (ts, r["id"]),
        )
        log_audit(conn, "system", "booking_expired", r["username"], f"res#{r['id']}")
    return rows


def cancel_user_reservations(
    conn: sqlite3.Connection,
    username: str,
    actor: str,
    reason: str,
    now: Optional[int] = None,
) -> bool:
    """Cancel active/approved reservations and reject pending requests for a user."""
    ts = int(time.time()) if now is None else int(now)
    rows = conn.execute(
        """
        SELECT id, status, start_ts, end_ts, actual_start_ts FROM reservations
        WHERE username=? AND status IN ('active', 'approved', 'pending_approval')
        """,
        (username,),
    ).fetchall()
    was_active = False
    for r in rows:
        if r["status"] == "pending_approval":
            conn.execute(
                "UPDATE reservations SET status='rejected', approved_by=?, reject_reason=?, updated_at=? WHERE id=?",
                (actor, reason[:200], ts, r["id"]),
            )
            log_audit(conn, actor, "reservation_reject", f"res#{r['id']}", f"owner={username} reason={reason}")
        else:
            if r["status"] == "active":
                was_active = True
                act_s = int(r["actual_start_ts"] if r["actual_start_ts"] is not None else r["start_ts"])
                act_e = min(int(r["end_ts"]), max(act_s, ts))
                end_reason = "user_deleted" if actor == "system" else "user_disabled"
                conn.execute(
                    """
                    UPDATE reservations
                    SET status='cancelled', actual_start_ts=?, actual_end_ts=?, end_reason=?, updated_at=?
                    WHERE id=?
                    """,
                    (act_s, act_e, end_reason, ts, r["id"]),
                )
            else:
                conn.execute(
                    "UPDATE reservations SET status='cancelled', end_reason='cancelled_before_start', updated_at=? WHERE id=?",
                    (ts, r["id"]),
                )
            log_audit(
                conn,
                actor,
                "reservation_cancel",
                f"res#{r['id']}",
                f"owner={username} was_active={r['status'] == 'active'} reason={reason}",
            )
    return was_active


def enrich_reservation_display_bounds(row: Dict[str, Any]) -> Dict[str, Any]:
    """Attach display_start_ts, display_end_ts, planned_duration_sec, actual_duration_sec, and is_early_ended."""
    out = dict(row)
    start_ts = int(out["start_ts"])
    end_ts = int(out["end_ts"])
    planned_dur = max(0, end_ts - start_ts)
    status = out.get("status") or ""
    act_s_raw = out.get("actual_start_ts")
    act_e_raw = out.get("actual_end_ts")
    act_s = int(act_s_raw) if act_s_raw is not None else None
    act_e = int(act_e_raw) if act_e_raw is not None else None

    if status in ("completed", "cancelled_idle", "cancelled") and act_s is not None and act_e is not None and act_e > act_s:
        disp_s, disp_e = act_s, act_e
        actual_dur: Optional[int] = act_e - act_s
        is_early_ended = act_e < (end_ts - 60)
    elif status == "active":
        disp_s = act_s if act_s is not None else start_ts
        disp_e = end_ts
        actual_dur = None
        is_early_ended = False
    else:
        disp_s, disp_e = start_ts, end_ts
        actual_dur = None
        is_early_ended = False

    out["display_start_ts"] = disp_s
    out["display_end_ts"] = disp_e
    out["planned_duration_sec"] = planned_dur
    out["actual_duration_sec"] = actual_dur
    out["is_early_ended"] = is_early_ended
    return out


def find_slot_conflict(
    conn: sqlite3.Connection,
    start_ts: int,
    end_ts: int,
    exclude_id: Optional[int] = None,
    now: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    sql = """
        SELECT r.id, r.username, COALESCE(u.display_name, '') AS display_name, r.start_ts, r.end_ts, r.status
        FROM reservations r
        LEFT JOIN users_meta u ON u.username = r.username
        WHERE r.status IN ('approved', 'active')
          AND r.start_ts < ?
          AND r.end_ts > ?
    """
    params: List[Any] = [end_ts, start_ts]
    if now is not None:
        sql += " AND r.end_ts > ?"
        params.append(now)
    if exclude_id is not None:
        sql += " AND r.id != ?"
        params.append(exclude_id)
    sql += " ORDER BY r.start_ts ASC LIMIT 1"
    row = conn.execute(sql, params).fetchone()
    return dict(row) if row else None


def find_user_pending_overlap(
    conn: sqlite3.Connection,
    username: str,
    start_ts: int,
    end_ts: int,
    now: int,
) -> Optional[Dict[str, Any]]:
    row = conn.execute(
        """
        SELECT id, username, start_ts, end_ts, status FROM reservations
        WHERE username=?
          AND status='pending_approval'
          AND end_ts > ?
          AND start_ts < ?
          AND end_ts > ?
        ORDER BY start_ts ASC LIMIT 1
        """,
        (username, now, end_ts, start_ts),
    ).fetchone()
    return dict(row) if row else None


def list_admins(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM users_meta WHERE role='admin' AND disabled=0 ORDER BY username"
    ).fetchall()
    return [dict(r) for r in rows]


def get_user_meta(conn: sqlite3.Connection, username: str) -> Optional[Dict[str, Any]]:
    row = conn.execute("SELECT * FROM users_meta WHERE username=?", (username,)).fetchone()
    return dict(row) if row else None


def get_active_reservation(conn: sqlite3.Connection, now: Optional[int] = None) -> Optional[Dict[str, Any]]:
    if now is not None:
        row = conn.execute(
            """
            SELECT r.*, COALESCE(u.display_name, '') AS display_name
            FROM reservations r
            LEFT JOIN users_meta u ON u.username = r.username
            WHERE r.status='active' AND r.end_ts > ?
            ORDER BY r.start_ts ASC LIMIT 1
            """,
            (now,),
        ).fetchone()
    else:
        row = conn.execute(
            """
            SELECT r.*, COALESCE(u.display_name, '') AS display_name
            FROM reservations r
            LEFT JOIN users_meta u ON u.username = r.username
            WHERE r.status='active'
            ORDER BY r.start_ts ASC LIMIT 1
            """
        ).fetchone()
    return dict(row) if row else None


def get_contiguous_chain_end_ts(
    conn: sqlite3.Connection,
    username: str,
    start_after_ts: int,
    max_gap_sec: int = 300,
    exclude_id: Optional[int] = None,
) -> Tuple[int, Optional[Dict[str, Any]]]:
    """Walk forward across approved/active reservations to find contiguous chain end for username."""
    meta = get_user_meta(conn, username)
    if not meta or int(meta.get("disabled") or 0) != 0:
        return int(start_after_ts), None

    gap_limit = max(0, int(max_gap_sec))
    sql = """
        SELECT r.*, COALESCE(u.display_name, '') AS display_name
        FROM reservations r
        LEFT JOIN users_meta u ON u.username = r.username
        WHERE r.status IN ('approved', 'active') AND r.end_ts > ?
    """
    params: List[Any] = [int(start_after_ts)]
    if exclude_id is not None:
        sql += " AND r.id != ?"
        params.append(int(exclude_id))
    sql += " ORDER BY r.start_ts ASC, r.id ASC"

    rows = conn.execute(sql, params).fetchall()
    cur_end = int(start_after_ts)
    first_next: Optional[Dict[str, Any]] = None
    for r in rows:
        if r["username"] != username:
            break
        if int(r["start_ts"]) - cur_end > gap_limit:
            break
        if first_next is None:
            first_next = dict(r)
        cur_end = max(cur_end, int(r["end_ts"]))
    return cur_end, first_next


def find_recent_completed_for_continuation(
    conn: sqlite3.Connection,
    username: str,
    start_ts: int,
    max_gap_sec: int = 300,
) -> Optional[Dict[str, Any]]:
    """Return the latest completed reservation for username within max_gap_sec before start_ts, if unbroken."""
    gap_limit = max(0, int(max_gap_sec))
    prev = conn.execute(
        """
        SELECT * FROM reservations
        WHERE status='completed' AND end_ts <= ? AND end_ts >= ?
        ORDER BY end_ts DESC, id DESC LIMIT 1
        """,
        (int(start_ts), int(start_ts) - gap_limit),
    ).fetchone()
    if not prev or prev["username"] != username:
        return None
    intervening = conn.execute(
        """
        SELECT id FROM reservations
        WHERE username=? AND status IN ('cancelled', 'cancelled_idle')
          AND start_ts >= ? AND start_ts < ?
        LIMIT 1
        """,
        (username, int(prev["end_ts"]), int(start_ts)),
    ).fetchone()
    if intervening:
        return None
    return dict(prev)


def find_recent_ended_for_idle_carry(
    conn: sqlite3.Connection,
    username: str,
    start_ts: int,
    max_gap_sec: int = 300,
    exclude_id: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """Return the latest actually-active reservation ending within max_gap_sec before start_ts to carry idle counters."""
    gap_limit = max(0, int(max_gap_sec))
    sql = """
        SELECT * FROM reservations
        WHERE username=?
          AND status IN ('completed', 'cancelled')
          AND (status='completed' OR actual_start_ts IS NOT NULL)
          AND COALESCE(actual_end_ts, end_ts) <= ?
          AND COALESCE(actual_end_ts, end_ts) >= ?
    """
    params: List[Any] = [username, int(start_ts), int(start_ts) - gap_limit]
    if exclude_id is not None:
        sql += " AND id != ?"
        params.append(int(exclude_id))
    sql += " ORDER BY COALESCE(actual_end_ts, end_ts) DESC, id DESC LIMIT 1"
    row = conn.execute(sql, params).fetchone()
    return dict(row) if row else None


def update_bridged_idle_seconds(
    conn: sqlite3.Connection,
    prev_id: int,
    idle_seconds: int,
    warned_5h: int,
) -> None:
    conn.execute(
        "UPDATE reservations SET idle_seconds=?, warned_5h=? WHERE id=?",
        (int(max(0, idle_seconds)), int(1 if warned_5h else 0), int(prev_id)),
    )


def get_bridged_continuation(
    conn: sqlite3.Connection,
    now: int,
    max_gap_sec: int = 300,
) -> Optional[Dict[str, Any]]:
    """If now sits inside a <=max_gap_sec gap between the same user's completed and next approved booking, bridge it."""
    gap_limit = max(0, int(max_gap_sec))
    if gap_limit <= 0:
        return None
    ts = int(now)
    prev = conn.execute(
        """
        SELECT r.*,
               u.username AS meta_username,
               COALESCE(u.display_name, '') AS display_name,
               COALESCE(u.disabled, 1) AS user_disabled
        FROM reservations r
        LEFT JOIN users_meta u ON u.username = r.username
        WHERE r.status='completed' AND r.end_ts <= ? AND r.end_ts >= ?
        ORDER BY r.end_ts DESC, r.id DESC LIMIT 1
        """,
        (ts, ts - gap_limit),
    ).fetchone()
    if not prev or prev["meta_username"] is None or int(prev["user_disabled"]) != 0:
        return None

    chain_end_ts, next_res = get_contiguous_chain_end_ts(
        conn,
        prev["username"],
        int(prev["end_ts"]),
        max_gap_sec=gap_limit,
        exclude_id=int(prev["id"]),
    )
    if (
        next_res is None
        or next_res["status"] != "approved"
        or int(next_res["start_ts"]) <= ts
        or int(next_res["end_ts"]) <= ts
        or int(next_res["start_ts"]) - int(prev["end_ts"]) > gap_limit
    ):
        return None

    intervening = conn.execute(
        """
        SELECT id FROM reservations
        WHERE username=? AND status IN ('cancelled', 'cancelled_idle')
          AND start_ts >= ? AND start_ts < ?
        LIMIT 1
        """,
        (prev["username"], int(prev["end_ts"]), int(next_res["start_ts"])),
    ).fetchone()
    if intervening:
        return None

    return {
        "id": int(next_res["id"]),
        "prev_id": int(prev["id"]),
        "next_id": int(next_res["id"]),
        "username": prev["username"],
        "display_name": prev["display_name"] or prev["username"],
        "start_ts": int(prev["start_ts"]),
        "end_ts": int(chain_end_ts),
        "bridge_from_ts": int(prev["end_ts"]),
        "bridge_until_ts": int(next_res["start_ts"]),
        "next_start_ts": int(next_res["start_ts"]),
        "next_end_ts": int(next_res["end_ts"]),
        "chain_end_ts": int(chain_end_ts),
        "purpose": next_res.get("purpose") or prev.get("purpose") or "",
        "idle_seconds": int(prev["idle_seconds"] or 0),
        "warned_5h": int(prev["warned_5h"] or 0),
        "status": "bridged",
        "is_bridged": True,
        "continued_to_id": int(next_res["id"]),
    }


def get_effective_active_reservation(
    conn: sqlite3.Connection,
    now: Optional[int] = None,
    max_gap_sec: int = 300,
) -> Optional[Dict[str, Any]]:
    """Return active reservation enriched with chain_end_ts, or bridged continuation if inside a short gap."""
    ts = int(time.time()) if now is None else int(now)
    active = get_active_reservation(conn, now=ts)
    if active is not None:
        chain_end_ts, next_chained = get_contiguous_chain_end_ts(
            conn,
            active["username"],
            int(active["end_ts"]),
            max_gap_sec=max_gap_sec,
            exclude_id=int(active["id"]),
        )
        active["chain_end_ts"] = int(chain_end_ts)
        active["is_bridged"] = False
        active["continued_to_id"] = int(next_chained["id"]) if next_chained else None
        return active
    return get_bridged_continuation(conn, now=ts, max_gap_sec=max_gap_sec)


def bump_user_token_version(conn: sqlite3.Connection, username: str) -> None:
    conn.execute(
        "UPDATE users_meta SET token_version = COALESCE(token_version, 1) + 1 WHERE username=?",
        (username,),
    )


def run_db_maintenance(
    conn: sqlite3.Connection,
    now: int,
    notification_retention_days: int = 180,
    audit_retention_days: int = 0,
) -> Dict[str, int]:
    """Prune aged notification logs (and audit logs only when explicitly enabled)."""
    deleted_notifications = 0
    deleted_audits = 0
    if notification_retention_days > 0:
        cutoff = int(now) - int(notification_retention_days) * 86400
        cur = conn.execute("DELETE FROM notification_logs WHERE ts < ?", (cutoff,))
        deleted_notifications = max(0, int(cur.rowcount or 0))
    if audit_retention_days > 0:
        cutoff = int(now) - int(audit_retention_days) * 86400
        cur = conn.execute("DELETE FROM audit_logs WHERE ts < ?", (cutoff,))
        deleted_audits = max(0, int(cur.rowcount or 0))
    return {
        "deleted_notifications": deleted_notifications,
        "deleted_audits": deleted_audits,
    }


def checkpoint_wal() -> None:
    """Run a passive WAL checkpoint so long-running deployments keep WAL bounded."""
    conn = get_conn()
    try:
        conn.execute("PRAGMA wal_checkpoint(PASSIVE);")
    finally:
        conn.close()


def sync_existing_human_users_detailed(
    conn: sqlite3.Connection,
    default_quota_gb: int = 300,
) -> Tuple[int, int, List[int]]:
    """Sync users_meta with /etc/passwd safely.

    - Users whose login shell changed to nologin/false are marked disabled rather than deleted.
    - Users genuinely removed from /etc/passwd are deleted and their old UIDs are returned for cleanup.
    """
    now = int(time.time())
    all_passwd_map = {e.pw_name: e for e in pwd.getpwall()}
    human_passwd_map = {
        e.pw_name: e.pw_uid
        for e in all_passwd_map.values()
        if _is_human_user(e)
    }
    meta_rows = {
        r["username"]: dict(r)
        for r in conn.execute("SELECT username, uid, role, disabled FROM users_meta").fetchall()
    }
    added = 0
    removed = 0
    stale_uids: List[int] = []
    for uname, uid in human_passwd_map.items():
        if uname not in meta_rows:
            conn.execute(
                """
                INSERT INTO users_meta
                (username, uid, role, display_name, disk_quota_gb, disabled, dingtalk_mobile, created_by, created_at)
                VALUES (?, ?, 'user', ?, ?, 0, '', 'sync', ?)
                ON CONFLICT(username) DO NOTHING
                """,
                (uname, uid, uname, default_quota_gb, now),
            )
            added += 1
        elif int(meta_rows[uname]["uid"]) != int(uid):
            stale_uids.append(int(meta_rows[uname]["uid"]))
            conn.execute("UPDATE users_meta SET uid=? WHERE username=?", (uid, uname))
    for uname, mrow in list(meta_rows.items()):
        if uname in human_passwd_map:
            continue
        if uname in all_passwd_map:
            entry = all_passwd_map[uname]
            old_uid = int(mrow["uid"])
            if old_uid != int(entry.pw_uid):
                stale_uids.append(old_uid)
                conn.execute("UPDATE users_meta SET uid=? WHERE username=?", (entry.pw_uid, uname))
            if (
                1000 <= entry.pw_uid < 60000
                and entry.pw_name not in EXCLUDED_SYSTEM_USERS
                and not int(mrow.get("disabled") or 0)
            ):
                is_last_admin = False
                if mrow.get("role") == "admin":
                    other_admins = [a for a in list_admins(conn) if a["username"] != uname]
                    is_last_admin = len(other_admins) == 0
                if not is_last_admin:
                    cancel_user_reservations(conn, uname, "system", "系统账号已禁止登录", now)
                    bump_user_token_version(conn, uname)
                    conn.execute("UPDATE users_meta SET disabled=1 WHERE username=?", (uname,))
                    log_audit(conn, "system", "user_shell_disabled", uname, f"shell={entry.pw_shell}")
            continue
        stale_uids.append(int(mrow["uid"]))
        cancel_user_reservations(conn, uname, "system", "系统账号已删除", now)
        conn.execute("DELETE FROM users_meta WHERE username=?", (uname,))
        conn.execute("DELETE FROM unbooked_sessions WHERE username=?", (uname,))
        removed += 1
    return added, removed, stale_uids


def sync_existing_human_users(conn: sqlite3.Connection, default_quota_gb: int = 300) -> Tuple[int, int]:
    """Ensure users_meta matches /etc/passwd for real human login accounts (excludes system accounts like slurm/munge)."""
    added, removed, _ = sync_existing_human_users_detailed(conn, default_quota_gb=default_quota_gb)
    return added, removed
