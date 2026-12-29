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

now = int(time.time())
updated_at = int(s.get("updated_at") or 0)
is_stale = updated_at > 0 and (now - updated_at) > 180
web_url = s.get("web_url", "http://127.0.0.1:8080")
act_user = s.get("active_username")
act_disp = s.get("active_display_name") or act_user
act_end = s.get("active_end_ts")
act_chain_end = s.get("active_chain_end_ts") or act_end
act_bridged = bool(s.get("active_is_bridged"))
rem_sec = max(0, int(act_chain_end) - now) if act_chain_end else 0
if act_chain_end and rem_sec <= 0:
    act_user = None
    act_disp = None
gpu_util = s.get("gpu_util_percent", 0)
idle_min = int((s.get("gpu_idle_seconds") or 0) // 60)
idle_cancel_min = int((s.get("gpu_idle_cancel_seconds") or 21600) // 60)
unbooked_max_h = s.get("unbooked_max_login_hours", 6.0)
disk_limit = s.get("disk_quota_gb", 300)
booked_desc = s.get("booked_resource_desc") or "16 核 CPU / 100 GB 内存"
unbooked_desc = s.get("unbooked_resource_desc") or "1 核 CPU / 1 GB 内存"
slurm_on = bool(s.get("slurm_enabled", False))

end_str = time.strftime("%Y-%m-%d %H:%M", time.localtime(act_end)) if act_end else ""
chain_end_str = time.strftime("%Y-%m-%d %H:%M", time.localtime(act_chain_end)) if act_chain_end else end_str
rem_h = round(rem_sec / 3600.0, 1)
idle_cancel_h = round(idle_cancel_min / 60.0, 1)

hostname = socket.gethostname()
print(f"\033[1;36m================ {hostname} 资源预约状态 ================\033[0m")
if is_stale:
    print(f"\033[1;33m[提示]\033[0m 状态快照已超过 {now - updated_at} 秒未更新，可能存在滞后。")
if act_user == me:
    if act_bridged:
        print(f"\033[1;32m[已生效]\033[0m 连续预约间隔续接中（至 {chain_end_str}，剩余 {rem_h} 小时）：{booked_desc} / 独占 GPU")
    elif act_chain_end and act_end and int(act_chain_end) > int(act_end):
        print(f"\033[1;32m[已生效]\033[0m 你的预约生效中（本段至 {end_str}，连续续接至 {chain_end_str}，剩余 {rem_h} 小时）：{booked_desc} / 独占 GPU")
    else:
        print(f"\033[1;32m[已生效]\033[0m 你的预约生效中（至 {end_str}，剩余 {rem_h} 小时）：{booked_desc} / 独占 GPU")
    print(f"         GPU 利用率 {gpu_util}%，已连续空闲 {idle_min} 分钟（满 {idle_cancel_h:g} 小时自动释放并收回 GPU 权限）")
    if slurm_on:
        print("         已开启 Slurm 调度：可用 sbatch/srun 提交后台任务（断开连接不中断），也可直接交互使用 GPU。")
elif act_user:
    print(f"\033[1;33m[已有预约]\033[0m 当前预约人员：{act_disp}（至 {chain_end_str}，剩余 {rem_h} 小时）")
    print(f"           你当前未预约（普通用户限 {unbooked_desc} / 无 GPU，连续在线不超过 {unbooked_max_h:g} 小时）")
    print(f"           如需使用 GPU，请前往预约平台预约其他时段：{web_url}")
else:
    print("\033[1;33m[当前空闲]\033[0m 服务器当前无预约人员，但你尚未预约，GPU 暂未解锁")
    print(f"           如需使用 GPU，请先前往预约平台预约：{web_url}")
print(f"           个人磁盘存储上限：{disk_limit} GB（个人目录独立隔离，他人无法查看）")
if os.path.isdir("/opt/conda"):
    parsed = urlsplit(web_url)
    jh_scheme = parsed.scheme or "http"
    jh_host = parsed.hostname or "127.0.0.1"
    print("           Conda：个人 default 已自动激活；公共只读环境 conda activate sci-public")
    print(f"           JupyterHub 统一入口：{jh_scheme}://{jh_host}:8000")
print("\033[1;36m=========================================================\033[0m")
PYEOF
fi
