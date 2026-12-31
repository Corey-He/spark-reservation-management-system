import math
import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from common.config import get_metrics_db_path

METRICS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS metrics_samples (
    ts INTEGER PRIMARY KEY,
    cpu_pct REAL,
    cpu_freq_ghz REAL,
    load1 REAL,
    mem_pct REAL,
    mem_used_gb REAL,
    cpu_temp REAL,
    nvme_temp REAL,
    cpu_power REAL,
    fan_rpm INTEGER,
    gpu_util INTEGER,
    gpu_mem_util INTEGER,
    gpu_temp REAL,
    gpu_power REAL,
    gpu_clock_mhz INTEGER
);
"""

_BUCKET_CANDIDATES = (10, 20, 30, 60, 120, 180, 300, 600, 900, 1200, 1800, 3600)


def _round_opt(val: Any, digits: int = 1) -> Optional[float]:
    if val is None:
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return round(num, digits)


def _int_opt(val: Any) -> Optional[int]:
    if val is None:
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return int(round(num))


def _choose_bucket_seconds(span_sec: int, max_points: int, sample_interval_sec: int) -> int:
    span = max(1, int(span_sec))
    limit = max(10, int(max_points))
    raw_bucket = math.ceil(span / limit)
    base = max(1, int(sample_interval_sec))
    for cand in _BUCKET_CANDIDATES:
        if cand >= base and cand >= raw_bucket:
            return cand
    return max(base, math.ceil(raw_bucket / 60) * 60)


def _get_db_size_bytes(db_path: Path) -> int:
    total = 0
    for suffix in ("", "-wal"):
        p = Path(f"{db_path}{suffix}")
        try:
            if p.exists():
                total += int(p.stat().st_size)
        except OSError:
            pass
    return total


def get_metrics_conn() -> sqlite3.Connection:
    db_path = get_metrics_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    is_new = (not db_path.exists()) or (db_path.stat().st_size == 0)
    conn = sqlite3.connect(str(db_path), timeout=10.0, isolation_level=None)
    if is_new and os.name == "posix":
        try:
            os.chmod(db_path, 0o600)
        except OSError:
            pass
    conn.row_factory = sqlite3.Row
    if is_new:
        # Must be set before journal_mode=WAL initializes page 1, otherwise SQLite ignores it.
        conn.execute("PRAGMA auto_vacuum=INCREMENTAL;")
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    return conn


def init_metrics_db() -> None:
    conn = get_metrics_conn()
    try:
        conn.executescript(METRICS_SCHEMA_SQL)
        av_row = conn.execute("PRAGMA auto_vacuum;").fetchone()
        av_mode = int(av_row[0]) if av_row else 0
        if av_mode != 2:
            conn.execute("PRAGMA auto_vacuum=INCREMENTAL;")
            conn.execute("VACUUM;")
    finally:
        conn.close()


def record_metrics_sample(sample: Dict[str, Any]) -> None:
    if not isinstance(sample, dict) or sample.get("ts") is None:
        return
    ts = int(sample["ts"])
    conn = get_metrics_conn()
    try:
        conn.execute(
            """
            INSERT OR REPLACE INTO metrics_samples (
                ts, cpu_pct, cpu_freq_ghz, load1, mem_pct, mem_used_gb,
                cpu_temp, nvme_temp, cpu_power, fan_rpm,
                gpu_util, gpu_mem_util, gpu_temp, gpu_power, gpu_clock_mhz
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ts,
                _round_opt(sample.get("cpu_pct"), 1),
                _round_opt(sample.get("cpu_freq_ghz"), 2),
                _round_opt(sample.get("load1"), 2),
                _round_opt(sample.get("mem_pct"), 1),
                _round_opt(sample.get("mem_used_gb"), 2),
                _round_opt(sample.get("cpu_temp"), 1),
                _round_opt(sample.get("nvme_temp"), 1),
                _round_opt(sample.get("cpu_power"), 2),
                _int_opt(sample.get("fan_rpm")),
                _int_opt(sample.get("gpu_util")),
                _int_opt(sample.get("gpu_mem_util")),
                _round_opt(sample.get("gpu_temp"), 1),
                _round_opt(sample.get("gpu_power"), 2),
                _int_opt(sample.get("gpu_clock_mhz")),
            ),
        )
    finally:
        conn.close()


