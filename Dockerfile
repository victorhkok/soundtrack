FROM python:3.13-slim-bookworm

# 容器里必须监听 0.0.0.0；端口和下载目录可通过环境变量覆盖
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Asia/Shanghai \
    HOST=0.0.0.0 \
    PORT=5000 \
    DOWNLOAD_DIR=/app/downloads

WORKDIR /app

# 编译工具：av / lxml / cryptography / curl_cffi 在无预编译 wheel 的平台可现场编译
RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential libffi-dev libssl-dev ca-certificates tzdata \
    && rm -rf /var/lib/apt/lists/*

# 可通过 --build-arg PIP_INDEX_URL=... 换国内镜像
ARG PIP_INDEX_URL=https://pypi.org/simple
ENV PIP_INDEX_URL=${PIP_INDEX_URL}

COPY requirements.txt ./
RUN python -m pip install --upgrade pip setuptools wheel \
    && python -m pip install -r requirements.txt

# 本地源码安装 musicdl 2.14.2（与 Windows 版完全相同）
COPY repo/ ./repo/
RUN python -m pip install --no-deps -e ./repo

COPY app.py ./
COPY library.py ./
COPY static/ ./static/
RUN mkdir -p /app/downloads /app/data /app/cache

EXPOSE 5000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('PORT','5000')+'/', timeout=3)" || exit 1

CMD ["python", "app.py"]
