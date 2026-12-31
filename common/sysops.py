import csv
import glob
import common._posix_compat  # noqa: F401
import grp
import io
import json
import os
import pwd
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from common.config import (
    get_enforcer_pid_path,
    get_group_policy,
    get_provisioning_dir,
    get_slurm_default_account,
    get_slurm_state_path,
    get_status_json_path,
    load_config,
)
from common.db import EXCLUDED_SYSTEM_USERS, NON_LOGIN_SHELL_NAMES

USERNAME_RE = re.compile(r"^[a-z][a-z0-9_-]{1,30}$")
GROUPNAME_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
FUSER_PID_RE = re.compile(r"^(\d+)[A-Za-z]*$")
PAM_NEW_AUTHTOK_REQD = 12

STANDARD_MANAGEABLE_GROUPS = (
    "sparkusers",
    "sudo",
    "docker",
    "adm",
    "users",
    "video",
    "render",
    "plugdev",
    "dialout",
    "audio",
    "dip",
    "lpadmin",
    "netdev",
)
HIGH_PRIVILEGE_GROUPS = {"sudo", "docker", "adm", "video", "render"}
FORBIDDEN_GROUPS = {
    "root", "daemon", "bin", "sys", "sync", "games", "man", "lp", "mail",
    "news", "uucp", "proxy", "www-data", "backup", "list", "irc", "shadow",
    "utmp", "sasl", "disk", "kmem", "tty", "klog", "crontab", "syslog",
    "messagebus", "ssl-cert", "slurm", "munge", "mysql", "gdm", "nogroup",
    "ssh", "_ssh", "staff",
}
GROUP_DESCRIPTIONS_CN = {
    "sparkusers": "普通用户基础组",
    "sudo": "系统管理员权限（可执行 sudo）",
    "docker": "Docker 权限（等同 root 风险）",
    "adm": "系统日志读取权限",
    "users": "Linux 通用用户组",
    "video": "视频设备访问（高权限，可能接触渲染节点）",
    "render": "渲染节点访问（高权限，可能绕过设备隔离）",
    "plugdev": "可移动设备访问",
    "dialout": "串口设备访问",
    "audio": "音频设备访问",
    "dip": "拨号/网络接口管理",
    "lpadmin": "打印管理",
    "netdev": "网络设备管理",
}

GPU_ALL_DEVS = [
    "/dev/nvidia0",
    "/dev/nvidiactl",
    "/dev/nvidia-uvm",
    "/dev/nvidia-uvm-tools",
    "/dev/nvidia-modeset",
]
GPU_DISPLAY_DEVS = [
    "/dev/nvidia0",
    "/dev/nvidiactl",
    "/dev/nvidia-modeset",
]

_TRUSTED_SYS_BIN_PREFIXES = (
    "/usr/bin/",
    "/bin/",
    "/usr/sbin/",
    "/sbin/",
    "/usr/libexec/",
    "/usr/lib/",
    "/lib/",
)

DESKTOP_PROTECTED_COMMS = {
    "Xorg",
    "Xorg.wrap",
    "gnome-shell",
    "gnome-shell-cal",
    "gdm-x-session",
    "gdm-wayland-ses",
    "gnome-session-b",
}
DESKTOP_PROTECTED_EXE_NAMES = {
    "Xorg",
    "Xorg.wrap",
    "gnome-shell",
    "gnome-shell-calendar-server",
    "gdm-x-session",
    "gdm-wayland-session",
    "gnome-session-binary",
}

SESSION_PROTECTED_COMMS = {
    "sshd",
    "bash",
    "sh",
    "dash",
    "zsh",
    "fish",
    "sftp-server",
    "systemd",
    "(sd-pam)",
    "dbus-daemon",
    "ssh-agent",
    "gpg-agent",
    "login",
    "su",
    "sudo",
    "scp",
    "rsync",
}
SESSION_PROTECTED_EXE_NAMES = {
    "sshd",
    "bash",
    "sh",
    "dash",
    "zsh",
    "fish",
    "sftp-server",
    "systemd",
    "dbus-daemon",
    "ssh-agent",
    "gpg-agent",
    "login",
    "su",
    "sudo",
    "scp",
    "rsync",
}

CPU_POWER_HWMON_NAMES = {
    "coretemp",
    "k10temp",
    "zenpower",
    "fam15h_power",
    "cpu_thermal",
    "soc_thermal",
    "grace_power",
    "arm_scmi",
}

_PAM_LOCK = threading.Lock()


def _run(
    cmd: List[str],
    input_text: Optional[str] = None,
    timeout: int = 20,
    c_locale: bool = False,
) -> subprocess.CompletedProcess:
    env = None
    if c_locale:
        env = os.environ.copy()
        env["LC_ALL"] = "C"
        env["LANG"] = "C"
    try:
        return subprocess.run(
            cmd,
            input=input_text,
            text=True,
            capture_output=True,
            timeout=timeout,
            env=env,
            check=False,
        )
    except FileNotFoundError:
        return subprocess.CompletedProcess(cmd, 127, "", f"command not found: {cmd[0]}")
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, 124, "", f"command timed out after {timeout}s")


def validate_username(username: str) -> bool:
    return bool(USERNAME_RE.match(username or ""))


def validate_password(password: str) -> Tuple[bool, str]:
    if not isinstance(password, str):
        return False, "密码格式无效"
    if len(password) < 6:
        return False, "密码长度至少为 6 位"
    if len(password) > 128:
        return False, "密码长度不能超过 128 位"
    for ch in password:
        if ord(ch) < 32 or ord(ch) == 127:
            return False, "密码不能包含换行或控制字符"
    return True, "ok"


def _validate_managed_human_user(username: str) -> Tuple[bool, str, Optional[pwd.struct_passwd]]:
    if not validate_username(username):
        return False, "用户名格式无效", None
    try:
        entry = pwd.getpwnam(username)
    except KeyError:
        return False, "用户不存在", None
    shell_name = Path(entry.pw_shell or "").name
    if (
        entry.pw_uid < 1000
        or entry.pw_uid >= 60000
        or entry.pw_name in EXCLUDED_SYSTEM_USERS
        or shell_name in NON_LOGIN_SHELL_NAMES
    ):
        return False, "禁止操作非托管系统账号", None
    return True, "ok", entry


def _read_shadow_entry(username: str) -> Optional[Tuple[str, str, str, str]]:
    """Read (password_hash, lstchg, min_days, max_days) from /etc/shadow when accessible."""
    if not validate_username(username):
        return None
    shadow_path = Path("/etc/shadow")
    try:
        content = shadow_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    prefix = f"{username}:"
    for line in content.splitlines():
        if line.startswith(prefix):
            parts = line.split(":")
            if len(parts) >= 3:
                return (
                    parts[1],
                    parts[2],
                    parts[3] if len(parts) >= 4 else "",
                    parts[4] if len(parts) >= 5 else "",
                )
            return None
    return None


def _read_shadow_fields(username: str) -> Optional[Tuple[str, str]]:
    """Read (password_hash, lstchg) from /etc/shadow for username when accessible."""
    entry = _read_shadow_entry(username)
    if entry is None:
        return None
    return entry[0], entry[1]


def is_password_expired(username: str) -> bool:
    """Return True if account password is valid (not locked) and expired (sp_lstchg==0 or past sp_max)."""
    entry = _read_shadow_entry(username)
    if entry is None:
        return False
    pw_hash, lstchg, _, max_days = entry
    if not pw_hash or pw_hash.startswith(("!", "*")):
        return False
    lstchg_s = lstchg.strip()
    if lstchg_s == "0":
        return True
    max_s = max_days.strip()
    if lstchg_s.isdigit() and max_s.isdigit():
        lstchg_day = int(lstchg_s)
        max_day = int(max_s)
        if lstchg_day > 0 and 0 < max_day < 99999:
            today_day = int(time.time()) // 86400
            if today_day > (lstchg_day + max_day):
                return True
    return False


def pam_authenticate_detailed(username: str, password: str) -> Tuple[bool, bool, str]:
    """Authenticate via PAM, returning (ok, must_change_pw, reason)."""
    if not validate_username(username) or not password:
        return False, False, "invalid_input"
    try:
        import pam
        with _PAM_LOCK:
            p = pam.pam()
            try:
                ok = bool(p.authenticate(username, password, service="login", resetcreds=False))
            except TypeError:
                ok = bool(p.authenticate(username, password, service="login"))
            code = getattr(p, "code", None)
            reason = str(getattr(p, "reason", "") or "auth_failed")
    except Exception as e:
        print(f"[auth] PAM exception for {username}: {e}", file=sys.stderr, flush=True)
        return False, False, f"pam_exception: {e}"

    if ok:
        return True, is_password_expired(username), "ok"

    if code == PAM_NEW_AUTHTOK_REQD:
        fields = _read_shadow_fields(username)
        if fields is not None and fields[0].startswith(("!", "*")):
            print(f"[auth] PAM rejected locked account {username} with code={code}", file=sys.stderr, flush=True)
            return False, False, "account_locked"
        return True, True, "password_change_required"

    print(f"[auth] PAM auth failed for {username}: code={code} reason={reason}", file=sys.stderr, flush=True)
    return False, False, reason


def pam_authenticate_user(username: str, password: str) -> bool:
    ok, _, _ = pam_authenticate_detailed(username, password)
    return ok


def user_exists(username: str) -> bool:
    try:
        pwd.getpwnam(username)
        return True
    except KeyError:
        return False


def get_uid(username: str) -> Optional[int]:
    try:
        return pwd.getpwnam(username).pw_uid
    except KeyError:
        return None


CONDA_BIN = "/opt/conda/bin/conda"
CONDA_USER_TEMPLATE = "/opt/conda/envs/_user_default_template"


def conda_provisioning_available() -> bool:
    return os.path.exists(CONDA_BIN) and os.path.isdir(CONDA_USER_TEMPLATE)


def _conda_sentinel_path(username: str) -> Path:
    if not validate_username(username):
        raise ValueError(f"invalid username for sentinel: {username}")
    return get_provisioning_dir() / f"{username}.conda.provisioning"


def _lchown_tree(root_path: Path, uid: int, gid: int) -> None:
    if not root_path.exists() or root_path.is_symlink():
        return
    if not hasattr(os, "lchown"):
        return
    try:
        os.lchown(root_path, uid, gid)
    except OSError:
        pass
    for root, dirs, files in os.walk(root_path, followlinks=False):
        if os.path.islink(root):
            continue
        try:
            os.lchown(root, uid, gid)
        except OSError:
            pass
        for dn in dirs:
            p = os.path.join(root, dn)
            try:
                os.lchown(p, uid, gid)
            except OSError:
                pass
        for fn in files:
            p = os.path.join(root, fn)
            try:
                os.lchown(p, uid, gid)
            except OSError:
                pass


def _ensure_safe_user_dir(
    home: Path,
    rel_parts: Tuple[str, ...],
    uid: int,
    gid: int,
    mode: int = 0o700,
) -> Tuple[bool, str, Optional[Path]]:
    try:
        home_st = os.lstat(home)
    except OSError as e:
        return False, f"home inaccessible: {e}", None
    if stat.S_ISLNK(home_st.st_mode) or not stat.S_ISDIR(home_st.st_mode):
        return False, "refusing to operate on symlinked or non-directory home", None

    cur = home
    for part in rel_parts:
        cur = cur / part
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            try:
                cur.mkdir(mode=mode)
            except OSError as e:
                return False, f"mkdir {cur.name} failed: {e}", None
            if hasattr(os, "lchown"):
                try:
                    os.lchown(cur, uid, gid)
                except OSError:
                    pass
            try:
                os.chmod(cur, mode)
            except OSError:
                pass
            continue
        except OSError as e:
            return False, f"lstat {cur.name} failed: {e}", None
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            return False, f"refusing to traverse symlinked path: {cur}", None
        if hasattr(os, "lchown"):
            try:
                os.lchown(cur, uid, gid)
            except OSError:
                pass
        try:
            os.chmod(cur, mode)
        except OSError:
            pass
    return True, "ok", cur