def load_recent_metrics_samples(since_ts: int, limit: int = 360) -> List[Dict[str, Any]]:
    db_path = get_metrics_db_path()
    if not db_path.exists():
        return []
    lim = max(1, int(limit))
    conn = get_metrics_conn()
    try:
        rows = conn.execute(
            """
            SELECT * FROM (
                SELECT ts, cpu_pct, cpu_freq_ghz, load1, mem_pct, mem_used_gb,
                       cpu_temp, nvme_temp, cpu_power, fan_rpm,
                       gpu_util, gpu_mem_util, gpu_temp, gpu_power, gpu_clock_mhz
                FROM metrics_samples
                WHERE ts >= ?
                ORDER BY ts DESC
                LIMIT ?
            ) ORDER BY ts ASC
            """,
            (int(since_ts), lim),
        ).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


def prune_metrics_history(now: Optional[int] = None, retention_days: int = 7) -> int:
    db_path = get_metrics_db_path()
    if not db_path.exists():
        return 0
    ts = int(time.time()) if now is None else int(now)
    cutoff = ts - max(1, int(retention_days)) * 86400
    conn = get_metrics_conn()
    try:
        cur = conn.execute("DELETE FROM metrics_samples WHERE ts < ?", (cutoff,))
        deleted = max(0, int(cur.rowcount or 0))
        if deleted > 0:
            conn.execute("PRAGMA incremental_vacuum(200);")
        conn.execute("PRAGMA wal_checkpoint(PASSIVE);")
        return deleted
    except sqlite3.OperationalError:
        return 0
    finally:
        conn.close()


def _empty_summary() -> Dict[str, Any]:
    return {
        "sample_count": 0,
        "cpu_pct_avg": None,
        "cpu_pct_max": None,
        "gpu_util_avg": None,
        "gpu_util_max": None,
        "cpu_temp_avg": None,
        "cpu_temp_max": None,
        "gpu_temp_avg": None,
        "gpu_temp_max": None,
        "nvme_temp_avg": None,
        "nvme_temp_max": None,
        "gpu_power_avg": None,
        "gpu_power_max": None,
        "cpu_power_avg": None,
        "cpu_power_max": None,
        "mem_pct_avg": None,
        "mem_pct_max": None,
        "mem_used_gb_avg": None,
        "mem_used_gb_max": None,
        "fan_rpm_avg": None,
        "fan_rpm_max": None,
        "fan_rpm_min": None,
        "latest": None,
    }


