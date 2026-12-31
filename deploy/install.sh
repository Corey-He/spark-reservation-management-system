#!/usr/bin/env bash
# Spark Reservation Management System (spark-booking + Slurm + slurmdbd + MariaDB)
# Ubuntu 24.04 (ARM64 / NVIDIA GB10) 一键幂等部署 / 安全升级脚本
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo "请使用 root / sudo 运行此脚本：sudo bash deploy/install.sh" >&2
  exit 1
fi

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP_DIR="/opt/spark-booking"
ETC_DIR="/etc/spark-booking"
VAR_DIR="/var/lib/spark-booking"
RUN_DIR="/run/spark-booking"
SLURM_ETC="/etc/slurm"
HOST_SHORT="$(hostname -s)"

if [ "$(readlink -f "${REPO_ROOT}")" = "$(readlink -f "${APP_DIR}")" ]; then
  echo "错误：禁止在已安装目录 ${APP_DIR} 内直接运行 install.sh，以免覆盖清理程序目录。请在源码仓库目录中执行。" >&2
  exit 1
fi

IS_UPGRADE=0
if [ -d "${APP_DIR}/app" ]; then
  IS_UPGRADE=1
  echo "[0/8] 检测到已有部署，自动创建升级前检查点..."
  if [ -f "${REPO_ROOT}/deploy/checkpoint.sh" ]; then
    CP_PRE="$(bash "${REPO_ROOT}/deploy/checkpoint.sh" create pre-install | tail -n 1)"
    echo "      已创建检查点: ${CP_PRE}"
  fi
fi

copy_if_changed() {
  local src="$1"
  local dst="$2"
  local mode="$3"
  local owner="${4:-root:root}"
  if [ -f "${dst}" ] && cmp -s "${src}" "${dst}"; then
    return 1
  fi
  install -D -m "${mode}" -o "${owner%%:*}" -g "${owner##*:}" "${src}" "${dst}"
  return 0
}

echo "[1/8] 检查并安装系统依赖（MariaDB / Munge / Slurm / slurmdbd / quota / acl）..."
export DEBIAN_FRONTEND=noninteractive
NEED_PKGS=()
for entry in \
  "python3:python3" \
  "sqlite3:sqlite3" \
  "setfacl:acl" \
  "quotaon:quota" \
  "mariadb:mariadb-server" \
  "munged:munge" \
  "slurmctld:slurm-wlm" \
  "slurmdbd:slurmdbd"; do
  cmd="${entry%%:*}"
  pkg="${entry##*:}"
  command -v "${cmd}" >/dev/null 2>&1 || NEED_PKGS+=("${pkg}")
done
dpkg -s python3-venv >/dev/null 2>&1 || NEED_PKGS+=("python3-venv")
dpkg -s python3-pip >/dev/null 2>&1 || NEED_PKGS+=("python3-pip")
dpkg -s slurm-wlm-mysql-plugin >/dev/null 2>&1 || NEED_PKGS+=("slurm-wlm-mysql-plugin")

if [ "${#NEED_PKGS[@]}" -gt 0 ]; then
  apt-get update -qq
  apt-get install -y -qq "${NEED_PKGS[@]}"
else
  echo "      系统依赖已齐全，跳过 apt 安装。"
fi

echo "[2/8] 确保用户磁盘配额 usrquota 已启用..."
DISK_MOUNT=""
if [ -f "${ETC_DIR}/config.yaml" ] && command -v python3 >/dev/null 2>&1; then
  DISK_MOUNT="$(python3 -c 'import yaml; c=yaml.safe_load(open("/etc/spark-booking/config.yaml", encoding="utf-8")) or {}; print(((c.get("quotas") or {}).get("disk_mount") or "").strip())' 2>/dev/null || true)"
fi
if [ -z "${DISK_MOUNT}" ]; then
  if awk '$2=="/home" && $0 !~ /^[[:space:]]*#/ {found=1} END{exit !found}' /etc/fstab; then
    DISK_MOUNT="/home"
  else
    DISK_MOUNT="/"
  fi
