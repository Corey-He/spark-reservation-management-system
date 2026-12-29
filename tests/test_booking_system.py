import http.client
import json
import os
import pwd
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent

from common import config as cfg_mod
from common import db as db_mod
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
             mock.patch.object(sysops_mod.os, "chown") as mock_chown, \
             mock.patch.object(sysops_mod.os, "chmod") as mock_chmod:
            ok, msg, uid = sysops_mod.create_linux_user("newstu", "initpass1", provision_conda=False)
        self.assertTrue(ok, msg)
        self.assertEqual(uid, 1020)
        self.assertTrue(fake_home.is_dir())
        self.assertTrue(any(c.args[0] == fake_home and c.args[1:] == (1020, 1020) for c in mock_chown.call_args_list))
        self.assertTrue(any(c.args == (fake_home, 0o700) for c in mock_chmod.call_args_list))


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
        self.assertNotIn('type="datetime-local"', raw_html)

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
             mock.patch.object(self.app_main, "get_gpu_status", return_value={"available": True, "name": "GB10", "util_percent": 0, "compute_apps": []}), \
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

    def test_cached_gpu_status_prefers_fresh_snapshot_and_falls_back(self):
        cached_gpu = {"available": True, "name": "Cached GB10", "util_percent": 42, "compute_apps": []}
        status_path = self.run_dir / "status.json"
        status_path.write_text(
            json.dumps({"updated_at": int(time.time()), "gpu": cached_gpu}),
            encoding="utf-8",
        )
        with mock.patch.object(self.app_main, "get_gpu_status", side_effect=AssertionError("should not call nvidia-smi")):
            got = self.app_main._get_cached_gpu_status()
        self.assertEqual(got, cached_gpu)

        # Stale snapshot -> fallback to get_gpu_status()
        status_path.write_text(
            json.dumps({"updated_at": int(time.time()) - 300, "gpu": cached_gpu}),
            encoding="utf-8",
        )
        live_gpu = {"available": True, "name": "Live GB10", "util_percent": 5, "compute_apps": []}
        with mock.patch.object(self.app_main, "get_gpu_status", return_value=live_gpu) as mock_gpu:
            got_stale = self.app_main._get_cached_gpu_status()
        self.assertEqual(got_stale, live_gpu)
        self.assertEqual(mock_gpu.call_count, 1)

        # Missing snapshot -> fallback to get_gpu_status()
        status_path.unlink()
        with mock.patch.object(self.app_main, "get_gpu_status", return_value=live_gpu) as mock_gpu:
            got_missing = self.app_main._get_cached_gpu_status()
        self.assertEqual(got_missing, live_gpu)
        self.assertEqual(mock_gpu.call_count, 1)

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
             mock.patch.object(self.app_main, "get_gpu_status", return_value={"available": True, "name": "GB10", "util_percent": 0, "compute_apps": []}), \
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


if __name__ == "__main__":
    unittest.main()