def _read_user_file_safe(path: Path) -> Tuple[bool, str]:
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(str(path), flags)
    except FileNotFoundError:
        return True, ""
    except OSError as e:
        return False, f"refusing to read unsafe file {path.name}: {e}"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            return False, f"refusing to read non-regular or hard-linked file {path.name}"
        chunks: List[bytes] = []
        while True:
            b = os.read(fd, 65536)
            if not b:
                break
            chunks.append(b)
        return True, b"".join(chunks).decode("utf-8", errors="ignore")
    except OSError as e:
        return False, str(e)
    finally:
        os.close(fd)


def _write_user_file_safe(
    path: Path,
    content: str,
    uid: int,
    gid: int,
    mode: int = 0o600,
    append: bool = False,
) -> Tuple[bool, str]:
    try:
        if path.is_symlink():
            return False, f"refusing to write symlinked {path.name}"
    except OSError:
        return False, f"refusing to write unsafe {path.name}"
    flags = os.O_WRONLY | os.O_CREAT | (os.O_APPEND if append else os.O_TRUNC)
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(str(path), flags, mode)
    except OSError as e:
        return False, f"refusing to write unsafe file {path.name}: {e}"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            return False, f"refusing to write non-regular or hard-linked file {path.name}"
        data = content.encode("utf-8")
        view = memoryview(data)
        written = 0
        while written < len(data):
            n = os.write(fd, view[written:])
            if n <= 0:
                return False, f"short write to {path.name}"
            written += n
        if hasattr(os, "fchown"):
            os.fchown(fd, uid, gid)
        if hasattr(os, "fchmod"):
            os.fchmod(fd, mode)
    except OSError as e:
        return False, f"write {path.name} failed: {e}"
    finally:
        os.close(fd)
    return True, "ok"


def _subproc_demote_kwargs(uid: int, gid: int) -> Dict[str, Any]:
    if hasattr(os, "geteuid") and os.geteuid() == 0 and uid > 0:
        return {"user": uid, "group": gid, "extra_groups": []}
    return {}


def _sanitized_user_env(home: Path, username: str, envs_dir: Path, pkgs_dir: Path) -> Dict[str, str]:
    return {
        "PATH": "/opt/conda/condabin:/usr/local/cuda/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "HOME": str(home),
        "USER": username,
        "LOGNAME": username,
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "CONDA_ENVS_PATH": f"{envs_dir}:/opt/conda/envs",
        "CONDA_PKGS_DIRS": f"{pkgs_dir},/opt/conda/pkgs",
        "PYTHONNOUSERSITE": "1",
        "PIP_USER": "0",
    }


def _is_conda_env_complete(env_dir: Path, sentinel_path: Path) -> bool:
    if sentinel_path.exists():
        return False
    if (env_dir / ".spark_provisioned_ok").is_file() and not (env_dir / ".spark_provisioned_ok").is_symlink():
        return True
    return (env_dir / "bin" / "python").is_file() and (env_dir / "conda-meta" / "history").is_file()


def has_stale_conda_provisioning(username: str, stale_seconds: int = 300) -> bool:
    """Return True if a root-owned provisioning sentinel indicates an interrupted Conda clone."""
    if not conda_provisioning_available() or not validate_username(username):
        return False
    sentinel = _conda_sentinel_path(username)
    try:
        if not sentinel.is_file() or sentinel.is_symlink():
            return False
        return (time.time() - sentinel.stat().st_mtime) >= max(0, int(stale_seconds))
    except OSError:
        return False


def _remove_sentinel_safe(sentinel: Path) -> None:
    try:
        if sentinel.exists() and not sentinel.is_symlink():
            sentinel.unlink()
    except OSError:
        pass


def provision_user_conda(username: str) -> Tuple[bool, str]:
    """Create isolated per-user .condarc, personal default Conda env (--copy), kernel, and .bashrc hook.

    All file writes guard against symlinks/TOCTOU, provisioning state lives under the root-owned
    provisioning directory, and conda/ipykernel execute strictly demoted to the target user's uid/gid.
    """
    if not validate_username(username):
        return False, "invalid_username"
    if not os.path.exists(CONDA_BIN) or not os.path.isdir(CONDA_USER_TEMPLATE):
        return True, "conda_not_installed"
    try:
        entry = pwd.getpwnam(username)
    except KeyError:
        return False, "user_not_found"

    home = Path(entry.pw_dir)
    uid, gid = entry.pw_uid, entry.pw_gid
    ok_c, msg_c, conda_dir = _ensure_safe_user_dir(home, (".conda",), uid, gid, 0o700)
    if not ok_c or conda_dir is None:
        return False, msg_c
    ok_e, msg_e, envs_dir = _ensure_safe_user_dir(home, (".conda", "envs"), uid, gid, 0o700)
    if not ok_e or envs_dir is None:
        return False, msg_e
    ok_p, msg_p, pkgs_dir = _ensure_safe_user_dir(home, (".conda", "pkgs"), uid, gid, 0o700)
    if not ok_p or pkgs_dir is None:
        return False, msg_p

    default_env = envs_dir / "default"
    legacy_sentinel = envs_dir / ".default.provisioning"
    sentinel = _conda_sentinel_path(username)
    sentinel.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        try:
            os.chmod(sentinel.parent, 0o700)
        except OSError:
            pass
    ok_marker = default_env / ".spark_provisioned_ok"
    condarc = home / ".condarc"

    condarc_text = (
        "channels:\n"
        "  - conda-forge\n"
        "channel_priority: flexible\n"
        "auto_activate_base: false\n"
        "envs_dirs:\n"
        f"  - {envs_dir}\n"
        "  - /opt/conda/envs\n"
        "pkgs_dirs:\n"
        f"  - {pkgs_dir}\n"
        "  - /opt/conda/pkgs\n"
    )
    ok_rc, msg_rc = _write_user_file_safe(condarc, condarc_text, uid, gid, 0o600, append=False)
    if not ok_rc:
        return False, msg_rc

    if default_env.is_symlink():
        return False, "refusing to use symlinked default conda env"
    if default_env.exists() and not _is_conda_env_complete(default_env, sentinel):
        shutil.rmtree(default_env, ignore_errors=True)

    user_env = _sanitized_user_env(home, username, envs_dir, pkgs_dir)
    demote = _subproc_demote_kwargs(uid, gid)

    if not default_env.exists():
        sentinel.write_text(str(int(time.time())), encoding="utf-8")
        if os.name == "posix":
            try:
                os.chmod(sentinel, 0o600)
            except OSError:
                pass
        try:
            res = subprocess.run(
                [
                    CONDA_BIN, "create",
                    "--prefix", str(default_env),
                    "--clone", CONDA_USER_TEMPLATE,
                    "--copy", "-y",
                ],
                env=user_env,
                text=True,
                capture_output=True,
                timeout=180,
                check=False,
                **demote,
            )
        except (subprocess.TimeoutExpired, OSError) as e:
            if default_env.exists() and not default_env.is_symlink():
                shutil.rmtree(default_env, ignore_errors=True)
            _remove_sentinel_safe(sentinel)
            _remove_sentinel_safe(legacy_sentinel)
            return False, f"conda clone error: {e}"
        if res.returncode != 0 or not (default_env / "bin" / "python").is_file():
            if default_env.exists() and not default_env.is_symlink():
                shutil.rmtree(default_env, ignore_errors=True)
            _remove_sentinel_safe(sentinel)
            _remove_sentinel_safe(legacy_sentinel)
            return False, res.stderr.strip() or res.stdout.strip() or "conda clone failed"
        _write_user_file_safe(ok_marker, str(int(time.time())), uid, gid, 0o600, append=False)
        _remove_sentinel_safe(sentinel)
        _remove_sentinel_safe(legacy_sentinel)
    else:
        _remove_sentinel_safe(sentinel)
        _remove_sentinel_safe(legacy_sentinel)

    _lchown_tree(conda_dir, uid, gid)
    if os.name == "posix":
        try:
            os.chmod(conda_dir, 0o700)
        except OSError:
            pass

    # Register personal default Jupyter kernel strictly demoted as target user
    kernel_py = default_env / "bin" / "python"
    if kernel_py.exists() and not kernel_py.is_symlink():
        ok_lj, msg_lj, _ = _ensure_safe_user_dir(home, (".local", "share", "jupyter"), uid, gid, 0o700)
        if not ok_lj:
            return False, msg_lj
        try:
            k_res = subprocess.run(
                [
                    str(kernel_py), "-m", "ipykernel", "install",
                    "--prefix", str(home / ".local"),
                    "--name", "default",
                    "--display-name", "个人默认环境 (default)",
                ],
                env=user_env,
                text=True,
                capture_output=True,
                timeout=60,
                check=False,
                **demote,
            )
            if k_res.returncode != 0:
                return False, k_res.stderr.strip() or k_res.stdout.strip() or "ipykernel install failed"
        except (subprocess.TimeoutExpired, OSError) as e:
            return False, f"ipykernel install error: {e}"
        _lchown_tree(home / ".local", uid, gid)

    # Append idempotent interactive-only auto-activation block to .bashrc safely
    bashrc = home / ".bashrc"
    ok_read, content = _read_user_file_safe(bashrc)
    if not ok_read:
        return False, content
    marker = "# spark-booking: personal conda default"
    if marker not in content:
        block = (
            f"\n{marker}\n"
            "export PYTHONNOUSERSITE=1\n"
            "export PIP_USER=0\n"
            "export MAMBA_ROOT_PREFIX=\"/opt/conda\"\n"
            "case \"$-\" in\n"
            "    *i*)\n"
            "        if [ -r /opt/conda/etc/profile.d/conda.sh ]; then . /opt/conda/etc/profile.d/conda.sh; fi\n"
            "        if [ -r /opt/conda/etc/profile.d/mamba.sh ]; then . /opt/conda/etc/profile.d/mamba.sh; fi\n"
            "        export CONDA_ENVS_PATH=\"$HOME/.conda/envs:/opt/conda/envs\"\n"
            "        export CONDA_PKGS_DIRS=\"$HOME/.conda/pkgs,/opt/conda/pkgs\"\n"
            "        if [ -d \"$HOME/.conda/envs/default\" ] && [ \"${CONDA_DEFAULT_ENV:-}\" != \"default\" ]; then\n"
            "            conda activate \"$HOME/.conda/envs/default\" 2>/dev/null || true\n"
            "        fi\n"
            "        ;;\n"
            "esac\n"
        )
        ok_wb, msg_wb = _write_user_file_safe(bashrc, block, uid, gid, 0o600, append=True)
        if not ok_wb:
            return False, msg_wb

    return True, "ok"


def _ensure_umask_in_bashrc(home_dir: Path, uid: int, gid: int) -> None:
    bashrc = home_dir / ".bashrc"
    ok_read, content = _read_user_file_safe(bashrc)
    if not ok_read:
        return
    marker = "# spark-booking: isolate user files"
    if marker not in content:
        addition = f"\n{marker}\numask 077\n"
        _write_user_file_safe(bashrc, addition, uid, gid, 0o600, append=True)