fi
echo "      目标配额挂载点: ${DISK_MOUNT}"
if [ ! -f /etc/fstab.bak.spark-booking ]; then
  cp -a /etc/fstab /etc/fstab.bak.spark-booking
fi
if ! awk -v mp="${DISK_MOUNT}" '$2==mp && $0 !~ /^[[:space:]]*#/ {print $4}' /etc/fstab | grep -qw usrquota; then
  awk -v mp="${DISK_MOUNT}" '$2==mp && $0 !~ /^[[:space:]]*#/ {$4=$4",usrquota"} {print}' /etc/fstab > /etc/fstab.spark-booking.tmp
  if [ ! -s /etc/fstab.spark-booking.tmp ]; then
    rm -f /etc/fstab.spark-booking.tmp
    echo "错误：生成的 /etc/fstab 临时文件为空，已中止修改。" >&2
    exit 1
  fi
  mv /etc/fstab.spark-booking.tmp /etc/fstab
  chmod 0644 /etc/fstab
  modprobe quota_v2 || true
  mount -o remount,usrquota "${DISK_MOUNT}"
fi
# Note: quotaon -p exits 1 when quota is ON, so inspect stdout instead of exit code.
if ! (quotaon -pu "${DISK_MOUNT}" 2>&1 || true) | grep -q "is on"; then
  modprobe quota_v2 || true
  mount -o remount,usrquota "${DISK_MOUNT}" || true
  quotacheck -cum "${DISK_MOUNT}"
  quotaon -u "${DISK_MOUNT}"
else
  echo "      ${DISK_MOUNT} 用户磁盘配额 usrquota 已处于开启状态。"
fi

echo "[3/8] 更新程序目录、虚拟环境与基础配置（保留已有密钥与数据库）..."
mkdir -p "${APP_DIR}"/{app,common,enforcer,notify,static,bin,deploy}
mkdir -p "${ETC_DIR}" "${VAR_DIR}" "${RUN_DIR}"
chmod 0755 "${APP_DIR}" "${RUN_DIR}"
chmod 0750 "${ETC_DIR}" "${VAR_DIR}"
getent group sparkusers >/dev/null 2>&1 || groupadd sparkusers

for d in app common enforcer notify static bin; do
  rm -rf "${APP_DIR:?}/${d}"
  mkdir -p "${APP_DIR}/${d}"
  cp -r "${REPO_ROOT}/${d}/." "${APP_DIR}/${d}/"
  find "${APP_DIR}/${d}" -type d -name '__pycache__' -exec rm -rf {} + 2>/dev/null || true
  find "${APP_DIR}/${d}" -type f -name '*.pyc' -delete 2>/dev/null || true
done
for f in checkpoint.sh rollback.sh install.sh uninstall.sh; do
  if [ -f "${REPO_ROOT}/deploy/${f}" ]; then
    install -m 0755 -o root -g root "${REPO_ROOT}/deploy/${f}" "${APP_DIR}/deploy/${f}"
  fi
done
for sub in modprobe.d gdm3 logrotate.d; do
  if [ -d "${REPO_ROOT}/deploy/${sub}" ]; then
    rm -rf "${APP_DIR:?}/deploy/${sub}"
    mkdir -p "${APP_DIR}/deploy/${sub}"
    cp -r "${REPO_ROOT}/deploy/${sub}/." "${APP_DIR}/deploy/${sub}/"
  fi
done
chown -R root:root "${APP_DIR}"/{app,common,enforcer,notify,static,bin,deploy}
chmod +x "${APP_DIR}/bin/spark-booking-cli"
ln -sf "${APP_DIR}/bin/spark-booking-cli" /usr/local/bin/spark-booking-cli

if [ ! -x "${APP_DIR}/venv/bin/python" ]; then
  python3 -m venv "${APP_DIR}/venv"
fi
MISSING_DEPS="$("${APP_DIR}/venv/bin/python" - <<'PYEOF'
import importlib.util
mods = ["fastapi", "uvicorn", "yaml", "multipart", "pam"]
print(" ".join(m for m in mods if importlib.util.find_spec(m) is None))
PYEOF
)"
if [ -n "${MISSING_DEPS}" ]; then
  "${APP_DIR}/venv/bin/pip" install -q -r "${REPO_ROOT}/requirements.txt"
