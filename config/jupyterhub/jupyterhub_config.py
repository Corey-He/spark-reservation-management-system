import contextlib
import logging
import pwd
import re
import sqlite3
from pathlib import Path

from jupyterhub.auth import PAMAuthenticator
from systemdspawner import SystemdSpawner
from tornado import web

BOOKING_DB = Path("/var/lib/spark-booking/booking.db")
USERNAME_RE = re.compile(r"^[a-z][a-z0-9_-]{1,30}$")
NON_LOGIN_SHELL_NAMES = {"nologin", "false", "sync", "halt", "shutdown"}
EXCLUDED_SYSTEM_USERS = {"nobody", "slurm", "munge"}
PAM_NEW_AUTHTOK_REQD = 12
_LOG = logging.getLogger("spark-booking.jupyterhub")


def _read_shadow_fields(username):
    """Read (password_hash, lstchg) from /etc/shadow for username when accessible."""
    if not username or not USERNAME_RE.match(username):
        return None
    try:
        content = Path("/etc/shadow").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    prefix = f"{username}:"
    for line in content.splitlines():
        if line.startswith(prefix):
            parts = line.split(":")
            if len(parts) >= 3:
                return parts[1], parts[2]
            return None
    return None


def _pamela_auth(pamela_mod, username, password, service, encoding):
    kwargs = {"service": service, "encoding": encoding}
    try:
        return pamela_mod.authenticate(username, password, resetcreds=False, **kwargs)
    except TypeError:
        return pamela_mod.authenticate(username, password, **kwargs)


def _is_managed_human_user(username):
    if not username or not USERNAME_RE.match(username):
        return False
    try:
        entry = pwd.getpwnam(username)
    except KeyError:
        return False
    shell_name = Path(entry.pw_shell or "").name
    return (
        1000 <= entry.pw_uid < 60000
        and entry.pw_name not in EXCLUDED_SYSTEM_USERS
        and shell_name not in NON_LOGIN_SHELL_NAMES
    )


def _load_booking_users():
    admins = set()
    disabled = set()
    managed = set()
    if not BOOKING_DB.exists():
        return admins, disabled, managed, True
    try:
        uri = f"file:{BOOKING_DB}?mode=ro"
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as conn:
            conn.execute("PRAGMA busy_timeout=5000;")
            for username, role, dis in conn.execute("SELECT username, role, disabled FROM users_meta"):
                managed.add(username)
                if dis:
                    disabled.add(username)
                elif role == "admin":
                    admins.add(username)
        return admins, disabled, managed, True
    except Exception as e:
        _LOG.error("Failed to read spark-booking DB %s (fail-closed): %s", BOOKING_DB, e)
        return set(), set(), set(), False


def _is_user_allowed(username):
    if not _is_managed_human_user(username):
        return False, "仅允许托管的普通用户或管理员账号登录。"
    _, disabled, _, db_ok = _load_booking_users()
    if not db_ok:
        return False, "预约系统用户库暂时不可用，已拒绝登录，请稍后重试。"
    if username in disabled:
        return False, "账号已被管理员禁用。"
    return True, "ok"


class SparkBookingPAMAuthenticator(PAMAuthenticator):
    """PAM authenticator synced dynamically with spark-booking disabled/admin state."""

    def check_allowed(self, username, authentication=None):
        ok, _ = _is_user_allowed(username)
        return ok

    async def authenticate(self, handler, data):
        username = (data or {}).get("username", "").strip()
        password = (data or {}).get("password", "")
        ok, reason = _is_user_allowed(username)
        if not ok:
            self.log.warning("Blocked JupyterHub login for %s: %s", username, reason)
            return None
        if not password:
            return None
        try:
            import pamela
        except ImportError:
            return await super().authenticate(handler, data)

        service = getattr(self, "service", "login")
        encoding = getattr(self, "encoding", "utf-8")
        try:
            _pamela_auth(pamela, username, password, service=service, encoding=encoding)
            return username
        except pamela.PAMError as e:
            errno = getattr(e, "errno", None)
            if errno == PAM_NEW_AUTHTOK_REQD:
                fields = _read_shadow_fields(username)
                if fields is not None and fields[0].startswith(("!", "*")):
                    self.log.warning("Blocked locked account %s with PAM_NEW_AUTHTOK_REQD", username)
                    return None
                self.log.info("Allowing JupyterHub login for %s with pending initial password change", username)
                return username
            self.log.warning("PAM authentication failed for %s: errno=%s err=%s", username, errno, e)
            return None

    async def post_auth_hook(self, authenticator, handler, authentication):
        uname = authentication.get("name")
        if not _is_managed_human_user(uname):
            raise web.HTTPError(403, "仅允许托管的普通用户或管理员账号登录。")
        admins, disabled, _, db_ok = _load_booking_users()
        if not db_ok:
            raise web.HTTPError(503, "预约系统用户库暂时不可用，请稍后重试。")
        if uname in disabled:
            raise web.HTTPError(403, "账号已被管理员禁用。")
        authentication["admin"] = uname in admins
        return authentication


