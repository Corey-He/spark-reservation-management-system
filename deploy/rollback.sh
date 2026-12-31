#!/usr/bin/env bash
# spark-booking safe rollback script
# Usage:
#   sudo bash deploy/rollback.sh --list
#   sudo bash deploy/rollback.sh --dry-run <checkpoint-id>
#   sudo bash deploy/rollback.sh <checkpoint-id> [--restore-db]
set -euo pipefail

BACKUP_ROOT="${SPARK_BOOKING_BACKUP_ROOT:-/var/backups/spark-booking/checkpoints}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

usage() {
  echo "用法：" >&2
  echo "  sudo bash $0 --list" >&2
  echo "  sudo bash $0 --dry-run <checkpoint-id>" >&2
  echo "  sudo bash $0 <checkpoint-id> [--restore-db]" >&2
  exit 1
}

if [ "$(id -u)" -ne 0 ]; then
  echo "请使用 root / sudo 运行此脚本" >&2
  exit 1
fi

DRY_RUN=0
RESTORE_DB=0
CP_ID=""

while [ "$#" -gt 0 ]; do
  case "$1" in
    --list)
      exec bash "${SCRIPT_DIR}/checkpoint.sh" list
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    --restore-db)
      RESTORE_DB=1
      shift
      ;;
    -h|--help)
      usage
      ;;
    *)
      if [ -z "${CP_ID}" ]; then
        CP_ID="$1"
        shift
      else
        echo "未知参数: $1" >&2
        usage
      fi
      ;;
  esac
done

[ -z "${CP_ID}" ] && usage

# Prevent path traversal
case "${CP_ID}" in
  */*|*..*)
    echo "非法的检查点 ID: ${CP_ID}" >&2
    exit 1
    ;;
esac

CP_DIR="${BACKUP_ROOT}/${CP_ID}"
if [ ! -d "${CP_DIR}" ]; then
  echo "检查点不存在: ${CP_DIR}" >&2
  exit 1
fi

echo "[rollback] verifying checkpoint ${CP_ID} ..."
if [ -f "${CP_DIR}/manifest.json" ]; then
  python3 - "${CP_DIR}" <<'PYEOF'
import hashlib, json, os, sys
cp_dir = sys.argv[1]
manifest = json.load(open(os.path.join(cp_dir, "manifest.json"), encoding="utf-8"))
for rel, meta in manifest.get("files", {}).items():
    p = os.path.join(cp_dir, rel)
    if not os.path.exists(p):
        print(f"MISSING: {rel}", file=sys.stderr)
        sys.exit(1)
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    if h.hexdigest() != meta.get("sha256"):
        print(f"CHECKSUM MISMATCH: {rel}", file=sys.stderr)
        sys.exit(1)
print(f"[rollback] manifest OK ({len(manifest.get('files', {}))} files verified)")
PYEOF
fi

for arc in opt-spark-booking.tar.gz etc-spark-booking.tar.gz system-configs.tar.gz; do
  if [ -f "${CP_DIR}/${arc}" ]; then
    tar -tzf "${CP_DIR}/${arc}" >/dev/null
    echo "[rollback] archive OK: ${arc}"
  fi
done

if [ "${RESTORE_DB}" -eq 1 ] && [ -f "${CP_DIR}/booking.db" ] && command -v sqlite3 >/dev/null 2>&1; then
  RES="$(sqlite3 "${CP_DIR}/booking.db" "PRAGMA integrity_check;")"
  if [ "${RES}" != "ok" ]; then
    echo "[rollback] booking.db integrity check failed: ${RES}" >&2
    exit 1
  fi
  echo "[rollback] booking.db integrity OK"
fi

if [ "${DRY_RUN}" -eq 1 ]; then
  echo "[rollback] dry-run 模式，以下内容将被恢复："
  [ -f "${CP_DIR}/opt-spark-booking.tar.gz" ] && echo "  - /opt/spark-booking (app/common/enforcer/notify/static/bin[/deploy])"
  [ -f "${CP_DIR}/etc-spark-booking.tar.gz" ] && echo "  - /etc/spark-booking"
  [ -f "${CP_DIR}/system-configs.tar.gz" ] && echo "  - system-configs (etc/slurm, etc/jupyterhub, profile.d, udev, tmpfiles, systemd units, .condarc；保护 live etc/fstab、home/*/.bashrc 与 run/spark-booking)"
  if [ "${RESTORE_DB}" -eq 1 ] && [ -f "${CP_DIR}/booking.db" ]; then
    echo "  - /var/lib/spark-booking/booking.db (已指定 --restore-db)"
  else
    echo "  - /var/lib/spark-booking/booking.db (保留当前数据库，如需恢复请加 --restore-db)"
  fi
  if [ "${RESTORE_DB}" -eq 1 ] && [ -f "${CP_DIR}/metrics.db" ]; then
    echo "  - /var/lib/spark-booking/metrics.db (已指定 --restore-db)"
  fi
  if [ "${RESTORE_DB}" -eq 1 ] && [ -f "${CP_DIR}/manual.tar.gz" ]; then
    echo "  - /var/lib/spark-booking/manual (已指定 --restore-db)"
  fi
  echo "[rollback] dry-run 验证通过，未执行任何修改。"
  exit 0
