#!/usr/bin/env bash
# 卸载 spark-booking 服务（清理持久化 slice 限流、GPU ACL 与 Slurm lua 钩子；默认保留数据库与用户主目录）
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo "请使用 root / sudo 运行此脚本：sudo bash deploy/uninstall.sh" >&2
  exit 1
fi

echo "正在停止并禁用 spark-booking 服务..."
systemctl disable --now jupyterhub.service spark-booking-web.service spark-booking-enforcer.service 2>/dev/null || true
rm -f /etc/systemd/system/jupyterhub.service
rm -f /etc/systemd/system/spark-booking-web.service
rm -f /etc/systemd/system/spark-booking-enforcer.service
rm -f /etc/systemd/system/spark-booking-enforcer.service.d/10-after-slurm.conf
rm -f /etc/systemd/system/slurmctld.service.d/10-after-slurmdbd.conf
rm -f /etc/profile.d/90-spark-conda.sh
rm -f /etc/profile.d/99-spark-booking-status.sh
rm -f /etc/logrotate.d/spark-slurm
rm -f /etc/udev/rules.d/99-spark-gpu-booking.rules
rm -f /etc/modprobe.d/zz-spark-gpu-permissions.conf
if [ -f /etc/gdm3/PostLogin/Default ] && grep -q "# spark-booking:" /etc/gdm3/PostLogin/Default 2>/dev/null; then
  rm -f /etc/gdm3/PostLogin/Default
fi
rm -f /etc/tmpfiles.d/spark-booking.conf
rm -f /usr/local/bin/spark-booking-cli
rm -f /run/spark-booking/slurm_active.env /run/spark-booking/status.json /run/spark-booking/metrics.json /run/spark-booking/metrics.touch /run/spark-booking/enforcer.pid

echo "正在清理持久化 user-*.slice 资源限制..."
SLICE_UNITS=""
if [ -d /etc/systemd/system.control ]; then
  for d in /etc/systemd/system.control/user-*.slice.d; do
    [ -d "${d}" ] || continue
    unit="$(basename "${d}" .d)"
    SLICE_UNITS="${SLICE_UNITS} ${unit}"
    rm -rf "${d}"
  done
fi
for unit in $(systemctl list-units --type=slice --all --plain --no-legend 'user-*.slice' 2>/dev/null | awk '{print $1}'); do
  SLICE_UNITS="${SLICE_UNITS} ${unit}"
done
systemctl daemon-reload
for unit in $(printf '%s\n' ${SLICE_UNITS} | sort -u); do
  [ -n "${unit}" ] || continue
  systemctl revert "${unit}" 2>/dev/null || true
  systemctl set-property --runtime "${unit}" CPUQuota=infinity MemoryHigh=infinity MemoryMax=infinity MemorySwapMax=infinity 2>/dev/null || true
done

echo "正在恢复 /dev/nvidia* 默认权限..."
for dev in /dev/nvidia[0-9]* /dev/nvidiactl /dev/nvidia-uvm /dev/nvidia-uvm-tools /dev/nvidia-modeset /dev/nvidia-caps/nvidia-cap*; do
  [ -e "${dev}" ] || continue
  command -v setfacl >/dev/null 2>&1 && setfacl -b "${dev}" 2>/dev/null || true
  chmod 0666 "${dev}" 2>/dev/null || true
done

if [ -f /etc/slurm/slurm.conf ] && grep -Eq '^[[:space:]]*JobSubmitPlugins=lua' /etc/slurm/slurm.conf; then
  echo "正在解除 /etc/slurm/slurm.conf 中的 JobSubmitPlugins=lua 拦截..."
  sed -i 's/^[[:space:]]*JobSubmitPlugins=lua/# JobSubmitPlugins=lua  # disabled by spark-booking uninstall/' /etc/slurm/slurm.conf
  if systemctl is-active --quiet slurmctld && command -v scontrol >/dev/null 2>&1; then
    scontrol reconfigure || true
  fi
fi

udevadm control --reload-rules || true

echo "已卸载 spark-booking 系统集成文件并恢复用户配额、GPU 与 Slurm 提交权限。"
echo "注意：未删除 /opt/spark-booking、/etc/spark-booking、/var/lib/spark-booking、Slurm/MariaDB 及其数据；如需彻底清理请人工核实后操作。"
