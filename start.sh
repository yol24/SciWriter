#!/usr/bin/env bash
# =====================================================================
#  MyAgent 一键启动脚本（Git Bash / Linux / macOS）
#  作用：在后台拉起
#    1) uvicorn 智能体服务（监听本地 127.0.0.1:8000）
#    2) cloudflared 内网穿透隧道（把公网域名映射到本地 8000）
#  运行： bash start.sh
#  停止： Ctrl+C（脚本会自动把后台进程一起收掉）
# =====================================================================

set -e

# --- 基本配置（按需修改）---
PORT=8000

# --- 上游 LLM 配置 ---
#     paratera 平台，模型 GLM-5.2，OpenAI 兼容接口
#     key / base_url / model 从用户环境变量读取（Windows 用 [Environment]::SetEnvironmentVariable 设定，不在脚本里留明文）。
#     若环境变量没设，回退到下面的默认值（key 需自行设置）。
export PRL_BASE_URL="${PRL_BASE_URL:-https://llmapi.paratera.com/v1}"
export PRL_MODEL="${PRL_MODEL:-GLM-5.2}"
export PRL_API_KEY="${PRL_API_KEY:-}"
echo "[LLM] base_url=$PRL_BASE_URL  model=$PRL_MODEL  key_set=${PRL_API_KEY:0:3}***"

# skill 来源（外部共享 skill 库；不设则只用 MyAgent 自带 skills/）
[ -n "$SKILLSHUB_DIR" ] && echo "[skills] hub=$SKILLSHUB_DIR"

# Windows Git Bash 下 cloudflared 的常见安装位置；Linux/macOS 用 PATH 里的
CLOUDFLARED_BIN="${CLOUDFLARED_BIN:-}"
if [ -z "$CLOUDFLARED_BIN" ]; then
    if [ -x "/c/Program Files (x86)/cloudflared/cloudflared.exe" ]; then
        CLOUDFLARED_BIN="/c/Program Files (x86)/cloudflared/cloudflared.exe"
    else
        CLOUDFLARED_BIN="cloudflared"   # 退回 PATH 查找
    fi
fi

# 切到脚本所在目录
cd "$(dirname "$0")"

# 捕获 Ctrl+C：杀掉后台拉起的进程，避免残留
UVICORN_PID=""
cleanup() {
    echo
    echo "[stop] 正在关闭 uvicorn 和 cloudflared ..."
    [ -n "$UVICORN_PID" ] && kill "$UVICORN_PID" 2>/dev/null || true
    [ -n "$TUNNEL_PID" ] && kill "$TUNNEL_PID" 2>/dev/null || true
    pkill -f "cloudflared.*tunnel --url" 2>/dev/null || true
    exit 0
}
trap cleanup INT TERM

echo "[1/3] 检查依赖 fastapi / uvicorn ..."
python -c "import fastapi, uvicorn" 2>/dev/null || {
    echo "      缺少依赖，正在安装：pip install -r requirements.txt"
    pip install -r requirements.txt
}

echo "[2/3] 检查 cloudflared ..."
if ! command -v "$CLOUDFLARED_BIN" >/dev/null 2>&1 && [ ! -x "$CLOUDFLARED_BIN" ]; then
    echo "[错误] 未找到 cloudflared。"
    echo "       Windows: winget install --id Cloudflare.cloudflared"
    echo "       macOS : brew install cloudflared"
    exit 1
fi

echo "[3/3] 启动本地智能体服务（端口 $PORT）并建立隧道 ..."
echo "      隧道会打印一行 https://xxxx.trycloudflare.com，即公网地址。"
echo "      停止： Ctrl+C"
echo "------------------------------------------------------------"

# 后台启动 uvicorn（输出接到本终端）
python -m uvicorn src.app:app --host 127.0.0.1 --port "$PORT" &
UVICORN_PID=$!

# 等本地服务起来再建隧道
sleep 2

# 前台启动 cloudflared，输出一边显示到终端、一边存日志
# 5 秒后从日志里抓出公网域名写进 public_url.txt
LOG="$(pwd)/.cloudflared.log"
: > "$LOG"                                        # 清空旧日志
( "$CLOUDFLARED_BIN" tunnel --url "http://127.0.0.1:$PORT" 2>&1 \
    | tee "$LOG" ) &                              # tee：既显示又存盘
TUNNEL_PID=$!

# 等隧道打印出 trycloudflare 公网地址（最多等 20 秒）
URL=""
for i in $(seq 1 20); do
    URL=$(grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' "$LOG" | head -n 1)
    [ -n "$URL" ] && break
    sleep 1
done

if [ -n "$URL" ]; then
    # 写到 public_url.txt，并附上广场向导要填的 baseUrl
    {
        echo "# MyAgent 公网地址（每次启动脚本会刷新，以本文件最新内容为准）"
        echo "# 生成时间：$(date '+%Y-%m-%d %H:%M:%S')"
        echo "public_url=$URL"
        echo "base_url=${URL}/v1"
    } > public_url.txt
    echo "------------------------------------------------------------"
    echo "✅ 公网地址已写入 public_url.txt"
    echo "   baseUrl = ${URL}/v1"
    echo "   credential = 你在 .env 中配置的 AGENT_API_KEY"
    echo "------------------------------------------------------------"
else
    echo "[警告] 20 秒内未抓到公网地址，请看终端上方 cloudflared 的输出。"
fi

wait "$TUNNEL_PID"
