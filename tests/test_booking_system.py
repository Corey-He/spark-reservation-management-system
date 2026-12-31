import ctypes
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
import common._posix_compat  # noqa: F401
import grp
import http.client
import json
import os
import pwd
import socket
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

import yaml

from common import config as cfg_mod
from common import db as db_mod
from common import metrics_store as ms_mod
from common import sysops as sysops_mod
from enforcer.daemon import EnforcerDaemon
from notify.dingtalk import NotificationService

try:
    import fastapi  # noqa: F401
    import uvicorn
    HAS_WEB = True
except ImportError:
    HAS_WEB = False


def _make_pw(name, uid, gid=None, home=None, shell="/bin/bash"):
    if gid is None:
        gid = uid
    if home is None:
        home = f"/home/{name}"
    return pwd.struct_passwd((name, "x", uid, gid, "", home, shell))


def _make_gr(name, gid, mem=()):
    return grp.struct_group((name, "x", gid, list(mem)))


class IsolatedEnvMixin:
    def _setup_isolated_env(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmpdir.name)
        self.cfg_path = self.tmp / "config.yaml"
        self.key_path = self.tmp / "session.key"
        self.db_path = self.tmp / "booking.db"
        self.run_dir = self.tmp / "run"
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.key_path.write_text("unit-test-secret-key", encoding="utf-8")
        self.base_cfg = {
            "web": {
                "host": "127.0.0.1",
                "port": 8080,
                "public_url": "http://10.0.0.5:8080",
                "session_ttl_hours": 1,
            },
            "quotas": {
                "booked": {
                    "cpu_quota": "1600%",
                    "cpu_weight": 300,
                    "memory_high": "95G",
                    "memory_max": "100G",
                    "memory_swap_max": "4G",
                },
                "admin_unbooked": {
                    "cpu_quota": "200%",
                    "cpu_weight": 100,
                    "memory_high": "3600M",
                    "memory_max": "4G",
                    "memory_swap_max": "1G",
                },
                "user_unbooked": {
                    "cpu_quota": "100%",
                    "cpu_weight": 30,
                    "memory_high": "900M",
                    "memory_max": "1G",
                    "memory_swap_max": "512M",
                },
                "default_disk_quota_gb": 300,
                "disk_soft_ratio": 0.95,
                "disk_mount": "/",
            },
            "policy": {
                "max_booking_hours_normal": 48,
                "min_booking_minutes": 15,
                "gpu_idle_warn_minutes": 300,
                "gpu_idle_cancel_minutes": 360,
                "gpu_idle_util_threshold": 5,
                "unbooked_login_warn_minutes": 330,
                "unbooked_login_max_minutes": 360,
                "pre_start_remind_minutes": 10,
                "pre_end_remind_minutes": 15,
                "poll_interval_seconds": 30,
                "initial_admins": ["admin1"],
            },
            "slurm": {
                "default_account": "lab",
            },
            "notifications": {
                "enabled": False,
                "dingtalk": {
                    "enabled": False,
                    "webhook_url": "",
                    "secret": "",
                    "at_mobiles": {},
                },
            },
        }
        self._write_cfg(self.base_cfg)
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "SPARK_BOOKING_CONFIG": str(self.cfg_path),
                "SPARK_BOOKING_SESSION_KEY": str(self.key_path),
                "SPARK_BOOKING_DB": str(self.db_path),
                "SPARK_BOOKING_RUN_DIR": str(self.run_dir),
            },
            clear=False,
        )
        self._env_patch.start()
        self.fake_users = [
            _make_pw("root", 0, home="/root"),
            _make_pw("admin1", 1000),
            _make_pw("alice", 1001),
            _make_pw("bob", 1002),
            _make_pw("slurm", 64030, home="/nonexistent", shell="/usr/sbin/nologin"),
            _make_pw("nobody", 65534, home="/nonexistent", shell="/usr/sbin/nologin"),
            _make_pw("svc1", 1050, home="/nonexistent", shell="/bin/false"),
        ]
        self._pwall_patch = mock.patch("pwd.getpwall", side_effect=lambda: list(self.fake_users))
        self._pwnam_patch = mock.patch("pwd.getpwnam", side_effect=self._fake_getpwnam)
        self._pwall_patch.start()
        self._pwnam_patch.start()

    def _fake_getpwnam(self, name):
        for entry in self.fake_users:
            if entry.pw_name == name:
                return entry
        raise KeyError(name)

    def _write_cfg(self, data):
        self.cfg_path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")

    def _teardown_isolated_env(self):
        self._pwnam_patch.stop()
        self._pwall_patch.stop()
        self._env_patch.stop()
        self._tmpdir.cleanup()


