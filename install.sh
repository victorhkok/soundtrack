#!/usr/bin/env bash
# 声轨 Soundtrack — Linux 本地部署：创建虚拟环境并安装依赖
set -euo pipefail
cd "$(dirname "$0")"

PYTHON_BIN="${PYTHON:-python3}"
echo "==> 使用 Python: $($PYTHON_BIN --version 2>&1)"

if [ ! -d venv ]; then
    "$PYTHON_BIN" -m venv venv
fi

echo "==> 升级 pip / setuptools / wheel"
./venv/bin/python -m pip install --upgrade pip setuptools wheel

echo "==> 安装运行依赖"
./venv/bin/python -m pip install -r requirements.txt

echo "==> 以本地源码方式安装 musicdl 2.14.2"
./venv/bin/python -m pip install --no-deps -e ./repo

echo "==> 完成。运行 ./start.sh 启动服务"
