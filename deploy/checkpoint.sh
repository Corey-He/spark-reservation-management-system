#!/usr/bin/env bash
# spark-booking checkpoint creator
# Usage: sudo bash deploy/checkpoint.sh create <label>
#        sudo bash deploy/checkpoint.sh list
#        sudo bash deploy/checkpoint.sh prune [keep_count]
set -euo pipefail

BACKUP_ROOT="${SPARK_BOOKING_BACKUP_ROOT:-/var/backups/spark-booking/checkpoints}"
MAX_CHECKPOINTS="${SPARK_BOOKING_MAX_CHECKPOINTS:-30}"

usage() {
  echo "用法：" >&2
  echo "  sudo bash $0 create <label>" >&2
  echo "  sudo bash $0 list" >&2
  echo "  sudo bash $0 prune [keep_count]" >&2
  exit 1
}

prune_old_checkpoints() {
  local keep="${1:-30}"
  local protect_id="${2:-}"
  if ! [[ "${keep}" =~ ^[0-9]+$ ]] || [ "${keep}" -le 0 ]; then
    return 0
  fi
  [ ! -d "${BACKUP_ROOT}" ] && return 0
  mapfile -t all_dirs < <(find "${BACKUP_ROOT}" -mindepth 1 -maxdepth 1 -type d | sort)
  local total="${#all_dirs[@]}"
  if [ "${total}" -le "${keep}" ]; then
    return 0
  fi
  local drop_count=$((total - keep))
  local removed=0
  for d in "${all_dirs[@]}"; do
    [ "${removed}" -ge "${drop_count}" ] && break
    local base
    base="$(basename "${d}")"
    if [ -n "${protect_id}" ] && [ "${base}" = "${protect_id}" ]; then
      continue
    fi
    rm -rf "${d}"
    echo "[checkpoint] pruned old checkpoint: ${base}" >&2
    removed=$((removed + 1))
  done
}

if [ "$(id -u)" -ne 0 ]; then
  echo "请使用 root / sudo 运行此脚本" >&2
  exit 1
fi

CMD="${1:-}"
case "${CMD}" in
  list)
    if [ ! -d "${BACKUP_ROOT}" ]; then
      echo "暂无检查点（${BACKUP_ROOT} 不存在）"
      exit 0
    fi
    find "${BACKUP_ROOT}" -mindepth 1 -maxdepth 1 -type d | sort | while read -r d; do
      sz="$(du -sh "${d}" 2>/dev/null | awk '{print $1}')"
      ts="$(date -r "${d}" '+%Y-%m-%d %H:%M:%S' 2>/dev/null || echo '-')"
      echo "$(basename "${d}")  size=${sz}  mtime=${ts}"
    done
    ;;
  create)
    RAW_LABEL="${2:-manual}"
    LABEL="$(printf '%s' "${RAW_LABEL}" | tr -c 'A-Za-z0-9._-' '-' | sed 's/^-*//;s/-*$//')"
    [ -z "${LABEL}" ] && LABEL="manual"
    STAMP="$(date '+%Y%m%d-%H%M%S')"
    CP_ID="${STAMP}-${LABEL}"
    CP_DIR="${BACKUP_ROOT}/${CP_ID}"

    # Avoid collision if called twice in the same second
    if [ -e "${CP_DIR}" ]; then
      CP_ID="${STAMP}-${LABEL}-$$"
      CP_DIR="${BACKUP_ROOT}/${CP_ID}"
    fi

    mkdir -p "${BACKUP_ROOT}"
    chmod 0700 "${BACKUP_ROOT}"
    mkdir -p "${CP_DIR}/state-snapshots"
    chmod 0700 "${CP_DIR}"

    echo "[checkpoint] creating ${CP_DIR} ..." >&2

    # 1. Backup /opt/spark-booking code (excluding venv & __pycache__)
    if [ -d /opt/spark-booking ]; then
      OPT_ITEMS=()
      for item in app common enforcer notify static bin deploy; do
        if [ -e "/opt/spark-booking/${item}" ]; then
          OPT_ITEMS+=("${item}")
        fi
      done
      if [ "${#OPT_ITEMS[@]}" -gt 0 ]; then
        tar -czf "${CP_DIR}/opt-spark-booking.tar.gz" \
          --exclude='__pycache__' --exclude='*.pyc' \
          -C /opt/spark-booking "${OPT_ITEMS[@]}"
      fi
      if [ -x /opt/spark-booking/venv/bin/pip ]; then
        /opt/spark-booking/venv/bin/pip freeze > "${CP_DIR}/pip-freeze.txt" 2>/dev/null || true
      fi
    fi

    # 2. Backup /etc/spark-booking
    if [ -d /etc/spark-booking ]; then
      tar -czf "${CP_DIR}/etc-spark-booking.tar.gz" -C / etc/spark-booking
    fi

    # 3. Online SQLite backup (WAL-safe with busy timeout)
    if [ -f /var/lib/spark-booking/booking.db ]; then
      if command -v python3 >/dev/null 2>&1; then
        python3 - "${CP_DIR}/booking.db" <<'PYEOF'