else
  echo "      Python 虚拟环境依赖已满足，跳过 pip install。"
fi

if [ ! -f "${ETC_DIR}/session.key" ]; then
  "${APP_DIR}/venv/bin/python" -c "import secrets; print(secrets.token_hex(32))" > "${ETC_DIR}/session.key"
  chmod 0600 "${ETC_DIR}/session.key"
fi
if [ ! -f "${ETC_DIR}/config.yaml" ]; then
  cp "${REPO_ROOT}/config/config.yaml.example" "${ETC_DIR}/config.yaml"
  chmod 0600 "${ETC_DIR}/config.yaml"
fi

echo "[4/8] 配置 MariaDB（仅监听 127.0.0.1）与 Slurm 记账库..."
MARIADB_CHANGED=0
if copy_if_changed "${REPO_ROOT}/config/mariadb/99-slurm.cnf" /etc/mysql/mariadb.conf.d/99-slurm.cnf 0644 root:root; then
  MARIADB_CHANGED=1
fi
systemctl enable mariadb >/dev/null 2>&1 || true
if [ "${MARIADB_CHANGED}" -eq 1 ] || ! systemctl is-active --quiet mariadb; then
  systemctl restart mariadb
fi

if [ ! -f "${ETC_DIR}/slurm-db.pass" ]; then
  "${APP_DIR}/venv/bin/python" -c "import secrets; print(secrets.token_hex(24))" > "${ETC_DIR}/slurm-db.pass"
  chmod 0600 "${ETC_DIR}/slurm-db.pass"
fi
DB_PASS="$(cat "${ETC_DIR}/slurm-db.pass")"
if ! mariadb -e "USE slurm_acct_db;" >/dev/null 2>&1; then
  SQLFILE="$(mktemp)"
  chmod 0600 "${SQLFILE}"
  trap 'rm -f "${SQLFILE}"' EXIT
  DB_PASS="${DB_PASS}" python3 - "${SQLFILE}" <<'PYEOF'
import os, sys
pw = os.environ["DB_PASS"].replace("\\", "\\\\").replace("'", "\\'")
sql = (
    "CREATE DATABASE IF NOT EXISTS slurm_acct_db CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;\n"
    f"CREATE USER IF NOT EXISTS 'slurm'@'localhost' IDENTIFIED BY '{pw}';\n"
    f"ALTER USER 'slurm'@'localhost' IDENTIFIED BY '{pw}';\n"
    "GRANT ALL PRIVILEGES ON slurm_acct_db.* TO 'slurm'@'localhost';\n"
    "FLUSH PRIVILEGES;\n"
)
with open(sys.argv[1], "w", encoding="utf-8") as f:
    f.write(sql)
PYEOF
  mariadb < "${SQLFILE}"
  rm -f "${SQLFILE}"
  trap - EXIT
fi

echo "[5/8] 配置 Munge 与 Slurm（保留已有 slurm.conf / gres.conf / slurmdbd.conf）..."
MUNGE_CHANGED=0
if [ ! -f /etc/munge/munge.key ]; then
  dd if=/dev/urandom bs=1 count=1024 of=/etc/munge/munge.key status=none
  chown munge:munge /etc/munge/munge.key
  chmod 0400 /etc/munge/munge.key
  MUNGE_CHANGED=1
fi
systemctl enable munge >/dev/null 2>&1 || true
if [ "${MUNGE_CHANGED}" -eq 1 ] || ! systemctl is-active --quiet munge; then
  systemctl restart munge
fi

mkdir -p "${SLURM_ETC}" /var/spool/slurmctld /var/spool/slurmd /var/log/slurm
chown slurm:slurm /var/spool/slurmctld /var/log/slurm
chmod 0755 /var/spool/slurmctld /var/spool/slurmd /var/log/slurm

