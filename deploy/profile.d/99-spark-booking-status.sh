# spark-booking interactive SSH status reminder
case "$-" in
    *i*) ;;
    *) return 0 2>/dev/null || exit 0 ;;
esac

if [ -r /run/spark-booking/status.json ] && command -v python3 >/dev/null 2>&1; then
    python3 - "$(id -un)" <<'PYEOF'
import json, os, socket, sys, time
from urllib.parse import urlsplit

me = sys.argv[1]
try:
    with open("/run/spark-booking/status.json", "r", encoding="utf-8") as f:
        s = json.load(f)
except Exception:
    sys.exit(0)

web_url = s.get("web_url", "http://127.0.0.1:8080")
act_user = s.get("active_username")
act_end = s.get("active_end_ts")
rem_sec = int(s.get("active_remaining_sec") or 0)
gpu_util = s.get("gpu_util_percent", 0)
idle_min = int((s.get("gpu_idle_seconds") or 0) // 60)
idle_cancel_min = int((s.get("gpu_idle_cancel_seconds") or 21600) // 60)
unbooked_max_h = s.get("unbooked_max_login_hours", 6.0)
disk_limit = s.get("disk_quota_gb", 300)
slurm_on = bool(s.get("slurm_enabled", False))

end_str = time.strftime("%Y-%m-%d %H:%M", time.localtime(act_end)) if act_end else ""
rem_h = round(rem_sec / 3600.0, 1)

hostname = socket.gethostname()
print(f"\033[1;36m================ {hostname} 资源预约状态 ================\033[0m")
if act_user == me:
    print(f"\033[1;32m[已解锁]\033[0m 你的预约生效中（至 {end_str}，剩余 {rem_h}h）：16核 / 100G / 独占 GPU")
    print(f"         GPU 利用率 {gpu_util}%，当前连续空闲 {idle_min} 分钟（满 {idle_cancel_min} 分钟自动取消并硬回收）")
    if slurm_on:
        print("         已开启混合模式：可用 sbatch/srun 提交脱机作业（关闭 SSH 不中断），也可直接交互使用 GPU。")
elif act_user:
    print(f"\033[1;33m[已占用]\033[0m 当前重度预约者：{act_user}（至 {end_str}，剩余 {rem_h}h）")
    print(f"         你当前处于未预约模式（普通用户 1核/1G+512M Swap/无GPU/最多连续登录{unbooked_max_h:g}h）")
    print(f"         请前往预约平台预约其他时段：{web_url}")
else:
    print("\033[1;33m[空闲未约]\033[0m 当前服务器空闲，但你尚未预约，GPU 与高算力暂未解锁")
    print(f"           如需运行重计算请先预约：{web_url}")
print(f"           单用户磁盘配额上限：{disk_limit}G（目录 0700 独立隔离）")
if os.path.isdir("/opt/conda"):
    parsed = urlsplit(web_url)
    jh_scheme = parsed.scheme or "http"
    jh_host = parsed.hostname or "127.0.0.1"
    print("           Conda：个人 default 已自动激活；公共只读环境 conda activate sci-public")
    print(f"           JupyterHub 统一入口：{jh_scheme}://{jh_host}:8000")
print("\033[1;36m=========================================================\033[0m")
PYEOF
fi