import sqlite3, sys
src = sqlite3.connect("/var/lib/spark-booking/booking.db", timeout=15.0)
dst = sqlite3.connect(sys.argv[1])
try:
    src.execute("PRAGMA busy_timeout=15000;")
    with dst:
        src.backup(dst)
finally:
    dst.close()
    src.close()
PYEOF
        chmod 0600 "${CP_DIR}/booking.db"
      elif command -v sqlite3 >/dev/null 2>&1; then
        sqlite3 /var/lib/spark-booking/booking.db ".timeout 15000" ".backup '${CP_DIR}/booking.db'"
        chmod 0600 "${CP_DIR}/booking.db"
      else
        cp -a /var/lib/spark-booking/booking.db "${CP_DIR}/booking.db"
        chmod 0600 "${CP_DIR}/booking.db"
      fi
    fi

    # 3b. Online SQLite backup of metrics.db (if present)
    if [ -f /var/lib/spark-booking/metrics.db ]; then
      if command -v python3 >/dev/null 2>&1; then
        python3 - "${CP_DIR}/metrics.db" <<'PYEOF'
import sqlite3, sys
src = sqlite3.connect("/var/lib/spark-booking/metrics.db", timeout=15.0)
dst = sqlite3.connect(sys.argv[1])
try:
    src.execute("PRAGMA busy_timeout=15000;")
    with dst:
        src.backup(dst)
finally:
    dst.close()
    src.close()