if [ ! -f "${SLURM_ETC}/slurm.conf" ]; then
  HOST_CPUS="$(nproc 2>/dev/null || echo 16)"
  HOST_MEM_MB="$(awk '/^MemTotal:/ {print int($2/1024)}' /proc/meminfo 2>/dev/null || echo 102400)"
  SLURM_CPUS="${HOST_CPUS}"
  if [ "${SLURM_CPUS}" -gt 16 ]; then
    SLURM_CPUS=16
  fi
  # Reserve headroom for OS & web control plane; never exceed physical RAM
  SLURM_REAL_MEM=$((HOST_MEM_MB - 8192))
  if [ "${SLURM_REAL_MEM}" -lt 1024 ]; then
    SLURM_REAL_MEM=$((HOST_MEM_MB * 8 / 10))
  fi
  if [ "${SLURM_REAL_MEM}" -gt 102400 ]; then
    SLURM_REAL_MEM=102400
  fi
  sed -e "s/spark-node/${HOST_SHORT}/g" \
      -e "s/CPUs=16 RealMemory=102400/CPUs=${SLURM_CPUS} RealMemory=${SLURM_REAL_MEM}/" \
      "${REPO_ROOT}/config/slurm/slurm.conf" > "${SLURM_ETC}/slurm.conf"
  chmod 0644 "${SLURM_ETC}/slurm.conf"
fi
if [ ! -f "${SLURM_ETC}/gres.conf" ]; then
  sed "s/spark-node/${HOST_SHORT}/g" "${REPO_ROOT}/config/slurm/gres.conf" > "${SLURM_ETC}/gres.conf"
  chmod 0644 "${SLURM_ETC}/gres.conf"
fi
SLURM_CHANGED=0
if copy_if_changed "${REPO_ROOT}/config/slurm/cgroup.conf" "${SLURM_ETC}/cgroup.conf" 0644 root:root; then
  SLURM_CHANGED=1
fi
if copy_if_changed "${REPO_ROOT}/config/slurm/job_submit.lua" "${SLURM_ETC}/job_submit.lua" 0644 root:root; then
  SLURM_CHANGED=1
fi
if [ ! -f "${SLURM_ETC}/slurmdbd.conf" ]; then
  DB_PASS="${DB_PASS}" python3 - "${REPO_ROOT}/config/slurm/slurmdbd.conf.example" "${SLURM_ETC}/slurmdbd.conf" <<'PYEOF'
import os, sys
src, dst = sys.argv[1], sys.argv[2]
text = open(src, "r", encoding="utf-8").read()
text = text.replace("CHANGE_ME_STRONG_PASSWORD", os.environ["DB_PASS"])
with open(dst, "w", encoding="utf-8") as f:
    f.write(text)
PYEOF
  chown slurm:slurm "${SLURM_ETC}/slurmdbd.conf"
  chmod 0600 "${SLURM_ETC}/slurmdbd.conf"
fi

echo "[6/8] 安装 systemd 服务、tmpfiles、udev、profile.d 与 JupyterHub 配置..."
copy_if_changed "${REPO_ROOT}/deploy/tmpfiles.d/spark-booking.conf" /etc/tmpfiles.d/spark-booking.conf 0644 root:root || true
systemd-tmpfiles --create /etc/tmpfiles.d/spark-booking.conf

if copy_if_changed "${REPO_ROOT}/deploy/udev/99-spark-gpu-booking.rules" /etc/udev/rules.d/99-spark-gpu-booking.rules 0644 root:root; then
  udevadm control --reload-rules
fi

if [ -f "${REPO_ROOT}/deploy/modprobe.d/zz-spark-gpu-permissions.conf" ]; then
  if copy_if_changed "${REPO_ROOT}/deploy/modprobe.d/zz-spark-gpu-permissions.conf" /etc/modprobe.d/zz-spark-gpu-permissions.conf 0644 root:root; then
    echo "      已安装 /etc/modprobe.d/zz-spark-gpu-permissions.conf（将于下次重启生效）"
  fi
fi

if [ -d /etc/gdm3/PostLogin ] && [ -f "${REPO_ROOT}/deploy/gdm3/PostLogin-Default" ]; then
  if [ ! -e /etc/gdm3/PostLogin/Default ] || grep -q "# spark-booking:" /etc/gdm3/PostLogin/Default 2>/dev/null; then
    copy_if_changed "${REPO_ROOT}/deploy/gdm3/PostLogin-Default" /etc/gdm3/PostLogin/Default 0755 root:root || true
  else
    echo "      跳过 /etc/gdm3/PostLogin/Default（检测到非本系统创建的现有脚本）"
  fi