def query_metrics_history(
    start_ts: int,
    end_ts: int,
    max_points: int = 720,
    sample_interval_sec: int = 10,
) -> Dict[str, Any]:
    s_ts = int(start_ts)
    e_ts = int(end_ts)
    lim = max(10, int(max_points))
    interval = max(1, int(sample_interval_sec))
    db_path = get_metrics_db_path()
    if not db_path.exists():
        return {
            "start_ts": s_ts,
            "end_ts": e_ts,
            "bucket_seconds": interval,
            "raw_count": 0,
            "points_count": 0,
            "db_coverage": {
                "first_ts": None,
                "last_ts": None,
                "total_samples": 0,
                "db_size_bytes": 0,
            },
            "summary": _empty_summary(),
            "points": [],
        }

    conn = get_metrics_conn()
    try:
        cov_row = conn.execute(
            "SELECT MIN(ts) AS first_ts, MAX(ts) AS last_ts, COUNT(*) AS total_samples FROM metrics_samples"
        ).fetchone()
        db_coverage = {
            "first_ts": int(cov_row["first_ts"]) if cov_row and cov_row["first_ts"] is not None else None,
            "last_ts": int(cov_row["last_ts"]) if cov_row and cov_row["last_ts"] is not None else None,
            "total_samples": int(cov_row["total_samples"] or 0) if cov_row else 0,
            "db_size_bytes": _get_db_size_bytes(db_path),
        }

        sum_row = conn.execute(
            """
            SELECT
                COUNT(*) AS cnt,
                AVG(cpu_pct) AS cpu_pct_avg,
                MAX(cpu_pct) AS cpu_pct_max,
                AVG(gpu_util) AS gpu_util_avg,
                MAX(gpu_util) AS gpu_util_max,
                AVG(cpu_temp) AS cpu_temp_avg,
                MAX(cpu_temp) AS cpu_temp_max,
                AVG(gpu_temp) AS gpu_temp_avg,
                MAX(gpu_temp) AS gpu_temp_max,
                AVG(nvme_temp) AS nvme_temp_avg,
                MAX(nvme_temp) AS nvme_temp_max,
                AVG(gpu_power) AS gpu_power_avg,
                MAX(gpu_power) AS gpu_power_max,
                AVG(cpu_power) AS cpu_power_avg,
                MAX(cpu_power) AS cpu_power_max,
                AVG(mem_pct) AS mem_pct_avg,
                MAX(mem_pct) AS mem_pct_max,
                AVG(mem_used_gb) AS mem_used_gb_avg,
                MAX(mem_used_gb) AS mem_used_gb_max,
                AVG(fan_rpm) AS fan_rpm_avg,
                MAX(fan_rpm) AS fan_rpm_max,
                MIN(fan_rpm) AS fan_rpm_min
            FROM metrics_samples
            WHERE ts >= ? AND ts <= ?
            """,
            (s_ts, e_ts),
        ).fetchone()

        raw_count = int(sum_row["cnt"] or 0) if sum_row else 0
        if raw_count == 0:
            return {
                "start_ts": s_ts,
                "end_ts": e_ts,
                "bucket_seconds": interval,
                "raw_count": 0,
                "points_count": 0,
                "db_coverage": db_coverage,
                "summary": _empty_summary(),
                "points": [],
            }

        latest_row = conn.execute(
            """
            SELECT ts, cpu_pct, cpu_freq_ghz, load1, mem_pct, mem_used_gb,
                   cpu_temp, nvme_temp, cpu_power, fan_rpm,
                   gpu_util, gpu_mem_util, gpu_temp, gpu_power, gpu_clock_mhz
            FROM metrics_samples
            WHERE ts >= ? AND ts <= ?
            ORDER BY ts DESC
            LIMIT 1
            """,
            (s_ts, e_ts),
        ).fetchone()

        summary = {
            "sample_count": raw_count,
            "cpu_pct_avg": _round_opt(sum_row["cpu_pct_avg"], 1),
            "cpu_pct_max": _round_opt(sum_row["cpu_pct_max"], 1),
            "gpu_util_avg": _round_opt(sum_row["gpu_util_avg"], 1),
            "gpu_util_max": _int_opt(sum_row["gpu_util_max"]),
            "cpu_temp_avg": _round_opt(sum_row["cpu_temp_avg"], 1),
            "cpu_temp_max": _round_opt(sum_row["cpu_temp_max"], 1),
            "gpu_temp_avg": _round_opt(sum_row["gpu_temp_avg"], 1),
            "gpu_temp_max": _round_opt(sum_row["gpu_temp_max"], 1),
            "nvme_temp_avg": _round_opt(sum_row["nvme_temp_avg"], 1),
            "nvme_temp_max": _round_opt(sum_row["nvme_temp_max"], 1),
            "gpu_power_avg": _round_opt(sum_row["gpu_power_avg"], 2),
            "gpu_power_max": _round_opt(sum_row["gpu_power_max"], 2),
            "cpu_power_avg": _round_opt(sum_row["cpu_power_avg"], 2),
            "cpu_power_max": _round_opt(sum_row["cpu_power_max"], 2),
            "mem_pct_avg": _round_opt(sum_row["mem_pct_avg"], 1),
            "mem_pct_max": _round_opt(sum_row["mem_pct_max"], 1),
            "mem_used_gb_avg": _round_opt(sum_row["mem_used_gb_avg"], 2),
            "mem_used_gb_max": _round_opt(sum_row["mem_used_gb_max"], 2),
            "fan_rpm_avg": _int_opt(sum_row["fan_rpm_avg"]),
            "fan_rpm_max": _int_opt(sum_row["fan_rpm_max"]),
            "fan_rpm_min": _int_opt(sum_row["fan_rpm_min"]),
            "latest": dict(latest_row) if latest_row else None,
        }

        points: List[Dict[str, Any]] = []
        if raw_count <= lim:
            bucket_seconds = interval
            rows = conn.execute(
                """
                SELECT ts, cpu_pct, cpu_freq_ghz, load1, mem_pct, mem_used_gb,
                       cpu_temp, nvme_temp, cpu_power, fan_rpm,
                       gpu_util, gpu_mem_util, gpu_temp, gpu_power, gpu_clock_mhz
                FROM metrics_samples
                WHERE ts >= ? AND ts <= ?
                ORDER BY ts ASC
                """,
                (s_ts, e_ts),
            ).fetchall()
            for r in rows:
                d = dict(r)
                t = int(d["ts"])
                d["ts_start"] = t
                d["ts_end"] = t
                d["samples"] = 1
                d["cpu_pct_max"] = d["cpu_pct"]
                d["gpu_util_max"] = d["gpu_util"]
                d["cpu_temp_max"] = d["cpu_temp"]
                d["gpu_temp_max"] = d["gpu_temp"]
                d["gpu_power_max"] = d["gpu_power"]
                d["fan_rpm_max"] = d["fan_rpm"]
                points.append(d)
        else:
            bucket_seconds = _choose_bucket_seconds(e_ts - s_ts, lim, interval)
            rows = conn.execute(
                """
                SELECT
                    CAST(AVG(ts) AS INTEGER) AS ts,
                    MIN(ts) AS ts_start,
                    MAX(ts) AS ts_end,
                    COUNT(*) AS samples,
                    AVG(cpu_pct) AS cpu_pct,
                    MAX(cpu_pct) AS cpu_pct_max,
                    AVG(cpu_freq_ghz) AS cpu_freq_ghz,
                    AVG(load1) AS load1,
                    AVG(mem_pct) AS mem_pct,
                    AVG(mem_used_gb) AS mem_used_gb,
                    AVG(cpu_temp) AS cpu_temp,
                    MAX(cpu_temp) AS cpu_temp_max,
                    AVG(nvme_temp) AS nvme_temp,
                    AVG(cpu_power) AS cpu_power,
                    AVG(fan_rpm) AS fan_rpm,
                    MAX(fan_rpm) AS fan_rpm_max,
                    AVG(gpu_util) AS gpu_util,
                    MAX(gpu_util) AS gpu_util_max,
                    AVG(gpu_mem_util) AS gpu_mem_util,
                    AVG(gpu_temp) AS gpu_temp,
                    MAX(gpu_temp) AS gpu_temp_max,
                    AVG(gpu_power) AS gpu_power,
                    MAX(gpu_power) AS gpu_power_max,
                    AVG(gpu_clock_mhz) AS gpu_clock_mhz
                FROM metrics_samples
                WHERE ts >= ? AND ts <= ?
                GROUP BY (ts / ?)
                ORDER BY ts ASC
                """,
                (s_ts, e_ts, bucket_seconds),
            ).fetchall()
            for r in rows:
                points.append({
                    "ts": int(r["ts"]),
                    "ts_start": int(r["ts_start"]),
                    "ts_end": int(r["ts_end"]),
                    "samples": int(r["samples"] or 0),
                    "cpu_pct": _round_opt(r["cpu_pct"], 1),
                    "cpu_pct_max": _round_opt(r["cpu_pct_max"], 1),
                    "cpu_freq_ghz": _round_opt(r["cpu_freq_ghz"], 2),
                    "load1": _round_opt(r["load1"], 2),
                    "mem_pct": _round_opt(r["mem_pct"], 1),
                    "mem_used_gb": _round_opt(r["mem_used_gb"], 2),
                    "cpu_temp": _round_opt(r["cpu_temp"], 1),
                    "cpu_temp_max": _round_opt(r["cpu_temp_max"], 1),
                    "nvme_temp": _round_opt(r["nvme_temp"], 1),
                    "cpu_power": _round_opt(r["cpu_power"], 2),
                    "fan_rpm": _int_opt(r["fan_rpm"]),
                    "fan_rpm_max": _int_opt(r["fan_rpm_max"]),
                    "gpu_util": _round_opt(r["gpu_util"], 1),
                    "gpu_util_max": _int_opt(r["gpu_util_max"]),
                    "gpu_mem_util": _round_opt(r["gpu_mem_util"], 1),
                    "gpu_temp": _round_opt(r["gpu_temp"], 1),
                    "gpu_temp_max": _round_opt(r["gpu_temp_max"], 1),
                    "gpu_power": _round_opt(r["gpu_power"], 2),
                    "gpu_power_max": _round_opt(r["gpu_power_max"], 2),
                    "gpu_clock_mhz": _int_opt(r["gpu_clock_mhz"]),
                })

        return {
            "start_ts": s_ts,
            "end_ts": e_ts,
            "bucket_seconds": bucket_seconds,
            "raw_count": raw_count,
            "points_count": len(points),
            "db_coverage": db_coverage,
            "summary": summary,
            "points": points,
        }
    except sqlite3.OperationalError:
        return {
            "start_ts": s_ts,
            "end_ts": e_ts,
            "bucket_seconds": interval,
            "raw_count": 0,
            "points_count": 0,
            "db_coverage": {
                "first_ts": None,
                "last_ts": None,
                "total_samples": 0,
                "db_size_bytes": _get_db_size_bytes(db_path),
            },
            "summary": _empty_summary(),
            "points": [],
        }
    finally:
        conn.close()
