import pwd
import sqlite3
from pathlib import Path

from jupyterhub.auth import PAMAuthenticator
from systemdspawner import SystemdSpawner
from tornado import web

BOOKING_DB = Path("/var/lib/spark-booking/booking.db")


def _load_booking_users():
    admins = set()
    disabled = set()
    if BOOKING_DB.exists():
        try:
            conn = sqlite3.connect(str(BOOKING_DB), timeout=5.0)
            for username, role, dis in conn.execute("SELECT username, role, disabled FROM users_meta"):
                if dis:
                    disabled.add(username)
                elif role == "admin":
                    admins.add(username)
            conn.close()
        except Exception:
            pass
    return admins, disabled


class SparkBookingPAMAuthenticator(PAMAuthenticator):
    """PAM authenticator synced dynamically with spark-booking disabled/admin state."""

    def check_allowed(self, username, authentication=None):
        _, disabled = _load_booking_users()
        if username in disabled:
            return False
        return True

    async def authenticate(self, handler, data):
        username = (data or {}).get("username", "").strip()
        _, disabled = _load_booking_users()
        if username in disabled:
            self.log.warning("Blocked disabled spark-booking user login: %s", username)
            return None
        return await super().authenticate(handler, data)

    async def post_auth_hook(self, authenticator, handler, authentication):
        admins, disabled = _load_booking_users()
        uname = authentication.get("name")
        if uname in disabled:
            raise web.HTTPError(403, "账号已被管理员禁用。")
        authentication["admin"] = uname in admins
        return authentication


class SparkBookingSystemdSpawner(SystemdSpawner):
    """Run each user's JupyterLab server inside user-<uid>.slice so spark-booking limits always apply."""

    def start(self):
        _, disabled = _load_booking_users()
        uname = self.user.name
        if uname in disabled:
            raise web.HTTPError(403, "账号已被管理员禁用，无法启动 JupyterLab。")
        try:
            entry = pwd.getpwnam(uname)
        except KeyError:
            raise web.HTTPError(404, f"系统用户 {uname} 不存在。")
        self.slice = f"user-{entry.pw_uid}.slice"
        return super().start()

    def get_env(self):
        env = super().get_env()
        uname = self.user.name
        home = pwd.getpwnam(uname).pw_dir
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
c.JupyterHub.allow_named_servers = False

# Auth: local Linux PAM accounts dynamically synced with spark-booking DB
c.JupyterHub.authenticator_class = SparkBookingPAMAuthenticator
c.Authenticator.any_allow_config = True
c.PAMAuthenticator.service = "login"
c.PAMAuthenticator.open_sessions = False
_init_admins, _ = _load_booking_users()
c.Authenticator.admin_users = _init_admins


def _check_disabled_hook(spawner):
    _, disabled = _load_booking_users()
    if spawner.user.name in disabled:
        raise web.HTTPError(403, "账号已被管理员禁用。")


c.Spawner.pre_spawn_hook = _check_disabled_hook

# Spawner binding into user-<uid>.slice + nb_conda_kernels auto-discovery
c.JupyterHub.spawner_class = SparkBookingSystemdSpawner
c.SystemdSpawner.user_workingdir = "/home/{USERNAME}"
c.SystemdSpawner.unit_name_template = "jupyter-{USERNAME}-singleuser"
c.SystemdSpawner.disable_user_sudo = True
c.SystemdSpawner.default_url = "/lab"
c.SystemdSpawner.isolate_tmp = False
c.SystemdSpawner.isolate_devices = False
c.SystemdSpawner.cmd = ["/opt/conda/envs/jupyterhub/bin/jupyterhub-singleuser"]
c.SystemdSpawner.args = [
    "--ServerApp.kernel_spec_manager_class=nb_conda_kernels.CondaKernelSpecManager",
    "--CondaKernelSpecManager.env_filter=.*(_user_default_template|jupyterhub)$",
    "--CondaKernelSpecManager.name_format={{0}}",
]
c.Spawner.start_timeout = 90
c.Spawner.http_timeout = 60