fi

copy_if_changed "${REPO_ROOT}/deploy/profile.d/90-spark-conda.sh" /etc/profile.d/90-spark-conda.sh 0644 root:root || true
copy_if_changed "${REPO_ROOT}/deploy/profile.d/99-spark-booking-status.sh" /etc/profile.d/99-spark-booking-status.sh 0644 root:root || true

if [ -d /etc/logrotate.d ] && [ -f "${REPO_ROOT}/deploy/logrotate.d/spark-slurm" ]; then
  HAS_DISTRO_SLURM_LR=0
  for lr_file in /etc/logrotate.d/*; do
    [ -f "${lr_file}" ] || continue
    [ "$(basename "${lr_file}")" = "spark-slurm" ] && continue
    if grep -qs "/var/log/slurm/slurmctld.log" "${lr_file}" 2>/dev/null; then
      HAS_DISTRO_SLURM_LR=1
      break
    fi
  done
  if [ "${HAS_DISTRO_SLURM_LR}" -eq 1 ]; then
    rm -f /etc/logrotate.d/spark-slurm
    echo "      跳过 /etc/logrotate.d/spark-slurm（系统发行版已包含 Slurm 日志轮转规则）"
  else
    copy_if_changed "${REPO_ROOT}/deploy/logrotate.d/spark-slurm" /etc/logrotate.d/spark-slurm 0644 root:root || true
  fi
fi

copy_if_changed "${REPO_ROOT}/deploy/systemd/spark-booking-enforcer.service" /etc/systemd/system/spark-booking-enforcer.service 0644 root:root || true
copy_if_changed "${REPO_ROOT}/deploy/systemd/spark-booking-web.service" /etc/systemd/system/spark-booking-web.service 0644 root:root || true
JH_UNIT_CHANGED=0
if copy_if_changed "${REPO_ROOT}/deploy/systemd/jupyterhub.service" /etc/systemd/system/jupyterhub.service 0644 root:root; then
  JH_UNIT_CHANGED=1
fi
mkdir -p /etc/systemd/system/slurmctld.service.d /etc/systemd/system/spark-booking-enforcer.service.d
copy_if_changed "${REPO_ROOT}/deploy/systemd/slurmctld-10-after-slurmdbd.conf" /etc/systemd/system/slurmctld.service.d/10-after-slurmdbd.conf 0644 root:root || true
copy_if_changed "${REPO_ROOT}/deploy/systemd/spark-booking-enforcer-10-after-slurm.conf" /etc/systemd/system/spark-booking-enforcer.service.d/10-after-slurm.conf 0644 root:root || true
systemctl daemon-reload

echo "[7/8] 启动 slurmdbd / 注册集群与默认账户 / 安装或保留只读 Conda 与 JupyterHub..."
systemctl enable --now slurmdbd >/dev/null 2>&1 || true
for _ in $(seq 1 20); do
  if sacctmgr -n show cluster >/dev/null 2>&1; then break; fi
  sleep 1
done
CLUSTER_NAME="$(awk -F= '/^ClusterName=/{print $2}' "${SLURM_ETC}/slurm.conf" | head -n1)"
DEFAULT_ACCOUNT="$("${APP_DIR}/venv/bin/python" -c 'import yaml; c=yaml.safe_load(open("/etc/spark-booking/config.yaml", encoding="utf-8")) or {}; print((c.get("slurm") or {}).get("default_account") or "users")')"
sacctmgr -i add cluster "${CLUSTER_NAME}" >/dev/null 2>&1 || true
sacctmgr -i add account "${DEFAULT_ACCOUNT}" Description="Default Users" Organization="${CLUSTER_NAME}" >/dev/null 2>&1 || true
INITIAL_ADMINS="$("${APP_DIR}/venv/bin/python" -c 'import yaml; c=yaml.safe_load(open("/etc/spark-booking/config.yaml", encoding="utf-8")) or {}; print(" ".join((c.get("policy") or {}).get("initial_admins") or []))')"
for adm in ${INITIAL_ADMINS}; do
  if id "${adm}" >/dev/null 2>&1; then
    sacctmgr -i add user "${adm}" "DefaultAccount=${DEFAULT_ACCOUNT}" AdminLevel=Admin >/dev/null 2>&1 || true
  fi
done

if [ ! -f "${RUN_DIR}/slurm_active.env" ]; then
  PUB_URL="$("${APP_DIR}/venv/bin/python" - <<'PYEOF'
import yaml
c = yaml.safe_load(open("/etc/spark-booking/config.yaml", encoding="utf-8")) or {}
w = c.get("web") or {}
port = w.get("port", 8080)
print(w.get("public_url") or f"http://127.0.0.1:{port}")
PYEOF
)"
  cat > "${RUN_DIR}/slurm_active.env" <<EOF
ACTIVE_UID=-1
ACTIVE_USER=
ACTIVE_END_TS=0
WEB_URL=${PUB_URL}
EOF
  chmod 0644 "${RUN_DIR}/slurm_active.env"
fi

if [ ! -x /opt/conda/bin/conda ]; then
  echo "[可选] 正在安装只读系统级 Miniforge3 至 /opt/conda..."
  ARCH_RAW="$(uname -m)"
  case "${ARCH_RAW}" in
    aarch64|arm64) CONDA_ARCH="aarch64" ;;
    x86_64|amd64)  CONDA_ARCH="x86_64" ;;
    *)
      echo "错误：暂不支持的系统架构 ${ARCH_RAW}，无法自动下载 Miniforge3。" >&2
      exit 1
      ;;
  esac
  MINIFORGE_TMP="$(mktemp -d)"
  trap 'rm -rf "${MINIFORGE_TMP}"' EXIT
  curl -fsSL "https://github.com/conda-forge/miniforge/releases/latest/download/Miniforge3-Linux-${CONDA_ARCH}.sh" -o "${MINIFORGE_TMP}/Miniforge3.sh"
  bash "${MINIFORGE_TMP}/Miniforge3.sh" -b -p /opt/conda
  rm -rf "${MINIFORGE_TMP}"
  trap - EXIT
  cp "${REPO_ROOT}/config/conda/condarc.global" /opt/conda/.condarc
  /opt/conda/bin/mamba create -y -p /opt/conda/envs/sci-public -c conda-forge \
    python=3.12 pip numpy scipy pandas matplotlib seaborn scikit-learn sympy \
    h5py openpyxl pillow tqdm rich pyyaml requests paramiko psutil ipykernel ipywidgets cython
  if [ -d /usr/local/cuda ]; then
    CUDA_REAL="$(readlink -f /usr/local/cuda)"
    mkdir -p /opt/conda/envs/sci-public/etc/conda/activate.d
    cat > /opt/conda/envs/sci-public/etc/conda/activate.d/cuda.sh <<CUDAEOF
export _OLD_SPARK_CUDA_HOME="\${CUDA_HOME:-}"
export _OLD_SPARK_LD_LIBRARY_PATH="\${LD_LIBRARY_PATH:-}"
export CUDA_HOME="${CUDA_REAL}"
case ":\${PATH}:" in
  *":${CUDA_REAL}/bin:"*) ;;
  *) export PATH="${CUDA_REAL}/bin:\${PATH}" ;;
esac
case ":\${LD_LIBRARY_PATH:-}:" in
  *":${CUDA_REAL}/lib64:"*) ;;
  *) export LD_LIBRARY_PATH="${CUDA_REAL}/lib64\${LD_LIBRARY_PATH:+:\${LD_LIBRARY_PATH}}" ;;
esac
CUDAEOF
  fi
  /opt/conda/envs/sci-public/bin/python -m ipykernel install --prefix=/usr/local --name sci-public --display-name "公共只读科研环境 (sci-public)"
  /opt/conda/bin/mamba create -y -p /opt/conda/envs/_user_default_template -c conda-forge python=3.12 pip ipykernel numpy
  /opt/conda/bin/mamba create -y -p /opt/conda/envs/jupyterhub -c conda-forge python=3.12 jupyterhub configurable-http-proxy jupyterlab nb_conda_kernels
  /opt/conda/envs/jupyterhub/bin/pip install --no-cache-dir -q jupyterhub-systemdspawner
  chown -R root:root /opt/conda /usr/local/share/jupyter/kernels/sci-public
  chmod -R a-w,a+rX /opt/conda /usr/local/share/jupyter/kernels/sci-public
fi

mkdir -p /etc/jupyterhub /var/lib/jupyterhub
chmod 0750 /etc/jupyterhub
chmod 0700 /var/lib/jupyterhub
JH_CFG_CHANGED=0
if copy_if_changed "${REPO_ROOT}/config/jupyterhub/jupyterhub_config.py" /etc/jupyterhub/jupyterhub_config.py 0640 root:root; then
  JH_CFG_CHANGED=1
fi

systemctl enable slurmctld slurmd spark-booking-enforcer.service spark-booking-web.service jupyterhub.service >/dev/null 2>&1 || true
if ! systemctl is-active --quiet slurmctld; then
  systemctl start slurmctld
elif [ "${SLURM_CHANGED}" -eq 1 ]; then
  scontrol reconfigure
fi
if ! systemctl is-active --quiet slurmd; then
  systemctl start slurmd
fi

systemctl restart spark-booking-enforcer.service spark-booking-web.service

if ! systemctl is-active --quiet jupyterhub.service; then
  systemctl start jupyterhub.service
elif [ "${SPARK_BOOKING_FORCE_JUPYTERHUB_RESTART:-0}" = "1" ]; then
  systemctl restart jupyterhub.service
elif [ "${JH_UNIT_CHANGED}" -eq 1 ] || [ "${JH_CFG_CHANGED}" -eq 1 ]; then
  RUNNING_JH_UNITS="$(systemctl list-units --type=service --state=running --plain --no-legend 'jupyter-*-singleuser.service' 2>/dev/null | awk '{print $1}' | tr '\n' ' ' || true)"
  if [ -z "${RUNNING_JH_UNITS// /}" ]; then
    systemctl restart jupyterhub.service
  else
    echo "      [无中断保护] 检测到运行中的 JupyterLab 实例（${RUNNING_JH_UNITS% }），已跳过重启 jupyterhub.service；如需强制生效，请在空闲时设置 SPARK_BOOKING_FORCE_JUPYTERHUB_RESTART=1。"
  fi
fi

if command -v ufw >/dev/null 2>&1 && ufw status | grep -qw active; then
  # Security: never expose cleartext HTTP 8080/8000 on 0.0.0.0/0 or global IPv6 by default.
  if [ "${SPARK_BOOKING_UFW_ALLOW_LAN:-0}" = "1" ]; then
    for cidr in 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16; do
      ufw allow proto tcp from "${cidr}" to any port 8080 || true
      ufw allow proto tcp from "${cidr}" to any port 8000 || true
    done
    echo "[安全提示] 已仅针对 RFC1918 IPv4 内网网段放行 TCP 8080/8000（未开放公网 IPv4/IPv6）。"
  else
    echo "[安全提示] 未自动对公网/IPv6 开放明文 HTTP 8080/8000；推荐使用 SSH 隧道访问，或设置 SPARK_BOOKING_UFW_ALLOW_LAN=1 仅放行 IPv4 内网网段。"
  fi
fi

echo "[8/8] 部署完成（mode=$([ "${IS_UPGRADE}" -eq 1 ] && echo upgrade || echo fresh)），服务状态如下："
for svc in mariadb munge slurmdbd slurmctld slurmd spark-booking-enforcer spark-booking-web jupyterhub; do
  printf "%-26s %s\n" "${svc}" "$(systemctl is-active "${svc}")"
done
echo "检查点管理：sudo bash ${APP_DIR}/deploy/checkpoint.sh list"
echo "一键回退：  sudo bash ${APP_DIR}/deploy/rollback.sh --dry-run <checkpoint-id>"
