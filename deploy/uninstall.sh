#!/usr/bin/env bash
# 卸载 spark-booking 服务（默认保留 MariaDB 数据、/var/lib/spark-booking、/etc/fstab 与用户主目录）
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

udevadm control --reload-rules || true
systemctl daemon-reload

echo "已卸载 spark-booking 系统集成文件。"
echo "注意：未删除 /opt/spark-booking、/etc/spark-booking、/var/lib/spark-booking、Slurm/MariaDB 及其数据；如需彻底清理请人工核实后操作。"
