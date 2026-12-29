#!/usr/bin/env bash
# Spark GPU 预约系统 & JupyterHub 通用 SSH 隧道启动脚本（macOS / Linux）
# 双击运行（macOS 首次需 chmod +x spark-booking-mac.command）或执行: bash spark-booking-mac.command
set -u

SSH_HOST="your-server-ip"
SSH_PORT="22"
WEB_PORT="8080"
JH_PORT="8000"
USER_CACHE="${HOME}/.spark-booking-user"

echo "========================================================"
echo "  Spark GPU 预约系统 & JupyterHub 一键安全连接工具"
echo "  目标服务器: ${SSH_HOST}:${SSH_PORT}"
echo "========================================================"
echo ""

if ! command -v ssh >/dev/null 2>&1; then
  echo "[错误] 未找到 ssh 命令，请先安装 OpenSSH 客户端。" >&2
  exit 1
fi

open_browser() {
  local url="$1"
  if command -v open >/dev/null 2>&1; then
    open "${url}" >/dev/null 2>&1 || true
  elif command -v xdg-open >/dev/null 2>&1; then
    xdg-open "${url}" >/dev/null 2>&1 || true
  fi
}

check_health() {
  local port="$1"
  if command -v curl >/dev/null 2>&1; then
    curl --noproxy '*' -fsS --max-time 1 "http://127.0.0.1:${port}/api/health" 2>/dev/null | grep -q '"ok"[[:space:]]*:[[:space:]]*true'
    return $?
  fi
  if command -v python3 >/dev/null 2>&1; then
    python3 -c "import json,sys,urllib.request; op=urllib.request.build_opener(urllib.request.ProxyHandler({})); r=op.open('http://127.0.0.1:${port}/api/health', timeout=1); d=json.loads(r.read().decode()); sys.exit(0 if d.get('ok') else 1)" >/dev/null 2>&1
    return $?
  fi
  return 1
}

port_in_use() {
  local port="$1"
  if command -v nc >/dev/null 2>&1; then
    nc -z 127.0.0.1 "${port}" >/dev/null 2>&1
    return $?
  fi
  if command -v python3 >/dev/null 2>&1; then
    python3 -c "import socket,sys; s=socket.socket(); s.settimeout(0.3); sys.exit(0 if s.connect_ex(('127.0.0.1', int('${port}')))==0 else 1)" >/dev/null 2>&1
    return $?
  fi
  return 1
}

# 如果已有活跃隧道直接打开浏览器
for try_port in 8080 18080; do
  if check_health "${try_port}"; then
    echo "[提示] 检测到预约系统隧道已开启，正在打开浏览器..."
    open_browser "http://127.0.0.1:${try_port}"
    echo "预约系统: http://127.0.0.1:${try_port}"
    if [ "${try_port}" = "8080" ]; then
      echo "JupyterHub: http://127.0.0.1:8000"
    else
      echo "JupyterHub: http://127.0.0.1:18000"
    fi
    exit 0
  fi
done

# 若默认本地端口被其他程序占用，自动回退到 18080 / 18000
if port_in_use "${WEB_PORT}" || port_in_use "${JH_PORT}"; then
  echo "[提示] 本机 ${WEB_PORT} 或 ${JH_PORT} 端口已被占用，自动改用 18080 / 18000。"
  WEB_PORT="18080"
  JH_PORT="18000"
  if port_in_use "${WEB_PORT}" || port_in_use "${JH_PORT}"; then
    echo "[错误] 备用端口 18080 / 18000 也被占用，请关闭冲突程序后重试。" >&2
    exit 1
  fi
fi

# 读取上次记住的用户名（绝不保存密码）
DEFAULT_USER=""
if [ -f "${USER_CACHE}" ]; then
  DEFAULT_USER="$(tr -d '\r\n' < "${USER_CACHE}")"
fi

while true; do
  if [ -n "${DEFAULT_USER}" ]; then
    if ! read -r -p "请输入你的服务器 Linux 用户名 [直接回车使用 ${DEFAULT_USER}]: " INPUT_USER; then
      echo ""
      echo "[提示] 输入已结束，退出。" >&2
      exit 1
    fi
    SPARK_USER="${INPUT_USER:-${DEFAULT_USER}}"
  else
    if ! read -r -p "请输入你的服务器 Linux 用户名: " SPARK_USER; then
      echo ""
      echo "[提示] 输入已结束，退出。" >&2
      exit 1
    fi
  fi
  if [[ "${SPARK_USER}" =~ ^[a-z][a-z0-9_-]{1,30}$ ]]; then
    break
  fi
  echo "[提示] 用户名格式无效（需以小写字母开头，仅含小写字母/数字/_/-，长度 2-31）。"
done

printf '%s' "${SPARK_USER}" > "${USER_CACHE}"
chmod 0600 "${USER_CACHE}" 2>/dev/null || true

WEB_URL="http://127.0.0.1:${WEB_PORT}"
JH_URL="http://127.0.0.1:${JH_PORT}"

echo ""
echo "连接成功后将自动打开浏览器："
echo "  预约系统   : ${WEB_URL}"
echo "  JupyterHub : ${JH_URL}"
echo ""
echo "提示："
echo "  1. 接下来请输入 ${SPARK_USER} 的服务器密码（输入时不显示字符，输完回车即可）。"
echo "  2. 浏览器访问期间请保持本窗口开启；关闭本窗口即断开连接。"
echo "  3. 若开启了代理软件，请确保将 127.0.0.1 / localhost 加入绕过列表。"
echo ""

WAITER_PID=""
cleanup() {
  if [ -n "${WAITER_PID}" ]; then
    kill "${WAITER_PID}" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

(
  for _ in $(seq 1 90); do
    if check_health "${WEB_PORT}"; then
      open_browser "${WEB_URL}"
      exit 0
    fi
    sleep 1
  done
) &
WAITER_PID=$!

ssh -p "${SSH_PORT}" -N \
  -o ExitOnForwardFailure=yes \
  -o ServerAliveInterval=30 \
  -o ServerAliveCountMax=3 \
  -o StrictHostKeyChecking=accept-new \
  -L "127.0.0.1:${WEB_PORT}:127.0.0.1:8080" \
  -L "127.0.0.1:${JH_PORT}:127.0.0.1:8000" \
  "${SPARK_USER}@${SSH_HOST}"
RC=$?
echo ""
echo "连接已结束（退出码: ${RC}）。"
exit "${RC}"