class TestConfigAndStaticRegression(IsolatedEnvMixin, unittest.TestCase):
    def setUp(self):
        self._setup_isolated_env()

    def tearDown(self):
        self._teardown_isolated_env()

    def test_config_mtime_reload_and_helpers(self):
        c1 = cfg_mod.load_config(force_reload=True)
        self.assertEqual(cfg_mod.get_web_public_url(c1), "http://10.0.0.5:8080")
        self.assertEqual(cfg_mod.get_slurm_default_account(c1), "lab")
        # Mutate returned copy and verify cache is isolated
        c1["slurm"]["default_account"] = "mutated"
        self.assertEqual(cfg_mod.get_slurm_default_account(cfg_mod.load_config()), "lab")

        updated = json.loads(json.dumps(self.base_cfg))
        updated["slurm"]["default_account"] = "team"
        updated["web"]["public_url"] = ""
        updated["web"]["port"] = 9090
        time.sleep(0.02)
        self._write_cfg(updated)
        st = self.cfg_path.stat()
        os.utime(self.cfg_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
        c2 = cfg_mod.load_config()
        self.assertEqual(cfg_mod.get_slurm_default_account(c2), "team")
        self.assertEqual(cfg_mod.get_web_public_url(c2), "http://127.0.0.1:9090")

    def test_no_conda_pkgs_dirs_colon_separator_in_repo(self):
        bad_hits = []
        for path in REPO_ROOT.rglob("*"):
            if not path.is_file():
                continue
            if ".git" in path.parts or "__pycache__" in path.parts or path.name == "test_booking_system.py":
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            if "pkgs:/opt/conda/pkgs" in text:
                bad_hits.append(str(path.relative_to(REPO_ROOT)))
        self.assertEqual(bad_hits, [], f"Found colon CONDA_PKGS_DIRS separator in: {bad_hits}")

    def test_mamba_root_prefix_and_jupyterhub_allow_config(self):
        profile_sh = (REPO_ROOT / "deploy" / "profile.d" / "90-spark-conda.sh").read_text(encoding="utf-8")
        self.assertIn('MAMBA_ROOT_PREFIX="/opt/conda"', profile_sh)
        jh_cfg = (REPO_ROOT / "config" / "jupyterhub" / "jupyterhub_config.py").read_text(encoding="utf-8")
        self.assertIn("c.Authenticator.any_allow_config = True", jh_cfg)

    def test_nvidia_modprobe_0600_gdm_hook_and_enforcer_ordering(self):
        mp_conf = (REPO_ROOT / "deploy" / "modprobe.d" / "zz-spark-gpu-permissions.conf").read_text(encoding="utf-8")
        self.assertIn("options nvidia NVreg_DeviceFileMode=0600", mp_conf)
        gdm_hook = (REPO_ROOT / "deploy" / "gdm3" / "PostLogin-Default").read_text(encoding="utf-8")
        self.assertIn("# spark-booking:", gdm_hook)
        self.assertIn("/dev/nvidia0", gdm_hook)
        self.assertNotIn("nvidia-uvm", gdm_hook)
        unit = (REPO_ROOT / "deploy" / "systemd" / "spark-booking-enforcer.service").read_text(encoding="utf-8")
        self.assertIn("Before=display-manager.service", unit)
        self.assertIn("ExecStartPre=-", unit)

    def test_no_confusing_legacy_ui_terms(self):
        banned = [
            "重度占用者",
            "重度预约者",
            "单重度独占位",
            "豁免上限",
            "管理豁免",
            "磁盘配额 / 系统内存",
            "1核/1G",
            "1核 / 1G",
        ]
        targets = [
            REPO_ROOT / "static" / "index.html",
            REPO_ROOT / "static" / "app.js",
            REPO_ROOT / "app" / "main.py",
            REPO_ROOT / "enforcer" / "daemon.py",
            REPO_ROOT / "deploy" / "profile.d" / "99-spark-booking-status.sh",
            REPO_ROOT / "config" / "slurm" / "job_submit.lua",
        ]
        hits = []
        for path in targets:
            text = path.read_text(encoding="utf-8")
            for term in banned:
                if term in text:
                    hits.append(f"{path.relative_to(REPO_ROOT)}: {term}")
        self.assertEqual(hits, [], f"Found confusing legacy terms: {hits}")

    def test_load_session_key_uses_ephemeral_random_fallback(self):
        self.key_path.unlink()
        with mock.patch.dict(os.environ, {"SPARK_BOOKING_SECRET": ""}, clear=False):
            cfg_mod._KEY_CACHE = None
            cfg_mod._EPHEMERAL_FALLBACK_KEY = None
            k1 = cfg_mod.load_session_key()
            k2 = cfg_mod.load_session_key()
        self.assertNotEqual(k1, b"fallback-dev-secret-change-me")
        self.assertGreaterEqual(len(k1), 32)
        self.assertEqual(k1, k2)

    def test_security_hardening_static_regressions(self):
        install_sh = (REPO_ROOT / "deploy" / "install.sh").read_text(encoding="utf-8")
        self.assertIn('readlink -f "${REPO_ROOT}"', install_sh)
        self.assertIn('mktemp -d', install_sh)
        self.assertNotIn("/tmp/Miniforge3.sh", install_sh)

        cp_sh = (REPO_ROOT / "deploy" / "checkpoint.sh").read_text(encoding="utf-8")
        self.assertIn('>&2', cp_sh)
        self.assertIn("src.backup(dst)", cp_sh)

        rb_sh = (REPO_ROOT / "deploy" / "rollback.sh").read_text(encoding="utf-8")
        self.assertIn("chmod 0600 /var/lib/spark-booking/booking.db", rb_sh)

        lua_txt = (REPO_ROOT / "config" / "slurm" / "job_submit.lua").read_text(encoding="utf-8")
        self.assertIn("tl == 0 or tl == slurm.INFINITE or tl > rem_min", lua_txt)

        jh_cfg = (REPO_ROOT / "config" / "jupyterhub" / "jupyterhub_config.py").read_text(encoding="utf-8")
        self.assertNotIn("c.Authenticator.admin_users = _init_admins", jh_cfg)
        self.assertIn('UMask": "0077"', jh_cfg)
        self.assertIn("?mode=ro", jh_cfg)
        self.assertIn("--MappingKernelManager.cull_idle_timeout=21600", jh_cfg)
        self.assertIn("--MappingKernelManager.cull_busy=False", jh_cfg)

        self.assertIn("spark_auto_clamped:", lua_txt)
        self.assertIn("admin_comment", lua_txt)

        lr_file = REPO_ROOT / "deploy" / "logrotate.d" / "spark-slurm"
        self.assertTrue(lr_file.is_file())
        self.assertIn("/var/log/slurm/slurmctld.log", lr_file.read_text(encoding="utf-8"))
        self.assertIn("HAS_DISTRO_SLURM_LR", install_sh)
        self.assertIn("logrotate.d", install_sh)
        self.assertIn("prune_old_checkpoints", cp_sh)
        self.assertIn("SPARK_BOOKING_MAX_CHECKPOINTS", cp_sh)

        css_txt = (REPO_ROOT / "static" / "style.css").read_text(encoding="utf-8")
        self.assertIn("--ws-ink-3:", css_txt)

    def test_jupyterhub_allows_expired_initial_password_and_blocks_locked_or_wrong(self):
        import asyncio
        import logging
        import types

        jh_path = REPO_ROOT / "config" / "jupyterhub" / "jupyterhub_config.py"
        jh_src = jh_path.read_text(encoding="utf-8")
        self.assertIn("PAM_NEW_AUTHTOK_REQD", jh_src)
        self.assertIn("_read_shadow_fields", jh_src)

        class _FakePAMError(Exception):
            def __init__(self, msg="", errno=None):
                super().__init__(msg)
                self.errno = errno

        class _BasePAMAuth:
            service = "login"
            encoding = "utf-8"

            def __init__(self):
                self.log = logging.getLogger("test.jh")

            async def authenticate(self, handler, data):
                return None

        class _BaseSpawner:
            pass

        class _FakeHTTPError(Exception):
            def __init__(self, code, msg=""):
                super().__init__(msg)
                self.status_code = code

        class _DummyConfig:
            def __getattr__(self, name):
                child = _DummyConfig()
                setattr(self, name, child)
                return child

        fake_jh = types.ModuleType("jupyterhub")
        fake_jh_auth = types.ModuleType("jupyterhub.auth")
        fake_jh_auth.PAMAuthenticator = _BasePAMAuth
        fake_sd = types.ModuleType("systemdspawner")
        fake_sd.SystemdSpawner = _BaseSpawner
        fake_tornado = types.ModuleType("tornado")
        fake_tornado.web = types.SimpleNamespace(HTTPError=_FakeHTTPError)
        fake_pamela = types.ModuleType("pamela")
        fake_pamela.PAMError = _FakePAMError

        ns = {"get_config": lambda: _DummyConfig()}
        with mock.patch.dict(
            "sys.modules",
            {
                "jupyterhub": fake_jh,
                "jupyterhub.auth": fake_jh_auth,
                "systemdspawner": fake_sd,
                "tornado": fake_tornado,
                "pamela": fake_pamela,
            },
        ):
            exec(compile(jh_src, str(jh_path), "exec"), ns)
            ns["BOOKING_DB"] = self.tmp / "no-booking.db"
            auth = ns["SparkBookingPAMAuthenticator"]()

            # Expired initial password (errno=12) and unlocked shadow -> allowed
            fake_pamela.authenticate = mock.Mock(side_effect=_FakePAMError("expired", errno=12))
            with mock.patch.dict(ns, {"_read_shadow_fields": lambda u: ("$6$hash", "0")}):
                self.assertEqual(
                    asyncio.run(auth.authenticate(None, {"username": "alice", "password": "initpass"})),
                    "alice",
                )
                # root must still be blocked
                self.assertIsNone(
                    asyncio.run(auth.authenticate(None, {"username": "root", "password": "initpass"}))
                )

            # Locked account even with errno=12 -> blocked
            with mock.patch.dict(ns, {"_read_shadow_fields": lambda u: ("!$6$hash", "0")}):
                self.assertIsNone(
                    asyncio.run(auth.authenticate(None, {"username": "alice", "password": "initpass"}))
                )

            # Wrong password (errno=7) -> blocked
            fake_pamela.authenticate = mock.Mock(side_effect=_FakePAMError("bad pw", errno=7))
            with mock.patch.dict(ns, {"_read_shadow_fields": lambda u: ("$6$hash", "0")}):
                self.assertIsNone(
                    asyncio.run(auth.authenticate(None, {"username": "alice", "password": "wrong"}))
                )


class TestDatabase(IsolatedEnvMixin, unittest.TestCase):
    def setUp(self):
        self._setup_isolated_env()
        db_mod.init_db(cfg_mod.load_config(force_reload=True))

    def tearDown(self):
        self._teardown_isolated_env()

    def test_human_user_filtering_and_upsert_idempotency(self):
        with db_mod.db_session() as conn:
            names = {r["username"] for r in conn.execute("SELECT username FROM users_meta").fetchall()}
        self.assertEqual(names, {"admin1", "alice", "bob"})

        with db_mod.db_session(immediate=True) as conn:
            db_mod.upsert_user_meta(conn, "alice", 1001, role="user", display_name="Alice A", disk_quota_gb=250)
            db_mod.upsert_user_meta(conn, "alice", 1001, role="admin", display_name="Alice Admin", disk_quota_gb=400)
            row = db_mod.get_user_meta(conn, "alice")
        self.assertEqual(row["role"], "admin")
        self.assertEqual(row["display_name"], "Alice Admin")
        self.assertEqual(row["disk_quota_gb"], 400)

    def test_concurrent_booking_serialized_by_begin_immediate(self):
        now = int(time.time())
        start_ts, end_ts = now + 600, now + 7200
        results = []
        barrier = threading.Barrier(2)

        def try_book(username):
            barrier.wait()
            with db_mod.db_session(immediate=True) as conn:
                if db_mod.find_slot_conflict(conn, start_ts, end_ts, now=now):
                    results.append((username, "conflict"))
                    return
                conn.execute(
                    """
                    INSERT INTO reservations
                    (username, start_ts, end_ts, purpose, status, requires_over48h, approved_by, created_at, updated_at)
                    VALUES (?, ?, ?, 'test', 'approved', 0, 'auto', ?, ?)
                    """,
                    (username, start_ts, end_ts, now, now),
                )
                results.append((username, "ok"))

        t1 = threading.Thread(target=try_book, args=("alice",))
        t2 = threading.Thread(target=try_book, args=("bob",))
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        outcomes = sorted(r[1] for r in results)
        self.assertEqual(outcomes, ["conflict", "ok"])

    def test_expired_active_completed_and_user_delete_cancels_bookings(self):
        now = int(time.time())
        with db_mod.db_session(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO reservations
                (username, start_ts, end_ts, purpose, status, requires_over48h, approved_by, created_at, updated_at)
                VALUES ('alice', ?, ?, 'old', 'active', 0, 'auto', ?, ?)
                """,
                (now - 7200, now - 60, now - 7200, now - 7200),
            )
            self.assertIsNone(db_mod.get_active_reservation(conn, now=now))
            self.assertIsNone(db_mod.find_slot_conflict(conn, now - 120, now + 3600, now=now))
            expired = db_mod.complete_expired_active(conn, now)
            self.assertEqual(len(expired), 1)

            conn.execute(
                """
                INSERT INTO reservations
                (username, start_ts, end_ts, purpose, status, requires_over48h, approved_by, created_at, updated_at)
                VALUES ('bob', ?, ?, 'cur', 'active', 0, 'auto', ?, ?)
                """,
                (now - 60, now + 3600, now - 60, now - 60),
            )
            conn.execute(
                """
                INSERT INTO reservations
                (username, start_ts, end_ts, purpose, status, requires_over48h, approved_by, created_at, updated_at)
                VALUES ('bob', ?, ?, 'pend', 'pending_approval', 1, NULL, ?, ?)
                """,
                (now + 7200, now + 10800, now, now),
            )
            self.assertIsNotNone(db_mod.find_user_pending_overlap(conn, "bob", now + 8000, now + 12000, now))

        # Remove bob from passwd and sync
        self.fake_users = [u for u in self.fake_users if u.pw_name != "bob"]
        with db_mod.db_session(immediate=True) as conn:
            added, removed = db_mod.sync_existing_human_users(conn)
            self.assertEqual((added, removed), (0, 1))
            statuses = {
                r["purpose"]: r["status"]
                for r in conn.execute("SELECT purpose, status FROM reservations WHERE username='bob'").fetchall()
            }
        self.assertEqual(statuses, {"cur": "cancelled", "pend": "rejected"})


class TestSysops(IsolatedEnvMixin, unittest.TestCase):
    def setUp(self):
        self._setup_isolated_env()

    def tearDown(self):
        self._teardown_isolated_env()

    def test_validate_managed_human_user_rejects_system_accounts(self):
        self.assertFalse(sysops_mod._validate_managed_human_user("root")[0])
        self.assertFalse(sysops_mod._validate_managed_human_user("slurm")[0])
        self.assertFalse(sysops_mod._validate_managed_human_user("nobody")[0])
        self.assertFalse(sysops_mod._validate_managed_human_user("svc1")[0])
        self.assertTrue(sysops_mod._validate_managed_human_user("alice")[0])

    def test_apply_gpu_acls_atomic_and_noop_skip(self):
        fake_stat = mock.Mock(st_uid=0, st_gid=0)
        desired_getfacl = "\n".join([
            "user::rw-",
            "user:admin1:rw-",
            "user:alice:rw-",
            "group::---",
            "mask::rw-",
            "other::---",
        ])
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if cmd[0] == "/usr/bin/getfacl":
                return subprocess.CompletedProcess(cmd, 0, desired_getfacl, "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(sysops_mod.os.path, "exists", side_effect=lambda p: p == "/dev/nvidia0"), \
             mock.patch.object(sysops_mod.os, "stat", return_value=fake_stat), \
             mock.patch.object(sysops_mod, "get_seat0_gui_users", return_value={"admin1"}), \
             mock.patch.object(sysops_mod, "_run", side_effect=fake_run):
            ok, msg = sysops_mod.apply_gpu_acls("alice")
        self.assertTrue(ok, msg)
        self.assertFalse(any(c[0] == "/usr/bin/setfacl" for c in calls))

        # Now return stale ACL with other::rw- and confirm atomic setfacl --set
        calls.clear()

        def fake_run_stale(cmd, **kwargs):
            calls.append(cmd)
            if cmd[0] == "/usr/bin/getfacl":
                return subprocess.CompletedProcess(cmd, 0, "user::rw-\ngroup::---\nother::rw-\n", "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(sysops_mod.os.path, "exists", side_effect=lambda p: p == "/dev/nvidia0"), \
             mock.patch.object(sysops_mod.os, "stat", return_value=fake_stat), \
             mock.patch.object(sysops_mod, "get_seat0_gui_users", return_value={"admin1"}), \
             mock.patch.object(sysops_mod, "_run", side_effect=fake_run_stale):
            ok, msg = sysops_mod.apply_gpu_acls("alice")
        self.assertTrue(ok, msg)
        setfacl_calls = [c for c in calls if c[0] == "/usr/bin/setfacl"]
        self.assertEqual(len(setfacl_calls), 1)
        self.assertTrue(setfacl_calls[0][1].startswith("--set="))
        self.assertIn("u:alice:rw-", setfacl_calls[0][1])
        self.assertIn("o::---", setfacl_calls[0][1])

    def test_ensure_slurm_account_user_treats_administrator_as_admin(self):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if "show" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "admin1|lab|Administrator\n", "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(sysops_mod.os.path, "exists", return_value=True), \
             mock.patch.object(sysops_mod, "_run", side_effect=fake_run):
            ok, msg = sysops_mod.ensure_slurm_account_user("admin1", is_admin=True, default_account="lab")
        self.assertTrue(ok)
        self.assertEqual(msg, "ok")
        self.assertEqual(len(calls), 1)

    def test_ensure_slurm_account_user_adds_assoc_before_changing_default_account(self):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if "show" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "alice|oldacct|None\n", "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(sysops_mod.os.path, "exists", return_value=True), \
             mock.patch.object(sysops_mod, "_run", side_effect=fake_run):
            ok, msg = sysops_mod.ensure_slurm_account_user("alice", is_admin=False, default_account="lab")
        self.assertTrue(ok)
        self.assertEqual(msg, "updated(None)")
        self.assertIn("add", calls[1])
        self.assertIn("account=lab", calls[1])
        self.assertIn("modify", calls[2])

    def test_find_user_gpu_pids_parses_fuser_suffixes(self):
        def fake_run(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 0, " 1234m 5678F 9999c", "/dev/nvidia0:")

        def fake_pid_info(pid):
            if pid == 1234:
                return 1001, "python3"
            if pid == 5678:
                return 1001, "gnome-shell"  # protected desktop process
            return 1002, "python3"  # other user

        with mock.patch.object(sysops_mod, "get_gpu_status", return_value={"compute_apps": []}), \
             mock.patch.object(sysops_mod.os.path, "exists", side_effect=lambda p: p == "/dev/nvidia0"), \
             mock.patch.object(sysops_mod, "_run", side_effect=fake_run), \
             mock.patch.object(sysops_mod, "get_pid_uid_and_comm", side_effect=fake_pid_info):
            found = sysops_mod._find_user_gpu_pids(1001)
        self.assertEqual(found, {1234})

    def test_password_validation_blocks_chpasswd_injection(self):
        for bad_pw in ("abc\nroot:pwned", "abc\rroot:pwned", "abc\x00def", "12345", "a" * 129):
            ok_set, _ = sysops_mod.set_user_password("alice", bad_pw)
            self.assertFalse(ok_set)
            ok_create, _, uid = sysops_mod.create_linux_user("newuser1", bad_pw)
            self.assertFalse(ok_create)
            self.assertIsNone(uid)

    def test_get_host_sensors_dedupes_power_and_ignores_zero_fan(self):
        fake_hwmon = self.tmp / "hwmon"
        h0 = fake_hwmon / "hwmon0"
        h0.mkdir(parents=True)
        (h0 / "name").write_text("coretemp\n", encoding="utf-8")
        (h0 / "power1_input").write_text("25000000\n", encoding="utf-8")
        (h0 / "power1_average").write_text("24000000\n", encoding="utf-8")
        (h0 / "power2_average").write_text("5000000\n", encoding="utf-8")
        (h0 / "fan1_input").write_text("0\n", encoding="utf-8")
        (h0 / "fan2_input").write_text("2400\n", encoding="utf-8")
        (h0 / "fan3_input").write_text("2600\n", encoding="utf-8")

        orig_path = sysops_mod.Path

        def fake_path(p):
            if p == "/sys/class/hwmon":
                return fake_hwmon
            if p == "/sys/class/thermal":
                return self.tmp / "no_thermal"
            return orig_path(p)

        with mock.patch.object(sysops_mod, "Path", side_effect=fake_path):
            sensors = sysops_mod.get_host_sensors()
        self.assertEqual(sensors["cpu_power_w"], 30.0)
        self.assertEqual(sensors["fan_rpm"], 2500)

    def test_pam_expired_password_allowed_and_locked_or_wrong_rejected(self):
        import types

        class _FakePam:
            def __init__(self, ok, code, reason=""):
                self._ok = ok
                self.code = code
                self.reason = reason

            def authenticate(self, username, password, service="login", resetcreds=False):
                return self._ok

        fake_mod = types.SimpleNamespace(pam=lambda: _FakePam(False, 12, "Authentication token is no longer valid"))
        with mock.patch.dict("sys.modules", {"pam": fake_mod}), \
             mock.patch.object(sysops_mod, "_read_shadow_fields", return_value=("$6$hash", "0")):
            self.assertEqual(
                sysops_mod.pam_authenticate_detailed("alice", "initpass"),
                (True, True, "password_change_required"),
            )
            self.assertTrue(sysops_mod.pam_authenticate_user("alice", "initpass"))

        # Locked account even with code=12 must be rejected
        with mock.patch.dict("sys.modules", {"pam": fake_mod}), \
             mock.patch.object(sysops_mod, "_read_shadow_fields", return_value=("!$6$hash", "0")):
            self.assertEqual(
                sysops_mod.pam_authenticate_detailed("alice", "initpass"),
                (False, False, "account_locked"),
            )
            self.assertFalse(sysops_mod.pam_authenticate_user("alice", "initpass"))

        # Wrong password (code=7) must be rejected
        wrong_mod = types.SimpleNamespace(pam=lambda: _FakePam(False, 7, "Authentication failure"))
        with mock.patch.dict("sys.modules", {"pam": wrong_mod}), \
             mock.patch.object(sysops_mod, "_read_shadow_fields", return_value=("$6$hash", "0")):
            ok, must_chg, _ = sysops_mod.pam_authenticate_detailed("alice", "wrong")
            self.assertEqual((ok, must_chg), (False, False))

    def test_create_linux_user_skips_conda_when_deferred_and_secures_home(self):
        fake_home = self.tmp / "homes" / "newstu"
        self.fake_users.append(_make_pw("newstu", 1020, home=str(fake_home)))
        calls = []

        def fake_user_exists(name):
            return False

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(sysops_mod, "user_exists", side_effect=fake_user_exists), \
             mock.patch.object(sysops_mod, "_run", side_effect=fake_run), \
             mock.patch.object(sysops_mod, "set_disk_quota", return_value=(True, "ok")), \
             mock.patch.object(sysops_mod, "ensure_slurm_account_user", return_value=(True, "ok")), \
             mock.patch.object(sysops_mod, "provision_user_conda", side_effect=AssertionError("must not run conda when deferred")), \
             mock.patch.object(sysops_mod.os, "chown", create=True) as mock_chown, \
             mock.patch.object(sysops_mod.os, "chmod") as mock_chmod:
            ok, msg, uid = sysops_mod.create_linux_user("newstu", "initpass1", provision_conda=False)
        self.assertTrue(ok, msg)
        self.assertEqual(uid, 1020)
        self.assertTrue(fake_home.is_dir())
        self.assertTrue(any(c.args[0] == fake_home and c.args[1:] == (1020, 1020) for c in mock_chown.call_args_list))
        self.assertTrue(any(c.args == (fake_home, 0o700) for c in mock_chmod.call_args_list))

    def test_hard_reclaim_holds_gpu_lock_across_acl_and_nvidia_smi(self):
        events = []

        class _TrackingLock:
            def __enter__(self):
                events.append("lock_enter")
                return self

            def __exit__(self, *args):
                events.append("lock_exit")
                return False

        def fake_acl(user):
            events.append(f"acl:{user}")
            return True, "ok"

        def fake_find_pids(uid):
            events.append("find_gpu_pids")
            return {2222}

        def fake_term(pids, wait_seconds=10.0, expected_uid=None):
            events.append("terminate_pids")
            return [2222], []

        with mock.patch.object(sysops_mod, "notify_user_ttys", return_value=0), \
             mock.patch.object(sysops_mod, "sync_slurm_partition", return_value=(True, "ok")), \
             mock.patch.object(sysops_mod, "cancel_slurm_user_jobs", return_value={"cancelled": [], "remaining": 0}), \
             mock.patch.object(sysops_mod, "apply_gpu_acls", side_effect=fake_acl), \
             mock.patch.object(sysops_mod, "_find_user_gpu_pids", side_effect=fake_find_pids), \
             mock.patch.object(sysops_mod, "_terminate_pids", side_effect=fake_term), \
             mock.patch.object(sysops_mod, "apply_slice_limits", return_value=(True, "ok")), \
             mock.patch.object(sysops_mod, "get_user_pids", return_value=[]):
            res = sysops_mod.hard_reclaim_user(
                username="alice",
                uid=1001,
                is_admin=False,
                unbooked_quota={"cpu_quota": "100%", "cpu_weight": 30, "memory_high": "900M", "memory_max": "1G", "memory_swap_max": "512M"},
                next_active_username="bob",
                reason="expired",
                gpu_lock=_TrackingLock(),
            )
        self.assertTrue(res["acl_ok"])
        self.assertEqual(
            events,
            ["lock_enter", "acl:bob", "find_gpu_pids", "acl:bob", "lock_exit", "terminate_pids"],
        )

    def test_extend_slurm_user_jobs_respects_clamped_tag_and_caps(self):
        base = int(time.mktime((2026, 12, 29, 10, 0, 0, 0, 0, -1)))
        prev_end = base + 3600 * 4     # 14:00 (240 min from start)
        new_end = base + 3600 * 10     # 20:00 (600 min from start)
        start_str = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(base))
        prev_end_str = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(prev_end))
        short_end_str = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(base + 3600))
        updates = []

        def fake_run(cmd, **kwargs):
            if cmd[0] == "/usr/bin/squeue":
                return subprocess.CompletedProcess(
                    cmd, 0,
                    "101|RUNNING\n102|RUNNING\n103|RUNNING\n104|RUNNING\n",
                    "",
                )
            if cmd[:3] == ["/usr/bin/scontrol", "-o", "show"]:
                jid = cmd[4]
                if jid == "101":
                    return subprocess.CompletedProcess(cmd, 0, f"JobId=101 TimeLimit=04:00:00 StartTime={start_str} EndTime={prev_end_str} AdminComment=spark_auto_clamped:INF\n", "")
                if jid == "102":
                    return subprocess.CompletedProcess(cmd, 0, f"JobId=102 TimeLimit=04:00:00 StartTime={start_str} EndTime={prev_end_str} AdminComment=spark_auto_clamped:360\n", "")
                if jid == "103":
                    return subprocess.CompletedProcess(cmd, 0, f"JobId=103 TimeLimit=04:00:00 StartTime={start_str} EndTime={prev_end_str} AdminComment=\n", "")
                return subprocess.CompletedProcess(cmd, 0, f"JobId=104 TimeLimit=01:00:00 StartTime={start_str} EndTime={short_end_str} AdminComment=\n", "")
            if cmd[:2] == ["/usr/bin/scontrol", "update"]:
                updates.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(sysops_mod, "slurm_available", return_value=True), \
             mock.patch.object(sysops_mod, "_run", side_effect=fake_run):
            res = sysops_mod.extend_slurm_user_jobs("alice", prev_end_ts=prev_end, new_end_ts=new_end, now=base + 60)

        self.assertEqual(res["errors"], [])
        self.assertEqual(
            res["extended"],
            [
                {"job_id": "101", "old_limit_min": 240, "new_limit_min": 600},
                {"job_id": "102", "old_limit_min": 240, "new_limit_min": 360},
                {"job_id": "103", "old_limit_min": 240, "new_limit_min": 600},
            ],
        )
        self.assertEqual(len(updates), 3)

    def test_provision_user_conda_cleans_partial_env_and_recovers_stale_sentinel(self):
        fake_home = self.tmp / "homes" / "alice"
        envs_dir = fake_home / ".conda" / "envs"
        default_env = envs_dir / "default"
        user_planted_sentinel = envs_dir / ".default.provisioning"
        (default_env / "partial").mkdir(parents=True)
        user_planted_sentinel.write_text("100", encoding="utf-8")
        old_t = time.time() - 600
        os.utime(user_planted_sentinel, (old_t, old_t))
        self.fake_users = [_make_pw("alice", 1001, home=str(fake_home))]

        # User-planted sentinel under ~/.conda/envs must NEVER trigger root recovery
        with mock.patch.object(sysops_mod, "conda_provisioning_available", return_value=True):
            self.assertFalse(sysops_mod.has_stale_conda_provisioning("alice", stale_seconds=300))

        # Root-owned provisioning sentinel triggers recovery
        sentinel = sysops_mod._conda_sentinel_path("alice")
        sentinel.parent.mkdir(parents=True, exist_ok=True)
        sentinel.write_text("100", encoding="utf-8")
        os.utime(sentinel, (old_t, old_t))
        with mock.patch.object(sysops_mod, "conda_provisioning_available", return_value=True):
            self.assertTrue(sysops_mod.has_stale_conda_provisioning("alice", stale_seconds=300))

        def fake_subproc_fail(cmd, **kwargs):
            (default_env / "half").mkdir(parents=True, exist_ok=True)
            return subprocess.CompletedProcess(cmd, 1, "", "boom")

        with mock.patch.object(sysops_mod.os.path, "exists", return_value=True), \
             mock.patch.object(sysops_mod.os.path, "isdir", return_value=True), \
             mock.patch.object(sysops_mod.os, "chown", create=True), \
             mock.patch.object(sysops_mod.os, "fchown", create=True), \
             mock.patch.object(sysops_mod.os, "lchown", create=True), \
             mock.patch.object(sysops_mod, "_lchown_tree"), \
             mock.patch.object(sysops_mod.subprocess, "run", side_effect=fake_subproc_fail):
            ok_f, _ = sysops_mod.provision_user_conda("alice")
        self.assertFalse(ok_f)
        self.assertFalse(default_env.exists())
        self.assertFalse(sentinel.exists())

        def fake_subproc_ok(cmd, **kwargs):
            if cmd[0] == sysops_mod.CONDA_BIN:
                py_bin = default_env / "bin" / "python"
                py_bin.parent.mkdir(parents=True, exist_ok=True)
                py_bin.write_text("#!/bin/sh\n", encoding="utf-8")
                (default_env / "conda-meta").mkdir(parents=True, exist_ok=True)
                (default_env / "conda-meta" / "history").write_text("", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(sysops_mod.os.path, "exists", return_value=True), \
             mock.patch.object(sysops_mod.os.path, "isdir", return_value=True), \
             mock.patch.object(sysops_mod.os, "chown", create=True), \
             mock.patch.object(sysops_mod.os, "fchown", create=True), \
             mock.patch.object(sysops_mod.os, "lchown", create=True), \
             mock.patch.object(sysops_mod, "_lchown_tree"), \
             mock.patch.object(sysops_mod.subprocess, "run", side_effect=fake_subproc_ok):
            ok_s, msg_s = sysops_mod.provision_user_conda("alice")
        self.assertTrue(ok_s, msg_s)
        self.assertTrue((default_env / ".spark_provisioned_ok").is_file())
        self.assertFalse(sentinel.exists())
        self.assertFalse(user_planted_sentinel.exists())


class TestDingTalkNotifier(IsolatedEnvMixin, unittest.TestCase):
    def setUp(self):
        self._setup_isolated_env()
        db_mod.init_db(cfg_mod.load_config(force_reload=True))

    def tearDown(self):
        self._teardown_isolated_env()

    def test_hmac_signing_at_mobiles_and_non_json_failure(self):
        cfg = json.loads(json.dumps(self.base_cfg))
        cfg["notifications"]["enabled"] = True
        cfg["notifications"]["dingtalk"]["enabled"] = True
        cfg["notifications"]["dingtalk"]["webhook_url"] = "https://oapi.dingtalk.com/robot/send?access_token=abc"
        cfg["notifications"]["dingtalk"]["secret"] = "SECtest"
        cfg["notifications"]["dingtalk"]["at_mobiles"] = {"alice": "13800001111"}
        svc = NotificationService(cfg)

        signed = svc._build_signed_url(cfg["notifications"]["dingtalk"]["webhook_url"], "SECtest")
        self.assertIn("&timestamp=", signed)
        self.assertIn("&sign=", signed)

        captured_payload = {}

        class _FakeResp:
            status = 200

            def __init__(self, body):
                self._body = body

            def read(self):
                return self._body.encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_urlopen(req, timeout=8):
            captured_payload.update(json.loads(req.data.decode("utf-8")))
            return _FakeResp("<html>not json</html>")

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            sent, resp = svc.notify("evt", "Test Title", "Body", target_user="alice", at_users=["alice"])
        self.assertFalse(sent)
        self.assertIn("not json", resp)
        self.assertIn("@13800001111", captured_payload["markdown"]["text"])
        self.assertEqual(captured_payload["at"]["atMobiles"], ["13800001111"])

    def test_rejects_non_http_webhook_scheme(self):
        cfg = json.loads(json.dumps(self.base_cfg))
        cfg["notifications"]["enabled"] = True
        cfg["notifications"]["dingtalk"]["enabled"] = True
        cfg["notifications"]["dingtalk"]["webhook_url"] = "file:///etc/passwd"
        svc = NotificationService(cfg)
        with mock.patch("urllib.request.urlopen", side_effect=AssertionError("must not open file URL")):
            sent, resp = svc.notify("evt", "Title", "Body")
        self.assertFalse(sent)
        self.assertEqual(resp, "invalid_webhook_scheme")


class TestEnforcerDaemon(IsolatedEnvMixin, unittest.TestCase):
    def setUp(self):
        self._setup_isolated_env()
        self.daemon = EnforcerDaemon()

    def tearDown(self):
        self._teardown_isolated_env()

    def _run_tick(self, now_ts, gpu_info, sessions=None, pids_by_uid=None):
        sessions = sessions or {}
        pids_by_uid = pids_by_uid or {}
        with mock.patch("enforcer.daemon.time.time", return_value=float(now_ts)), \
             mock.patch("enforcer.daemon.get_gpu_status", return_value=gpu_info), \
             mock.patch("enforcer.daemon.apply_gpu_acls", return_value=(True, "ok")), \
             mock.patch("enforcer.daemon.sync_slurm_partition", return_value=(True, "ok")), \
             mock.patch("enforcer.daemon.apply_slice_limits", return_value=(True, "ok")), \
             mock.patch("enforcer.daemon.get_all_disk_quotas", return_value={"admin1": {"hard_kb": 100}, "alice": {"hard_kb": 100}, "bob": {"hard_kb": 100}}), \
             mock.patch("enforcer.daemon.get_active_loginctl_users", return_value=sessions), \
             mock.patch("enforcer.daemon.get_user_pids", side_effect=lambda u: pids_by_uid.get(u, [])), \
             mock.patch("enforcer.daemon.ensure_slurm_account_user", return_value=(True, "ok")) as mock_sacct, \
             mock.patch("enforcer.daemon.hard_reclaim_user", return_value={"gpu_termed": [], "gpu_killed": []}) as mock_reclaim, \
             mock.patch("enforcer.daemon.evict_unbooked_user", return_value={"leftover_count": 0}) as mock_evict, \
             mock.patch("enforcer.daemon.notify_user_ttys", return_value=0), \
             mock.patch("enforcer.daemon.write_slurm_active_env") as mock_env:
            self.daemon.run_once()
            return mock_sacct, mock_reclaim, mock_evict, mock_env

    def test_gpu_unavailable_pauses_idle_and_idle_lifecycle(self):
        base = int(time.time())
        with db_mod.db_session(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO reservations
                (username, start_ts, end_ts, purpose, status, requires_over48h, approved_by, created_at, updated_at)
                VALUES ('alice', ?, ?, 'train', 'approved', 0, 'auto', ?, ?)
                """,
                (base, base + 40000, base, base),
            )
        # Activate
        self.daemon.last_poll_ts = base - 30
        mock_sacct, _, _, mock_env = self._run_tick(base, {"available": True, "util_percent": 0, "compute_apps": []})
        self.assertEqual(mock_env.call_args.kwargs["active_username"], "alice")
        self.assertTrue(all(c.kwargs["default_account"] == "lab" for c in mock_sacct.call_args_list))

        # Advance idle to 18000s (5h) -> warn
        with db_mod.db_session(immediate=True) as conn:
            conn.execute("UPDATE reservations SET idle_seconds=17940 WHERE username='alice'")
        self.daemon.last_poll_ts = base + 10
        self._run_tick(base + 70, {"available": True, "util_percent": 0, "compute_apps": []})
        with db_mod.db_session() as conn:
            row = conn.execute("SELECT status, idle_seconds, warned_5h FROM reservations WHERE username='alice'").fetchone()
        self.assertEqual((row["status"], row["idle_seconds"], row["warned_5h"]), ("active", 18000, 1))

        # GPU unavailable -> idle_seconds must NOT increase
        self.daemon.last_poll_ts = base + 70
        self._run_tick(base + 130, {"available": False, "util_percent": 0, "compute_apps": []})
        with db_mod.db_session() as conn:
            row = conn.execute("SELECT status, idle_seconds FROM reservations WHERE username='alice'").fetchone()
        self.assertEqual((row["status"], row["idle_seconds"]), ("active", 18000))

        # Advance to 6h idle -> auto cancel + hard reclaim
        with db_mod.db_session(immediate=True) as conn:
            conn.execute("UPDATE reservations SET idle_seconds=21570 WHERE username='alice'")
        self.daemon.last_poll_ts = base + 130
        _, mock_reclaim, _, _ = self._run_tick(base + 160, {"available": True, "util_percent": 0, "compute_apps": []})
        self.assertEqual(mock_reclaim.call_count, 1)
        with db_mod.db_session() as conn:
            status = conn.execute("SELECT status FROM reservations WHERE username='alice'").fetchone()["status"]
        self.assertEqual(status, "cancelled_idle")

    def test_disabled_active_user_reclaimed_and_unbooked_evicted(self):
        base = int(time.time())
        with db_mod.db_session(immediate=True) as conn:
            conn.execute("UPDATE users_meta SET disabled=1 WHERE username='alice'")
            conn.execute(
                """
                INSERT INTO reservations
                (username, start_ts, end_ts, purpose, status, requires_over48h, approved_by, created_at, updated_at)
                VALUES ('alice', ?, ?, 'train', 'active', 0, 'auto', ?, ?)
                """,
                (base - 60, base + 3600, base - 60, base - 60),
            )
            conn.execute(
                "INSERT INTO unbooked_sessions (username, first_seen_ts, warned_5h30m, last_seen_ts) VALUES ('bob', ?, 0, ?)",
                (base - 20000, base - 60),
            )
        self.daemon.last_poll_ts = base - 30
        _, mock_reclaim, mock_evict, _ = self._run_tick(
            base,
            {"available": True, "util_percent": 0, "compute_apps": []},
            sessions={"bob": [{"user": "bob", "state": "active"}]},
        )
        self.assertEqual(mock_reclaim.call_count, 1)
        self.assertEqual(mock_evict.call_count, 0)
        with db_mod.db_session() as conn:
            self.assertEqual(conn.execute("SELECT status FROM reservations WHERE username='alice'").fetchone()["status"], "cancelled")
            self.assertEqual(conn.execute("SELECT warned_5h30m FROM unbooked_sessions WHERE username='bob'").fetchone()["warned_5h30m"], 1)

        # Past 6h -> bob evicted
        self.daemon.last_poll_ts = base
        _, _, mock_evict, _ = self._run_tick(
            base + 1700,
            {"available": True, "util_percent": 0, "compute_apps": []},
            sessions={"bob": [{"user": "bob", "state": "active"}]},
        )
        self.assertEqual(mock_evict.call_count, 1)

    def test_enforcer_collect_metrics_sample_writes_ring_buffer(self):
        base = int(time.time())
        gpu_sample = {
            "available": True,
            "name": "NVIDIA GB10",
            "util_percent": 35,
            "mem_util_percent": 20,
            "temp_c": 44,
            "power_w": 18.5,
            "clock_mhz": 1200,
            "compute_apps": [{"pid": 123, "uid": 1001, "username": "alice"}],
        }
        sys_sample = {"cpu_count": 20, "load1": 2.0, "mem_total_gb": 120.0, "mem_used_gb": 30.0}
        sensors_sample = {"cpu_temp_c": 42.5, "nvme_temp_c": 36.0, "fan_rpm": 2100, "cpu_power_w": None}
        usage_1 = {
            "alice": {"uid": 1001, "mem_gb": 2.5, "mem_max_gb": 100.0, "cpu_usage_ns": 1_000_000_000, "tasks": 5, "channels": ["SSH"], "has_session": True},
            "admin1": {"uid": 1000, "mem_gb": 1.2, "mem_max_gb": 4.0, "cpu_usage_ns": 500_000_000, "tasks": 10, "channels": ["本地桌面"], "has_session": True},
            "bob": {"uid": 1002, "mem_gb": 0.0, "mem_max_gb": 1.0, "cpu_usage_ns": 0, "tasks": 0, "channels": [], "has_session": False},
        }
        usage_2 = json.loads(json.dumps(usage_1))
        usage_2["alice"]["cpu_usage_ns"] = 7_000_000_000

        with mock.patch("enforcer.daemon.get_gpu_status", return_value=gpu_sample), \
             mock.patch("enforcer.daemon.apply_gpu_acls", return_value=(True, "ok")), \
             mock.patch("enforcer.daemon.get_system_stats", return_value=sys_sample), \
             mock.patch("enforcer.daemon.get_cpu_freq_ghz", return_value=2.8), \
             mock.patch("enforcer.daemon.get_host_sensors", return_value=sensors_sample), \
             mock.patch("enforcer.daemon.read_proc_stat_totals", side_effect=[(1000, 800), (1200, 900)]), \
             mock.patch("enforcer.daemon.time.monotonic", side_effect=[100.0, 103.0]), \
             mock.patch("enforcer.daemon.get_all_user_slice_usage", side_effect=[usage_1, usage_2]):
            self.daemon.collect_metrics_sample(now=base)
            payload = self.daemon.collect_metrics_sample(now=base + 3)

        metrics_path = self.run_dir / "metrics.json"
        self.assertTrue(metrics_path.exists())
        disk_data = json.loads(metrics_path.read_text(encoding="utf-8"))
        self.assertEqual(len(disk_data["history"]), 2)
        self.assertEqual(disk_data["latest"]["cpu_pct"], 50.0)
        self.assertEqual(disk_data["latest"]["gpu_util"], 35)
        self.assertEqual(disk_data["latest"]["gpu_power"], 18.5)
        self.assertEqual(disk_data["latest"]["cpu_temp"], 42.5)
        self.assertEqual(disk_data["latest"]["fan_rpm"], 2100)
        alice_live = next(u for u in payload["users_live"] if u["username"] == "alice")
        self.assertTrue(alice_live["online"])
        self.assertEqual(alice_live["cpu_cores"], 2.0)
        self.assertEqual(alice_live["gpu_procs"], 1)

        with db_mod.db_session(immediate=True) as conn:
            conn.execute("UPDATE users_meta SET display_name='Alice Lab' WHERE username='alice'")
            conn.execute(
                """
                INSERT INTO reservations
                (username, start_ts, end_ts, purpose, status, requires_over48h, approved_by, created_at, updated_at)
                VALUES ('alice', ?, ?, 'train', 'active', 0, 'auto', ?, ?)
                """,
                (base - 60, base + 3600, base - 60, base - 60),
            )
            act_res = db_mod.get_active_reservation(conn, now=base)
        self.assertEqual(act_res["display_name"], "Alice Lab")
        self.daemon._write_status_json(act_res, None, gpu_sample, base)
        status_data = json.loads((self.run_dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(status_data["active_username"], "alice")
        self.assertEqual(status_data["active_display_name"], "Alice Lab")

    def test_signal_handler_reclaim_missing_user_and_boot_reset(self):
        with mock.patch.object(self.daemon, "_reload_config_if_changed", side_effect=AssertionError("signal handler must not reload")):
            self.daemon._handle_sync(10, None)
        self.assertTrue(self.daemon._force_reload_config)
        self.assertTrue(self.daemon.wake_event.is_set())
        self.daemon._force_reload_config = False
        self.daemon.wake_event.clear()

        with mock.patch("enforcer.daemon.cancel_slurm_user_jobs", return_value={"cancelled": ["1:RUNNING"], "remaining": 0}) as m_sc, \
             mock.patch("enforcer.daemon.apply_gpu_acls", return_value=(True, "ok")) as m_acl:
            self.daemon._reclaim_user("ghost_user", "deleted", next_active_username="alice")
        self.assertEqual(m_sc.call_count, 1)
        self.assertEqual(m_acl.call_args[0][0], "alice")

        base = int(time.time())
        with db_mod.db_session(immediate=True) as conn:
            conn.execute(
                "INSERT INTO unbooked_sessions (username, first_seen_ts, warned_5h30m, last_seen_ts) VALUES ('bob', ?, 1, ?)",
                (base - 30000, base - 20000),
            )
        self.daemon.last_poll_ts = base - 30
        with mock.patch("enforcer.daemon.get_system_boot_time", return_value=base - 1000):
            _, _, mock_evict, _ = self._run_tick(
                base,
                {"available": True, "util_percent": 0, "compute_apps": []},
                sessions={"bob": [{"user": "bob", "state": "active"}]},
            )
        self.assertEqual(mock_evict.call_count, 0)
        with db_mod.db_session() as conn:
            srow = conn.execute("SELECT first_seen_ts, warned_5h30m FROM unbooked_sessions WHERE username='bob'").fetchone()
        self.assertEqual((srow["first_seen_ts"], srow["warned_5h30m"]), (base, 0))

    def _run_tick_capture(self, now_ts, gpu_info, sessions=None, pids_by_uid=None):
        sessions = sessions or {}
        pids_by_uid = pids_by_uid or {}
        with mock.patch("enforcer.daemon.time.time", return_value=float(now_ts)), \
             mock.patch("enforcer.daemon.get_gpu_status", return_value=gpu_info), \
             mock.patch("enforcer.daemon.apply_gpu_acls", return_value=(True, "ok")) as mock_acl, \
             mock.patch("enforcer.daemon.sync_slurm_partition", return_value=(True, "ok")), \
             mock.patch("enforcer.daemon.apply_slice_limits", return_value=(True, "ok")) as mock_slice, \
             mock.patch("enforcer.daemon.get_all_disk_quotas", return_value={"admin1": {"hard_kb": 100}, "alice": {"hard_kb": 100}, "bob": {"hard_kb": 100}}), \
             mock.patch("enforcer.daemon.get_active_loginctl_users", return_value=sessions), \
             mock.patch("enforcer.daemon.get_user_pids", side_effect=lambda u: pids_by_uid.get(u, [])), \
             mock.patch("enforcer.daemon.ensure_slurm_account_user", return_value=(True, "ok")), \
             mock.patch("enforcer.daemon.hard_reclaim_user", return_value={"gpu_termed": [], "gpu_killed": []}) as mock_reclaim, \
             mock.patch("enforcer.daemon.evict_unbooked_user", return_value={"leftover_count": 0}) as mock_evict, \
             mock.patch("enforcer.daemon.notify_user_ttys", return_value=0) as mock_tty, \
             mock.patch("enforcer.daemon.write_slurm_active_env") as mock_env:
            self.daemon.run_once()
            return mock_acl, mock_slice, mock_reclaim, mock_evict, mock_tty, mock_env

    def test_same_user_zero_gap_consecutive_booking_no_reclaim(self):
        base = int(time.time())
        r1_start, r1_end = base - 3600, base + 600
        r2_start, r2_end = r1_end, r1_end + 3600
        with db_mod.db_session(immediate=True) as conn:
            cur1 = conn.execute(
                """
                INSERT INTO reservations
                (username, start_ts, end_ts, purpose, status, requires_over48h, approved_by, created_at, updated_at)
                VALUES ('alice', ?, ?, 'seg1', 'active', 0, 'auto', ?, ?)
                """,
                (r1_start, r1_end, r1_start, r1_start),
            )
            r1_id = cur1.lastrowid
            cur2 = conn.execute(
                """
                INSERT INTO reservations
                (username, start_ts, end_ts, purpose, status, requires_over48h, approved_by, created_at, updated_at)
                VALUES ('alice', ?, ?, 'seg2', 'approved', 0, 'auto', ?, ?)
                """,
                (r2_start, r2_end, r1_start, r1_start),
            )
            r2_id = cur2.lastrowid

        gpu_busy = {"available": True, "util_percent": 80, "compute_apps": [{"pid": 100, "uid": 1001, "username": "alice"}]}
        self.daemon.last_active_user = "alice"
        self.daemon.last_active_res_id = r1_id
        self.daemon.last_poll_ts = base - 30

        # 10 min before R1 ends: Slurm end aligned to R2 end, pre_end_remind suppressed
        mock_acl, _, mock_reclaim, _, _, mock_env = self._run_tick_capture(base, gpu_busy)
        self.assertEqual(mock_reclaim.call_count, 0)
        self.assertEqual(mock_env.call_args.kwargs["active_username"], "alice")
        self.assertEqual(mock_env.call_args.kwargs["active_end_ts"], r2_end)
        self.assertEqual(mock_acl.call_args[0][0], "alice")
        with db_mod.db_session() as conn:
            w1 = conn.execute("SELECT warned_pre_end FROM reservations WHERE id=?", (r1_id,)).fetchone()["warned_pre_end"]
            w2 = conn.execute("SELECT warned_pre_start FROM reservations WHERE id=?", (r2_id,)).fetchone()["warned_pre_start"]
        self.assertEqual((w1, w2), (0, 0))

        # Exactly at R1 end / R2 start: seamless transition, zero reclaim, booking_continued logged
        self.daemon.last_poll_ts = r1_end - 30
        mock_acl, mock_slice, mock_reclaim, _, _, mock_env = self._run_tick_capture(r1_end, gpu_busy)
        self.assertEqual(mock_reclaim.call_count, 0)
        self.assertEqual(mock_env.call_args.kwargs["active_username"], "alice")
        self.assertEqual(mock_env.call_args.kwargs["active_end_ts"], r2_end)
        self.assertEqual(mock_acl.call_args[0][0], "alice")
        self.assertEqual(self.daemon.last_slice_applied.get(1001), "booked")
        with db_mod.db_session() as conn:
            s1 = conn.execute("SELECT status FROM reservations WHERE id=?", (r1_id,)).fetchone()["status"]
            s2 = conn.execute("SELECT status FROM reservations WHERE id=?", (r2_id,)).fetchone()["status"]
            cont_log = conn.execute(
                "SELECT detail FROM audit_logs WHERE action='booking_continued' AND actor='enforcer' AND target='alice'"
            ).fetchone()
        self.assertEqual((s1, s2), ("completed", "active"))
        self.assertIsNotNone(cont_log)
        self.assertIn(f"res#{r1_id} -> res#{r2_id}", cont_log["detail"])

        # 10 min before R2 ends: real pre_end_remind fires
        self.daemon.last_poll_ts = r2_end - 630
        self._run_tick_capture(r2_end - 600, gpu_busy)
        with db_mod.db_session() as conn:
            w2_end = conn.execute("SELECT warned_pre_end FROM reservations WHERE id=?", (r2_id,)).fetchone()["warned_pre_end"]
        self.assertEqual(w2_end, 1)

        # At R2 end: hard reclaim finally executes once
        self.daemon.last_poll_ts = r2_end - 30
        _, _, mock_reclaim, _, _, mock_env = self._run_tick_capture(r2_end, gpu_busy)
        self.assertEqual(mock_reclaim.call_count, 1)
        self.assertIsNone(mock_env.call_args.kwargs["active_username"])

    def test_same_user_5min_gap_bridged_and_3seg_chain(self):
        base = int(time.time())
        r1_start, r1_end = base - 1800, base
        r2_start, r2_end = r1_end + 300, r1_end + 3900      # exact 5 min (300s) gap
        r3_start, r3_end = r2_end + 180, r2_end + 3780      # 3 min (180s) gap
        with db_mod.db_session(immediate=True) as conn:
            r1_id = conn.execute(
                """
                INSERT INTO reservations
                (username, start_ts, end_ts, purpose, status, requires_over48h, approved_by, created_at, updated_at)
                VALUES ('alice', ?, ?, 's1', 'active', 0, 'auto', ?, ?)
                """,
                (r1_start, r1_end, r1_start, r1_start),
            ).lastrowid
            r2_id = conn.execute(
                """
                INSERT INTO reservations
                (username, start_ts, end_ts, purpose, status, requires_over48h, approved_by, created_at, updated_at)
                VALUES ('alice', ?, ?, 's2', 'approved', 0, 'auto', ?, ?)
                """,
                (r2_start, r2_end, r1_start, r1_start),
            ).lastrowid
            r3_id = conn.execute(
                """
                INSERT INTO reservations
                (username, start_ts, end_ts, purpose, status, requires_over48h, approved_by, created_at, updated_at)
                VALUES ('alice', ?, ?, 's3', 'approved', 0, 'auto', ?, ?)
                """,
                (r3_start, r3_end, r1_start, r1_start),
            ).lastrowid

        gpu_busy = {"available": True, "util_percent": 75, "compute_apps": [{"pid": 111, "uid": 1001, "username": "alice"}]}
        self.daemon.last_active_user = "alice"
        self.daemon.last_active_res_id = r1_id
        self.daemon.last_poll_ts = base - 30

        # Enter gap (now == r1_end): bridged, NO reclaim, ACL/slice/Slurm preserved, excluded from unbooked_sessions
        mock_acl, _, mock_reclaim, mock_evict, _, mock_env = self._run_tick_capture(
            r1_end + 10,
            gpu_busy,
            sessions={"alice": [{"user": "alice", "state": "active"}]},
        )
        self.assertEqual(mock_reclaim.call_count, 0)
        self.assertEqual(mock_evict.call_count, 0)
        self.assertEqual(mock_acl.call_args[0][0], "alice")
        self.assertEqual(mock_env.call_args.kwargs["active_username"], "alice")
        self.assertEqual(mock_env.call_args.kwargs["active_end_ts"], r3_end)
        self.assertEqual(self.daemon.last_slice_applied.get(1001), "booked")
        status_json = json.loads((self.run_dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(status_json["active_username"], "alice")
        self.assertTrue(status_json["active_is_bridged"])
        self.assertEqual(status_json["active_chain_end_ts"], r3_end)
        with db_mod.db_session() as conn:
            self.assertIsNone(
                conn.execute("SELECT username FROM unbooked_sessions WHERE username='alice'").fetchone()
            )

        # Telemetry during gap marks alice as is_booked=True
        usage = {
            "alice": {"uid": 1001, "mem_gb": 4.0, "mem_max_gb": 100.0, "cpu_usage_ns": 1000, "tasks": 2, "channels": ["SSH"], "has_session": True},
        }
        with mock.patch("enforcer.daemon.get_gpu_status", return_value=gpu_busy), \
             mock.patch("enforcer.daemon.apply_gpu_acls", return_value=(True, "ok")), \
             mock.patch("enforcer.daemon.get_system_stats", return_value={"cpu_count": 20, "load1": 1.0, "mem_total_gb": 120.0, "mem_used_gb": 10.0}), \
             mock.patch("enforcer.daemon.get_cpu_freq_ghz", return_value=2.0), \
             mock.patch("enforcer.daemon.get_host_sensors", return_value={}), \
             mock.patch("enforcer.daemon.read_proc_stat_totals", return_value=(100, 50)), \
             mock.patch("enforcer.daemon.get_all_user_slice_usage", return_value=usage):
            m_payload = self.daemon.collect_metrics_sample(now=r1_end + 60)
        alice_live = next(u for u in m_payload["users_live"] if u["username"] == "alice")
        self.assertTrue(alice_live["is_booked"])

        # R2 activates seamlessly
        self.daemon.last_poll_ts = r2_start - 30
        _, _, mock_reclaim, _, _, mock_env = self._run_tick_capture(r2_start, gpu_busy)
        self.assertEqual(mock_reclaim.call_count, 0)
        self.assertEqual(mock_env.call_args.kwargs["active_end_ts"], r3_end)

        # R2 -> R3 gap bridged, then R3 activates seamlessly
        self.daemon.last_poll_ts = r2_end - 30
        _, _, mock_reclaim, _, _, _ = self._run_tick_capture(r2_end + 30, gpu_busy)
        self.assertEqual(mock_reclaim.call_count, 0)
        self.daemon.last_poll_ts = r3_start - 30
        _, _, mock_reclaim, _, _, _ = self._run_tick_capture(r3_start, gpu_busy)
        self.assertEqual(mock_reclaim.call_count, 0)

        # R3 ends -> finally reclaimed
        self.daemon.last_poll_ts = r3_end - 30
        _, _, mock_reclaim, _, _, _ = self._run_tick_capture(r3_end, gpu_busy)
        self.assertEqual(mock_reclaim.call_count, 1)
        with db_mod.db_session() as conn:
            statuses = [
                conn.execute("SELECT status FROM reservations WHERE id=?", (rid,)).fetchone()["status"]
                for rid in (r1_id, r2_id, r3_id)
            ]
        self.assertEqual(statuses, ["completed", "completed", "completed"])

    def test_gap_over_5min_triggers_reclaim(self):
        base = int(time.time())
        r1_start, r1_end = base - 1800, base + 600
        r2_start, r2_end = r1_end + 301, r1_end + 3901  # 5 min 1 sec gap
        with db_mod.db_session(immediate=True) as conn:
            r1_id = conn.execute(
                """
                INSERT INTO reservations
                (username, start_ts, end_ts, purpose, status, requires_over48h, approved_by, created_at, updated_at)
                VALUES ('alice', ?, ?, 's1', 'active', 0, 'auto', ?, ?)
                """,
                (r1_start, r1_end, r1_start, r1_start),
            ).lastrowid
            conn.execute(
                """
                INSERT INTO reservations
                (username, start_ts, end_ts, purpose, status, requires_over48h, approved_by, created_at, updated_at)
                VALUES ('alice', ?, ?, 's2', 'approved', 0, 'auto', ?, ?)
                """,
                (r2_start, r2_end, r1_start, r1_start),
            )
        gpu_busy = {"available": True, "util_percent": 50, "compute_apps": [{"pid": 1, "uid": 1001, "username": "alice"}]}
        self.daemon.last_active_user = "alice"
        self.daemon.last_active_res_id = r1_id
        self.daemon.last_poll_ts = base - 30
        _, _, mock_reclaim, _, _, mock_env = self._run_tick_capture(base, gpu_busy)
        self.assertEqual(mock_reclaim.call_count, 0)
        self.assertEqual(mock_env.call_args.kwargs["active_end_ts"], r1_end)
        with db_mod.db_session() as conn:
            self.assertEqual(
                conn.execute("SELECT warned_pre_end FROM reservations WHERE id=?", (r1_id,)).fetchone()["warned_pre_end"],
                1,
            )

        self.daemon.last_poll_ts = r1_end - 30
        _, _, mock_reclaim, _, _, mock_env = self._run_tick_capture(r1_end, gpu_busy)
        self.assertEqual(mock_reclaim.call_count, 1)
        self.assertIsNone(mock_env.call_args.kwargs["active_username"])

    def test_different_user_and_intervening_user_stop_chain(self):
        base = int(time.time())
        r1_end = base + 100
        with db_mod.db_session(immediate=True) as conn:
            r1_id = conn.execute(
                """
                INSERT INTO reservations
                (username, start_ts, end_ts, purpose, status, requires_over48h, approved_by, created_at, updated_at)
                VALUES ('alice', ?, ?, 'a1', 'active', 0, 'auto', ?, ?)
                """,
                (base - 1800, r1_end, base - 1800, base - 1800),
            ).lastrowid
            # bob sits between alice and alice's second booking (within 5 min overall)
            conn.execute(
                """
                INSERT INTO reservations
                (username, start_ts, end_ts, purpose, status, requires_over48h, approved_by, created_at, updated_at)
                VALUES ('bob', ?, ?, 'b1', 'approved', 0, 'auto', ?, ?)
                """,
                (r1_end, r1_end + 120, base - 1800, base - 1800),
            )
            conn.execute(
                """
                INSERT INTO reservations
                (username, start_ts, end_ts, purpose, status, requires_over48h, approved_by, created_at, updated_at)
                VALUES ('alice', ?, ?, 'a2', 'approved', 0, 'auto', ?, ?)
                """,
                (r1_end + 120, r1_end + 3720, base - 1800, base - 1800),
            )
            chain_end, nxt = db_mod.get_contiguous_chain_end_ts(conn, "alice", r1_end, max_gap_sec=300, exclude_id=r1_id)
            self.assertEqual(chain_end, r1_end)
            self.assertIsNone(nxt)

        gpu_busy = {"available": True, "util_percent": 60, "compute_apps": [{"pid": 1, "uid": 1001, "username": "alice"}]}
        self.daemon.last_active_user = "alice"
        self.daemon.last_active_res_id = r1_id
        self.daemon.last_poll_ts = r1_end - 30
        _, _, mock_reclaim, _, _, mock_env = self._run_tick_capture(r1_end, gpu_busy)
        self.assertEqual(mock_reclaim.call_count, 1)
        self.assertEqual(mock_reclaim.call_args.kwargs["username"], "alice")
        self.assertEqual(mock_reclaim.call_args.kwargs["next_active_username"], "bob")
        self.assertEqual(mock_env.call_args.kwargs["active_username"], "bob")

    def test_pending_next_and_cancellations_do_not_bridge(self):
        base = int(time.time())
        r1_end = base
        # Case 1: unapproved pending_approval next booking does NOT bridge
        with db_mod.db_session(immediate=True) as conn:
            r1_id = conn.execute(
                """
                INSERT INTO reservations
                (username, start_ts, end_ts, purpose, status, requires_over48h, approved_by, created_at, updated_at)
                VALUES ('alice', ?, ?, 'a1', 'active', 0, 'auto', ?, ?)
                """,
                (base - 1800, r1_end, base - 1800, base - 1800),
            ).lastrowid
            conn.execute(
                """
                INSERT INTO reservations
                (username, start_ts, end_ts, purpose, status, requires_over48h, approved_by, created_at, updated_at)
                VALUES ('alice', ?, ?, 'a2-pend', 'pending_approval', 1, NULL, ?, ?)
                """,
                (r1_end, r1_end + 3600, base - 1800, base - 1800),
            )
        gpu_busy = {"available": True, "util_percent": 50, "compute_apps": []}
        self.daemon.last_active_user = "alice"
        self.daemon.last_active_res_id = r1_id
        self.daemon.last_poll_ts = base - 30
        _, _, mock_reclaim, _, _, _ = self._run_tick_capture(base, gpu_busy)
        self.assertEqual(mock_reclaim.call_count, 1)

        # Case 2: cancelling R2 during bridge gap triggers reclaim immediately
        r3_end = base + 1000
        with db_mod.db_session(immediate=True) as conn:
            conn.execute("DELETE FROM reservations")
            r3_id = conn.execute(
                """
                INSERT INTO reservations
                (username, start_ts, end_ts, purpose, status, requires_over48h, approved_by, created_at, updated_at)
                VALUES ('alice', ?, ?, 'r3', 'active', 0, 'auto', ?, ?)
                """,
                (base, r3_end, base, base),
            ).lastrowid
            r4_id = conn.execute(
                """
                INSERT INTO reservations
                (username, start_ts, end_ts, purpose, status, requires_over48h, approved_by, created_at, updated_at)
                VALUES ('alice', ?, ?, 'r4', 'approved', 0, 'auto', ?, ?)
                """,
                (r3_end + 240, r3_end + 3840, base, base),
            ).lastrowid
        self.daemon.last_active_user = "alice"
        self.daemon.last_active_res_id = r3_id
        self.daemon.last_poll_ts = r3_end - 10
        _, _, mock_reclaim, _, _, _ = self._run_tick_capture(r3_end + 20, gpu_busy)
        self.assertEqual(mock_reclaim.call_count, 0)
        with db_mod.db_session(immediate=True) as conn:
            conn.execute("UPDATE reservations SET status='cancelled' WHERE id=?", (r4_id,))
        self.daemon.last_poll_ts = r3_end + 20
        _, _, mock_reclaim, _, _, _ = self._run_tick_capture(r3_end + 50, gpu_busy)
        self.assertEqual(mock_reclaim.call_count, 1)

        # Case 3: manually cancelling R1 before R2 does NOT bridge R2
        r5_end = base + 5000
        with db_mod.db_session(immediate=True) as conn:
            conn.execute("DELETE FROM reservations")
            conn.execute(
                """
                INSERT INTO reservations
                (username, start_ts, end_ts, purpose, status, requires_over48h, approved_by, created_at, updated_at)
                VALUES ('alice', ?, ?, 'r5-cancel', 'cancelled', 0, 'auto', ?, ?)
                """,
                (base + 3000, r5_end, base, base),
            )
            conn.execute(
                """
                INSERT INTO reservations
                (username, start_ts, end_ts, purpose, status, requires_over48h, approved_by, created_at, updated_at)
                VALUES ('alice', ?, ?, 'r6', 'approved', 0, 'auto', ?, ?)
                """,
                (r5_end + 120, r5_end + 3720, base, base),
            )
        self.daemon.last_active_user = "alice"
        self.daemon.last_active_res_id = None
        self.daemon.last_poll_ts = r5_end
        _, _, mock_reclaim, _, _, mock_env = self._run_tick_capture(r5_end + 30, gpu_busy)
        self.assertEqual(mock_reclaim.call_count, 1)
        self.assertIsNone(mock_env.call_args.kwargs["active_username"])

    def test_idle_counter_carries_over_across_contiguous_chain(self):
        base = int(time.time())
        r1_end = base + 60
        with db_mod.db_session(immediate=True) as conn:
            r1_id = conn.execute(
                """
                INSERT INTO reservations
                (username, start_ts, end_ts, purpose, status, requires_over48h, approved_by, idle_seconds, warned_5h, created_at, updated_at)
                VALUES ('alice', ?, ?, 'i1', 'active', 0, 'auto', 19000, 1, ?, ?)
                """,
                (base - 20000, r1_end, base - 20000, base - 20000),
            ).lastrowid
            r2_id = conn.execute(
                """
                INSERT INTO reservations
                (username, start_ts, end_ts, purpose, status, requires_over48h, approved_by, created_at, updated_at)
                VALUES ('alice', ?, ?, 'i2', 'approved', 0, 'auto', ?, ?)
                """,
                (r1_end, r1_end + 7200, base - 20000, base - 20000),
            ).lastrowid

        gpu_idle = {"available": True, "util_percent": 0, "compute_apps": []}
        self.daemon.last_active_user = "alice"
        self.daemon.last_active_res_id = r1_id
        self.daemon.last_poll_ts = r1_end - 30
        _, _, mock_reclaim, _, _, _ = self._run_tick_capture(r1_end, gpu_idle)
        self.assertEqual(mock_reclaim.call_count, 0)
        with db_mod.db_session() as conn:
            r2 = conn.execute("SELECT status, idle_seconds, warned_5h FROM reservations WHERE id=?", (r2_id,)).fetchone()
        self.assertEqual((r2["status"], r2["idle_seconds"], r2["warned_5h"]), ("active", 19000, 1))

        # Active GPU resets idle_seconds to 0
        gpu_busy = {"available": True, "util_percent": 80, "compute_apps": [{"pid": 99, "uid": 1001, "username": "alice"}]}
        self.daemon.last_poll_ts = r1_end
        self._run_tick_capture(r1_end + 30, gpu_busy)
        with db_mod.db_session() as conn:
            r2_busy = conn.execute("SELECT idle_seconds, warned_5h FROM reservations WHERE id=?", (r2_id,)).fetchone()
        self.assertEqual((r2_busy["idle_seconds"], r2_busy["warned_5h"]), (0, 0))

    def test_enforcer_extends_slurm_jobs_when_chain_grows(self):
        base = int(time.time())
        r1_end = base + 3600
        r2_end = r1_end + 7200
        with db_mod.db_session(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO reservations
                (username, start_ts, end_ts, purpose, status, requires_over48h, approved_by, created_at, updated_at)
                VALUES ('alice', ?, ?, 's1', 'active', 0, 'auto', ?, ?)
                """,
                (base - 600, r1_end, base - 600, base - 600),
            )
            conn.execute(
                """
                INSERT INTO reservations
                (username, start_ts, end_ts, purpose, status, requires_over48h, approved_by, created_at, updated_at)
                VALUES ('alice', ?, ?, 's2', 'approved', 0, 'auto', ?, ?)
                """,
                (r1_end, r2_end, base, base),
            )
        self.daemon._last_slurm_chain = ("alice", r1_end)
        self.daemon.last_active_user = "alice"
        self.daemon.last_poll_ts = base - 30
        with mock.patch("enforcer.daemon.extend_slurm_user_jobs", return_value={"extended": [{"job_id": "42", "old_limit_min": 60, "new_limit_min": 180}], "errors": []}) as mock_ext:
            self._run_tick_capture(base, {"available": True, "util_percent": 50, "compute_apps": []})
        mock_ext.assert_called_once_with("alice", prev_end_ts=r1_end, new_end_ts=r2_end, now=base)
        with db_mod.db_session() as conn:
            row = conn.execute("SELECT target, detail FROM audit_logs WHERE action='slurm_job_extended'").fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["target"], "alice")
        self.assertIn("42", row["detail"])

    def test_admin_idle_jupyter_stopped_only_when_unbooked_and_idle(self):
        base = int(time.time())
        self.daemon._admin_jh_idle["admin1"] = (1000, 21580)
        self.daemon.last_poll_ts = base - 30
        # Active CPU burst resets idle timer -> NOT stopped
        with mock.patch("enforcer.daemon.get_running_jupyter_units_cpu", return_value={"admin1": ("jupyter-admin1-singleuser.service", 5_000_000_000)}), \
             mock.patch("enforcer.daemon.stop_user_jupyter_units", return_value=True) as mock_stop:
            self._run_tick_capture(base, {"available": True, "util_percent": 0, "compute_apps": []})
        self.assertEqual(mock_stop.call_count, 0)
        self.assertEqual(self.daemon._admin_jh_idle["admin1"][1], 0)

        # Idle past 6h while unbooked -> stopped & audited
        self.daemon._admin_jh_idle["admin1"] = (5_000_000_000, 21580)
        self.daemon.last_poll_ts = base
        with mock.patch("enforcer.daemon.get_running_jupyter_units_cpu", return_value={"admin1": ("jupyter-admin1-singleuser.service", 5_010_000_000)}), \
             mock.patch("enforcer.daemon.stop_user_jupyter_units", return_value=True) as mock_stop:
            self._run_tick_capture(base + 30, {"available": True, "util_percent": 0, "compute_apps": []})
        mock_stop.assert_called_once_with("admin1", 1000)
        with db_mod.db_session() as conn:
            self.assertIsNotNone(
                conn.execute("SELECT id FROM audit_logs WHERE action='admin_jupyter_idle_stopped' AND target='admin1'").fetchone()
            )

        # While admin is actively booked -> never stopped
        with db_mod.db_session(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO reservations
                (username, start_ts, end_ts, purpose, status, requires_over48h, approved_by, created_at, updated_at)
                VALUES ('admin1', ?, ?, 'adm', 'active', 0, 'auto', ?, ?)
                """,
                (base, base + 3600, base, base),
            )
        self.daemon._admin_jh_idle["admin1"] = (1000, 21590)
        self.daemon.last_poll_ts = base + 30
        with mock.patch("enforcer.daemon.get_running_jupyter_units_cpu", return_value={"admin1": ("jupyter-admin1-singleuser.service", 1000)}), \
             mock.patch("enforcer.daemon.stop_user_jupyter_units", return_value=True) as mock_stop:
            self._run_tick_capture(base + 60, {"available": True, "util_percent": 0, "compute_apps": []})
        self.assertEqual(mock_stop.call_count, 0)

    def test_telemetry_reuses_loginctl_and_adapts_sampling_interval(self):
        base = int(time.time())
        gpu_sample = {"available": True, "name": "NVIDIA GB10", "util_percent": 10, "mem_util_percent": 5, "temp_c": 40, "power_w": 6.0, "clock_mhz": 500, "compute_apps": []}
        touch_path = self.run_dir / "metrics.touch"
        if touch_path.exists():
            touch_path.unlink()
        sessions = {"admin1": [{"user": "admin1", "seat": "seat0", "state": "active"}]}

        with mock.patch("enforcer.daemon.get_active_loginctl_users", return_value=sessions) as mock_lc, \
             mock.patch("enforcer.daemon.get_gpu_status", return_value=gpu_sample), \
             mock.patch("enforcer.daemon.apply_gpu_acls", return_value=(True, "ok")) as mock_acl, \
             mock.patch("enforcer.daemon.get_system_stats", return_value={"cpu_count": 20, "load1": 0.5, "mem_total_gb": 120.0, "mem_used_gb": 10.0}), \
             mock.patch("enforcer.daemon.get_cpu_freq_ghz", return_value=2.0), \
             mock.patch("enforcer.daemon.get_host_sensors", return_value={}), \
             mock.patch("enforcer.daemon.read_proc_stat_totals", return_value=(100, 90)), \
             mock.patch("enforcer.daemon.get_all_user_slice_usage", return_value={}) as mock_usage:
            idle_payload = self.daemon.collect_metrics_sample(now=base)
        self.assertEqual(mock_lc.call_count, 1)
        self.assertEqual(mock_acl.call_args.kwargs["gui_users"], {"admin1"})
        self.assertEqual(mock_usage.call_args.kwargs["sessions_by_user"], sessions)
        self.assertEqual(idle_payload["interval_seconds"], 10)

        touch_path.write_text("", encoding="utf-8")
        os.utime(touch_path, (base, base))
        with mock.patch("enforcer.daemon.get_active_loginctl_users", return_value=sessions), \
             mock.patch("enforcer.daemon.get_gpu_status", return_value=gpu_sample), \
             mock.patch("enforcer.daemon.apply_gpu_acls", return_value=(True, "ok")), \
             mock.patch("enforcer.daemon.get_system_stats", return_value={"cpu_count": 20, "load1": 0.5, "mem_total_gb": 120.0, "mem_used_gb": 10.0}), \
             mock.patch("enforcer.daemon.get_cpu_freq_ghz", return_value=2.0), \
             mock.patch("enforcer.daemon.get_host_sensors", return_value={}), \
             mock.patch("enforcer.daemon.read_proc_stat_totals", return_value=(120, 100)), \
             mock.patch("enforcer.daemon.get_all_user_slice_usage", return_value={}):
            active_payload = self.daemon.collect_metrics_sample(now=base + 5)
        self.assertEqual(active_payload["interval_seconds"], 3)


    def test_metrics_store_10s_persistence_downsampling_and_retention(self):
        ms_mod.init_metrics_db()
        base = int(time.time())
        base = (base // 10) * 10

        # Insert 1500 simulated 10s samples (~4.16h) plus 2 expired samples older than 7 days
        ms_mod.record_metrics_sample({"ts": base - 8 * 86400, "cpu_pct": 1.0, "gpu_util": 1})
        ms_mod.record_metrics_sample({"ts": base - 7 * 86400 - 10, "cpu_pct": 2.0, "gpu_util": 2})

        start = base - 1500 * 10
        conn = ms_mod.get_metrics_conn()
        try:
            rows = []
            for i in range(1500):
                ts = start + i * 10
                gpu = 95 if i == 500 else (i % 50)
                cpu = round(10.0 + (i % 20), 1)
                rows.append((ts, cpu, 2.5, 0.5, 30.0, 36.0, 42.0, 35.0, None, 2100 + (i % 400), gpu, 10, 40.0 + (i % 15), 12.5 + (i % 20), 1200))
            conn.executemany(
                """
                INSERT OR REPLACE INTO metrics_samples (
                    ts, cpu_pct, cpu_freq_ghz, load1, mem_pct, mem_used_gb,
                    cpu_temp, nvme_temp, cpu_power, fan_rpm,
                    gpu_util, gpu_mem_util, gpu_temp, gpu_power, gpu_clock_mhz
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
        finally:
            conn.close()

        # Warm loader returns newest rows in ascending ts order
        recent = ms_mod.load_recent_metrics_samples(since_ts=base - 600, limit=15)
        self.assertEqual(len(recent), 15)
        self.assertLess(recent[0]["ts"], recent[-1]["ts"])

        # Raw query when raw_count <= max_points
        raw_res = ms_mod.query_metrics_history(base - 300, base, max_points=100, sample_interval_sec=10)
        self.assertEqual(raw_res["bucket_seconds"], 10)
        self.assertEqual(raw_res["raw_count"], raw_res["points_count"])
        self.assertEqual(raw_res["points"][0]["samples"], 1)

        # Downsampled query when raw_count > max_points preserves AVG and MAX peaks
        agg_res = ms_mod.query_metrics_history(start, base, max_points=120, sample_interval_sec=10)
        self.assertGreater(agg_res["bucket_seconds"], 10)
        self.assertLessEqual(agg_res["points_count"], 125)
        self.assertEqual(agg_res["raw_count"], 1500)
        self.assertEqual(agg_res["summary"]["gpu_util_max"], 95)
        self.assertEqual(max(p["gpu_util_max"] for p in agg_res["points"]), 95)
        self.assertGreater(agg_res["db_coverage"]["db_size_bytes"], 0)

        # Retention pruning deletes expired >7d rows only
        deleted = ms_mod.prune_metrics_history(now=base, retention_days=7)
        self.assertEqual(deleted, 2)
        post = ms_mod.query_metrics_history(start, base, max_points=120, sample_interval_sec=10)
        self.assertEqual(post["db_coverage"]["total_samples"], 1500)

    def test_enforcer_persists_history_at_10s_bucket_cadence_and_warms_on_restart(self):
        base = (int(time.time()) // 10) * 10
        gpu_sample = {"available": True, "name": "NVIDIA GB10", "util_percent": 33, "mem_util_percent": 12, "temp_c": 48, "power_w": 18.5, "clock_mhz": 900, "compute_apps": []}
        with mock.patch("enforcer.daemon.get_active_loginctl_users", return_value={}), \
             mock.patch("enforcer.daemon.get_gpu_status", return_value=gpu_sample), \
             mock.patch("enforcer.daemon.apply_gpu_acls", return_value=(True, "ok")), \
             mock.patch("enforcer.daemon.get_system_stats", return_value={"cpu_count": 20, "load1": 1.0, "mem_total_gb": 120.0, "mem_used_gb": 24.0}), \
             mock.patch("enforcer.daemon.get_cpu_freq_ghz", return_value=2.4), \
             mock.patch("enforcer.daemon.get_host_sensors", return_value={"cpu_temp_c": 45.0, "nvme_temp_c": 36.0, "cpu_power_w": None, "fan_rpm": 2200}), \
             mock.patch("enforcer.daemon.read_proc_stat_totals", return_value=(1000, 800)), \
             mock.patch("enforcer.daemon.get_all_user_slice_usage", return_value={}):
            self.daemon.collect_metrics_sample(now=base + 1)
            self.daemon.collect_metrics_sample(now=base + 4)   # same 10s bucket -> skipped
            self.daemon.collect_metrics_sample(now=base + 7)   # same 10s bucket -> skipped
            self.daemon.collect_metrics_sample(now=base + 10)  # next 10s bucket -> persisted
            self.daemon.collect_metrics_sample(now=base + 20)  # next 10s bucket -> persisted

        res = ms_mod.query_metrics_history(base, base + 30, max_points=100, sample_interval_sec=10)
        self.assertEqual(res["raw_count"], 3)
        self.assertEqual([p["ts"] for p in res["points"]], [base + 1, base + 10, base + 20])
        self.assertEqual(len(self.daemon._metrics_history), 5)

        # New daemon instance warms in-memory ring buffer from metrics.db
        restarted = EnforcerDaemon()
        self.assertEqual(len(restarted._metrics_history), 3)
        self.assertEqual(restarted._metrics_history[-1]["gpu_util"], 33)

    def test_reservation_actual_bounds_backfill_and_early_end_tracking(self):
        # Create a legacy-like DB scenario missing actual_start_ts / actual_end_ts / end_reason
        base = int(time.time())
        with db_mod.db_session(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO reservations
                (username, start_ts, end_ts, purpose, status, requires_over48h, approved_by, actual_start_ts, actual_end_ts, end_reason, created_at, updated_at)
                VALUES
                  ('alice', ?, ?, 'done', 'completed', 0, 'auto', NULL, NULL, '', ?, ?),
                  ('alice', ?, ?, 'idle', 'cancelled_idle', 0, 'auto', NULL, NULL, '', ?, ?),
                  ('alice', ?, ?, 'early', 'cancelled', 0, 'auto', NULL, NULL, '', ?, ?),
                  ('alice', ?, ?, 'unused', 'cancelled', 0, 'auto', NULL, NULL, '', ?, ?)
                """,
                (
                    base - 20000, base - 16400, base - 20000, base - 16400,
                    base - 14000, base - 6800, base - 14000, base - 10400,
                    base - 6000, base - 2400, base - 6000, base - 4200,
                    base - 2000, base + 1600, base - 2000, base - 1900,
                ),
            )
            early_id = conn.execute("SELECT id FROM reservations WHERE purpose='early'").fetchone()["id"]
            unused_id = conn.execute("SELECT id FROM reservations WHERE purpose='unused'").fetchone()["id"]
            db_mod.log_audit(conn, "alice", "reservation_cancel", f"res#{early_id}", "owner=alice was_active=True")
            db_mod.log_audit(conn, "alice", "reservation_cancel", f"res#{unused_id}", "owner=alice was_active=False")

        # Re-run idempotent init_db backfill
        db_mod.init_db(cfg_mod.load_config(force_reload=True))
        with db_mod.db_session() as conn:
            rows = {r["purpose"]: dict(r) for r in conn.execute("SELECT * FROM reservations").fetchall()}

        self.assertEqual(rows["done"]["actual_start_ts"], base - 20000)
        self.assertEqual(rows["done"]["actual_end_ts"], base - 16400)
        self.assertEqual(rows["done"]["end_reason"], "completed")

        self.assertEqual(rows["idle"]["actual_start_ts"], base - 14000)
        self.assertEqual(rows["idle"]["actual_end_ts"], base - 10400)
        self.assertEqual(rows["idle"]["end_reason"], "gpu_idle_reclaim")

        self.assertEqual(rows["early"]["actual_start_ts"], base - 6000)
        self.assertEqual(rows["early"]["actual_end_ts"], base - 4200)
        self.assertEqual(rows["early"]["end_reason"], "user_early_end")

        self.assertIsNone(rows["unused"]["actual_start_ts"])
        self.assertIsNone(rows["unused"]["actual_end_ts"])

        # Enrich helper uses actual bounds for early-ended rows
        enr = db_mod.enrich_reservation_display_bounds(rows["early"])
        self.assertEqual(enr["display_start_ts"], base - 6000)
        self.assertEqual(enr["display_end_ts"], base - 4200)
        self.assertEqual(enr["actual_duration_sec"], 1800)
        self.assertTrue(enr["is_early_ended"])


@unittest.skipUnless(HAS_WEB, "fastapi/uvicorn not installed in this Python environment")
class TestWebAPI(IsolatedEnvMixin, unittest.TestCase):
    def setUp(self):
        self._setup_isolated_env()
        from app import main as app_main
        self.app_main = app_main
        self.app_main._login_limiter = self.app_main._LoginRateLimiter()
        db_mod.init_db(cfg_mod.load_config(force_reload=True))

        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        self.port = sock.getsockname()[1]
        sock.close()

        self.server = uvicorn.Server(
            uvicorn.Config(self.app_main.app, host="127.0.0.1", port=self.port, log_level="error")
        )
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        deadline = time.time() + 5.0
        while not self.server.started and time.time() < deadline:
            time.sleep(0.05)

    def tearDown(self):
        self.server.should_exit = True
        self.thread.join(timeout=5.0)
        self._teardown_isolated_env()

    def _req(self, method, path, body=None, cookie=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Content-Type": "application/json"}
        if cookie:
            headers["Cookie"] = cookie
        data = json.dumps(body).encode("utf-8") if body is not None else None
        conn.request(method, path, body=data, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8")
        set_cookies = resp.headers.get_all("Set-Cookie") or []
        set_cookie = next(
            (sc for sc in set_cookies if "Max-Age=0" not in sc and '=""' not in sc),
            set_cookies[0] if set_cookies else None,
        )
        conn.close()
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = raw
        return resp.status, parsed, set_cookie

    def _login(self, username):
        with mock.patch.object(self.app_main, "pam_authenticate_user", return_value=True):
            status, _, sc = self._req("POST", "/api/login", {"username": username, "password": "secret"})
        self.assertEqual(status, 200)
        return sc.split(";", 1)[0]

    def _req_raw(self, method, path, body=None, cookie=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Content-Type": "application/json"}
        if cookie:
            headers["Cookie"] = cookie
        data = json.dumps(body).encode("utf-8") if body is not None else None
        conn.request(method, path, body=data, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8")
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        conn.close()
        return resp.status, raw, resp_headers

    def test_public_info_and_index_no_cache(self):
        st, raw_html, headers = self._req_raw("GET", "/")
        self.assertEqual(st, 200)
        self.assertEqual(headers.get("cache-control"), "no-cache")
        self.assertIn("当前预约人员", raw_html)
        self.assertIn("个人磁盘空间", raw_html)
        self.assertIn("性能监控", raw_html)
        self.assertIn("dt-picker-popover", raw_html)
        self.assertIn("dt-picker-confirm", raw_html)
        self.assertIn("modal-edit-display-name", raw_html)
        self.assertIn("modal-edit-user-groups", raw_html)
        self.assertIn("sparkusers", raw_html)
        self.assertNotIn('type="datetime-local"', raw_html)
        idx_pw = raw_html.index('id="btn-self-password"')
        idx_doc = raw_html.index('id="btn-doc-download"')
        idx_out = raw_html.index('id="btn-logout"')
        self.assertLess(idx_pw, idx_doc)
        self.assertLess(idx_doc, idx_out)

        st2, info, _ = self._req("GET", "/api/public-info")
        self.assertEqual(st2, 200)
        self.assertEqual(info["policy"]["max_booking_hours_normal"], 48)
        self.assertEqual(info["policy"]["max_advance_days"], 14)
        self.assertEqual(info["policy"]["unbooked_login_max_minutes"], 360)
        self.assertEqual(info["quotas"]["booked"]["cpu_quota"], "1600%")
        self.assertEqual(info["quotas"]["booked"]["memory_max"], "100G")
        self.assertEqual(info["quotas"]["default_disk_quota_gb"], 300)
        self.assertNotIn("initial_admins", info["policy"])

    def test_health_login_rate_limit_and_root_blocked(self):
        st, data, _ = self._req("GET", "/api/health")
        self.assertEqual((st, data), (200, {"ok": True}))

        # 10 failed logins -> 11th returns 429
        with mock.patch.object(self.app_main, "pam_authenticate_user", return_value=False):
            for _ in range(10):
                st, _, _ = self._req("POST", "/api/login", {"username": "alice", "password": "wrong"})
                self.assertEqual(st, 401)
            st, _, _ = self._req("POST", "/api/login", {"username": "alice", "password": "wrong"})
            self.assertEqual(st, 429)

        admin_cookie = self._login("admin1")
        st, _, _ = self._req("POST", "/api/admin/users/root/password", {"password": "newpassword"}, admin_cookie)
        self.assertEqual(st, 404)
        st, _, _ = self._req("POST", "/api/admin/users/root/quota", {"disk_quota_gb": 100}, admin_cookie)
        self.assertEqual(st, 404)

    def test_reservation_over48h_approve_and_lock_cancels_bookings(self):
        alice_cookie = self._login("alice")
        admin_cookie = self._login("admin1")
        now = int(time.time())

        with mock.patch.object(self.app_main, "trigger_enforcer_sync", return_value=True), \
             mock.patch.object(self.app_main, "set_user_locked", return_value=(True, "ok")), \
             mock.patch.object(self.app_main, "get_all_disk_quotas", return_value={}), \
             mock.patch.object(self.app_main, "get_slurm_queue", return_value=[]):
            # Immediate 2h booking succeeds as active
            st, data, _ = self._req("POST", "/api/reservations", {"start_ts": now, "end_ts": now + 7200, "purpose": "run1"}, alice_cookie)
            self.assertEqual(st, 200)
            self.assertEqual(data["reservation"]["status"], "active")
            res1_id = data["reservation"]["id"]

            # Overlapping booking -> 409
            st, _, _ = self._req("POST", "/api/reservations", {"start_ts": now + 1800, "end_ts": now + 5400}, alice_cookie)
            self.assertEqual(st, 409)

            # Over 48h without double confirm -> 409 requires_double_confirm
            st, data, _ = self._req("POST", "/api/reservations", {"start_ts": now + 10000, "end_ts": now + 10000 + 50 * 3600}, alice_cookie)
            self.assertEqual(st, 409)
            self.assertTrue(data["requires_double_confirm"])

            # Over 48h with double confirm -> pending_approval
            st, data, _ = self._req(
                "POST",
                "/api/reservations",
                {"start_ts": now + 10000, "end_ts": now + 10000 + 50 * 3600, "confirm_step1": True, "confirm_step2": True},
                alice_cookie,
            )
            self.assertEqual(st, 200)
            self.assertEqual(data["reservation"]["status"], "pending_approval")
            pending_id = data["reservation"]["id"]

            # Duplicate overlapping pending request -> 409
            st, _, _ = self._req(
                "POST",
                "/api/reservations",
                {"start_ts": now + 12000, "end_ts": now + 12000 + 50 * 3600, "confirm_step1": True, "confirm_step2": True},
                alice_cookie,
            )
            self.assertEqual(st, 409)

            # Approve pending request
            st, data, _ = self._req("POST", f"/api/admin/reservations/{pending_id}/approve", {}, admin_cookie)
            self.assertEqual(st, 200)
            self.assertEqual(data["status"], "approved")

            # Locking alice cancels active & approved bookings
            st, data, _ = self._req("POST", "/api/admin/users/alice/lock", {"disabled": True}, admin_cookie)
            self.assertEqual(st, 200)
            self.assertTrue(data["was_active"])

            with db_mod.db_session() as conn:
                s1 = conn.execute("SELECT status FROM reservations WHERE id=?", (res1_id,)).fetchone()["status"]
                s2 = conn.execute("SELECT status FROM reservations WHERE id=?", (pending_id,)).fetchone()["status"]
            self.assertEqual((s1, s2), ("cancelled", "cancelled"))

            # Overview still loads cleanly for admin
            st, ov, _ = self._req("GET", "/api/overview", cookie=admin_cookie)
            self.assertEqual(st, 200)
            self.assertIsNone(ov["active_reservation"])

    def test_overview_uses_readonly_gpu_snapshot_never_nvidia_smi(self):
        alice_cookie = self._login("alice")
        cached_gpu = {"available": True, "name": "Cached GB10", "util_percent": 42, "compute_apps": []}
        status_path = self.run_dir / "status.json"
        status_path.write_text(
            json.dumps({"updated_at": int(time.time()), "gpu": cached_gpu}),
            encoding="utf-8",
        )
        with mock.patch.object(sysops_mod, "get_gpu_status", side_effect=AssertionError("web must never call nvidia-smi")), \
             mock.patch.object(self.app_main, "get_all_disk_quotas", return_value={}), \
             mock.patch.object(self.app_main, "get_slurm_queue", return_value=[]):
            st, ov, _ = self._req("GET", "/api/overview", cookie=alice_cookie)
        self.assertEqual(st, 200)
        self.assertEqual(ov["gpu"], cached_gpu)

        # Stale snapshot -> safe degraded snapshot without calling nvidia-smi
        status_path.write_text(
            json.dumps({"updated_at": int(time.time()) - 300, "gpu": cached_gpu}),
            encoding="utf-8",
        )
        with mock.patch.object(sysops_mod, "get_gpu_status", side_effect=AssertionError("web must never call nvidia-smi")), \
             mock.patch.object(self.app_main, "get_all_disk_quotas", return_value={}), \
             mock.patch.object(self.app_main, "get_slurm_queue", return_value=[]):
            st, ov_stale, _ = self._req("GET", "/api/overview", cookie=alice_cookie)
        self.assertEqual(st, 200)
        self.assertFalse(ov_stale["gpu"]["available"])

        # Missing snapshot -> safe degraded snapshot without calling nvidia-smi
        status_path.unlink()
        with mock.patch.object(sysops_mod, "get_gpu_status", side_effect=AssertionError("web must never call nvidia-smi")), \
             mock.patch.object(self.app_main, "get_all_disk_quotas", return_value={}), \
             mock.patch.object(self.app_main, "get_slurm_queue", return_value=[]):
            st, ov_miss, _ = self._req("GET", "/api/overview", cookie=alice_cookie)
        self.assertEqual(st, 200)
        self.assertFalse(ov_miss["gpu"]["available"])

    def test_metrics_endpoint_role_isolation_and_history_filter(self):
        now = int(time.time())
        metrics_path = self.run_dir / "metrics.json"
        metrics_path.write_text(
            json.dumps({
                "updated_at": now,
                "interval_seconds": 3,
                "hardware": {"cpu_count": 20, "mem_total_gb": 120.0, "gpu_name": "NVIDIA GB10", "cpu_power_supported": False},
                "latest": {"ts": now, "cpu_pct": 12.5, "gpu_util": 5, "gpu_power": 6.2},
                "history": [
                    {"ts": now - 600, "cpu_pct": 1.0, "gpu_util": 0},
                    {"ts": now - 60, "cpu_pct": 8.0, "gpu_util": 2},
                    {"ts": now, "cpu_pct": 12.5, "gpu_util": 5},
                ],
                "users_live": [
                    {"username": "alice", "uid": 1001, "role": "user", "online": True, "cpu_cores": 1.5, "cpu_pct": 7.5, "mem_gb": 1.2, "mem_max_gb": 100.0, "tasks": 4, "gpu_procs": 1, "channels": ["SSH"]},
                    {"username": "bob", "uid": 1002, "role": "user", "online": False, "cpu_cores": 0.0, "cpu_pct": 0.0, "mem_gb": 0.0, "mem_max_gb": 1.0, "tasks": 0, "gpu_procs": 0, "channels": []},
                ],
            }),
            encoding="utf-8",
        )
        alice_cookie = self._login("alice")
        admin_cookie = self._login("admin1")

        st, data_user, _ = self._req("GET", "/api/metrics?minutes=5", cookie=alice_cookie)
        self.assertEqual(st, 200)
        self.assertEqual(len(data_user["history"]), 2)
        self.assertNotIn("users_live", data_user)
        self.assertTrue((self.run_dir / "metrics.touch").exists())

        st, data_admin, _ = self._req("GET", "/api/metrics?minutes=5", cookie=admin_cookie)
        self.assertEqual(st, 200)
        self.assertEqual(len(data_admin["history"]), 2)
        self.assertIn("users_live", data_admin)

        st, _, _ = self._req("GET", "/api/admin/online-users", cookie=alice_cookie)
        self.assertEqual(st, 403)
        st, ou, _ = self._req("GET", "/api/admin/online-users", cookie=admin_cookie)
        self.assertEqual(st, 200)
        self.assertEqual(ou["summary"]["online_count"], 1)
        self.assertEqual(ou["items"][0]["username"], "alice")

    def test_audit_summary_grouped_by_actor_and_detail_lookup(self):
        alice_cookie = self._login("alice")
        admin_cookie = self._login("admin1")

        now = int(time.time())
        with db_mod.db_session(immediate=True) as conn:
            conn.execute("INSERT INTO audit_logs (ts, actor, action, target, detail) VALUES (?, 'alice', 'reservation_create', 'res#1', 'd1')", (now - 300,))
            conn.execute("INSERT INTO audit_logs (ts, actor, action, target, detail) VALUES (?, 'alice', 'web_login', 'alice', '')", (now - 200,))
            conn.execute("INSERT INTO audit_logs (ts, actor, action, target, detail) VALUES (?, 'enforcer', 'hard_reclaim', 'bob', 'done')", (now + 10,))
            conn.execute("INSERT INTO audit_logs (ts, actor, action, target, detail) VALUES (?, 'admin1', 'reservation_approve', 'res#1', 'ok')", (now + 20,))

        st, _, _ = self._req("GET", "/api/admin/audit/summary", cookie=alice_cookie)
        self.assertEqual(st, 403)
        st, _, _ = self._req("GET", "/api/admin/audit/by-actor/alice", cookie=alice_cookie)
        self.assertEqual(st, 403)

        st, summ, _ = self._req("GET", "/api/admin/audit/summary", cookie=admin_cookie)
        self.assertEqual(st, 200)
        actors = [it["actor"] for it in summ["items"]]
        self.assertEqual(actors[0], "admin1")
        self.assertEqual(actors[1], "enforcer")
        self.assertEqual(actors[2], "alice")
        alice_row = next(it for it in summ["items"] if it["actor"] == "alice")
        self.assertEqual(alice_row["total_count"], 3)  # 2 inserted + 1 web_login from _login("alice")

        st, det, _ = self._req("GET", "/api/admin/audit/by-actor/alice", cookie=admin_cookie)
        self.assertEqual(st, 200)
        self.assertTrue(all(it["actor"] == "alice" for it in det["items"]))
        self.assertEqual(len(det["items"]), 3)

    def test_reservation_window_forbids_past_and_beyond_14_days(self):
        alice_cookie = self._login("alice")
        now = int(time.time())
        with mock.patch.object(self.app_main, "trigger_enforcer_sync", return_value=True):
            # Past start time (>2 min ago) rejected
            st, d, _ = self._req("POST", "/api/reservations", {"start_ts": now - 180, "end_ts": now + 3600}, alice_cookie)
            self.assertEqual(st, 400)
            self.assertIn("当前系统时间之前", d["detail"])

            # Within silent 2-min grace (90s ago, no conflict) accepted as active
            st, d, _ = self._req("POST", "/api/reservations", {"start_ts": now - 90, "end_ts": now + 3600}, alice_cookie)
            self.assertEqual(st, 200)
            self.assertEqual(d["reservation"]["status"], "active")

            # End beyond 14 days rejected
            st, d, _ = self._req("POST", "/api/reservations", {"start_ts": now + 13 * 86400, "end_ts": now + 14 * 86400 + 3600}, alice_cookie)
            self.assertEqual(st, 400)
            self.assertIn("14 天", d["detail"])

            # Start beyond 14 days rejected
            st, d, _ = self._req("POST", "/api/reservations", {"start_ts": now + 14 * 86400 + 60, "end_ts": now + 14 * 86400 + 7200}, alice_cookie)
            self.assertEqual(st, 400)
            self.assertIn("14 天", d["detail"])

            # Within 14 days accepted
            st, d, _ = self._req("POST", "/api/reservations", {"start_ts": now + 14 * 86400 - 3600, "end_ts": now + 14 * 86400 - 300}, alice_cookie)
            self.assertEqual(st, 200)
            self.assertEqual(d["reservation"]["status"], "approved")

            # Reservation list includes display_name field
            st, lst, _ = self._req("GET", f"/api/reservations?start_ts={now - 3600}&end_ts={now + 15 * 86400}", cookie=alice_cookie)
            self.assertEqual(st, 200)
            self.assertTrue(len(lst["items"]) >= 2)
            self.assertIn("display_name", lst["items"][0])

    def test_admin_display_name_create_update_and_propagation(self):
        alice_cookie = self._login("alice")
        bob_cookie = self._login("bob")
        admin_cookie = self._login("admin1")

        # Non-admin denied; root blocked
        st, _, _ = self._req("POST", "/api/admin/users/alice/display-name", {"display_name": "Nope"}, alice_cookie)
        self.assertEqual(st, 403)
        st, _, _ = self._req("POST", "/api/admin/users/root/display-name", {"display_name": "Nope"}, admin_cookie)
        self.assertEqual(st, 404)

        # Create user with distinct display nickname
        with mock.patch.object(self.app_main, "create_linux_user", return_value=(True, "ok", 1010)), \
             mock.patch.object(self.app_main, "apply_slice_limits", return_value=(True, "ok")), \
             mock.patch.object(self.app_main, "trigger_enforcer_sync", return_value=True):
            st, cu, _ = self._req(
                "POST",
                "/api/admin/users",
                {"username": "charlie", "password": "password123", "display_name": "实验室张三", "disk_quota_gb": 300},
                admin_cookie,
            )
        self.assertEqual(st, 200)
        self.assertEqual(cu["username"], "charlie")
        self.assertEqual(cu["display_name"], "实验室张三")

        # Too long (>64 chars) rejected
        st, _, _ = self._req("POST", "/api/admin/users/alice/display-name", {"display_name": "A" * 65}, admin_cookie)
        self.assertEqual(st, 400)

        # Update existing user's display nickname
        with mock.patch.object(self.app_main, "trigger_enforcer_sync", return_value=True):
            st, upd, _ = self._req("POST", "/api/admin/users/alice/display-name", {"display_name": "  AAAAAA  "}, admin_cookie)
        self.assertEqual(st, 200)
        self.assertEqual(upd["display_name"], "AAAAAA")

        with db_mod.db_session() as conn:
            u = db_mod.get_user_meta(conn, "alice")
            self.assertEqual(u["display_name"], "AAAAAA")
            audit = conn.execute(
                "SELECT action, target, detail FROM audit_logs WHERE action='user_display_name_update' AND target='alice' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            self.assertIsNotNone(audit)
            self.assertIn("AAAAAA", audit["detail"])

        now = int(time.time())
        with mock.patch.object(self.app_main, "trigger_enforcer_sync", return_value=True), \
             mock.patch.object(self.app_main, "get_all_disk_quotas", return_value={}), \
             mock.patch.object(self.app_main, "get_slurm_queue", return_value=[]):
            st, _, _ = self._req("POST", "/api/reservations", {"start_ts": now, "end_ts": now + 7200, "purpose": "nick-test"}, alice_cookie)
            self.assertEqual(st, 200)

            # Overview reflects active_reservation.display_name & me.display_name
            st, ov, _ = self._req("GET", "/api/overview", cookie=alice_cookie)
            self.assertEqual(st, 200)
            self.assertEqual(ov["me"]["display_name"], "AAAAAA")
            self.assertEqual(ov["active_reservation"]["display_name"], "AAAAAA")

            # Reservations list returns display_name
            st, lst, _ = self._req("GET", f"/api/reservations?start_ts={now - 3600}&end_ts={now + 86400}", cookie=bob_cookie)
            self.assertEqual(st, 200)
            self.assertEqual(lst["items"][0]["display_name"], "AAAAAA")

            # Conflict detail uses display nickname
            st, cf, _ = self._req("POST", "/api/reservations", {"start_ts": now + 600, "end_ts": now + 3600}, bob_cookie)
            self.assertEqual(st, 409)
            self.assertIn("AAAAAA", cf["detail"])

            # Over-48h pending list includes display_name
            st, _, _ = self._req(
                "POST",
                "/api/reservations",
                {"start_ts": now + 10000, "end_ts": now + 10000 + 50 * 3600, "confirm_step1": True, "confirm_step2": True},
                alice_cookie,
            )
            self.assertEqual(st, 200)
            st, pend, _ = self._req("GET", "/api/admin/pending", cookie=admin_cookie)
            self.assertEqual(st, 200)
            alice_pend = next(p for p in pend["items"] if p["username"] == "alice")
            self.assertEqual(alice_pend["display_name"], "AAAAAA")

        # Empty string resets display_name back to username
        with mock.patch.object(self.app_main, "trigger_enforcer_sync", return_value=True):
            st, rst, _ = self._req("POST", "/api/admin/users/alice/display-name", {"display_name": "   "}, admin_cookie)
        self.assertEqual(st, 200)
        self.assertEqual(rst["display_name"], "alice")

    def test_csrf_security_headers_cookie_path_and_token_revocation(self):
        # Security headers & Cookie Path=/api
        with mock.patch.object(self.app_main, "pam_authenticate_user", return_value=True):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            conn.request("POST", "/api/login", body=json.dumps({"username": "alice", "password": "pw"}), headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            resp.read()
            headers = {k.lower(): v for k, v in resp.getheaders()}
            conn.close()
        self.assertEqual(resp.status, 200)
        self.assertEqual(headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(headers.get("x-frame-options"), "DENY")
        self.assertEqual(headers.get("referrer-policy"), "same-origin")
        sc = headers.get("set-cookie", "")
        self.assertIn("Path=/api", sc)
        alice_cookie = sc.split(";", 1)[0]

        # Cross-port Origin, null Origin, same-site Sec-Fetch-Site, and text/plain form body rejected
        bad_cases = [
            ({"Origin": f"http://127.0.0.1:8000", "Content-Type": "application/json"}, 403),
            ({"Origin": "null", "Content-Type": "application/json"}, 403),
            ({"Sec-Fetch-Site": "same-site", "Content-Type": "application/json"}, 403),
            ({"Content-Type": "text/plain"}, 415),
        ]
        for extra_headers, expected_status in bad_cases:
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            h = {"Cookie": alice_cookie, **extra_headers}
            conn.request("POST", "/api/logout", body="{}", headers=h)
            resp = conn.getresponse()
            resp.read()
            conn.close()
            self.assertEqual(resp.status, expected_status, f"failed for {extra_headers}")

        # Password reset revokes existing session token via token_version
        admin_cookie = self._login("admin1")
        with mock.patch.object(self.app_main, "set_user_password", return_value=(True, "ok")):
            st, _, _ = self._req("POST", "/api/admin/users/alice/password", {"password": "newpassword1"}, admin_cookie)
        self.assertEqual(st, 200)
        st, _, _ = self._req("GET", "/api/me", cookie=alice_cookie)
        self.assertEqual(st, 401)

        # Loopback failures for one account do not block another valid account after 25 fails
        limiter = self.app_main._LoginRateLimiter()
        for _ in range(30):
            limiter.record_failure("127.0.0.1", "alice")
        self.assertFalse(limiter.is_allowed("127.0.0.1", "alice"))
        self.assertTrue(limiter.is_allowed("127.0.0.1", "bob"))

        # Empty admins table does not throw IndexError on role/lock checks
        with db_mod.db_session(immediate=True) as conn:
            conn.execute("UPDATE users_meta SET role='user' WHERE username='admin1'")
            self.assertEqual(db_mod.list_admins(conn), [])
            remaining = [a for a in db_mod.list_admins(conn) if a["username"] != "admin1"]
            self.assertEqual(remaining, [])

    def test_new_user_immediate_login_self_password_and_multi_cookie(self):
        admin_cookie = self._login("admin1")

        # Seed prior rate-limit failures for new user before creation
        for _ in range(12):
            self.app_main._login_limiter.record_failure("127.0.0.1", "freshu")
        self.assertFalse(self.app_main._login_limiter.is_allowed("127.0.0.1", "freshu"))

        # Admin creates user (with deferred conda)
        with mock.patch.object(self.app_main, "create_linux_user", return_value=(True, "ok", 1030)) as mock_cu, \
             mock.patch.object(self.app_main, "apply_slice_limits", return_value=(True, "ok")), \
             mock.patch.object(self.app_main, "trigger_enforcer_sync", return_value=True), \
             mock.patch.object(self.app_main, "conda_provisioning_available", return_value=False):
            st, cu, _ = self._req(
                "POST",
                "/api/admin/users",
                {
                    "username": "freshu",
                    "password": "InitPassword1",
                    "display_name": "新生测试",
                    "disk_quota_gb": 300,
                    "force_change_pw": True,
                },
                admin_cookie,
            )
        self.assertEqual(st, 200)
        self.assertTrue(cu["ready_to_login"])
        self.assertFalse(mock_cu.call_args.kwargs["provision_conda"])
        self.assertTrue(self.app_main._login_limiter.is_allowed("127.0.0.1", "freshu"))

        # New user immediately logs in with expired password -> must_change_password=True
        with mock.patch.object(self.app_main, "pam_authenticate_user", return_value=True), \
             mock.patch.object(self.app_main, "is_password_expired", return_value=True):
            st, lg, sc = self._req("POST", "/api/login", {"username": "freshu", "password": "InitPassword1"})
        self.assertEqual(st, 200)
        self.assertTrue(lg["user"]["must_change_password"])
        old_cookie = sc.split(";", 1)[0]

        with mock.patch.object(self.app_main, "is_password_expired", return_value=True):
            st, me_resp, _ = self._req("GET", "/api/me", cookie=old_cookie)
        self.assertEqual(st, 200)
        self.assertTrue(me_resp["user"]["must_change_password"])

        # Self change password rotates token_version and clears expired flag
        with mock.patch.object(self.app_main, "pam_authenticate_user", return_value=True), \
             mock.patch.object(self.app_main, "set_user_password", return_value=(True, "ok")):
            st, cpw, new_sc = self._req(
                "POST",
                "/api/me/password",
                {"old_password": "InitPassword1", "new_password": "NewPassword2"},
                old_cookie,
            )
        self.assertEqual(st, 200)
        self.assertFalse(cpw["must_change_password"])
        new_cookie = new_sc.split(";", 1)[0]

        # Old cookie invalidated; new cookie works; duplicate Cookie header picks first valid token
        st, _, _ = self._req("GET", "/api/me", cookie=old_cookie)
        self.assertEqual(st, 401)
        st, _, _ = self._req("GET", "/api/me", cookie=f"{new_cookie}; {old_cookie}")
        self.assertEqual(st, 200)

    def test_public_info_and_overview_expose_contiguous_chain_and_bridge(self):
        alice_cookie = self._login("alice")
        st, info, _ = self._req("GET", "/api/public-info")
        self.assertEqual(st, 200)
        self.assertEqual(info["policy"]["contiguous_gap_minutes"], 5)

        now = int(time.time())
        r1_end = now + 1800
        r2_start, r2_end = r1_end + 180, r1_end + 3780  # 3 min gap
        with db_mod.db_session(immediate=True) as conn:
            r1_id = conn.execute(
                """
                INSERT INTO reservations
                (username, start_ts, end_ts, purpose, status, requires_over48h, approved_by, created_at, updated_at)
                VALUES ('alice', ?, ?, 'c1', 'active', 0, 'auto', ?, ?)
                """,
                (now - 600, r1_end, now - 600, now - 600),
            ).lastrowid
            conn.execute(
                """
                INSERT INTO reservations
                (username, start_ts, end_ts, purpose, status, requires_over48h, approved_by, created_at, updated_at)
                VALUES ('alice', ?, ?, 'c2', 'approved', 0, 'auto', ?, ?)
                """,
                (r2_start, r2_end, now - 600, now - 600),
            )

        with mock.patch.object(self.app_main, "get_all_disk_quotas", return_value={}), \
             mock.patch.object(self.app_main, "get_slurm_queue", return_value=[]):
            st, ov1, _ = self._req("GET", "/api/overview", cookie=alice_cookie)
            self.assertEqual(st, 200)
            self.assertEqual(ov1["policy"]["contiguous_gap_minutes"], 5)
            self.assertEqual(ov1["active_reservation"]["chain_end_ts"], r2_end)
            self.assertFalse(ov1["active_reservation"]["is_bridged"])
            self.assertTrue(ov1["me"]["is_currently_booked"])

            # Simulate being inside the 3-min gap after R1 completed
            with db_mod.db_session(immediate=True) as conn:
                conn.execute(
                    "UPDATE reservations SET status='completed', start_ts=?, end_ts=? WHERE id=?",
                    (now - 3600, now - 60, r1_id),
                )
                conn.execute(
                    "UPDATE reservations SET start_ts=?, end_ts=? WHERE purpose='c2'",
                    (now + 120, now + 3720),
                )
            st, ov2, _ = self._req("GET", "/api/overview", cookie=alice_cookie)
            self.assertEqual(st, 200)
            self.assertIsNotNone(ov2["active_reservation"])
            self.assertTrue(ov2["active_reservation"]["is_bridged"])
            self.assertEqual(ov2["active_reservation"]["username"], "alice")
            self.assertEqual(ov2["active_reservation"]["chain_end_ts"], now + 3720)
            self.assertTrue(ov2["me"]["is_currently_booked"])

    def test_admin_metrics_history_and_usage_distribution_api(self):
        alice_cookie = self._login("alice")
        admin_cookie = self._login("admin1")

        # Non-admin denied
        st, _, _ = self._req("GET", "/api/admin/metrics/history", cookie=alice_cookie)
        self.assertEqual(st, 403)
        st, _, _ = self._req("GET", "/api/admin/usage-distribution", cookie=alice_cookie)
        self.assertEqual(st, 403)

        # Invalid range returns 400
        now = int(time.time())
        st, _, _ = self._req("GET", f"/api/admin/metrics/history?start_ts={now}&end_ts={now - 10}", cookie=admin_cookie)
        self.assertEqual(st, 400)
        st, _, _ = self._req("GET", f"/api/admin/metrics/history?start_ts={now}", cookie=admin_cookie)
        self.assertEqual(st, 400)

        # Seed metrics DB
        ms_mod.init_metrics_db()
        for i in range(12):
            ms_mod.record_metrics_sample({
                "ts": now - 600 + i * 10,
                "cpu_pct": 10.0 + i,
                "mem_pct": 25.0,
                "mem_used_gb": 30.0,
                "cpu_temp": 40.0,
                "gpu_temp": 42.0,
                "gpu_power": 15.0 + i,
                "gpu_util": 50 if i == 5 else 20,
                "gpu_mem_util": 10,
                "fan_rpm": 2100,
                "gpu_clock_mhz": 900,
            })

        st, hist, _ = self._req("GET", "/api/admin/metrics/history?hours=1", cookie=admin_cookie)
        self.assertEqual(st, 200)
        self.assertEqual(hist["raw_count"], 12)
        self.assertEqual(hist["summary"]["gpu_util_max"], 50)
        self.assertEqual(hist["retention_days"], 7)

        # Seed reservations: 1 completed, 1 early-ended by user, 1 idle-reclaimed, 1 cancelled before start
        with db_mod.db_session(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO reservations
                (username, start_ts, end_ts, purpose, status, requires_over48h, approved_by, actual_start_ts, actual_end_ts, end_reason, created_at, updated_at)
                VALUES
                  ('alice', ?, ?, 'full', 'completed', 0, 'auto', ?, ?, 'completed', ?, ?),
                  ('alice', ?, ?, 'early', 'cancelled', 0, 'auto', ?, ?, 'user_early_end', ?, ?),
                  ('bob', ?, ?, 'idle', 'cancelled_idle', 0, 'auto', ?, ?, 'gpu_idle_reclaim', ?, ?),
                  ('bob', ?, ?, 'unused', 'cancelled', 0, 'auto', NULL, NULL, 'cancelled_before_start', ?, ?)
                """,
                (
                    now - 28800, now - 25200, now - 28800, now - 25200, now - 28800, now - 25200,   # 1h full
                    now - 21600, now - 14400, now - 21600, now - 18000, now - 21600, now - 18000,   # 2h planned, 1h actual (-1h)
                    now - 10800, now - 3600,  now - 10800, now - 7200,  now - 10800, now - 7200,    # 2h planned, 1h actual (-1h)
                    now - 3600,  now,                                    now - 3600,  now - 3500,   # unused
                ),
            )

        # Calendar API includes actual-ended cancelled bookings with actual bounds, excludes never-started cancelled
        st, cal, _ = self._req("GET", f"/api/reservations?start_ts={now - 36000}&end_ts={now + 3600}", cookie=alice_cookie)
        self.assertEqual(st, 200)
        by_purpose = {it["purpose"]: it for it in cal["items"]}
        self.assertIn("early", by_purpose)
        self.assertNotIn("unused", by_purpose)
        self.assertEqual(by_purpose["early"]["display_end_ts"], now - 18000)
        self.assertTrue(by_purpose["early"]["is_early_ended"])

        # Usage distribution API aggregates accurately
        st, usage, _ = self._req("GET", "/api/admin/usage-distribution?days=1", cookie=admin_cookie)
        self.assertEqual(st, 200)
        s = usage["summary"]
        self.assertAlmostEqual(s["total_actual_hours"], 3.0, places=2)
        self.assertAlmostEqual(s["total_planned_hours"], 5.0, places=2)
        self.assertAlmostEqual(s["fulfillment_pct"], 60.0, places=1)
        self.assertEqual(s["early_ended_count"], 1)
        self.assertEqual(s["idle_reclaim_count"], 1)
        self.assertAlmostEqual(s["released_early_hours"], 2.0, places=2)
        self.assertEqual(s["cancelled_unused_count"], 1)
        self.assertEqual(s["active_users_count"], 2)
        users_map = {u["username"]: u for u in usage["by_user"]}
        self.assertAlmostEqual(users_map["alice"]["actual_hours"], 2.0, places=2)
        self.assertAlmostEqual(users_map["bob"]["actual_hours"], 1.0, places=2)
        self.assertTrue(len(usage["daily_buckets"]) >= 1)
        rec_map = {r["purpose"]: r for r in usage["records"]}
        self.assertTrue(rec_map["early"]["can_view_metrics"])
        self.assertFalse(rec_map["unused"]["can_view_metrics"])

        # Live cancel of active reservation populates actual_start_ts/actual_end_ts/end_reason
        with mock.patch.object(self.app_main, "trigger_enforcer_sync", return_value=True):
            st, cr, _ = self._req(
                "POST",
                "/api/reservations",
                {"start_ts": now + 60, "end_ts": now + 7200, "purpose": "live-early"},
                alice_cookie,
            )
        self.assertEqual(st, 200)
        live_id = cr["reservation"]["id"]
        with db_mod.db_session(immediate=True) as conn:
            conn.execute(
                "UPDATE reservations SET status='active', start_ts=?, actual_start_ts=? WHERE id=?",
                (now - 1200, now - 1200, live_id),
            )
        with mock.patch.object(self.app_main, "trigger_enforcer_sync", return_value=True):
            st, _, _ = self._req("POST", f"/api/reservations/{live_id}/cancel", {}, alice_cookie)
        self.assertEqual(st, 200)
        with db_mod.db_session() as conn:
            row = conn.execute("SELECT actual_start_ts, actual_end_ts, end_reason FROM reservations WHERE id=?", (live_id,)).fetchone()
        self.assertEqual(row["actual_start_ts"], now - 1200)
        self.assertIsNotNone(row["actual_end_ts"])
        self.assertEqual(row["end_reason"], "user_early_end")

    def _multipart_upload(self, path, filename, content_bytes, cookie="", extra_headers=None, content_type_part="application/octet-stream"):
        boundary = "----SparkTestBoundary7MA4YWxkTrZu0gW"
        body = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            f"Content-Type: {content_type_part}\r\n\r\n"
        ).encode("utf-8") + content_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")
        headers = {
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Content-Length": str(len(body)),
        }
        if cookie:
            headers["Cookie"] = cookie
        if extra_headers:
            headers.update(extra_headers)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("POST", path, body=body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        conn.close()
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            data = {}
        return resp.status, data, raw, resp_headers

    def test_manual_document_upload_update_download_delete_and_security(self):
        alice_cookie = self._login("alice")
        admin_cookie = self._login("admin1")

        # Empty state
        st, info, _ = self._req("GET", "/api/manual", cookie=alice_cookie)
        self.assertEqual(st, 200)
        self.assertFalse(info["exists"])
        st, _, _ = self._req_raw("GET", "/api/manual/download", cookie=alice_cookie)
        self.assertEqual(st, 404)

        # Non-admin blocked on upload/delete; cross-origin upload blocked
        st, _, _, _ = self._multipart_upload("/api/admin/manual", "guide.pdf", b"%PDF-1.4", cookie=alice_cookie)
        self.assertEqual(st, 403)
        st, _, _ = self._req("DELETE", "/api/admin/manual", cookie=alice_cookie)
        self.assertEqual(st, 403)
        st, _, _, _ = self._multipart_upload(
            "/api/admin/manual",
            "guide.pdf",
            b"%PDF-1.4",
            cookie=admin_cookie,
            extra_headers={"Origin": "http://evil.example"},
        )
        self.assertEqual(st, 403)

        # Unsupported extension and empty file rejected
        st, _, _, _ = self._multipart_upload("/api/admin/manual", "bad.sh", b"echo hi", cookie=admin_cookie)
        self.assertEqual(st, 400)
        st, _, _, _ = self._multipart_upload("/api/admin/manual", "empty.pdf", b"", cookie=admin_cookie)
        self.assertEqual(st, 400)

        # Oversized file rejected with 413
        with mock.patch.object(self.app_main, "_MANUAL_MAX_BYTES", 16):
            st, _, _, _ = self._multipart_upload("/api/admin/manual", "big.pdf", b"0123456789ABCDEFG", cookie=admin_cookie)
        self.assertEqual(st, 413)

        # Admin uploads Chinese-named PDF
        v1_bytes = b"%PDF-1.4 v1 manual content"
        st, up1, _, _ = self._multipart_upload("/api/admin/manual", "使用手册_v1.pdf", v1_bytes, cookie=admin_cookie)
        self.assertEqual(st, 200)
        self.assertTrue(up1["ok"])
        self.assertFalse(up1["replaced"])
        self.assertEqual(up1["manual"]["filename"], "使用手册_v1.pdf")

        # User queries meta & downloads exact bytes with UTF-8 Content-Disposition & no-store
        st, meta, _ = self._req("GET", "/api/manual", cookie=alice_cookie)
        self.assertEqual(st, 200)
        self.assertTrue(meta["exists"])
        self.assertEqual(meta["filename"], "使用手册_v1.pdf")
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", "/api/manual/download", headers={"Cookie": alice_cookie})
        resp = conn.getresponse()
        dl1 = resp.read()
        dl_headers = {k.lower(): v for k, v in resp.getheaders()}
        conn.close()
        self.assertEqual(resp.status, 200)
        self.assertEqual(dl1, v1_bytes)
        self.assertEqual(dl_headers.get("cache-control"), "no-store")
        cd = dl_headers.get("content-disposition", "")
        self.assertIn("attachment;", cd)
        self.assertIn("filename*=UTF-8''", cd)

        # Admin replaces with v2 PDF
        v2_bytes = b"%PDF-1.4 v2 updated manual content!"
        st, up2, _, _ = self._multipart_upload("/api/admin/manual", "使用手册_v2.pdf", v2_bytes, cookie=admin_cookie)
        self.assertEqual(st, 200)
        self.assertTrue(up2["replaced"])
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", "/api/manual/download", headers={"Cookie": alice_cookie})
        resp = conn.getresponse()
        dl2 = resp.read()
        conn.close()
        self.assertEqual(resp.status, 200)
        self.assertEqual(dl2, v2_bytes)

        # Admin deletes document
        st, del_resp, _ = self._req("DELETE", "/api/admin/manual", cookie=admin_cookie)
        self.assertEqual(st, 200)
        self.assertTrue(del_resp["deleted"])
        st, info2, _ = self._req("GET", "/api/manual", cookie=alice_cookie)
        self.assertEqual(st, 200)
        self.assertFalse(info2["exists"])
        st, _, _ = self._req_raw("GET", "/api/manual/download", cookie=alice_cookie)
        self.assertEqual(st, 404)

        # Verify audit actions recorded
        with db_mod.db_session() as conn:
            actions = [r["action"] for r in conn.execute("SELECT action FROM audit_logs WHERE action LIKE 'manual_%' ORDER BY id ASC").fetchall()]
        self.assertEqual(actions, ["manual_upload", "manual_update", "manual_delete"])

    def test_admin_groups_api_role_sync_and_anti_lockout(self):
        alice_cookie = self._login("alice")
        admin_cookie = self._login("admin1")

        fake_groups = [
            _make_gr("root", 0, []),
            _make_gr("sudo", 27, ["admin1"]),
            _make_gr("adm", 4, ["admin1"]),
            _make_gr("docker", 988, []),
            _make_gr("video", 44, []),
            _make_gr("admin1", 1000, []),
            _make_gr("alice", 1001, []),
            _make_gr("bob", 1002, []),
            _make_gr("sparkusers", 1010, ["alice"]),
            _make_gr("labdata", 1100, ["alice"]),
            _make_gr("legacy_extra", 950, ["alice"]),
        ]
        gr_map = {g.gr_name: g for g in fake_groups}
        gr_gid_map = {g.gr_gid: g for g in fake_groups}
        cmds = []

        def fake_run(cmd, **kwargs):
            cmds.append(cmd)
            if cmd[0] == "/usr/sbin/usermod" and cmd[1] == "-aG":
                uname = cmd[3]
                for gn in cmd[2].split(","):
                    if gn in gr_map and uname not in gr_map[gn].gr_mem:
                        gr_map[gn].gr_mem.append(uname)
            elif cmd[0] == "/usr/bin/gpasswd" and cmd[1] == "-d":
                uname, gn = cmd[2], cmd[3]
                if gn in gr_map and uname in gr_map[gn].gr_mem:
                    gr_map[gn].gr_mem.remove(uname)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch("grp.getgrall", side_effect=lambda: list(fake_groups)), \
             mock.patch("grp.getgrnam", side_effect=lambda n: gr_map[n]), \
             mock.patch("grp.getgrgid", side_effect=lambda gid: gr_gid_map[gid]), \
             mock.patch.object(sysops_mod, "_run", side_effect=fake_run), \
             mock.patch.object(self.app_main, "get_all_disk_quotas", return_value={}), \
             mock.patch.object(self.app_main, "get_slice_statuses_batch", return_value={}), \
             mock.patch.object(self.app_main, "ensure_slurm_account_user", return_value=(True, "ok")), \
             mock.patch.object(self.app_main, "trigger_enforcer_sync", return_value=True):
            # Non-admin blocked
            st, _, _ = self._req("GET", "/api/admin/groups", cookie=alice_cookie)
            self.assertEqual(st, 403)
            st, _, _ = self._req("POST", "/api/admin/users/alice/groups", {"groups": ["sparkusers"]}, alice_cookie)
            self.assertEqual(st, 403)

            # Admin lists manageable groups (excludes root & private user groups & gid 950 non-standard)
            st, gl, _ = self._req("GET", "/api/admin/groups", cookie=admin_cookie)
            self.assertEqual(st, 200)
            gnames = {g["name"] for g in gl["groups"]}
            self.assertIn("sparkusers", gnames)
            self.assertIn("sudo", gnames)
            self.assertIn("labdata", gnames)
            self.assertNotIn("root", gnames)
            self.assertNotIn("alice", gnames)
            self.assertNotIn("legacy_extra", gnames)

            # Admin users list includes group info
            st, ul, _ = self._req("GET", "/api/admin/users", cookie=admin_cookie)
            self.assertEqual(st, 200)
            alice_u = next(u for u in ul["items"] if u["username"] == "alice")
            self.assertEqual(alice_u["primary_group"], "alice")
            self.assertIn("sparkusers", alice_u["groups"])
            self.assertIn("legacy_extra", alice_u["groups"])

            # Forbidden group rejected
            st, _, _ = self._req("POST", "/api/admin/users/alice/groups", {"groups": ["sparkusers", "root"]}, admin_cookie)
            self.assertEqual(st, 400)

            # Anti-lockout: cannot remove sudo from the only active sudo admin
            st, d_lock, _ = self._req("POST", "/api/admin/users/admin1/groups", {"groups": ["adm"]}, admin_cookie)
            self.assertEqual(st, 400)
            self.assertIn("sudo", d_lock["detail"])

            # Update alice groups: add video, remove labdata, keep legacy_extra untouched
            st, upd, _ = self._req(
                "POST",
                "/api/admin/users/alice/groups",
                {"groups": ["sparkusers", "video"]},
                admin_cookie,
            )
            self.assertEqual(st, 200)
            self.assertEqual(upd["added"], ["video"])
            self.assertEqual(upd["removed"], ["labdata"])
            self.assertIn("sparkusers", upd["groups"])
            self.assertIn("video", upd["groups"])
            self.assertIn("legacy_extra", upd["groups"])
            self.assertNotIn("labdata", upd["groups"])

            # Promoting bob to admin adds sparkusers + sudo
            st, pr, _ = self._req("POST", "/api/admin/users/bob/role", {"role": "admin"}, admin_cookie)
            self.assertEqual(st, 200)
            self.assertIn("sparkusers", pr["groups"])
            self.assertIn("sudo", pr["groups"])

            # Now admin1 can have sudo removed since bob is also an active sudo admin
            st, _, _ = self._req("POST", "/api/admin/users/admin1/groups", {"groups": ["adm"]}, admin_cookie)
            self.assertEqual(st, 200)

            # Demoting bob while admin1 lacks sudo MUST be blocked (anti-lockout)
            st, dm_block, _ = self._req("POST", "/api/admin/users/bob/role", {"role": "user"}, admin_cookie)
            self.assertEqual(st, 400)
            self.assertIn("sudo", dm_block["detail"])

            # Re-grant sudo to admin1, then demoting bob succeeds
            st, _, _ = self._req("POST", "/api/admin/users/admin1/groups", {"groups": ["adm", "sudo"]}, admin_cookie)
            self.assertEqual(st, 200)
            st, dm, _ = self._req("POST", "/api/admin/users/bob/role", {"role": "user"}, admin_cookie)
            self.assertEqual(st, 200)
            self.assertIn("sparkusers", dm["groups"])
            self.assertNotIn("sudo", dm["groups"])

            # Verify audit records exist (alice update, admin1 remove sudo, admin1 re-grant sudo)
            with db_mod.db_session() as conn:
                acts = [r["action"] for r in conn.execute("SELECT action FROM audit_logs WHERE action='user_groups_update'").fetchall()]
            self.assertEqual(len(acts), 3)


class TestGroupSysopsAndSlurmLua(IsolatedEnvMixin, unittest.TestCase):
    def setUp(self):
        self._setup_isolated_env()

    def tearDown(self):
        self._teardown_isolated_env()

    def test_group_policy_defaults_and_create_user_adds_sparkusers(self):
        c = cfg_mod.load_config(force_reload=True)
        self.assertEqual(
            cfg_mod.get_group_policy(c),
            {"user_default_groups": ["sparkusers"], "admin_extra_groups": ["sudo"]},
        )

        fake_home = self.tmp / "homes" / "newgrp"
        self.fake_users.append(_make_pw("newgrp", 1040, home=str(fake_home)))
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        def fake_getgrnam(name):
            if name == "sparkusers":
                return _make_gr("sparkusers", 1010, [])
            raise KeyError(name)

        with mock.patch.object(sysops_mod, "user_exists", return_value=False), \
             mock.patch("grp.getgrnam", side_effect=fake_getgrnam), \
             mock.patch("grp.getgrgid", return_value=_make_gr("newgrp", 1040, [])), \
             mock.patch.object(sysops_mod, "_run", side_effect=fake_run), \
             mock.patch.object(sysops_mod, "set_disk_quota", return_value=(True, "ok")), \
             mock.patch.object(sysops_mod, "ensure_slurm_account_user", return_value=(True, "ok")), \
             mock.patch.object(sysops_mod.os, "chown", create=True), \
             mock.patch.object(sysops_mod.os, "chmod"):
            ok, msg, uid = sysops_mod.create_linux_user("newgrp", "initpass1", provision_conda=False)
        self.assertTrue(ok, msg)
        self.assertEqual(uid, 1040)
        self.assertIn(["/usr/sbin/usermod", "-aG", "sparkusers", "newgrp"], calls)

    def test_create_user_creates_missing_sparkusers_via_whitelist(self):
        fake_home = self.tmp / "homes" / "newgrp2"
        self.fake_users.append(_make_pw("newgrp2", 1041, home=str(fake_home)))
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(sysops_mod, "user_exists", return_value=False), \
             mock.patch("grp.getgrnam", side_effect=KeyError("missing")), \
             mock.patch("grp.getgrgid", return_value=_make_gr("newgrp2", 1041, [])), \
             mock.patch.object(sysops_mod, "_run", side_effect=fake_run), \
             mock.patch.object(sysops_mod, "set_disk_quota", return_value=(True, "ok")), \
             mock.patch.object(sysops_mod, "ensure_slurm_account_user", return_value=(True, "ok")), \
             mock.patch.object(sysops_mod.os, "chown", create=True), \
             mock.patch.object(sysops_mod.os, "chmod"):
            ok, msg, _ = sysops_mod.create_linux_user("newgrp2", "initpass1", provision_conda=False)
        self.assertTrue(ok, msg)
        self.assertIn(["/usr/sbin/groupadd", "-f", "sparkusers"], calls)
        self.assertIn(["/usr/sbin/usermod", "-aG", "sparkusers", "newgrp2"], calls)

    def test_job_submit_lua_gpu_min_memory_static_and_runtime(self):
        lua_path = REPO_ROOT / "config" / "slurm" / "job_submit.lua"
        lua_src = lua_path.read_text(encoding="utf-8")
        self.assertIn("local GPU_MIN_MEM_MB = 30720", lua_src)
        self.assertIn("enforce_gpu_min_memory", lua_src)

        try:
            lib = ctypes.CDLL("liblua5.1.so.0")
        except OSError:
            self.skipTest("liblua5.1.so.0 not installed in this environment")

        # Configure Lua 5.1 C API prototypes
        lib.luaL_newstate.restype = ctypes.c_void_p
        lib.luaL_openlibs.argtypes = [ctypes.c_void_p]
        lib.luaL_loadstring.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        lib.luaL_loadstring.restype = ctypes.c_int
        lib.lua_pcall.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int]
        lib.lua_pcall.restype = ctypes.c_int
        lib.lua_tolstring.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_size_t)]
        lib.lua_tolstring.restype = ctypes.c_char_p
        lib.lua_close.argtypes = [ctypes.c_void_p]

        state_file = self.tmp / "slurm_active.env"
        now = int(time.time())
        state_file.write_text(
            f"ACTIVE_UID=1003\nACTIVE_USER=alice\nACTIVE_END_TS={now + 7200}\nWEB_URL=http://127.0.0.1:8080\n",
            encoding="utf-8",
        )
        patched_lua = lua_src.replace(
            'local STATE_FILE = "/run/spark-booking/slurm_active.env"',
            f'local STATE_FILE = "{state_file.as_posix()}"',
        )

        harness = r"""
local logs = {}
slurm = {
    SUCCESS = 0,
    ESLURM_ACCESS_DENIED = 2001,
    NO_VAL = 4294967294,
    NO_VAL64 = 18446744073709551614,
    INFINITE = 4294967295,
    log_user = function(fmt, ...)
        table.insert(logs, string.format(fmt, ...))
    end,
}

""" + patched_lua + r"""

local function run_submit(desc)
    logs = {}
    local rc = slurm_job_submit(desc, {}, 1003)
    return rc, table.concat(logs, " | ")
end

local function run_modify(desc, rec)
    logs = {}
    local rc = slurm_job_modify(desc, rec, {}, 1003)
    return rc, table.concat(logs, " | ")
end

-- 1. CPU-only 1G untouched
local d1 = { min_mem_per_node = 1024, time_limit = 30 }
local rc1, msg1 = run_submit(d1)
assert(rc1 == 0 and d1.min_mem_per_node == 1024 and msg1 == "", "case 1 failed")

-- 2. GPU --mem=1G -> 30720 + notice
local d2 = { tres_per_node = "gres/gpu:gb10:1", min_mem_per_node = 1024, time_limit = 30 }
local rc2, msg2 = run_submit(d2)
assert(rc2 == 0 and d2.min_mem_per_node == 30720 and string.find(msg2, "30G"), "case 2 failed: " .. tostring(msg2))

-- 3. GPU --mem=6G -> 30720 + notice
local d3 = { tres_per_node = "gres/gpu:gb10:1", min_mem_per_node = 6144, time_limit = 30 }
local rc3, msg3 = run_submit(d3)
assert(rc3 == 0 and d3.min_mem_per_node == 30720 and string.find(msg3, "6G"), "case 3 failed: " .. tostring(msg3))

-- 4. GPU --mem=40G untouched
local d4 = { tres_per_node = "gres/gpu:gb10:1", min_mem_per_node = 40960, time_limit = 30 }
local rc4, msg4 = run_submit(d4)
assert(rc4 == 0 and d4.min_mem_per_node == 40960 and msg4 == "", "case 4 failed")

-- 5. GPU --mem=0 (all memory) untouched
local d5 = { tres_per_node = "gres/gpu:gb10:1", min_mem_per_node = 0, time_limit = 30 }
local rc5, msg5 = run_submit(d5)
assert(rc5 == 0 and d5.min_mem_per_node == 0 and msg5 == "", "case 5 failed")

-- 6. GPU unset --mem untouched (DefMemPerNode=UNLIMITED allocates 100G)
local d6 = { tres_per_node = "gres/gpu:gb10:1", time_limit = 30 }
local rc6, msg6 = run_submit(d6)
assert(rc6 == 0 and d6.min_mem_per_node == nil and msg6 == "", "case 6 failed")

-- 7. GPU --mem-per-cpu=1G x 2 CPUs -> min_mem_per_node=30720 + notice
local d7 = { tres_per_node = "gpu:1", min_mem_per_cpu = 1024, min_cpus = 2, time_limit = 30 }
local rc7, msg7 = run_submit(d7)
assert(rc7 == 0 and d7.min_mem_per_node == 30720 and string.find(msg7, "30G"), "case 7 failed: " .. tostring(msg7))

-- 8. GPU --mem-per-cpu=8G x 4 CPUs = 32G untouched
local d8 = { tres_per_node = "gpu:1", min_mem_per_cpu = 8192, min_cpus = 4, time_limit = 30 }
local rc8, msg8 = run_submit(d8)
assert(rc8 == 0 and d8.min_mem_per_node == nil and d8.min_mem_per_cpu == 8192 and msg8 == "", "case 8 failed")

-- 9. GPU --mem-per-gpu=2G -> gres:gpu:30720 + notice
local d9 = { tres_per_job = "gres/gpu:1", mem_per_tres = "gres:gpu:2048", time_limit = 30 }
local rc9, msg9 = run_submit(d9)
assert(rc9 == 0 and d9.mem_per_tres == "gres:gpu:30720" and string.find(msg9, "30G"), "case 9 failed: " .. tostring(d9.mem_per_tres))

-- 10. Explicit gpu:0 is NOT a GPU job
local d10 = { tres_per_node = "gres/gpu:0", min_mem_per_node = 1024, time_limit = 30 }
local rc10, msg10 = run_submit(d10)
assert(rc10 == 0 and d10.min_mem_per_node == 1024 and msg10 == "", "case 10 failed")

-- 11. Modify existing GPU job down to 1G -> forced back to 30G
local d11 = { min_mem_per_node = 1024 }
local rec11 = { tres_req_str = "cpu=2,mem=40G,gres/gpu:gb10=1", min_cpus = 2 }
local rc11, msg11 = run_modify(d11, rec11)
assert(rc11 == 0 and d11.min_mem_per_node == 30720 and string.find(msg11, "30G"), "case 11 failed: " .. tostring(msg11))

-- 12. Modify GPU job down to --mem-per-cpu=1G with no min_cpus on job_desc -> uses rec12.min_cpus
local d12 = { min_mem_per_cpu = 1024 }
local rec12 = { tres_req_str = "cpu=4,mem=40G,gres/gpu:gb10=1", min_cpus = 4 }
local rc12, msg12 = run_modify(d12, rec12)
assert(rc12 == 0 and d12.min_mem_per_node == 30720 and string.find(msg12, "4 核"), "case 12 failed: " .. tostring(msg12))

-- 13. Unbooked user still denied
local rc13, _ = slurm_job_submit({ tres_per_node = "gpu:1", min_mem_per_node = 1024 }, {}, 1004)
assert(rc13 == 2001, "case 13 failed")

-- 14. min_cpus=1 with num_tasks=1, cpus_per_task=16, mem_per_cpu=4G = 64G (>=30G) must stay untouched
local d14 = { tres_per_node = "gpu:1", min_cpus = 1, num_tasks = 1, cpus_per_task = 16, min_mem_per_cpu = 4096, time_limit = 30 }
local rc14, msg14 = run_submit(d14)
assert(rc14 == 0 and d14.min_mem_per_node == nil and d14.min_mem_per_cpu == 4096 and msg14 == "", "case 14 failed: " .. tostring(msg14))
"""

        L = lib.luaL_newstate()
        self.assertTrue(L)
        try:
            lib.luaL_openlibs(L)
            load_rc = lib.luaL_loadstring(L, harness.encode("utf-8"))
            if load_rc != 0:
                err = lib.lua_tolstring(L, -1, None)
                self.fail(f"Lua compile error: {err.decode('utf-8', errors='replace') if err else load_rc}")
            call_rc = lib.lua_pcall(L, 0, 0, 0)
            if call_rc != 0:
                err = lib.lua_tolstring(L, -1, None)
                self.fail(f"Lua runtime assertion failed: {err.decode('utf-8', errors='replace') if err else call_rc}")
        finally:
            lib.lua_close(L)


class TestAuditRemediationRegressions(IsolatedEnvMixin, unittest.TestCase):
    def setUp(self):
        self._setup_isolated_env()
        db_mod.init_db(cfg_mod.load_config(force_reload=True))

    def tearDown(self):
        self._teardown_isolated_env()

    def test_fix1_conda_lchown_symlink_guard_and_demotion(self):
        real_dir = self.tmp / "real_target"
        real_dir.mkdir(parents=True)
        fake_home = self.tmp / "homes" / "alice"
        fake_home.mkdir(parents=True)
        self.fake_users = [_make_pw("alice", 1001, home=str(fake_home))]

        # _lchown_tree must skip a top-level symlink directory
        with mock.patch.object(Path, "is_symlink", return_value=True), \
             mock.patch.object(sysops_mod.os, "lchown", create=True) as mock_lchown, \
             mock.patch.object(sysops_mod.os, "walk") as mock_walk:
            sysops_mod._lchown_tree(real_dir, 1001, 1001)
        mock_lchown.assert_not_called()
        mock_walk.assert_not_called()

        # When running as root (geteuid == 0), both conda create and ipykernel install MUST demote
        default_env = fake_home / ".conda" / "envs" / "default"
        subproc_calls = []

        def fake_subproc(cmd, **kwargs):
            subproc_calls.append((cmd, kwargs))
            if cmd[0] == sysops_mod.CONDA_BIN:
                py_bin = default_env / "bin" / "python"
                py_bin.parent.mkdir(parents=True, exist_ok=True)
                py_bin.write_text("#!/bin/sh\n", encoding="utf-8")
                (default_env / "conda-meta").mkdir(parents=True, exist_ok=True)
                (default_env / "conda-meta" / "history").write_text("", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(sysops_mod.os.path, "exists", return_value=True), \
             mock.patch.object(sysops_mod.os.path, "isdir", return_value=True), \
             mock.patch.object(sysops_mod.os, "geteuid", create=True, return_value=0), \
             mock.patch.object(sysops_mod.os, "fchown", create=True), \
             mock.patch.object(sysops_mod.os, "lchown", create=True), \
             mock.patch.object(sysops_mod, "_lchown_tree"), \
             mock.patch.object(sysops_mod.subprocess, "run", side_effect=fake_subproc):
            ok, msg = sysops_mod.provision_user_conda("alice")
        self.assertTrue(ok, msg)
        self.assertEqual(len(subproc_calls), 2)
        for _, kw in subproc_calls:
            self.assertEqual(kw.get("user"), 1001)
            self.assertEqual(kw.get("group"), 1001)
            self.assertEqual(kw.get("extra_groups"), [])

    def test_fix2_exe_verification_multi_gpu_and_reclaim_order(self):
        # Spoofed python3 process with comm='gnome-shell' must NOT be protected
        with mock.patch.object(sysops_mod.os.path, "exists", side_effect=lambda p: p == "/proc/4242"), \
             mock.patch.object(sysops_mod.os, "readlink", return_value="/usr/bin/python3.12"):
            self.assertFalse(sysops_mod._is_protected_desktop_pid(4242, "gnome-shell"))

        # Genuine /usr/bin/gnome-shell IS protected
        with mock.patch.object(sysops_mod.os.path, "exists", side_effect=lambda p: p == "/proc/4243"), \
             mock.patch.object(sysops_mod.os, "readlink", return_value="/usr/bin/gnome-shell"):
            self.assertTrue(sysops_mod._is_protected_desktop_pid(4243, "gnome-shell"))

        # Multi-GPU & nvidia-caps discovery
        with mock.patch.object(sysops_mod.glob, "glob", side_effect=lambda pat: ["/dev/nvidia0", "/dev/nvidia1"] if "nvidia[0-9]" in pat else ["/dev/nvidia-caps/nvidia-cap1"]), \
             mock.patch.object(sysops_mod.os.path, "exists", return_value=True):
            devs = sysops_mod._discover_gpu_devices()
        self.assertIn("/dev/nvidia1", devs)
        self.assertIn("/dev/nvidia-caps/nvidia-cap1", devs)

        # hard_reclaim_user terminates extra user compute procs BEFORE shrinking slice
        order = []
        with mock.patch.object(sysops_mod, "notify_user_ttys", return_value=0), \
             mock.patch.object(sysops_mod, "sync_slurm_partition", return_value=(True, "ok")), \
             mock.patch.object(sysops_mod, "cancel_slurm_user_jobs", return_value={"cancelled": [], "remaining": 0}), \
             mock.patch.object(sysops_mod, "apply_gpu_acls", return_value=(True, "ok")), \
             mock.patch.object(sysops_mod, "_find_user_gpu_pids", return_value=set()), \
             mock.patch.object(sysops_mod, "get_user_pids", return_value=[(3333, "python3")]), \
             mock.patch.object(sysops_mod, "_terminate_pids", side_effect=lambda pids, **k: (order.append("term_extra" if pids else "term_gpu"), (list(pids), []))[1]), \
             mock.patch.object(sysops_mod, "apply_slice_limits", side_effect=lambda *a, **k: (order.append("shrink_slice"), (True, "ok"))[1]):
            sysops_mod.hard_reclaim_user(
                username="alice",
                uid=1001,
                is_admin=False,
                unbooked_quota=self.base_cfg["quotas"]["user_unbooked"],
                reason="test",
            )
        self.assertEqual(order, ["term_gpu", "term_extra", "shrink_slice"])

    def test_fix3_sudo_lockout_helper_and_docker_strip(self):
        fake_groups = [
            _make_gr("sudo", 27, ["admin1"]),
            _make_gr("docker", 988, ["admin1"]),
            _make_gr("sparkusers", 1010, ["admin1"]),
        ]
        gr_map = {g.gr_name: g for g in fake_groups}
        removed_cmds = []

        def fake_run(cmd, **kwargs):
            removed_cmds.append(cmd)
            if cmd[0] == "/usr/bin/gpasswd" and cmd[1] == "-d":
                gr_map[cmd[3]].gr_mem.remove(cmd[2])
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch("grp.getgrnam", side_effect=lambda n: gr_map[n]), \
             mock.patch("grp.getgrgid", return_value=_make_gr("admin1", 1000, [])), \
             mock.patch.object(sysops_mod, "_run", side_effect=fake_run):
            ok_lock, msg_lock = sysops_mod.check_admin_demote_or_lock_safe("admin1", ["bob"])
            self.assertFalse(ok_lock)
            self.assertIn("sudo", msg_lock)

            ok_s, _, diff = sysops_mod.sync_user_role_groups(
                "admin1", is_admin=False, cfg=self.base_cfg, remove_admin_extras_for_user=True
            )
            self.assertTrue(ok_s)
            self.assertIn("sudo", diff["removed"])
            self.assertIn("docker", diff["removed"])

    def test_fix4_5_6_7_enforcer_hardening(self):
        daemon = EnforcerDaemon()
        base = int(time.time())
        with db_mod.db_session(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO reservations
                (username, start_ts, end_ts, purpose, status, requires_over48h, approved_by, idle_seconds, created_at, updated_at)
                VALUES ('alice', ?, ?, 'ctx', 'active', 0, 'auto', 21570, ?, ?)
                """,
                (base - 22000, base + 7200, base - 22000, base - 22000),
            )
            res_id = conn.execute("SELECT id FROM reservations WHERE username='alice'").fetchone()["id"]
        daemon.last_active_res_id = res_id
        daemon.last_active_user = "alice"
        daemon.last_poll_ts = base - 30

        # Fix 5A: idle CUDA context (compute_apps non-empty, util=0, mem_util=0) MUST still reclaim at 6h
        gpu_idle_ctx = {
            "available": True,
            "util_percent": 0,
            "mem_util_percent": 0,
            "compute_apps": [{"pid": 999999, "uid": 1001, "username": "alice"}],
        }
        with mock.patch("enforcer.daemon.time.time", return_value=float(base)), \
             mock.patch("enforcer.daemon.get_gpu_status", return_value=gpu_idle_ctx), \
             mock.patch("enforcer.daemon.apply_gpu_acls", return_value=(True, "ok")), \
             mock.patch("enforcer.daemon.sync_slurm_partition", return_value=(True, "ok")), \
             mock.patch("enforcer.daemon.apply_slice_limits", return_value=(False, "timeout")), \
             mock.patch("enforcer.daemon.get_all_disk_quotas", return_value={"admin1": {"hard_kb": 1}, "alice": {"hard_kb": 1}, "bob": {"hard_kb": 1}}), \
             mock.patch("enforcer.daemon.get_active_loginctl_users", return_value={}), \
             mock.patch("enforcer.daemon.get_user_pids", return_value=[]), \
             mock.patch("enforcer.daemon.ensure_slurm_account_user", return_value=(True, "ok")), \
             mock.patch("enforcer.daemon.hard_reclaim_user", return_value={"slice_ok": False, "gpu_termed": [], "gpu_killed": []}) as m_reclaim, \
             mock.patch("enforcer.daemon.slurm_available", return_value=False), \
             mock.patch("enforcer.daemon.notify_user_ttys", return_value=0), \
             mock.patch("enforcer.daemon.write_slurm_active_env"):
            daemon.run_once()
        self.assertEqual(m_reclaim.call_count, 1)
        # Fix 6: failed slice_ok=False must NOT cache last_slice_applied (retried next tick)
        self.assertNotIn(1001, daemon.last_slice_applied)
        with db_mod.db_session() as conn:
            self.assertEqual(
                conn.execute("SELECT status FROM reservations WHERE id=?", (res_id,)).fetchone()["status"],
                "cancelled_idle",
            )

        # Fix 4 + Fix 6 (steady-state stray Slurm cancel) + Fix 7 (unbooked normal user idle Jupyter stop)
        with db_mod.db_session(immediate=True) as conn:
            conn.execute("DELETE FROM reservations")
            conn.execute(
                """
                INSERT INTO reservations
                (username, start_ts, end_ts, purpose, status, requires_over48h, approved_by, created_at, updated_at)
                VALUES ('alice', ?, ?, 'sl', 'active', 0, 'auto', ?, ?)
                """,
                (base, base + 7200, base, base),
            )
        daemon.last_active_user = "alice"
        daemon.last_slice_applied.clear()
        daemon._admin_jh_idle["bob"] = (1000, 3580)
        daemon.last_poll_ts = base - 30
        slurm_jobs = [
            {"job_id": "10", "user": "alice", "state": "RUNNING", "cpus": "8", "mem": "60G"},
            {"job_id": "11", "user": "bob", "state": "RUNNING", "cpus": "2", "mem": "4G"},
        ]
        slice_calls = []
        with mock.patch("enforcer.daemon.time.time", return_value=float(base)), \
             mock.patch("enforcer.daemon.get_gpu_status", return_value={"available": True, "util_percent": 50, "mem_util_percent": 50, "compute_apps": []}), \
             mock.patch("enforcer.daemon.apply_gpu_acls", return_value=(True, "ok")), \
             mock.patch("enforcer.daemon.sync_slurm_partition", return_value=(True, "ok")), \
             mock.patch("enforcer.daemon.apply_slice_limits", side_effect=lambda uid, q: (slice_calls.append((uid, q)), (True, "ok"))[1]), \
             mock.patch("enforcer.daemon.get_all_disk_quotas", return_value={"admin1": {"hard_kb": 1}, "alice": {"hard_kb": 1}, "bob": {"hard_kb": 1}}), \
             mock.patch("enforcer.daemon.get_active_loginctl_users", return_value={}), \
             mock.patch("enforcer.daemon.get_user_pids", return_value=[]), \
             mock.patch("enforcer.daemon.ensure_slurm_account_user", return_value=(True, "ok")), \
             mock.patch("enforcer.daemon.slurm_available", return_value=True), \
             mock.patch("enforcer.daemon.get_slurm_queue", return_value=slurm_jobs), \
             mock.patch("enforcer.daemon.cancel_slurm_user_jobs", return_value={"cancelled": ["11:RUNNING"], "remaining": 0}) as m_sc, \
             mock.patch("enforcer.daemon.get_running_jupyter_units_cpu", return_value={"bob": ("jupyter-bob-singleuser.service", 1000)}), \
             mock.patch("enforcer.daemon.stop_user_jupyter_units", return_value=True) as m_stop_jh, \
             mock.patch("enforcer.daemon.notify_user_ttys", return_value=0), \
             mock.patch("enforcer.daemon.write_slurm_active_env"):
            daemon.run_once()
        m_sc.assert_called_once_with("bob", wait_seconds=5.0)
        m_stop_jh.assert_called_once_with("bob", 1002)
        alice_slice = next(q for uid, q in slice_calls if uid == 1001)
        self.assertEqual(alice_slice["cpu_quota"], "800%")
        self.assertEqual(alice_slice["memory_max"], "40960M")
        with db_mod.db_session() as conn:
            self.assertIsNotNone(
                conn.execute("SELECT id FROM audit_logs WHERE action='user_jupyter_idle_stopped' AND target='bob'").fetchone()
            )

        # get_all_user_slice_usage surfaces Slurm channel
        with mock.patch.object(sysops_mod, "_run", return_value=subprocess.CompletedProcess([], 0, "", "")), \
             mock.patch.object(sysops_mod, "_get_running_jupyter_users", return_value=set()), \
             mock.patch.object(sysops_mod, "_read_slurm_cgroup_usage_by_job", return_value={}):
            usage = sysops_mod.get_all_user_slice_usage(
                [{"username": "alice", "uid": 1001}],
                sessions_by_user={},
                slurm_jobs=[{"job_id": "10", "user": "alice", "state": "RUNNING", "cpus": "8", "mem": "60G"}],
            )
        self.assertIn("Slurm", usage["alice"]["channels"])
        self.assertTrue(usage["alice"]["has_session"])

    def test_fix9_metrics_db_auto_vacuum_incremental_and_upgrade(self):
        # Fresh DB must have auto_vacuum=2 (INCREMENTAL)
        ms_mod.init_metrics_db()
        conn = ms_mod.get_metrics_conn()
        try:
            self.assertEqual(conn.execute("PRAGMA auto_vacuum;").fetchone()[0], 2)
        finally:
            conn.close()

        # Simulate legacy DB with auto_vacuum=0; init_metrics_db must upgrade to 2
        legacy_path = self.tmp / "legacy_metrics.db"
        c_leg = sqlite3.connect(str(legacy_path), isolation_level=None)
        try:
            c_leg.execute("PRAGMA journal_mode=WAL;")
            c_leg.execute("CREATE TABLE t (id INTEGER PRIMARY KEY);")
            self.assertEqual(c_leg.execute("PRAGMA auto_vacuum;").fetchone()[0], 0)
        finally:
            c_leg.close()
        with mock.patch.dict(os.environ, {"SPARK_BOOKING_METRICS_DB": str(legacy_path)}):
            ms_mod.init_metrics_db()
            c_chk = ms_mod.get_metrics_conn()
            try:
                self.assertEqual(c_chk.execute("PRAGMA auto_vacuum;").fetchone()[0], 2)
            finally:
                c_chk.close()

    def test_fix10_11_12_13_14_regressions(self):
        # Fix 10: sp_max expiry detection
        old_day = (int(time.time()) // 86400) - 100
        with mock.patch.object(sysops_mod, "_read_shadow_entry", return_value=("$6$hash", str(old_day), "0", "90")):
            self.assertTrue(sysops_mod.is_password_expired("alice"))
        with mock.patch.object(sysops_mod, "_read_shadow_entry", return_value=("$6$hash", str(old_day), "0", "120")):
            self.assertFalse(sysops_mod.is_password_expired("alice"))

        # Fix 14: sync_existing_human_users disables rather than deletes user switched to nologin
        self.fake_users = [
            _make_pw("alice", 1001, shell="/usr/sbin/nologin") if u.pw_name == "alice" else u
            for u in self.fake_users
        ]
        with db_mod.db_session(immediate=True) as conn:
            added, removed = db_mod.sync_existing_human_users(conn)
            self.assertEqual((added, removed), (0, 0))
            mrow = db_mod.get_user_meta(conn, "alice")
        self.assertIsNotNone(mrow)
        self.assertEqual(mrow["disabled"], 1)

        # Fix 14: get_host_sensors ignores ina3221 / acpi_power_meter rails
        fake_hwmon = self.tmp / "hwmon_fix14"
        h0 = fake_hwmon / "hwmon0"
        h0.mkdir(parents=True)
        (h0 / "name").write_text("ina3221\n", encoding="utf-8")
        (h0 / "power1_input").write_text("85000000\n", encoding="utf-8")
        orig_path = sysops_mod.Path

        def fake_path(p):
            if p == "/sys/class/hwmon":
                return fake_hwmon
            if p == "/sys/class/thermal":
                return self.tmp / "no_thermal_fix14"
            return orig_path(p)

        with mock.patch.object(sysops_mod, "Path", side_effect=fake_path):
            sensors = sysops_mod.get_host_sensors()
        self.assertIsNone(sensors["cpu_power_w"])

        # Fix 8, 11, 12, 13, 14 static script checks
        lua_txt = (REPO_ROOT / "config" / "slurm" / "job_submit.lua").read_text(encoding="utf-8")
        self.assertIn("if n > best then", lua_txt)
        cp_sh = (REPO_ROOT / "deploy" / "checkpoint.sh").read_text(encoding="utf-8")
        self.assertIn("metrics.db", cp_sh)
        self.assertIn("manual.tar.gz", cp_sh)
        self.assertNotIn('"etc/fstab"', cp_sh)
        self.assertNotIn('"run/spark-booking"', cp_sh)
        rb_sh = (REPO_ROOT / "deploy" / "rollback.sh").read_text(encoding="utf-8")
        self.assertIn("--exclude='etc/fstab'", rb_sh)
        self.assertIn("rm -f /run/spark-booking/enforcer.pid /run/spark-booking/slurm_active.env /run/spark-booking/status.json", rb_sh)
        un_sh = (REPO_ROOT / "deploy" / "uninstall.sh").read_text(encoding="utf-8")
        self.assertIn("/etc/systemd/system.control/user-*.slice.d", un_sh)
        self.assertIn("JobSubmitPlugins=lua", un_sh)
        self.assertIn("setfacl -b", un_sh)
        in_sh = (REPO_ROOT / "deploy" / "install.sh").read_text(encoding="utf-8")
        self.assertIn("uname -m", in_sh)
        self.assertIn("DISK_MOUNT", in_sh)
        self.assertNotIn("ufw allow 8080/tcp", in_sh)
        win_bat = (REPO_ROOT / "client" / "spark-booking-win.bat").read_text(encoding="utf-8")
        self.assertIn('set "SSH_HOST=', win_bat)
        self.assertIn('set "SSH_PORT=', win_bat)
        self.assertIn("WAITER_PID_FILE", win_bat)

        # Fix 13: remote IP brute force must NOT lock out 127.0.0.1 SSH tunnel
        if HAS_WEB:
            from app import main as app_main
            lim = app_main._LoginRateLimiter()
            for _ in range(30):
                lim.record_failure("203.0.113.10", "admin1")
            self.assertFalse(lim.is_allowed("203.0.113.10", "admin1"))
            self.assertTrue(lim.is_allowed("127.0.0.1", "admin1"))

    @unittest.skipUnless(HAS_WEB, "fastapi/uvicorn not installed in this Python environment")
    def test_fix5b_fix10_fix13_web_api_behaviors(self):
        from app import main as app_main
        app_main._login_limiter = app_main._LoginRateLimiter()
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        server = uvicorn.Server(uvicorn.Config(app_main.app, host="127.0.0.1", port=port, log_level="error"))
        t = threading.Thread(target=server.run, daemon=True)
        t.start()
        deadline = time.time() + 5.0
        while not server.started and time.time() < deadline:
            time.sleep(0.05)

        def req(method, path, body=None, cookie=None):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            headers = {"Content-Type": "application/json"}
            if cookie:
                headers["Cookie"] = cookie
            data = json.dumps(body).encode("utf-8") if body is not None else None
            conn.request(method, path, body=data, headers=headers)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8")
            scs = resp.headers.get_all("Set-Cookie") or []
            sc = next((x for x in scs if "Max-Age=0" not in x and '=""' not in x), None)
            conn.close()
            return resp.status, (json.loads(raw) if raw else {}), sc

        try:
            with mock.patch.object(app_main, "pam_authenticate_user", return_value=True), \
                 mock.patch.object(app_main, "is_password_expired", return_value=False):
                _, _, sc_old = req("POST", "/api/login", {"username": "alice", "password": "pw"})
                _, _, sc_new = req("POST", "/api/login", {"username": "alice", "password": "pw"})
            c_old = sc_old.split(";", 1)[0]
            c_new = sc_new.split(";", 1)[0]

            # Fix 10: logout with BOTH old and new cookies still bumps token_version for all verified cookies
            with mock.patch.object(app_main, "is_password_expired", return_value=False):
                st, _, _ = req("POST", "/api/logout", {}, cookie=f"{c_old}; {c_new}")
                self.assertEqual(st, 200)
                st_after, _, _ = req("GET", "/api/me", cookie=c_new)
                self.assertEqual(st_after, 401)

            # Re-login alice with expired password -> mutating /api/reservations blocked with 403
            with mock.patch.object(app_main, "pam_authenticate_user", return_value=True), \
                 mock.patch.object(app_main, "is_password_expired", return_value=True):
                _, _, sc_exp = req("POST", "/api/login", {"username": "alice", "password": "pw"})
                c_exp = sc_exp.split(";", 1)[0]
                now = int(time.time())
                st_blk, d_blk, _ = req("POST", "/api/reservations", {"start_ts": now, "end_ts": now + 3600}, cookie=c_exp)
                self.assertEqual(st_blk, 403)
                self.assertIn("修改", d_blk["detail"])

            # Fix 5B: immediate rebook after early-ending active idle booking carries over idle_seconds
            now = int(time.time())
            with db_mod.db_session(immediate=True) as conn:
                conn.execute(
                    """
                    INSERT INTO reservations
                    (username, start_ts, end_ts, purpose, status, requires_over48h, approved_by,
                     idle_seconds, warned_5h, actual_start_ts, actual_end_ts, end_reason, created_at, updated_at)
                    VALUES ('alice', ?, ?, 'prev-idle', 'cancelled', 0, 'auto', 19000, 1, ?, ?, 'user_early_end', ?, ?)
                    """,
                    (now - 20000, now + 3600, now - 20000, now - 30, now - 20000, now - 30),
                )
            with mock.patch.object(app_main, "pam_authenticate_user", return_value=True), \
                 mock.patch.object(app_main, "is_password_expired", return_value=False), \
                 mock.patch.object(app_main, "trigger_enforcer_sync", return_value=True):
                _, _, sc_ok = req("POST", "/api/login", {"username": "alice", "password": "pw"})
                c_ok = sc_ok.split(";", 1)[0]
                st_rb, d_rb, _ = req("POST", "/api/reservations", {"start_ts": now, "end_ts": now + 7200}, cookie=c_ok)
                self.assertEqual(st_rb, 200)
                self.assertEqual(d_rb["reservation"]["idle_seconds"], 19000)
                self.assertEqual(d_rb["reservation"]["warned_5h"], 1)

                # Fix 13: /api/overview uses disk_quotas and slurm_jobs from status.json snapshot
                snap = {
                    "updated_at": now,
                    "gpu": {"available": True, "name": "Snap GPU", "util_percent": 11, "compute_apps": []},
                    "disk_quotas": {"alice": {"used_gb": 12.3, "soft_gb": 285.0, "hard_gb": 300.0, "status": "ok"}},
                    "slurm_jobs": [{"job_id": "99", "user": "alice", "name": "snap", "state": "RUNNING", "time_used": "0:01", "time_limit": "1:00", "cpus": "4", "mem": "30G", "gres": "gpu:1", "reason_or_node": "spark"}],
                }
                (self.run_dir / "status.json").write_text(json.dumps(snap), encoding="utf-8")
                with mock.patch.object(app_main, "get_all_disk_quotas", side_effect=AssertionError("must read cached disk_quotas")), \
                     mock.patch.object(app_main, "get_slurm_queue", side_effect=AssertionError("must read cached slurm_jobs")):
                    st_ov, ov, _ = req("GET", "/api/overview", cookie=c_ok)
                self.assertEqual(st_ov, 200)
                self.assertEqual(ov["me"]["disk_usage"]["used_gb"], 12.3)
                self.assertEqual(ov["slurm_jobs"][0]["job_id"], "99")
        finally:
            server.should_exit = True
            t.join(timeout=5.0)

    def test_zero_disruption_live_upgrade_safeguards(self):
        from enforcer.daemon import _effective_booked_quota

        now = int(time.time())
        status_path = self.run_dir / "status.json"

        # 1. apply_boot_or_resume_gpu_acls: missing / expired / stale -> None; fresh active -> alice
        if status_path.exists():
            status_path.unlink()
        with mock.patch.object(sysops_mod, "apply_gpu_acls", return_value=(True, "ok")) as m_acl:
            sysops_mod.apply_boot_or_resume_gpu_acls(now=now)
        m_acl.assert_called_once_with(None)

        status_path.write_text(
            json.dumps({"active_username": "alice", "updated_at": now - 10, "active_chain_end_ts": now - 1}),
            encoding="utf-8",
        )
        with mock.patch.object(sysops_mod, "apply_gpu_acls", return_value=(True, "ok")) as m_acl:
            sysops_mod.apply_boot_or_resume_gpu_acls(now=now)
        m_acl.assert_called_once_with(None)

        status_path.write_text(
            json.dumps({"active_username": "alice", "updated_at": now - 600, "active_chain_end_ts": now + 3600}),
            encoding="utf-8",
        )
        with mock.patch.object(sysops_mod, "apply_gpu_acls", return_value=(True, "ok")) as m_acl:
            sysops_mod.apply_boot_or_resume_gpu_acls(now=now)
        m_acl.assert_called_once_with(None)

        status_path.write_text(
            json.dumps({"active_username": "alice", "updated_at": now - 15, "active_chain_end_ts": now + 3600}),
            encoding="utf-8",
        )
        with mock.patch.object(sysops_mod, "apply_gpu_acls", return_value=(True, "ok")) as m_acl:
            sysops_mod.apply_boot_or_resume_gpu_acls(now=now)
        m_acl.assert_called_once_with("alice")

        # 2. _effective_booked_quota resident memory floor prevents cgroup OOM
        _, eff_q = _effective_booked_quota(
            self.base_cfg["quotas"]["booked"],
            {"cpus": 8, "mem_mb": 98304},
            current_slice_mem_mb=9000,
        )
        self.assertEqual(eff_q["memory_max"], "11264M")
        self.assertEqual(eff_q["memory_high"], "10752M")
        self.assertEqual(eff_q["cpu_quota"], "800%")

        # 3. Low-util Slurm GPU job & CPU-active CUDA process must NOT count as idle
        daemon = EnforcerDaemon()
        with db_mod.db_session(immediate=True) as conn:
            conn.execute("DELETE FROM reservations")
            conn.execute(
                """
                INSERT INTO reservations
                (username, start_ts, end_ts, purpose, status, requires_over48h, approved_by, idle_seconds, created_at, updated_at)
                VALUES ('alice', ?, ?, 'small-gru', 'active', 0, 'auto', 1200, ?, ?)
                """,
                (now - 3600, now + 7200, now - 3600, now - 3600),
            )
            res_id = conn.execute("SELECT id FROM reservations WHERE username='alice'").fetchone()["id"]
        daemon.last_active_res_id = res_id
        daemon.last_active_user = "alice"
        daemon.last_poll_ts = now - 30

        gpu_zero_util = {
            "available": True,
            "util_percent": 0,
            "mem_util_percent": 0,
            "compute_apps": [{"pid": 7777, "uid": 1001, "username": "alice"}],
        }
        gpu_slurm = [
            {"job_id": "647", "user": "alice", "state": "RUNNING", "cpus": "2", "mem": "30G", "gres": "gres/gpu:gb10:1"},
        ]

        def _run_idle_tick(tick_ts, jobs, ticks_val):
            with mock.patch("enforcer.daemon.time.time", return_value=float(tick_ts)), \
                 mock.patch("enforcer.daemon.get_gpu_status", return_value=gpu_zero_util), \
                 mock.patch("enforcer.daemon.apply_gpu_acls", return_value=(True, "ok")), \
                 mock.patch("enforcer.daemon.sync_slurm_partition", return_value=(True, "ok")), \
                 mock.patch("enforcer.daemon.apply_slice_limits", return_value=(True, "ok")), \
                 mock.patch("enforcer.daemon.get_all_disk_quotas", return_value={"admin1": {"hard_kb": 1}, "alice": {"hard_kb": 1}, "bob": {"hard_kb": 1}}), \
                 mock.patch("enforcer.daemon.get_active_loginctl_users", return_value={}), \
                 mock.patch("enforcer.daemon.get_user_pids", return_value=[]), \
                 mock.patch("enforcer.daemon.ensure_slurm_account_user", return_value=(True, "ok")), \
                 mock.patch("enforcer.daemon.slurm_available", return_value=True), \
                 mock.patch("enforcer.daemon.get_slurm_queue", return_value=jobs), \
                 mock.patch("enforcer.daemon.get_user_slice_memory_current_mb", return_value=0), \
                 mock.patch("enforcer.daemon.get_clk_tck", return_value=100), \
                 mock.patch("enforcer.daemon.read_pid_cpu_ticks", return_value=ticks_val), \
                 mock.patch("enforcer.daemon.notify_user_ttys", return_value=0), \
                 mock.patch("enforcer.daemon.write_slurm_active_env"):
                daemon.run_once()
            with db_mod.db_session() as conn:
                return conn.execute("SELECT idle_seconds FROM reservations WHERE id=?", (res_id,)).fetchone()["idle_seconds"]

        # 3a. Running Slurm GPU job with 0% util resets idle_seconds to 0
        self.assertEqual(_run_idle_tick(now, gpu_slurm, 1000), 0)

        # 3b. No Slurm job, CUDA PID advancing 600 ticks in 30s (0.20 cores >= 0.10) stays at 0
        with db_mod.db_session(immediate=True) as conn:
            conn.execute("UPDATE reservations SET idle_seconds=900 WHERE id=?", (res_id,))
        self.assertEqual(_run_idle_tick(now + 30, [], 1600), 0)

        # 3c. No Slurm job, CUDA PID with 0 tick delta counts as idle (+30s)
        self.assertEqual(_run_idle_tick(now + 60, [], 1600), 30)

        # 4. Static checks on service unit, JupyterHub config, and install.sh
        enf_unit = (REPO_ROOT / "deploy" / "systemd" / "spark-booking-enforcer.service").read_text(encoding="utf-8")
        self.assertIn("apply_boot_or_resume_gpu_acls", enf_unit)
        jh_cfg = (REPO_ROOT / "config" / "jupyterhub" / "jupyterhub_config.py").read_text(encoding="utf-8")
        self.assertIn("c.JupyterHub.cleanup_servers = False", jh_cfg)
        in_sh = (REPO_ROOT / "deploy" / "install.sh").read_text(encoding="utf-8")
        self.assertIn("jupyter-*-singleuser.service", in_sh)


if __name__ == "__main__":
    unittest.main()