class SparkBookingSystemdSpawner(SystemdSpawner):
    """Run each user's JupyterLab server inside user-<uid>.slice so spark-booking limits always apply."""

    def start(self):
        uname = self.user.name
        ok, reason = _is_user_allowed(uname)
        if not ok:
            raise web.HTTPError(403, reason)
        try:
            entry = pwd.getpwnam(uname)
        except KeyError:
            raise web.HTTPError(404, f"系统用户 {uname} 不存在。")
        self.slice = f"user-{entry.pw_uid}.slice"
        return super().start()

    def get_env(self):
        env = super().get_env()
        uname = self.user.name
        try:
            home = pwd.getpwnam(uname).pw_dir
        except KeyError:
            raise web.HTTPError(404, f"系统用户 {uname} 不存在。")
        env.update({
            "PATH": "/opt/conda/envs/jupyterhub/bin:/opt/conda/condabin:/usr/local/cuda/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            "CONDA_ENVS_PATH": f"{home}/.conda/envs:/opt/conda/envs",
            "CONDA_PKGS_DIRS": f"{home}/.conda/pkgs,/opt/conda/pkgs",
            "JUPYTER_PATH": f"{home}/.local/share/jupyter:/usr/local/share/jupyter",
            "PYTHONNOUSERSITE": "1",
            "PIP_USER": "0",
            "SHELL": "/bin/bash",
        })
        return env


c = get_config()  # noqa: F821

# Network & persistence
c.JupyterHub.bind_url = "http://0.0.0.0:8000"
c.JupyterHub.db_url = "sqlite:////var/lib/jupyterhub/jupyterhub.sqlite"
c.JupyterHub.cookie_secret_file = "/var/lib/jupyterhub/jupyterhub_cookie_secret"
c.ConfigurableHTTPProxy.pid_file = "/var/lib/jupyterhub/jupyterhub-proxy.pid"
c.JupyterHub.shutdown_on_logout = False
c.JupyterHub.cleanup_servers = False
c.JupyterHub.allow_named_servers = False

# Auth: local Linux PAM accounts dynamically synced with spark-booking DB
c.JupyterHub.authenticator_class = SparkBookingPAMAuthenticator
c.Authenticator.any_allow_config = True
c.PAMAuthenticator.service = "login"
c.PAMAuthenticator.open_sessions = False


def _check_disabled_hook(spawner):
    ok, reason = _is_user_allowed(spawner.user.name)
    if not ok:
        raise web.HTTPError(403, reason)


c.Spawner.pre_spawn_hook = _check_disabled_hook

# Spawner binding into user-<uid>.slice + nb_conda_kernels auto-discovery
c.JupyterHub.spawner_class = SparkBookingSystemdSpawner
c.SystemdSpawner.user_workingdir = "/home/{USERNAME}"
c.SystemdSpawner.unit_name_template = "jupyter-{USERNAME}-singleuser"
c.SystemdSpawner.unit_extra_properties = {"UMask": "0077"}
c.SystemdSpawner.disable_user_sudo = True
c.SystemdSpawner.default_url = "/lab"
c.SystemdSpawner.isolate_tmp = False
c.SystemdSpawner.isolate_devices = False
c.SystemdSpawner.cmd = ["/opt/conda/envs/jupyterhub/bin/jupyterhub-singleuser"]
c.SystemdSpawner.args = [
    "--ServerApp.kernel_spec_manager_class=nb_conda_kernels.CondaKernelSpecManager",
    "--CondaKernelSpecManager.env_filter=.*(_user_default_template|jupyterhub)$",
    "--CondaKernelSpecManager.name_format={{0}}",
    "--MappingKernelManager.cull_idle_timeout=21600",
    "--MappingKernelManager.cull_interval=600",
    "--MappingKernelManager.cull_busy=False",
    "--MappingKernelManager.cull_connected=True",
    "--ServerApp.shutdown_no_activity_timeout=3600",
]
c.Spawner.start_timeout = 90
c.Spawner.http_timeout = 60
