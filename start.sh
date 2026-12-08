#!/usr/bin/env bash
# 声轨 Soundtrack — 启动脚本
set -euo pipefail
cd "$(dirname "$0")"

PY="${PYTHON:-./venv/bin/python}"
if [ ! -x "$PY" ]; then
    echo "[ERROR] 找不到 $PY —— 请先执行 ./install.sh" >&2
    exit 1
fi

export HOST="${HOST:-0.0.0.0}"
export PORT="${PORT:-5000}"

echo ""
echo "  声轨 Soundtrack"
echo "  本机访问:   http://127.0.0.1:${PORT}/"
echo "  局域网访问: http://<服务器IP>:${PORT}/"
echo "  停止:       Ctrl+C"
echo ""

exec "$PY" app.py