PYEOF
        chmod 0600 "${CP_DIR}/metrics.db"
      elif command -v sqlite3 >/dev/null 2>&1; then
        sqlite3 /var/lib/spark-booking/metrics.db ".timeout 15000" ".backup '${CP_DIR}/metrics.db'"
        chmod 0600 "${CP_DIR}/metrics.db"
      fi
    fi

    # 3c. Backup uploaded manual document directory
    if [ -d /var/lib/spark-booking/manual ]; then
      tar -czf "${CP_DIR}/manual.tar.gz" -C /var/lib/spark-booking manual
      chmod 0600 "${CP_DIR}/manual.tar.gz"
    fi

    # 4. System configs (never overwrite live /etc/fstab, /home/*/.bashrc, or /run/spark-booking on rollback)
    SYS_CANDIDATES=(
      "etc/slurm"
      "etc/jupyterhub"
      "etc/mysql/mariadb.conf.d/99-slurm.cnf"
      "etc/profile.d/90-spark-conda.sh"
      "etc/profile.d/99-spark-booking-status.sh"
      "etc/tmpfiles.d/spark-booking.conf"
      "etc/udev/rules.d/99-spark-gpu-booking.rules"
      "etc/modprobe.d/zz-spark-gpu-permissions.conf"
      "etc/gdm3/PostLogin/Default"
      "etc/logrotate.d/spark-slurm"
      "etc/systemd/system/spark-booking-enforcer.service"
      "etc/systemd/system/spark-booking-web.service"
      "etc/systemd/system/jupyterhub.service"
      "etc/systemd/system/slurmctld.service.d"
      "etc/systemd/system/spark-booking-enforcer.service.d"
      "etc/systemd/system.control"
      "opt/conda/.condarc"
      "usr/local/bin/spark-booking-cli"
    )

    SYS_EXISTING=()
    for rel in "${SYS_CANDIDATES[@]}"; do
      if [ -e "/${rel}" ] || [ -L "/${rel}" ]; then
        SYS_EXISTING+=("${rel}")
      fi
    done
    if [ "${#SYS_EXISTING[@]}" -gt 0 ]; then
      tar -czf "${CP_DIR}/system-configs.tar.gz" -C / "${SYS_EXISTING[@]}"
    fi

    # 5. Live state snapshots (read-only diagnostics; never blindly extracted onto /)
    SNAP="${CP_DIR}/state-snapshots"
    [ -f /etc/fstab ] && cp -a /etc/fstab "${SNAP}/fstab.txt" || true
    [ -f /run/spark-booking/status.json ] && cp -a /run/spark-booking/status.json "${SNAP}/status.json" || true
    if command -v getfacl >/dev/null 2>&1; then
      getfacl -p /dev/nvidia* > "${SNAP}/nvidia-acl.txt" 2>&1 || true
    fi
    {
      for svc in mariadb munge slurmdbd slurmctld slurmd spark-booking-enforcer spark-booking-web jupyterhub dgx-dashboard; do
        printf "%-28s active=%-10s enabled=%s\n" \
          "${svc}" \
          "$(systemctl is-active "${svc}" 2>/dev/null || echo unknown)" \
          "$(systemctl is-enabled "${svc}" 2>/dev/null || echo unknown)"
      done
    } > "${SNAP}/services.txt"
    if command -v sacctmgr >/dev/null 2>&1; then
      {
        echo "# clusters"
        sacctmgr -n -P show cluster 2>&1 || true
        echo "# accounts"
        sacctmgr -n -P show account 2>&1 || true
        echo "# users"
        sacctmgr -n -P show user 2>&1 || true
      } > "${SNAP}/sacctmgr.txt"
    fi
    if command -v repquota >/dev/null 2>&1; then
      repquota -u -O csv / > "${SNAP}/repquota.txt" 2>&1 || true
    fi
    {
      for u_slice in $(systemctl list-units --type=slice --all --plain --no-legend 'user-*.slice' 2>/dev/null | awk '{print $1}'); do
        echo "=== ${u_slice} ==="
        systemctl show "${u_slice}" -p CPUQuotaPerSecUSec -p CPUWeight -p MemoryHigh -p MemoryMax -p MemorySwapMax -p MemoryCurrent 2>&1 || true
      done
    } > "${SNAP}/slices.txt"

    # 6. Manifest + sha256 checksums
    python3 - "${CP_DIR}" "${CP_ID}" "${RAW_LABEL}" <<'PYEOF'
import hashlib, json, os, socket, sys, time
cp_dir, cp_id, label = sys.argv[1], sys.argv[2], sys.argv[3]
files = {}
for root, _, fnames in os.walk(cp_dir):
    for fn in sorted(fnames):
        if fn == "manifest.json":
            continue
        p = os.path.join(root, fn)
        rel = os.path.relpath(p, cp_dir)
        h = hashlib.sha256()
        with open(p, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        files[rel] = {"size": os.path.getsize(p), "sha256": h.hexdigest()}
manifest = {
    "checkpoint_id": cp_id,
    "label": label,
    "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    "hostname": socket.gethostname(),
    "files": files,
}
with open(os.path.join(cp_dir, "manifest.json"), "w", encoding="utf-8") as f:
    json.dump(manifest, f, ensure_ascii=False, indent=2)
PYEOF
    chmod 0600 "${CP_DIR}/manifest.json"
    chmod -R go-rwx "${CP_DIR}"
    prune_old_checkpoints "${MAX_CHECKPOINTS}" "${CP_ID}"
    echo "${CP_ID}"
    ;;
  prune)
    KEEP="${2:-${MAX_CHECKPOINTS}}"
    if ! [[ "${KEEP}" =~ ^[0-9]+$ ]] || [ "${KEEP}" -le 0 ]; then
      echo "keep_count 必须为正整数: ${KEEP}" >&2
      exit 1
    fi
    prune_old_checkpoints "${KEEP}" ""
    ;;
  *)
    usage
    ;;
esac