def create_linux_user(
    username: str,
    password: str,
    disk_quota_gb: int = 300,
    disk_soft_ratio: float = 0.95,
    mount: str = "/",
    force_change_pw: bool = False,
    slurm_default_account: Optional[str] = None,
    provision_conda: bool = True,
    extra_groups: Optional[List[str]] = None,
) -> Tuple[bool, str, Optional[int]]:
    if not validate_username(username):
        return False, "用户名格式无效（需以小写字母开头，仅含小写字母/数字/_/-，长度2-31）", None
    ok_pw, msg_pw = validate_password(password)
    if not ok_pw:
        return False, msg_pw, None
    if user_exists(username):
        return False, f"系统用户 {username} 已存在", None

    # Create user with private primary group (-U), home dir (-m), NO sudo, NO docker
    res = _run(["/usr/sbin/useradd", "-m", "-s", "/bin/bash", "-U", username])
    if res.returncode != 0:
        return False, f"useradd 失败: {res.stderr.strip() or res.stdout.strip()}", None

    # Set password strictly via stdin (never on command line)
    pw_res = _run(["/usr/sbin/chpasswd"], input_text=f"{username}:{password}\n")
    if pw_res.returncode != 0:
        _run(["/usr/sbin/userdel", "-r", username])
        return False, f"设置密码失败: {pw_res.stderr.strip()}", None

    entry = pwd.getpwnam(username)
    home_dir = Path(entry.pw_dir)
    home_dir.mkdir(parents=True, exist_ok=True)
    os.chown(home_dir, entry.pw_uid, entry.pw_gid)
    os.chmod(home_dir, 0o700)
    _ensure_umask_in_bashrc(home_dir, entry.pw_uid, entry.pw_gid)

    if force_change_pw:
        _run(["/usr/bin/chage", "-d", "0", username])

    notes: List[str] = []
    groups_to_add = (
        list(extra_groups)
        if extra_groups is not None
        else list(get_group_policy(load_config())["user_default_groups"])
    )
    if groups_to_add:
        ok_g, msg_g, _ = add_user_to_groups(
            username,
            groups_to_add,
            create_missing_whitelist=set(groups_to_add),
        )
        if not ok_g:
            notes.append(f"默认用户组设置警告: {msg_g}")

    ok_q, msg_q = set_disk_quota(username, disk_quota_gb, disk_soft_ratio, mount)
    if not ok_q:
        notes.append(f"磁盘配额设置警告: {msg_q}")

    ok_sl, msg_sl = ensure_slurm_account_user(
        username,
        is_admin=False,
        default_account=slurm_default_account,
    )
    if not ok_sl:
        notes.append(f"Slurm 记账注册警告: {msg_sl}")

    if provision_conda:
        ok_cd, msg_cd = provision_user_conda(username)
        if not ok_cd:
            notes.append(f"个人 Conda 环境初始化警告: {msg_cd}")

    return True, ("; ".join(notes) if notes else "ok"), entry.pw_uid


def set_user_password(username: str, password: str) -> Tuple[bool, str]:
    ok, msg, _ = _validate_managed_human_user(username)
    if not ok:
        return False, msg
    ok_pw, msg_pw = validate_password(password)
    if not ok_pw:
        return False, msg_pw
    res = _run(["/usr/sbin/chpasswd"], input_text=f"{username}:{password}\n")
    if res.returncode != 0:
        return False, res.stderr.strip() or "chpasswd 失败"
    return True, "ok"


def set_user_locked(username: str, locked: bool) -> Tuple[bool, str]:
    ok, msg, entry = _validate_managed_human_user(username)
    if not ok or entry is None:
        return False, msg
    flag = "-L" if locked else "-U"
    res = _run(["/usr/sbin/usermod", flag, username])
    if res.returncode != 0:
        return False, res.stderr.strip() or "usermod 失败"
    if locked:
        evict_unbooked_user(username, entry.pw_uid, "账号已被管理员禁用")
    return True, "ok"


def set_disk_quota(
    username: str,
    quota_gb: int,
    soft_ratio: float = 0.95,
    mount: str = "/",
) -> Tuple[bool, str]:
    ok, msg, _ = _validate_managed_human_user(username)
    if not ok:
        return False, msg
    if quota_gb < 1 or quota_gb > 3500:
        return False, "磁盘配额范围须在 1 - 3500 GB 之间"
    hard_kb = int(quota_gb) * 1024 * 1024
    soft_kb = int(hard_kb * soft_ratio)
    res = _run(["/usr/sbin/setquota", "-u", username, str(soft_kb), str(hard_kb), "0", "0", mount])
    if res.returncode != 0:
        return False, res.stderr.strip() or res.stdout.strip() or "setquota 失败"
    return True, "ok"


def get_all_disk_quotas(mount: str = "/") -> Dict[str, Dict[str, Any]]:
    res = _run(["/usr/sbin/repquota", "-u", "-O", "csv", mount], c_locale=True)
    result: Dict[str, Dict[str, Any]] = {}
    if res.returncode != 0 or not res.stdout.strip():
        return result
    reader = csv.DictReader(io.StringIO(res.stdout))
    for row in reader:
        uname = (row.get("User") or "").strip()
        if not uname:
            continue
        try:
            used_kb = int(row.get("BlockUsed") or 0)
            soft_kb = int(row.get("BlockSoftLimit") or 0)
            hard_kb = int(row.get("BlockHardLimit") or 0)
        except ValueError:
            continue
        result[uname] = {
            "used_gb": round(used_kb / (1024 * 1024), 2),
            "soft_gb": round(soft_kb / (1024 * 1024), 2),
            "hard_gb": round(hard_kb / (1024 * 1024), 2),
            "used_kb": used_kb,
            "hard_kb": hard_kb,
            "status": (row.get("BlockStatus") or "ok").strip(),
        }
    return result


def is_user_in_group(username: str, groupname: str) -> bool:
    try:
        g = grp.getgrnam(groupname)
        return username in g.gr_mem
    except KeyError:
        return False


def validate_groupname(groupname: str) -> bool:
    return bool(GROUPNAME_RE.match(groupname or ""))


def _is_forbidden_group(groupname: str) -> bool:
    name = (groupname or "").strip()
    return (not name) or (name in FORBIDDEN_GROUPS) or name.startswith("systemd-")


def _group_sort_key(group_name: str, user_defaults: Set[str], admin_extras: Set[str]) -> Tuple[int, str]:
    if group_name in user_defaults:
        return (0, group_name)
    if group_name in admin_extras:
        return (1, group_name)
    return (2, group_name)


def ensure_group_exists(groupname: str) -> Tuple[bool, str]:
    name = (groupname or "").strip()
    if not validate_groupname(name) or _is_forbidden_group(name):
        return False, f"非法或受保护的用户组: {name}"
    try:
        grp.getgrnam(name)
        return True, "exists"
    except KeyError:
        pass
    res = _run(["/usr/sbin/groupadd", "-f", name])
    if res.returncode != 0:
        return False, res.stderr.strip() or res.stdout.strip() or f"创建用户组 {name} 失败"
    return True, "created"


def get_all_users_groups(usernames: List[str], cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Dict[str, Any]]:
    """Return {username: {'primary_group': str, 'supplementary_groups': [str, ...]}} in a single /etc/group pass."""
    if not usernames:
        return {}
    pol = get_group_policy(cfg or load_config())
    user_defaults = set(pol["user_default_groups"])
    admin_extras = set(pol["admin_extra_groups"])

    all_groups = grp.getgrall()
    gid_to_name = {g.gr_gid: g.gr_name for g in all_groups}
    member_map: Dict[str, Set[str]] = {u: set() for u in usernames}
    target_set = set(usernames)
    for g in all_groups:
        for m in g.gr_mem:
            if m in target_set:
                member_map[m].add(g.gr_name)

    out: Dict[str, Dict[str, Any]] = {}
    for uname in usernames:
        primary_name = ""
        try:
            entry = pwd.getpwnam(uname)
            primary_name = gid_to_name.get(entry.pw_gid, str(entry.pw_gid))
        except KeyError:
            primary_name = ""
        supp = sorted(
            [gname for gname in member_map.get(uname, set()) if gname != primary_name],
            key=lambda gn: _group_sort_key(gn, user_defaults, admin_extras),
        )
        out[uname] = {
            "primary_group": primary_name,
            "supplementary_groups": supp,
        }
    return out