fi

# Always create a safety checkpoint before modifying live system
SAFETY_ID="$(bash "${SCRIPT_DIR}/checkpoint.sh" create pre-rollback | tail -n 1)"
echo "[rollback] created safety checkpoint: ${SAFETY_ID}"

# Stop application services cleanly before swapping files
systemctl stop jupyterhub.service spark-booking-web.service spark-booking-enforcer.service 2>/dev/null || true

if [ -f "${CP_DIR}/opt-spark-booking.tar.gz" ]; then
  for d in app common enforcer notify static bin; do
    rm -rf "/opt/spark-booking/${d}"
  done
  tar -xzf "${CP_DIR}/opt-spark-booking.tar.gz" -C /opt/spark-booking
  chown -R root:root /opt/spark-booking/app /opt/spark-booking/common /opt/spark-booking/enforcer \
    /opt/spark-booking/notify /opt/spark-booking/static /opt/spark-booking/bin 2>/dev/null || true
  [ -d /opt/spark-booking/deploy ] && chown -R root:root /opt/spark-booking/deploy || true
  chmod +x /opt/spark-booking/bin/spark-booking-cli
fi

if [ -f "${CP_DIR}/etc-spark-booking.tar.gz" ]; then
  tar -xzf "${CP_DIR}/etc-spark-booking.tar.gz" -C /
fi

if [ -f "${CP_DIR}/system-configs.tar.gz" ]; then
  ARCHIVE_LIST="$(tar -tzf "${CP_DIR}/system-configs.tar.gz")"
  TAR_EXCLUDES=(
    --exclude='etc/fstab'
    --exclude='home/*/.bashrc'
    --exclude='run/spark-booking*'
  )
  if [ "${RESTORE_DB}" -ne 1 ]; then
    TAR_EXCLUDES+=(--exclude='etc/systemd/system.control*')
  fi
  tar --no-same-owner "${TAR_EXCLUDES[@]}" -xzf "${CP_DIR}/system-configs.tar.gz" -C /
  if ! printf '%s\n' "${ARCHIVE_LIST}" | grep -qx 'etc/modprobe.d/zz-spark-gpu-permissions.conf'; then
    rm -f /etc/modprobe.d/zz-spark-gpu-permissions.conf
  fi
  if ! printf '%s\n' "${ARCHIVE_LIST}" | grep -qx 'etc/gdm3/PostLogin/Default'; then
    if [ -f /etc/gdm3/PostLogin/Default ] && grep -q "# spark-booking:" /etc/gdm3/PostLogin/Default 2>/dev/null; then
      rm -f /etc/gdm3/PostLogin/Default
    fi
  fi
fi

if [ "${RESTORE_DB}" -eq 1 ] && [ -f "${CP_DIR}/booking.db" ]; then
  rm -f /var/lib/spark-booking/booking.db-wal /var/lib/spark-booking/booking.db-shm
  cp -a "${CP_DIR}/booking.db" /var/lib/spark-booking/booking.db
  chown root:root /var/lib/spark-booking/booking.db
  chmod 0600 /var/lib/spark-booking/booking.db
fi
if [ "${RESTORE_DB}" -eq 1 ] && [ -f "${CP_DIR}/metrics.db" ]; then
  rm -f /var/lib/spark-booking/metrics.db-wal /var/lib/spark-booking/metrics.db-shm
  cp -a "${CP_DIR}/metrics.db" /var/lib/spark-booking/metrics.db
  chown root:root /var/lib/spark-booking/metrics.db
  chmod 0600 /var/lib/spark-booking/metrics.db
fi
if [ "${RESTORE_DB}" -eq 1 ] && [ -f "${CP_DIR}/manual.tar.gz" ]; then
  rm -rf /var/lib/spark-booking/manual
  tar -xzf "${CP_DIR}/manual.tar.gz" -C /var/lib/spark-booking
  chown -R root:root /var/lib/spark-booking/manual
fi

# Always clear runtime snapshots so stale status.json never triggers false hard-reclaim kills
rm -f /run/spark-booking/enforcer.pid /run/spark-booking/slurm_active.env /run/spark-booking/status.json /run/spark-booking/metrics.json

if command -v udevadm >/dev/null 2>&1; then
  udevadm control --reload-rules || true
fi
if command -v systemd-tmpfiles >/dev/null 2>&1 && [ -f /etc/tmpfiles.d/spark-booking.conf ]; then
  systemd-tmpfiles --create /etc/tmpfiles.d/spark-booking.conf || true
fi
systemctl daemon-reload
if systemctl is-active --quiet slurmctld && command -v scontrol >/dev/null 2>&1; then
  scontrol reconfigure || true
fi

systemctl restart spark-booking-enforcer.service spark-booking-web.service jupyterhub.service
echo "[rollback] 已回退至检查点 ${CP_ID}（回退前安全检查点：${SAFETY_ID}）"
for svc in mariadb munge slurmdbd slurmctld slurmd spark-booking-enforcer spark-booking-web jupyterhub; do
  printf "%-26s %s\n" "${svc}" "$(systemctl is-active "${svc}" 2>/dev/null || echo unknown)"
done