def get_user_groups(username: str, cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    return get_all_users_groups([username], cfg=cfg).get(
        username,
        {"primary_group": "", "supplementary_groups": []},
    )


def list_manageable_system_groups(cfg: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """List live /etc/group entries safe for admin assignment, excluding forbidden & private user groups."""
    pol = get_group_policy(cfg or load_config())
    user_defaults = set(pol["user_default_groups"])
    admin_extras = set(pol["admin_extra_groups"])
    role_groups = user_defaults | admin_extras
    standard_set = set(STANDARD_MANAGEABLE_GROUPS)

    human_primary_map: Dict[str, int] = {}
    for entry in pwd.getpwall():
        if 1000 <= entry.pw_uid < 60000 and entry.pw_name not in EXCLUDED_SYSTEM_USERS:
            human_primary_map[entry.pw_name] = entry.pw_gid

    items: List[Dict[str, Any]] = []
    for g in grp.getgrall():
        name = g.gr_name
        if _is_forbidden_group(name):
            continue
        if (
            name not in role_groups
            and name in human_primary_map
            and human_primary_map[name] == g.gr_gid
        ):
            continue
        is_custom = 1000 <= g.gr_gid < 60000
        if name not in role_groups and name not in standard_set and not is_custom:
            continue

        if name in role_groups:
            category = "role"
        elif is_custom:
            category = "custom"
        else:
            category = "system"

        items.append({
            "name": name,
            "gid": int(g.gr_gid),
            "members": sorted(set(g.gr_mem or [])),
            "category": category,
            "high_privilege": name in HIGH_PRIVILEGE_GROUPS,
            "description": GROUP_DESCRIPTIONS_CN.get(name, "自定义课题组用户组" if is_custom else "系统用户组"),
            "is_default_user_group": name in user_defaults,
            "is_default_admin_group": name in admin_extras,
        })

    def _sort_item(it: Dict[str, Any]) -> Tuple[int, str]:
        if it["is_default_user_group"]:
            return (0, it["name"])
        if it["is_default_admin_group"]:
            return (1, it["name"])
        if it["category"] == "custom":
            return (2, it["name"])
        return (3, it["name"])

    items.sort(key=_sort_item)
    return items


def add_user_to_groups(
    username: str,
    groups: List[str],
    create_missing_whitelist: Optional[Set[str]] = None,
) -> Tuple[bool, str, List[str]]:
    ok, msg, entry = _validate_managed_human_user(username)
    if not ok or entry is None:
        return False, msg, []

    primary_name = ""
    try:
        primary_name = grp.getgrgid(entry.pw_gid).gr_name
    except KeyError:
        primary_name = ""

    whitelist = set(create_missing_whitelist or set())
    to_add: List[str] = []
    seen: Set[str] = set()
    errors: List[str] = []

    for raw in groups:
        gname = str(raw or "").strip()
        if not gname or gname in seen or gname == primary_name:
            continue
        if not validate_groupname(gname) or _is_forbidden_group(gname):
            continue
        seen.add(gname)
        try:
            g = grp.getgrnam(gname)
            if username not in g.gr_mem:
                to_add.append(gname)
        except KeyError:
            if gname in whitelist:
                ok_c, msg_c = ensure_group_exists(gname)
                if ok_c:
                    to_add.append(gname)
                else:
                    errors.append(msg_c)
            else:
                errors.append(f"用户组不存在: {gname}")

    added: List[str] = []
    if to_add:
        res = _run(["/usr/sbin/usermod", "-aG", ",".join(to_add), username])
        if res.returncode != 0:
            errors.append(res.stderr.strip() or res.stdout.strip() or f"usermod -aG 失败: {to_add}")
        else:
            added = list(to_add)

    if errors:
        return False, "; ".join(errors), added
    return True, "ok", added


def remove_user_from_groups(username: str, groups: List[str]) -> Tuple[bool, str, List[str]]:
    ok, msg, entry = _validate_managed_human_user(username)
    if not ok or entry is None:
        return False, msg, []

    primary_name = ""
    try:
        primary_name = grp.getgrgid(entry.pw_gid).gr_name
    except KeyError:
        primary_name = ""

    removed: List[str] = []
    errors: List[str] = []
    seen: Set[str] = set()
    for raw in groups:
        gname = str(raw or "").strip()
        if not gname or gname in seen or gname == primary_name:
            continue
        if not validate_groupname(gname) or _is_forbidden_group(gname):
            continue
        seen.add(gname)
        try:
            g = grp.getgrnam(gname)
        except KeyError:
            continue
        if username not in g.gr_mem:
            continue
        res = _run(["/usr/bin/gpasswd", "-d", username, gname])
        if res.returncode != 0:
            errors.append(res.stderr.strip() or res.stdout.strip() or f"移出用户组 {gname} 失败")
        else:
            removed.append(gname)

    if errors:
        return False, "; ".join(errors), removed
    return True, "ok", removed


def set_user_supplementary_groups(
    username: str,
    target_groups: List[str],
    allowed_groups: Set[str],
) -> Tuple[bool, str, Dict[str, Any]]:
    ok, msg, entry = _validate_managed_human_user(username)
    if not ok or entry is None:
        return False, msg, {"added": [], "removed": [], "before": [], "after": []}

    cur_info = get_user_groups(username)
    primary_name = cur_info["primary_group"]
    cur_supp = set(cur_info["supplementary_groups"])

    target_set: Set[str] = set()
    disallowed: List[str] = []
    for raw in target_groups:
        gname = str(raw or "").strip()
        if not gname or gname == primary_name:
            continue
        if gname not in allowed_groups or not validate_groupname(gname) or _is_forbidden_group(gname):
            disallowed.append(gname)
            continue
        target_set.add(gname)

    if disallowed:
        return (
            False,
            f"禁止调整以下用户组：{', '.join(sorted(set(disallowed)))}",
            {"added": [], "removed": [], "before": sorted(cur_supp), "after": sorted(cur_supp)},
        )

    to_add = sorted(target_set - cur_supp)
    to_remove = sorted((cur_supp & allowed_groups) - target_set)

    added: List[str] = []
    removed: List[str] = []
    errors: List[str] = []
    if to_add:
        ok_a, msg_a, added = add_user_to_groups(username, to_add)
        if not ok_a:
            errors.append(msg_a)
    if to_remove:
        ok_r, msg_r, removed = remove_user_from_groups(username, to_remove)
        if not ok_r:
            errors.append(msg_r)

    after_set = (cur_supp - set(removed)) | set(added)
    diff = {
        "added": added,
        "removed": removed,
        "before": sorted(cur_supp),
        "after": sorted(after_set),
    }
    if errors:
        return False, "; ".join(errors), diff
    return True, "ok", diff


def check_admin_demote_or_lock_safe(
    username: str,
    remaining_admins: List[str],
    cfg: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str]:
    """Block demoting or locking the last admin holding sudo group membership."""
    if not remaining_admins:
        return False, "不能移除最后一名管理员"
    try:
        sudo_grp = grp.getgrnam("sudo")
    except KeyError:
        return True, "ok"
    members = set(sudo_grp.gr_mem or [])
    if username not in members:
        return True, "ok"
    other_has_sudo = any(a in members for a in remaining_admins if a != username)
    if not other_has_sudo:
        return False, "不能移除或禁用最后一名具有 sudo 权限的管理员"
    return True, "ok"


def sync_user_role_groups(
    username: str,
    is_admin: bool,
    cfg: Optional[Dict[str, Any]] = None,
    remove_admin_extras_for_user: bool = True,
) -> Tuple[bool, str, Dict[str, List[str]]]:
    pol = get_group_policy(cfg or load_config())
    user_defaults = list(pol["user_default_groups"])
    admin_extras = list(pol["admin_extra_groups"])
    errors: List[str] = []
    added: List[str] = []
    removed: List[str] = []

    if is_admin:
        want_add = list(dict.fromkeys(user_defaults + admin_extras))
        ok_a, msg_a, added = add_user_to_groups(
            username,
            want_add,
            create_missing_whitelist=set(user_defaults),
        )
        if not ok_a:
            errors.append(msg_a)
    else:
        ok_a, msg_a, added = add_user_to_groups(
            username,
            user_defaults,
            create_missing_whitelist=set(user_defaults),
        )
        if not ok_a:
            errors.append(msg_a)
        if remove_admin_extras_for_user:
            extras_to_remove = [
                g for g in dict.fromkeys(admin_extras + ["docker"])
                if g not in user_defaults
            ]
            if extras_to_remove:
                ok_r, msg_r, removed = remove_user_from_groups(username, extras_to_remove)
                if not ok_r:
                    errors.append(msg_r)

    diff = {"added": added, "removed": removed}
    if errors:
        return False, "; ".join(errors), diff
    return True, "ok", diff


def apply_slice_limits(uid: int, quota_cfg: Dict[str, Any]) -> Tuple[bool, str]:
    unit = f"user-{uid}.slice"
    cmd = [
        "/usr/bin/systemctl",
        "set-property",
        unit,
        "CPUAccounting=yes",
        "MemoryAccounting=yes",
        f"CPUQuota={quota_cfg['cpu_quota']}",
        f"CPUWeight={quota_cfg['cpu_weight']}",
        f"MemoryHigh={quota_cfg['memory_high']}",
        f"MemoryMax={quota_cfg['memory_max']}",
        f"MemorySwapMax={quota_cfg['memory_swap_max']}",
    ]
    res = _run(cmd, c_locale=True)
    if res.returncode != 0:
        return False, res.stderr.strip() or res.stdout.strip()
    return True, "ok"


def get_user_slice_memory_current_mb(uid: int) -> int:
    """Read live cgroup v2 resident memory of user-<uid>.slice in MiB (ceil), or 0 if unavailable."""
    mem_path = Path(f"/sys/fs/cgroup/user.slice/user-{int(uid)}.slice/memory.current")
    try:
        raw = mem_path.read_text(encoding="utf-8").strip()
        if raw.isdigit():
            return (int(raw) + 1048575) // (1024 * 1024)
    except OSError:
        pass
    return 0


def get_slice_status(uid: int) -> Dict[str, str]:
    unit = f"user-{uid}.slice"
    res = _run(
        [
            "/usr/bin/systemctl",
            "show",
            unit,
            "-p", "CPUQuotaPerSecUSec",
            "-p", "CPUWeight",
            "-p", "MemoryHigh",
            "-p", "MemoryMax",
            "-p", "MemorySwapMax",
            "-p", "MemoryCurrent",
        ],
        c_locale=True,
    )
    out: Dict[str, str] = {}
    if res.returncode == 0:
        for line in res.stdout.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip()
    return out


def get_slice_statuses_batch(uids: List[int]) -> Dict[int, Dict[str, str]]:
    if not uids:
        return {}
    units = [f"user-{int(uid)}.slice" for uid in uids]
    res = _run(
        [
            "/usr/bin/systemctl",
            "show",
            *units,
            "-p", "Id",
            "-p", "CPUQuotaPerSecUSec",
            "-p", "CPUWeight",
            "-p", "MemoryHigh",
            "-p", "MemoryMax",
            "-p", "MemorySwapMax",
            "-p", "MemoryCurrent",
        ],
        c_locale=True,
    )
    out: Dict[int, Dict[str, str]] = {int(uid): {} for uid in uids}
    if res.returncode != 0 or not res.stdout.strip():
        return out
    cur: Dict[str, str] = {}
    blocks: List[Dict[str, str]] = []
    for raw_line in res.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            if cur:
                blocks.append(cur)
                cur = {}
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            cur[k.strip()] = v.strip()
    if cur:
        blocks.append(cur)
    for blk in blocks:
        unit_id = blk.get("Id", "")
        m = re.match(r"^user-(\d+)\.slice$", unit_id)
        if m:
            uid = int(m.group(1))
            blk_copy = dict(blk)
            blk_copy.pop("Id", None)
            out[uid] = blk_copy
    return out


def seat0_gui_users_from_sessions(sessions_by_user: Dict[str, List[Dict[str, Any]]]) -> Set[str]:
    gui_users: Set[str] = set()
    for uname, sess_list in (sessions_by_user or {}).items():
        if uname == "gdm":
            continue
        if any(s.get("seat") == "seat0" and s.get("state") in ("active", "online") for s in sess_list):
            gui_users.add(uname)
    return gui_users


def get_seat0_gui_users() -> Set[str]:
    gui_users: Set[str] = set()
    res = _run(["/usr/bin/loginctl", "list-sessions", "-o", "json"], c_locale=True)
    if res.returncode == 0 and res.stdout.strip():
        try:
            sessions = json.loads(res.stdout)
            for s in sessions:
                if s.get("seat") == "seat0" and s.get("state") in ("active", "online"):
                    u = s.get("user")
                    if u and u != "gdm":
                        gui_users.add(u)
            return gui_users
        except Exception:
            pass
    # Fallback plain output
    res2 = _run(["/usr/bin/loginctl", "list-sessions", "--no-legend"], c_locale=True)
    if res2.returncode == 0:
        for line in res2.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 4 and parts[3] == "seat0" and parts[2] != "gdm":
                gui_users.add(parts[2])
    return gui_users


def get_active_loginctl_users() -> Dict[str, List[Dict[str, Any]]]:
    by_user: Dict[str, List[Dict[str, Any]]] = {}
    res = _run(["/usr/bin/loginctl", "list-sessions", "-o", "json"], c_locale=True)
    if res.returncode == 0 and res.stdout.strip():
        try:
            sessions = json.loads(res.stdout)
            for s in sessions:
                u = s.get("user")
                if not u:
                    continue
                if s.get("state") in ("active", "online"):
                    by_user.setdefault(u, []).append(s)
            return by_user
        except Exception:
            pass
    return by_user


def get_user_pids(uid: int) -> List[Tuple[int, str]]:
    res = _run(["/usr/bin/ps", "-u", str(uid), "-o", "pid=,comm="], c_locale=True)
    pids: List[Tuple[int, str]] = []
    if res.returncode == 0:
        for line in res.stdout.splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) == 2 and parts[0].isdigit():
                pids.append((int(parts[0]), parts[1].strip()))
    return pids


def get_pid_uid_and_comm(pid: int) -> Tuple[Optional[int], str]:
    status_path = Path(f"/proc/{pid}/status")
    comm_path = Path(f"/proc/{pid}/comm")
    uid = None
    comm = ""
    try:
        for line in status_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("Uid:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    uid = int(parts[1])
                break
        comm = comm_path.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return None, ""
    return uid, comm


def _build_gpu_acl_spec(
    dev: str,
    service_users: List[str],
    gui_users: Set[str],
    active_username: Optional[str],
) -> Tuple[List[str], Set[str]]:
    named_users: List[str] = list(service_users)
    if dev in GPU_DISPLAY_DEVS:
        named_users.extend(sorted(gui_users))
    if active_username and user_exists(active_username):
        named_users.append(active_username)

    seen: Set[str] = set()
    deduped_users = [u for u in named_users if not (u in seen or seen.add(u))]

    setfacl_entries = ["u::rw-"]
    canonical_lines = {"user::rw-"}
    for u in deduped_users:
        setfacl_entries.append(f"u:{u}:rw-")
        canonical_lines.add(f"user:{u}:rw-")
    setfacl_entries.append("g::---")
    canonical_lines.add("group::---")
    if deduped_users:
        setfacl_entries.append("m::rw-")
        canonical_lines.add("mask::rw-")
    setfacl_entries.append("o::---")
    canonical_lines.add("other::---")
    return setfacl_entries, canonical_lines


def _get_normalized_acl_entries(dev: str) -> Optional[Set[str]]:
    res = _run(["/usr/bin/getfacl", "--omit-header", "--absolute-names", dev], c_locale=True)
    if res.returncode != 0:
        return None
    lines: Set[str] = set()
    for raw in res.stdout.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        lines.add(line)
    return lines


def reset_slice_limits(uid: int) -> Tuple[bool, str]:
    """Remove persistent systemd control drop-ins created for a deleted/changed UID."""
    if int(uid) < 1000:
        return False, "refusing to reset system uid slice"
    unit = f"user-{int(uid)}.slice"
    ctrl_dir = Path(f"/etc/systemd/system.control/{unit}.d")
    errors: List[str] = []
    if ctrl_dir.exists():
        try:
            shutil.rmtree(ctrl_dir)
        except OSError as e:
            errors.append(f"rmtree {ctrl_dir}: {e}")
    res = _run(["/usr/bin/systemctl", "revert", unit], c_locale=True)
    if res.returncode not in (0, 1, 127):
        errors.append(res.stderr.strip() or res.stdout.strip())
    if errors:
        return False, "; ".join(errors)
    return True, "ok"


def _discover_gpu_devices() -> List[str]:
    """Discover static and multi-GPU NVIDIA device nodes (including nvidia-caps)."""
    seen: Set[str] = set()
    out: List[str] = []
    candidates: List[str] = list(GPU_ALL_DEVS)
    candidates.extend(sorted(glob.glob("/dev/nvidia[0-9]*")))
    candidates.extend(sorted(glob.glob("/dev/nvidia-caps/nvidia-cap*")))
    for dev in candidates:
        if dev in seen:
            continue
        if os.path.exists(dev):
            seen.add(dev)
            out.append(dev)
    return out


def _is_trusted_exe(pid: int, allowed_names: Set[str]) -> bool:
    try:
        target = os.readlink(f"/proc/{pid}/exe")
    except OSError:
        return False
    if target.endswith(" (deleted)"):
        target = target[:-10]
    if not target.startswith(_TRUSTED_SYS_BIN_PREFIXES):
        return False
    return Path(target).name in allowed_names


def _is_protected_desktop_pid(pid: int, comm: str) -> bool:
    if os.path.exists(f"/proc/{pid}"):
        return _is_trusted_exe(pid, DESKTOP_PROTECTED_EXE_NAMES)
    return comm in DESKTOP_PROTECTED_COMMS


def _is_protected_session_pid(pid: int, comm: str) -> bool:
    if os.path.exists(f"/proc/{pid}"):
        return _is_trusted_exe(pid, SESSION_PROTECTED_EXE_NAMES)
    return comm in SESSION_PROTECTED_COMMS


def apply_gpu_acls(
    active_username: Optional[str],
    gui_users: Optional[Set[str]] = None,
) -> Tuple[bool, str]:
    """Atomically reconcile /dev/nvidia* ownership and POSIX ACLs strictly by role."""
    existing_devs = _discover_gpu_devices()
    if not existing_devs:
        return True, "no nvidia devices"

    if gui_users is None:
        gui_users = get_seat0_gui_users()
    service_users = [u for u in ("nvidia-persistenced", "gdm") if user_exists(u)]
    errors: List[str] = []

    for dev in existing_devs:
        setfacl_entries, desired_lines = _build_gpu_acl_spec(
            dev=dev,
            service_users=service_users,
            gui_users=gui_users,
            active_username=active_username,
        )
        try:
            st = os.stat(dev)
        except OSError as e:
            errors.append(f"stat {dev}: {e}")
            continue

        cur_lines = _get_normalized_acl_entries(dev)
        if st.st_uid == 0 and st.st_gid == 0 and cur_lines == desired_lines:
            continue

        if st.st_uid != 0 or st.st_gid != 0:
            try:
                os.chown(dev, 0, 0)
            except OSError as e:
                errors.append(f"chown {dev}: {e}")
                continue

        r_set = _run(
            ["/usr/bin/setfacl", f"--set={','.join(setfacl_entries)}", dev],
            c_locale=True,
        )
        if r_set.returncode != 0:
            errors.append(f"setfacl --set {dev}: {r_set.stderr.strip()}")

    if errors:
        return False, "; ".join(errors)
    return True, "ok"


def apply_boot_or_resume_gpu_acls(
    now: Optional[int] = None,
    max_stale_seconds: int = 300,
) -> Tuple[bool, str]:
    """Preserve unexpired active booked user's GPU ACL on daemon restart; lock to None on fresh boot."""
    ts = int(time.time()) if now is None else int(now)
    resume_user: Optional[str] = None
    status_path = get_status_json_path()
    if status_path.exists():
        try:
            data = json.loads(status_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                cand = str(data.get("active_username") or "").strip()
                updated_at = int(data.get("updated_at") or 0)
                end_ts = int(data.get("active_chain_end_ts") or data.get("active_end_ts") or 0)
                if (
                    cand
                    and updated_at > 0
                    and (ts - updated_at) <= max_stale_seconds
                    and end_ts > ts
                    and _validate_managed_human_user(cand)[0]
                ):
                    resume_user = cand
        except Exception:
            resume_user = None
    return apply_gpu_acls(resume_user)


def get_gpu_status() -> Dict[str, Any]:
    info: Dict[str, Any] = {
        "available": False,
        "name": "NVIDIA GB10",
        "util_percent": 0,
        "mem_util_percent": 0,
        "temp_c": None,
        "power_w": None,
        "clock_mhz": None,
        "compute_apps": [],
    }
    res = _run(
        [
            "/usr/bin/nvidia-smi",
            "--query-gpu=name,utilization.gpu,utilization.memory,temperature.gpu,power.draw,clocks.gr",
            "--format=csv,noheader,nounits",
        ],
        c_locale=True,
    )
    if res.returncode == 0 and res.stdout.strip():
        line = res.stdout.strip().splitlines()[0]
        parts = [p.strip() for p in line.split(",")]
        if len(parts) >= 4:
            info["available"] = True
            info["name"] = parts[0]
            try:
                info["util_percent"] = int(float(parts[1]))
            except ValueError:
                info["util_percent"] = 0
            if len(parts) >= 6:
                try:
                    info["mem_util_percent"] = int(float(parts[2]))
                except ValueError:
                    info["mem_util_percent"] = 0
                temp_idx, power_idx, clock_idx = 3, 4, 5
            else:
                temp_idx, power_idx, clock_idx = 2, 3, -1
            try:
                info["temp_c"] = int(float(parts[temp_idx]))
            except ValueError:
                info["temp_c"] = None
            try:
                info["power_w"] = round(float(parts[power_idx]), 2)
            except ValueError:
                info["power_w"] = None
            if clock_idx >= 0 and len(parts) > clock_idx:
                try:
                    info["clock_mhz"] = int(float(parts[clock_idx]))
                except ValueError:
                    info["clock_mhz"] = None

    apps_res = _run(
        [
            "/usr/bin/nvidia-smi",
            "--query-compute-apps=pid,process_name,used_gpu_memory",
            "--format=csv,noheader,nounits",
        ],
        c_locale=True,
    )
    if apps_res.returncode == 0 and apps_res.stdout.strip():
        for line in apps_res.stdout.strip().splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 2 and parts[0].isdigit():
                pid = int(parts[0])
                uid, comm = get_pid_uid_and_comm(pid)
                uname = ""
                if uid is not None:
                    try:
                        uname = pwd.getpwuid(uid).pw_name
                    except KeyError:
                        uname = str(uid)
                mem = parts[2] if len(parts) >= 3 else "N/A"
                info["compute_apps"].append({
                    "pid": pid,
                    "uid": uid,
                    "username": uname,
                    "process_name": parts[1],
                    "comm": comm,
                    "used_memory_mib": mem,
                })
    return info


def get_system_stats(mount: str = "/") -> Dict[str, Any]:
    cpu_count = os.cpu_count() or 1
    if hasattr(os, "getloadavg"):
        load1, load5, load15 = os.getloadavg()
    else:
        load1, load5, load15 = 0.0, 0.0, 0.0
    mem: Dict[str, int] = {}
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                tok = v.strip().split()
                if tok and tok[0].isdigit():
                    mem[k.strip()] = int(tok[0])
    except OSError:
        pass
    mem_total_gb = round(mem.get("MemTotal", 0) / (1024 * 1024), 1)
    mem_avail_gb = round(mem.get("MemAvailable", 0) / (1024 * 1024), 1)
    mem_used_gb = round(max(0.0, mem_total_gb - mem_avail_gb), 1)
    swap_total_gb = round(mem.get("SwapTotal", 0) / (1024 * 1024), 1)
    swap_used_gb = round((mem.get("SwapTotal", 0) - mem.get("SwapFree", 0)) / (1024 * 1024), 1)

    if hasattr(os, "statvfs"):
        st = os.statvfs(mount or "/")
        disk_total_gb = round((st.f_blocks * st.f_frsize) / (1024 ** 3), 1)
        disk_avail_gb = round((st.f_bavail * st.f_frsize) / (1024 ** 3), 1)
    else:
        du = shutil.disk_usage(mount or os.getcwd())
        disk_total_gb = round(du.total / (1024 ** 3), 1)
        disk_avail_gb = round(du.free / (1024 ** 3), 1)
    disk_used_gb = round(max(0.0, disk_total_gb - disk_avail_gb), 1)

    return {
        "cpu_count": cpu_count,
        "load1": round(load1, 2),
        "load5": round(load5, 2),
        "load15": round(load15, 2),
        "mem_total_gb": mem_total_gb,
        "mem_used_gb": mem_used_gb,
        "mem_avail_gb": mem_avail_gb,
        "swap_total_gb": swap_total_gb,
        "swap_used_gb": swap_used_gb,
        "disk_total_gb": disk_total_gb,
        "disk_used_gb": disk_used_gb,
        "disk_avail_gb": disk_avail_gb,
    }


def read_proc_stat_totals() -> Tuple[int, int]:
    """Return (total_ticks, idle_ticks) from /proc/stat aggregate cpu line."""
    try:
        first = Path("/proc/stat").read_text(encoding="utf-8", errors="ignore").splitlines()[0]
    except (OSError, IndexError):
        return 0, 0
    parts = first.split()
    if len(parts) < 5 or parts[0] != "cpu":
        return 0, 0
    vals: List[int] = []
    for tok in parts[1:]:
        try:
            vals.append(int(tok))
        except ValueError:
            vals.append(0)
    total = sum(vals)
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
    return total, idle


def get_clk_tck() -> int:
    """Return system clock ticks per second (SC_CLK_TCK), defaulting to 100."""
    if hasattr(os, "sysconf"):
        try:
            return max(1, int(os.sysconf("SC_CLK_TCK")))
        except (ValueError, OSError):
            return 100
    return 100


def read_pid_cpu_ticks(pid: int) -> Optional[int]:
    """Return utime + stime CPU ticks for pid from /proc/<pid>/stat, or None if unavailable."""
    try:
        raw = Path(f"/proc/{int(pid)}/stat").read_text(encoding="utf-8", errors="ignore")
    except (OSError, ValueError):
        return None
    rpar = raw.rfind(")")
    if rpar < 0:
        return None
    rest = raw[rpar + 1 :].split()
    if len(rest) > 12 and rest[11].isdigit() and rest[12].isdigit():
        return int(rest[11]) + int(rest[12])
    return None


def get_system_boot_time() -> Optional[int]:
    """Return UNIX timestamp of host boot from /proc/stat btime."""
    try:
        for line in Path("/proc/stat").read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("btime "):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    return int(parts[1])
    except OSError:
        pass
    return None


def get_cpu_freq_ghz() -> Optional[float]:
    freqs_khz: List[int] = []
    cpu_root = Path("/sys/devices/system/cpu")
    if not cpu_root.exists():
        return None
    for fpath in cpu_root.glob("cpu[0-9]*/cpufreq/scaling_cur_freq"):
        try:
            raw = fpath.read_text(encoding="utf-8", errors="ignore").strip()
            if raw.isdigit():
                freqs_khz.append(int(raw))
        except OSError:
            continue
    if not freqs_khz:
        return None
    return round(sum(freqs_khz) / len(freqs_khz) / 1_000_000.0, 2)


def get_host_sensors() -> Dict[str, Any]:
    """Collect real host temperatures, fan RPM, and optional non-GPU CPU power."""
    cpu_temps: List[float] = []
    nvme_temps: List[float] = []
    fan_rpms: List[int] = []
    cpu_powers: List[float] = []

    hwmon_root = Path("/sys/class/hwmon")
    if hwmon_root.exists():
        for hdir in sorted(hwmon_root.glob("hwmon*")):
            try:
                name = (hdir / "name").read_text(encoding="utf-8", errors="ignore").strip().lower()
            except OSError:
                name = ""

            if name in ("coretemp", "k10temp", "acpitz", "cpu_thermal", "soc_thermal"):
                for tf in hdir.glob("temp*_input"):
                    try:
                        val = int(tf.read_text(encoding="utf-8", errors="ignore").strip()) / 1000.0
                        if -10.0 < val < 130.0:
                            cpu_temps.append(val)
                    except (OSError, ValueError):
                        continue
            elif name == "nvme":
                tf = hdir / "temp1_input"
                try:
                    val = int(tf.read_text(encoding="utf-8", errors="ignore").strip()) / 1000.0
                    if -10.0 < val < 130.0:
                        nvme_temps.append(val)
                except (OSError, ValueError):
                    pass

            for ff in hdir.glob("fan*_input"):
                try:
                    rpm = int(ff.read_text(encoding="utf-8", errors="ignore").strip())
                    if rpm >= 0:
                        fan_rpms.append(rpm)
                except (OSError, ValueError):
                    continue

            if name in CPU_POWER_HWMON_NAMES:
                power_channels: Dict[str, float] = {}
                for pf in sorted(hdir.glob("power*_input")):
                    chan = pf.name.rsplit("_", 1)[0]
                    try:
                        pw = int(pf.read_text(encoding="utf-8", errors="ignore").strip()) / 1_000_000.0
                        if 0.0 <= pw < 2000.0:
                            power_channels[chan] = pw
                    except (OSError, ValueError):
                        continue
                for pf in sorted(hdir.glob("power*_average")):
                    chan = pf.name.rsplit("_", 1)[0]
                    if chan in power_channels:
                        continue
                    try:
                        pw = int(pf.read_text(encoding="utf-8", errors="ignore").strip()) / 1_000_000.0
                        if 0.0 <= pw < 2000.0:
                            power_channels[chan] = pw
                    except (OSError, ValueError):
                        continue
                cpu_powers.extend(power_channels.values())

    if not cpu_temps:
        tz_root = Path("/sys/class/thermal")
        if tz_root.exists():
            for zdir in sorted(tz_root.glob("thermal_zone*")):
                try:
                    val = int((zdir / "temp").read_text(encoding="utf-8", errors="ignore").strip()) / 1000.0
                    if -10.0 < val < 130.0:
                        cpu_temps.append(val)
                except (OSError, ValueError):
                    continue

    positive_fans = [rpm for rpm in fan_rpms if rpm > 0]
    chosen_fans = positive_fans if positive_fans else fan_rpms

    return {
        "cpu_temp_c": round(max(cpu_temps), 1) if cpu_temps else None,
        "nvme_temp_c": round(max(nvme_temps), 1) if nvme_temps else None,
        "fan_rpm": int(round(sum(chosen_fans) / len(chosen_fans))) if chosen_fans else None,
        "cpu_power_w": round(sum(cpu_powers), 2) if cpu_powers else None,
    }


def _get_running_jupyter_users() -> Set[str]:
    users: Set[str] = set()
    res = _run(
        [
            "/usr/bin/systemctl",
            "list-units",
            "--type=service",
            "--state=running",
            "--plain",
            "--no-legend",
            "jupyter-*-singleuser.service",
        ],
        c_locale=True,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return users
    units: List[str] = []
    for line in res.stdout.splitlines():
        parts = line.split()
        if not parts:
            continue
        unit = parts[0]
        units.append(unit)
        m = re.match(r"^jupyter-(.+)-singleuser\.service$", unit)
        if m:
            users.add(m.group(1))
    if units:
        show_res = _run(
            ["/usr/bin/systemctl", "show", *units, "-p", "Id", "-p", "MainPID"],
            c_locale=True,
        )
        if show_res.returncode == 0 and show_res.stdout.strip():
            cur_id = ""
            cur_pid = 0
            pairs: List[Tuple[str, int]] = []
            for raw_line in show_res.stdout.splitlines():
                line = raw_line.strip()
                if not line:
                    if cur_id and cur_pid > 0:
                        pairs.append((cur_id, cur_pid))
                    cur_id = ""
                    cur_pid = 0
                    continue
                if line.startswith("Id="):
                    cur_id = line[3:].strip()
                elif line.startswith("MainPID="):
                    val = line[8:].strip()
                    cur_pid = int(val) if val.isdigit() else 0
            if cur_id and cur_pid > 0:
                pairs.append((cur_id, cur_pid))
            for unit_id, main_pid in pairs:
                puid, _ = get_pid_uid_and_comm(main_pid)
                if puid is not None and puid >= 1000:
                    try:
                        real_user = pwd.getpwuid(puid).pw_name
                        # Prefer resolved Linux username over systemd-escaped unit fragment
                        m = re.match(r"^jupyter-(.+)-singleuser\.service$", unit_id)
                        if m and m.group(1) != real_user:
                            users.discard(m.group(1))
                        users.add(real_user)
                    except KeyError:
                        pass
    return users


def parse_slurm_mem_to_mb(raw: str, cpus: int = 1) -> int:
    """Parse Slurm squeue %m memory string (e.g. 30G, 30720M, 4000Mc, 2000Mn) to MiB."""
    s = (raw or "").strip()
    if not s or s.upper() in ("N/A", "UNKNOWN", "(NULL)", "0"):
        return 0
    m = re.match(r"^(\d+(?:\.\d+)?)\s*([KMGTP]?)([cn]?)$", s, re.IGNORECASE)
    if not m:
        return 0
    val = float(m.group(1))
    unit = m.group(2).upper()
    per_cpu = m.group(3).lower() == "c"
    mult = {
        "": 1.0,
        "K": 1.0 / 1024.0,
        "M": 1.0,
        "G": 1024.0,
        "T": 1024.0 * 1024.0,
        "P": 1024.0 * 1024.0 * 1024.0,
    }.get(unit, 1.0)
    mb = val * mult
    if per_cpu:
        mb *= max(1, int(cpus))
    return int(round(max(0.0, mb)))


def summarize_slurm_user_allocations(slurm_jobs: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Summarize active RUNNING/COMPLETING Slurm job counts, CPUs, and memory MiB per user."""
    summary: Dict[str, Dict[str, Any]] = {}
    for job in slurm_jobs or []:
        state = str(job.get("state") or "").upper()
        if state not in ("RUNNING", "COMPLETING"):
            continue
        user = str(job.get("user") or "").strip()
        if not user:
            continue
        try:
            cpus = int(str(job.get("cpus") or "0").strip())
        except ValueError:
            cpus = 0
        mem_mb = parse_slurm_mem_to_mb(str(job.get("mem") or ""), cpus=cpus)
        rec = summary.setdefault(user, {"job_count": 0, "cpus": 0, "mem_mb": 0, "job_ids": []})
        rec["job_count"] += 1
        rec["cpus"] += max(0, cpus)
        rec["mem_mb"] += max(0, mem_mb)
        jid = str(job.get("job_id") or "").strip()
        if jid:
            rec["job_ids"].append(jid)
    return summary


def _read_slurm_cgroup_usage_by_job() -> Dict[str, Tuple[int, int, int]]:
    """Read (mem_bytes, cpu_usage_ns, pids_current) for Slurm job_<id> cgroup v2 directories."""
    out: Dict[str, Tuple[int, int, int]] = {}
    root = Path("/sys/fs/cgroup/system.slice")
    if not root.exists():
        return out
    try:
        candidates = list(root.rglob("job_*"))
    except OSError:
        return out
    for cdir in candidates:
        if not cdir.is_dir():
            continue
        m = re.match(r"^job_(\d+)$", cdir.name)
        if not m:
            continue
        jid = m.group(1)
        mem_b = 0
        cpu_ns = 0
        tasks = 0
        try:
            raw_m = (cdir / "memory.current").read_text(encoding="utf-8").strip()
            if raw_m.isdigit():
                mem_b = int(raw_m)
        except OSError:
            pass
        try:
            for line in (cdir / "cpu.stat").read_text(encoding="utf-8").splitlines():
                if line.startswith("usage_usec "):
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].isdigit():
                        cpu_ns = int(parts[1]) * 1000
                        break
        except OSError:
            pass
        try:
            raw_p = (cdir / "pids.current").read_text(encoding="utf-8").strip()
            if raw_p.isdigit():
                tasks = int(raw_p)
        except OSError:
            pass
        out[jid] = (mem_b, cpu_ns, tasks)
    return out


def get_all_user_slice_usage(
    users: List[Dict[str, Any]],
    sessions_by_user: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    slurm_jobs: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Batch-read systemd user-<uid>.slice usage plus login/JupyterHub/Slurm channels."""
    if not users:
        return {}
    units = [f"user-{int(u['uid'])}.slice" for u in users]
    slice_map: Dict[str, Dict[str, str]] = {}
    res = _run(
        [
            "/usr/bin/systemctl",
            "show",
            *units,
            "-p", "Id",
            "-p", "MemoryCurrent",
            "-p", "CPUUsageNSec",
            "-p", "TasksCurrent",
            "-p", "CPUQuotaPerSecUSec",
            "-p", "MemoryMax",
        ],
        c_locale=True,
    )
    if res.returncode == 0 and res.stdout.strip():
        cur: Dict[str, str] = {}
        for raw_line in res.stdout.splitlines():
            line = raw_line.strip()
            if not line:
                if cur.get("Id"):
                    slice_map[cur["Id"]] = cur
                cur = {}
                continue
            if "=" in line:
                k, v = line.split("=", 1)
                cur[k.strip()] = v.strip()
        if cur.get("Id"):
            slice_map[cur["Id"]] = cur

    if sessions_by_user is None:
        sessions_by_user = get_active_loginctl_users()
    jh_users = _get_running_jupyter_users()
    slurm_allocs = summarize_slurm_user_allocations(slurm_jobs or [])
    slurm_cg = _read_slurm_cgroup_usage_by_job() if slurm_allocs else {}
    out: Dict[str, Dict[str, Any]] = {}

    for u in users:
        uname = u["username"]
        uid = int(u["uid"])
        sl = slice_map.get(f"user-{uid}.slice", {})

        def _parse_int(val: Optional[str]) -> int:
            s = (val or "").strip()
            if s.isdigit():
                return int(s)
            return 0

        mem_cur_bytes = _parse_int(sl.get("MemoryCurrent"))
        cpu_usage_ns = _parse_int(sl.get("CPUUsageNSec"))
        tasks = _parse_int(sl.get("TasksCurrent"))
        mem_max_raw = (sl.get("MemoryMax") or "").strip()
        mem_max_gb: Optional[float] = (
            round(int(mem_max_raw) / (1024 ** 3), 1)
            if mem_max_raw.isdigit()
            else None
        )

        sl_info = slurm_allocs.get(uname)
        sl_job_count = int(sl_info["job_count"]) if sl_info else 0
        if sl_info:
            cg_hit = False
            for jid in sl_info.get("job_ids", []):
                if jid in slurm_cg:
                    cg_hit = True
                    jm, jc, jt = slurm_cg[jid]
                    mem_cur_bytes += jm
                    cpu_usage_ns += jc
                    tasks += jt
            if not cg_hit:
                tasks += sl_job_count

        channels: List[str] = []
        sess_list = sessions_by_user.get(uname, [])
        has_desktop = any(s.get("seat") == "seat0" for s in sess_list)
        ssh_count = sum(1 for s in sess_list if s.get("seat") != "seat0")
        if has_desktop:
            channels.append("本地桌面")
        if ssh_count == 1:
            channels.append("SSH")
        elif ssh_count > 1:
            channels.append(f"SSH ×{ssh_count}")
        if uname in jh_users:
            channels.append("JupyterHub")
        if sl_job_count == 1:
            channels.append("Slurm")
        elif sl_job_count > 1:
            channels.append(f"Slurm ×{sl_job_count}")
        if not channels and tasks > 0:
            channels.append("后台任务")

        out[uname] = {
            "uid": uid,
            "mem_bytes": mem_cur_bytes,
            "mem_gb": round(mem_cur_bytes / (1024 ** 3), 2),
            "mem_max_gb": mem_max_gb,
            "cpu_usage_ns": cpu_usage_ns,
            "cpu_quota_raw": (sl.get("CPUQuotaPerSecUSec") or "").strip(),
            "tasks": tasks,
            "channels": channels,
            "has_session": bool(sess_list) or (uname in jh_users) or (sl_job_count > 0),
        }
    return out


def get_slice_statuses_batch(uids: List[int]) -> Dict[int, Dict[str, str]]:
    if not uids:
        return {}
    units = [f"user-{int(uid)}.slice" for uid in uids]
    res = _run(
        [
            "/usr/bin/systemctl",
            "show",
            *units,
            "-p", "Id",
            "-p", "CPUQuotaPerSecUSec",
            "-p", "CPUWeight",
            "-p", "MemoryHigh",
            "-p", "MemoryMax",
            "-p", "MemorySwapMax",
            "-p", "MemoryCurrent",
        ],
        c_locale=True,
    )
    out: Dict[int, Dict[str, str]] = {int(uid): {} for uid in uids}
    if res.returncode != 0 or not res.stdout.strip():
        return out
    cur: Dict[str, str] = {}
    blocks: List[Dict[str, str]] = []
    for raw_line in res.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            if cur:
                blocks.append(cur)
                cur = {}
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            cur[k.strip()] = v.strip()
    if cur:
        blocks.append(cur)
    for blk in blocks:
        unit_id = blk.get("Id", "")
        m = re.match(r"^user-(\d+)\.slice$", unit_id)
        if m:
            uid = int(m.group(1))
            blk_copy = dict(blk)
            blk_copy.pop("Id", None)
            out[uid] = blk_copy
    return out


def _scan_proc_gpu_pids(uid: int, existing_devs: Set[str]) -> Set[int]:
    pids: Set[int] = set()
    proc_dir = Path("/proc")
    if not proc_dir.exists():
        return pids
    for entry in proc_dir.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        puid, comm = get_pid_uid_and_comm(pid)
        if puid != uid or _is_protected_desktop_pid(pid, comm):
            continue
        fd_dir = entry / "fd"
        try:
            for fd_entry in fd_dir.iterdir():
                try:
                    target = os.readlink(fd_entry)
                except OSError:
                    continue
                if target in existing_devs:
                    pids.add(pid)
                    break
        except OSError:
            continue
    return pids


def _find_user_gpu_pids(uid: int) -> Set[int]:
    if uid < 1000:
        return set()
    pids: Set[int] = set()
    gpu = get_gpu_status()
    for app in gpu.get("compute_apps", []):
        if app.get("uid") == uid and not _is_protected_desktop_pid(int(app["pid"]), app.get("comm", "")):
            pids.add(int(app["pid"]))
    existing_devs = _discover_gpu_devices()
    if existing_devs:
        res = _run(["/usr/bin/fuser", *existing_devs], c_locale=True)
        if res.returncode == 127:
            pids.update(_scan_proc_gpu_pids(uid, set(existing_devs)))
        else:
            raw = f"{res.stdout} {res.stderr}"
            for tok in raw.split():
                m = FUSER_PID_RE.match(tok)
                if m:
                    pid = int(m.group(1))
                    puid, comm = get_pid_uid_and_comm(pid)
                    if puid == uid and not _is_protected_desktop_pid(pid, comm):
                        pids.add(pid)
            if res.returncode not in (0, 1):
                pids.update(_scan_proc_gpu_pids(uid, set(existing_devs)))
    return pids


def reclaim_rogue_gpu_processes(
    gpu: Dict[str, Any],
    active_username: Optional[str],
    skip_users: Optional[Set[str]] = None,
) -> List[int]:
    """Terminate unauthorized non-desktop GPU compute PIDs belonging to unbooked users."""
    skip = set(skip_users or set())
    termed_all: List[int] = []
    by_uid: Dict[int, Set[int]] = {}
    for app in gpu.get("compute_apps", []) or []:
        uid = app.get("uid")
        uname = app.get("username") or ""
        pid_raw = app.get("pid")
        if uid is None or int(uid) < 1000 or not pid_raw:
            continue
        if active_username and uname == active_username:
            continue
        if uname and uname in skip:
            continue
        pid = int(pid_raw)
        live_uid, live_comm = get_pid_uid_and_comm(pid)
        if live_uid != int(uid):
            continue
        if _is_protected_desktop_pid(pid, live_comm):
            continue
        by_uid.setdefault(int(uid), set()).add(pid)
    for uid, pids in by_uid.items():
        t, k = _terminate_pids(pids, wait_seconds=5.0, expected_uid=uid)
        termed_all.extend(sorted(set(t) | set(k)))
    return termed_all


def _terminate_pids(
    pids: Set[int],
    wait_seconds: float = 10.0,
    expected_uid: Optional[int] = None,
) -> Tuple[List[int], List[int]]:
    if not pids:
        return [], []
    termed: List[int] = []
    for pid in sorted(pids):
        if expected_uid is not None:
            puid, _ = get_pid_uid_and_comm(pid)
            if puid != expected_uid:
                continue
        try:
            os.kill(pid, signal.SIGTERM)
            termed.append(pid)
        except OSError:
            pass

    deadline = time.monotonic() + wait_seconds
    alive = set(termed)
    while alive and time.monotonic() < deadline:
        time.sleep(0.5)
        still: Set[int] = set()
        for pid in alive:
            if expected_uid is not None:
                puid, _ = get_pid_uid_and_comm(pid)
                if puid != expected_uid:
                    continue
            try:
                os.kill(pid, 0)
                still.add(pid)
            except ProcessLookupError:
                pass
            except OSError:
                pass
        alive = still

    killed: List[int] = []
    for pid in sorted(alive):
        if expected_uid is not None:
            puid, _ = get_pid_uid_and_comm(pid)
            if puid != expected_uid:
                continue
        try:
            os.kill(pid, signal.SIGKILL)
            killed.append(pid)
        except OSError:
            pass
    return termed, killed


def notify_user_ttys(username: str, message: str) -> int:
    uid = get_uid(username)
    if uid is None:
        return 0
    sent = 0
    banner = f"\r\n\033[1;33m[spark-booking 通知]\033[0m {message}\r\n"
    pts_dir = Path("/dev/pts")
    if pts_dir.exists():
        for pts in pts_dir.iterdir():
            if not pts.name.isdigit():
                continue
            fd = None
            try:
                fd = os.open(str(pts), os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK)
                st = os.fstat(fd)
                if st.st_uid == uid:
                    os.write(fd, banner.encode("utf-8", errors="ignore"))
                    sent += 1
            except OSError:
                continue
            finally:
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
    return sent


def slurm_available() -> bool:
    return os.path.exists("/usr/bin/scontrol") and os.path.exists("/usr/bin/scancel")


def write_slurm_active_env(
    active_username: Optional[str],
    active_uid: Optional[int],
    active_end_ts: Optional[int],
    web_url: str,
) -> None:
    state_path = get_slurm_state_path()
    state_path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        f"ACTIVE_UID={active_uid if active_uid is not None else -1}",
        f"ACTIVE_USER={active_username or ''}",
        f"ACTIVE_END_TS={active_end_ts if active_end_ts is not None else 0}",
        f"WEB_URL={web_url}",
    ]
    tmp = state_path.with_suffix(".tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o644)
    tmp.replace(state_path)


def sync_slurm_partition(active_username: Optional[str], partition: str = "gpu") -> Tuple[bool, str]:
    if not slurm_available():
        return True, "slurm_unavailable"
    # Partition stays AllowGroups=ALL so freshly created users never hit Slurm group-cache lag;
    # job_submit.lua strictly gates active_uid in real time.
    return True, f"managed_by_lua(active={active_username or 'none'})"


def ensure_slurm_account_user(
    username: str,
    is_admin: bool = False,
    default_account: Optional[str] = None,
) -> Tuple[bool, str]:
    """Ensure Linux user is registered in slurmdbd under default_account with matching AdminLevel."""
    if not os.path.exists("/usr/bin/sacctmgr"):
        return True, "sacctmgr_unavailable"
    target_acct = (default_account or get_slurm_default_account(load_config())).strip() or "users"
    desired_admin = "Admin" if is_admin else "None"
    chk = _run(
        [
            "/usr/bin/sacctmgr", "-n", "-P", "show", "user", username,
            "format=User,DefaultAccount,Admin",
        ],
        c_locale=True,
    )
    if chk.returncode != 0:
        return False, chk.stderr.strip() or chk.stdout.strip()
    existing = chk.stdout.strip()
    if not existing:
        add = _run(
            [
                "/usr/bin/sacctmgr", "-i", "add", "user", username,
                f"DefaultAccount={target_acct}",
                f"AdminLevel={desired_admin}",
            ],
            c_locale=True,
        )
        if add.returncode != 0:
            return False, add.stderr.strip() or add.stdout.strip()
        return True, f"added({desired_admin})"
    parts = existing.splitlines()[0].split("|")
    cur_acct = parts[1].strip() if len(parts) > 1 else ""
    cur_admin = parts[2].strip() if len(parts) > 2 else ""
    cur_is_admin = cur_admin.lower().startswith("admin")
    if cur_acct != target_acct or cur_is_admin != is_admin:
        if cur_acct != target_acct:
            add_assoc = _run(
                [
                    "/usr/bin/sacctmgr", "-i", "add", "user", username,
                    f"account={target_acct}",
                    f"DefaultAccount={target_acct}",
                    f"AdminLevel={desired_admin}",
                ],
                c_locale=True,
            )
            if add_assoc.returncode != 0 and "already exists" not in (add_assoc.stderr + add_assoc.stdout).lower():
                return False, add_assoc.stderr.strip() or add_assoc.stdout.strip()
        mod = _run(
            [
                "/usr/bin/sacctmgr", "-i", "modify", "user", "where", f"name={username}",
                "set", f"DefaultAccount={target_acct}", f"AdminLevel={desired_admin}",
            ],
            c_locale=True,
        )
        if mod.returncode != 0:
            return False, mod.stderr.strip() or mod.stdout.strip()
        return True, f"updated({desired_admin})"
    return True, "ok"


def get_slurm_queue() -> List[Dict[str, Any]]:
    if not os.path.exists("/usr/bin/squeue"):
        return []
    res = _run(
        [
            "/usr/bin/squeue", "-h",
            "-o", "%i|%u|%j|%T|%M|%l|%C|%m|%b|%R",
        ],
        c_locale=True,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return []
    items: List[Dict[str, Any]] = []
    for line in res.stdout.splitlines():
        parts = line.strip().split("|")
        if len(parts) >= 10:
            items.append({
                "job_id": parts[0],
                "user": parts[1],
                "name": parts[2],
                "state": parts[3],
                "time_used": parts[4],
                "time_limit": parts[5],
                "cpus": parts[6],
                "mem": parts[7],
                "gres": parts[8],
                "reason_or_node": parts[9],
            })
    return items


def cancel_slurm_user_jobs(username: str, wait_seconds: float = 10.0) -> Dict[str, Any]:
    if not slurm_available():
        return {"cancelled": [], "remaining": 0}
    q_before = _run(["/usr/bin/squeue", "-h", "-u", username, "-o", "%i:%T"], c_locale=True)
    jobs = [line.strip() for line in q_before.stdout.splitlines() if line.strip()] if q_before.returncode == 0 else []
    if jobs or q_before.returncode != 0:
        _run(["/usr/bin/scancel", "-u", username], c_locale=True)
        deadline = time.monotonic() + wait_seconds
        while time.monotonic() < deadline:
            q_now = _run(["/usr/bin/squeue", "-h", "-u", username, "-o", "%i"], c_locale=True)
            if q_now.returncode == 0 and not q_now.stdout.strip():
                break
            time.sleep(0.5)
    q_mid = _run(["/usr/bin/squeue", "-h", "-u", username, "-o", "%i"], c_locale=True)
    if q_mid.returncode == 0 and q_mid.stdout.strip():
        _run(["/usr/bin/scancel", "-f", "-s", "KILL", "-u", username], c_locale=True)
        time.sleep(0.5)
    q_after = _run(["/usr/bin/squeue", "-h", "-u", username, "-o", "%i"], c_locale=True)
    rem = len([line for line in q_after.stdout.splitlines() if line.strip()]) if q_after.returncode == 0 else 0
    return {"cancelled": jobs, "remaining": rem}


def _parse_slurm_timelimit_minutes(raw: str) -> Optional[int]:
    """Parse Slurm TimeLimit string to integer minutes, returning None for UNLIMITED/INFINITE."""
    s = (raw or "").strip().upper()
    if not s or s in ("UNLIMITED", "INFINITE", "N/A", "UNKNOWN"):
        return None
    days = 0
    if "-" in s:
        d_part, s = s.split("-", 1)
        if not d_part.isdigit():
            return None
        days = int(d_part)
    parts = s.split(":")
    try:
        if len(parts) == 3:
            h, m, sec = int(parts[0]), int(parts[1]), int(parts[2])
            return days * 1440 + h * 60 + m + (1 if sec >= 30 else 0)
        if len(parts) == 2:
            m, sec = int(parts[0]), int(parts[1])
            return days * 1440 + m + (1 if sec >= 30 else 0)
        if len(parts) == 1 and parts[0].isdigit():
            return days * 1440 + int(parts[0])
    except ValueError:
        return None
    return None


def _parse_slurm_timestamp(raw: str) -> Optional[int]:
    s = (raw or "").strip()
    if not s or s.upper() in ("UNKNOWN", "N/A", "NONE"):
        return None
    try:
        st = time.strptime(s, "%Y-%m-%dT%H:%M:%S")
        return int(time.mktime(st))
    except ValueError:
        return None


def extend_slurm_user_jobs(
    username: str,
    prev_end_ts: int,
    new_end_ts: int,
    now: Optional[int] = None,
) -> Dict[str, Any]:
    """Extend walltime of auto-clamped Slurm jobs belonging to username when their booking chain extends."""
    if not slurm_available() or int(new_end_ts) <= int(prev_end_ts):
        return {"extended": [], "errors": []}
    ts = int(time.time()) if now is None else int(now)
    q_res = _run(["/usr/bin/squeue", "-h", "-u", username, "-o", "%i|%T"], c_locale=True)
    if q_res.returncode != 0 or not q_res.stdout.strip():
        return {"extended": [], "errors": []}

    extended: List[Dict[str, Any]] = []
    errors: List[str] = []
    for line in q_res.stdout.splitlines():
        parts = line.strip().split("|")
        if len(parts) < 2:
            continue
        job_id, state = parts[0].strip(), parts[1].strip().upper()
        if not job_id.isdigit() or state not in ("RUNNING", "PENDING", "CONFIGURING"):
            continue
        sc = _run(["/usr/bin/scontrol", "-o", "show", "job", job_id], c_locale=True)
        if sc.returncode != 0 or not sc.stdout.strip():
            continue
        raw_line = sc.stdout.strip()
        m_tl = re.search(r"\bTimeLimit=(\S+)", raw_line)
        m_st = re.search(r"\bStartTime=(\S+)", raw_line)
        m_et = re.search(r"\bEndTime=(\S+)", raw_line)
        m_ac = re.search(r"AdminComment=(.*?)(?=\s+[A-Za-z0-9_]+=|$)", raw_line)
        admin_comment = (m_ac.group(1).strip() if m_ac else "")
        cur_limit_min = _parse_slurm_timelimit_minutes(m_tl.group(1) if m_tl else "")
        if cur_limit_min is None:
            continue
        start_ts = _parse_slurm_timestamp(m_st.group(1) if m_st else "")
        end_ts = _parse_slurm_timestamp(m_et.group(1) if m_et else "")

        m_tag = re.search(r"spark_auto_clamped:(INF|\d+)", admin_comment)
        orig_cap_min: Optional[int] = None
        eligible = False
        if m_tag:
            eligible = True
            if m_tag.group(1) != "INF":
                orig_cap_min = int(m_tag.group(1))
        elif end_ts is not None and abs(end_ts - int(prev_end_ts)) <= 180:
            eligible = True
        if not eligible:
            continue

        if state == "RUNNING" and start_ts is not None:
            avail_min = max(1, (int(new_end_ts) - start_ts) // 60)
        else:
            avail_min = max(1, (int(new_end_ts) - ts) // 60)

        target_min = min(avail_min, orig_cap_min) if orig_cap_min is not None else avail_min
        if target_min <= cur_limit_min:
            continue

        upd = _run(
            ["/usr/bin/scontrol", "update", f"JobId={job_id}", f"TimeLimit={target_min}"],
            c_locale=True,
        )
        if upd.returncode == 0:
            extended.append({
                "job_id": job_id,
                "old_limit_min": cur_limit_min,
                "new_limit_min": target_min,
            })
        else:
            errors.append(f"job {job_id}: {upd.stderr.strip() or upd.stdout.strip()}")

    return {"extended": extended, "errors": errors}


def hard_reclaim_user(
    username: str,
    uid: int,
    is_admin: bool,
    unbooked_quota: Dict[str, Any],
    next_active_username: Optional[str] = None,
    reason: str = "预约已结束",
    gpu_lock: Optional[Any] = None,
) -> Dict[str, Any]:
    ok, msg, entry = _validate_managed_human_user(username)
    if not ok or entry is None or entry.pw_uid != uid or uid < 1000:
        return {"username": username, "skipped": True, "reason": msg if not ok else "uid_mismatch"}

    notify_user_ttys(username, f"{reason}，正在执行严格硬回收：取消 Slurm 作业、撤销 GPU 权限并降回未预约资源配额。")
    # 0. Lock Slurm submission state first and cancel ALL pending/running Slurm jobs of this user
    slurm_part_ok, slurm_part_msg = sync_slurm_partition(next_active_username)
    slurm_cancel = cancel_slurm_user_jobs(username, wait_seconds=10.0)

    # 1. Atomically revoke GPU ACL, inspect GPU PIDs (nvidia-smi), and re-lock ACL under gpu_lock
    if gpu_lock is not None:
        with gpu_lock:
            acl_ok, acl_msg = apply_gpu_acls(next_active_username)
            gpu_pids = _find_user_gpu_pids(uid)
            relock_ok, relock_msg = apply_gpu_acls(next_active_username)
            if not relock_ok:
                acl_ok, acl_msg = relock_ok, relock_msg
    else:
        acl_ok, acl_msg = apply_gpu_acls(next_active_username)
        gpu_pids = _find_user_gpu_pids(uid)
        relock_ok, relock_msg = apply_gpu_acls(next_active_username)
        if not relock_ok:
            acl_ok, acl_msg = relock_ok, relock_msg

    # 2. Kill GPU compute processes owned by user (never touching verified desktop Xorg/gnome-shell)
    gpu_termed, gpu_killed = _terminate_pids(gpu_pids, wait_seconds=10.0, expected_uid=uid)

    # 3. For normal users, clean up non-interactive compute processes BEFORE shrinking MemoryMax
    #    so dropping MemoryMax to 1G does not trigger synchronous kernel OOM/swap thrashing.
    extra_termed: List[int] = []
    extra_killed: List[int] = []
    if not is_admin:
        user_pids = get_user_pids(uid)
        if any(comm.lower().startswith("jupyter") for _, comm in user_pids):
            stop_user_jupyter_units(username, uid)
        cand_pids: Set[int] = set()
        for pid, comm in user_pids:
            if _is_protected_desktop_pid(pid, comm) or _is_protected_session_pid(pid, comm):
                continue
            cand_pids.add(pid)
        if cand_pids:
            extra_termed, extra_killed = _terminate_pids(cand_pids, wait_seconds=5.0, expected_uid=uid)

    # 4. Drop user slice immediately to unbooked limits after compute processes have exited
    slice_ok, slice_msg = apply_slice_limits(uid, unbooked_quota)

    return {
        "username": username,
        "slurm_partition_ok": slurm_part_ok,
        "slurm_partition_msg": slurm_part_msg,
        "slurm_cancelled_jobs": slurm_cancel["cancelled"],
        "slurm_remaining_jobs": slurm_cancel["remaining"],
        "acl_ok": acl_ok,
        "acl_msg": acl_msg,
        "slice_ok": slice_ok,
        "slice_msg": slice_msg,
        "gpu_termed": gpu_termed,
        "gpu_killed": gpu_killed,
        "extra_termed": extra_termed,
        "extra_killed": extra_killed,
    }


def get_running_jupyter_units_cpu() -> Dict[str, Tuple[str, int]]:
    """Return {linux_username: (systemd_unit_name, cpu_usage_nsec)} for running JupyterHub servers."""
    res = _run(
        [
            "/usr/bin/systemctl",
            "list-units",
            "--type=service",
            "--state=running",
            "--plain",
            "--no-legend",
            "jupyter-*-singleuser.service",
        ],
        c_locale=True,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return {}
    units: List[str] = []
    for line in res.stdout.splitlines():
        parts = line.split()
        if parts:
            units.append(parts[0])
    if not units:
        return {}

    show_res = _run(
        ["/usr/bin/systemctl", "show", *units, "-p", "Id", "-p", "MainPID", "-p", "CPUUsageNSec"],
        c_locale=True,
    )
    out: Dict[str, Tuple[str, int]] = {}
    if show_res.returncode != 0 or not show_res.stdout.strip():
        return out
    blocks: List[Dict[str, str]] = []
    cur: Dict[str, str] = {}
    for raw_line in show_res.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            if cur:
                blocks.append(cur)
                cur = {}
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            cur[k.strip()] = v.strip()
    if cur:
        blocks.append(cur)

    for blk in blocks:
        unit_id = blk.get("Id", "")
        if not unit_id:
            continue
        mp_txt = blk.get("MainPID", "")
        cpu_txt = blk.get("CPUUsageNSec", "")
        cpu_ns = int(cpu_txt) if cpu_txt.isdigit() else 0
        uname = ""
        if mp_txt.isdigit() and int(mp_txt) > 0:
            puid, _ = get_pid_uid_and_comm(int(mp_txt))
            if puid is not None and puid >= 1000:
                try:
                    uname = pwd.getpwuid(puid).pw_name
                except KeyError:
                    uname = ""
        if not uname:
            m = re.match(r"^jupyter-(.+)-singleuser\.service$", unit_id)
            if m:
                uname = m.group(1)
        if uname:
            out[uname] = (unit_id, cpu_ns)
    return out


def stop_user_jupyter_units(username: str, uid: int) -> bool:
    units: Set[str] = {f"jupyter-{username}-singleuser.service"}
    lst = _run(
        [
            "/usr/bin/systemctl",
            "list-units",
            "--type=service",
            "--state=running",
            "--plain",
            "--no-legend",
            "jupyter-*-singleuser.service",
        ],
        c_locale=True,
    )
    running_units: Set[str] = set()
    if lst.returncode == 0:
        for line in lst.stdout.splitlines():
            parts = line.split()
            if not parts:
                continue
            unit = parts[0]
            running_units.add(unit)
            if unit in units:
                continue
            mp = _run(
                ["/usr/bin/systemctl", "show", unit, "-p", "MainPID", "--value"],
                c_locale=True,
            )
            pid_txt = mp.stdout.strip()
            if pid_txt.isdigit() and int(pid_txt) > 0:
                puid, _ = get_pid_uid_and_comm(int(pid_txt))
                if puid == uid:
                    units.add(unit)
    stopped_any = False
    for unit in sorted(units):
        res = _run(["/usr/bin/systemctl", "stop", unit], c_locale=True)
        if res.returncode == 0 and unit in running_units:
            stopped_any = True
    return stopped_any


def _stop_user_jupyter_units(username: str, uid: int) -> None:
    stop_user_jupyter_units(username, uid)


def evict_unbooked_user(username: str, uid: int, reason: str = "非预约连续登录已满 6 小时") -> Dict[str, Any]:
    ok, msg, entry = _validate_managed_human_user(username)
    if not ok or entry is None or entry.pw_uid != uid or uid < 1000:
        return {"username": username, "skipped": True, "reason": msg if not ok else "uid_mismatch", "leftover_count": 0}

    notify_user_ttys(username, f"{reason}，系统正在清退登录并清理全部进程。")
    time.sleep(0.5)
    if slurm_available():
        cancel_slurm_user_jobs(username, wait_seconds=5.0)
    _stop_user_jupyter_units(username, uid)
    t1 = _run(["/usr/bin/pkill", "-TERM", "-u", str(uid)], c_locale=True)
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if not get_user_pids(uid):
            break
        time.sleep(0.4)
    remaining = get_user_pids(uid)
    if remaining:
        _run(["/usr/bin/pkill", "-KILL", "-u", str(uid)], c_locale=True)
    _run(["/usr/bin/loginctl", "terminate-user", username], c_locale=True)
    time.sleep(0.3)
    leftover = get_user_pids(uid)
    return {
        "username": username,
        "term_rc": t1.returncode,
        "leftover_count": len(leftover),
    }


def trigger_enforcer_sync() -> bool:
    pid_path = get_enforcer_pid_path()
    try:
        if pid_path.exists() and hasattr(signal, "SIGUSR1"):
            pid = int(pid_path.read_text(encoding="utf-8").strip())
            os.kill(pid, signal.SIGUSR1)
            return True
    except (OSError, ValueError):
        return False
    return False
