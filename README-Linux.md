# 声轨 Soundtrack — Linux / Docker 部署说明

基于 `CharlesPikachu/musicdl` 的 Web 播放器，与 Windows 版功能完全一致：**52 个可用音源（分 5 组）+ 5 个需额外配置音源、流式搜索、歌词/封面/音频流、下载、网易云歌单导入（含 `163cn.tv` 分享短链与「我喜欢的音乐」收藏）**。

Linux 版相对 Windows 版只做了两处必要改造：

| 改造 | 说明 |
|---|---|
| 监听地址 | 新增 `HOST` 环境变量，默认 `0.0.0.0`（Windows 版固定 `127.0.0.1`）。Docker 必须监听 `0.0.0.0` 才能从宿主机访问 |
| 下载目录 | 新增 `DOWNLOAD_DIR` 环境变量，默认脚本同级的 `downloads/`。Docker 里指向挂载卷，删容器不丢歌 |

其余业务代码、前端、musicdl 源码与 Windows 版逐字一致。

---

## 目录结构

```
musicdl_linux/
├── app.py                    # Flask 服务（全部 API）
├── static/                   # 前端 index.html / app.js / style.css
├── repo/                     # musicdl 2.14.2 源码（本地源码安装）
├── requirements.txt          # 锁定版本的全部依赖
├── install.sh                # 本地部署：建 venv + 装依赖
├── start.sh                  # 本地部署：启动服务
├── soundtrack.service        # systemd 开机自启模板
├── Dockerfile
├── docker-compose.yml
├── .dockerignore
├── tools/pip_install.py      # 遇到 pip 403 时的短 UA 兜底脚本
└── downloads/                # 下载目录（可挂到宿主机卷）
```

---

## 方式一：Linux 本地部署

### 1. 环境要求

- Linux x86_64（CentOS 7+ / Ubuntu 20.04+ / Debian 11+）
- **Python 3.12 或 3.13**（推荐 3.13，与 Windows 版 venv 一致）；依赖 `puremagic==2.3.0` 要求 ≥3.12
- 约 1 GB 可用磁盘（venv + 依赖）
- 服务器能访问各音乐平台（部分平台会按出口 IP 拦截，见排障）

### 2. 上传与安装

```bash
# 把整个 musicdl_linux 目录传到服务器，例如 /opt/musicdl
sudo mkdir -p /opt/musicdl
sudo cp -r ./musicdl_linux/. /opt/musicdl/
cd /opt/musicdl

# 给脚本执行权限（从 Windows 复制过来通常会丢 x 位）
chmod +x install.sh start.sh

# 安装依赖
./install.sh
```

`install.sh` 做的事：创建 `venv/` → 升级 pip/setuptools/wheel → `pip install -r requirements.txt` → `pip install --no-deps -e ./repo`。

### 3. 启动

```bash
./start.sh
```

输出：

```
  声轨 Soundtrack
  本机访问:   http://127.0.0.1:5000/
  局域网访问: http://<服务器IP>:5000/
```

浏览器打开 `http://<服务器IP>:5000/`。

### 4. 改端口 / 只监听本机

```bash
PORT=8080 ./start.sh
HOST=127.0.0.1 PORT=5000 ./start.sh     # 配合 Nginx 反代时用
DOWNLOAD_DIR=/data/music ./start.sh     # 自定义下载目录
```

### 5. 开机自启（systemd）

```bash
sudo cp /opt/musicdl/soundtrack.service /etc/systemd/system/
sudo vim /etc/systemd/system/soundtrack.service
# 按实际修改 User、WorkingDirectory、ExecStart、DOWNLOAD_DIR
sudo systemctl daemon-reload
sudo systemctl enable --now soundtrack
sudo systemctl status soundtrack
journalctl -u soundtrack -f
```

### 6. 可选：Nginx 反向代理

把服务改成 `HOST=127.0.0.1` 后，用 Nginx 对外提供 80/443：

```nginx
server {
    listen 80;
    server_name music.example.com;
    client_max_body_size 20m;

    location / {
        proxy_pass http://127.0.0.1:5000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        # SSE 必须关闭缓冲，否则歌单导入/搜索不会实时刷新
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 3600s;
    }
}
```

> `proxy_buffering off` 是关键：搜索结果和歌单匹配都走 Server-Sent Events，缓冲会让页面一直转圈。

---

## 方式二：Docker 镜像部署

### 1. 一键启动（推荐）

在 `musicdl_linux/` 目录下执行：

```bash
docker compose up -d --build
```

首次会构建镜像（约几分钟，取决于网速），之后启动只需 `docker compose up -d`。

打开 `http://<服务器IP>:5000/`。

常用命令：

```bash
docker compose logs -f          # 看日志
docker compose restart          # 重启
docker compose down             # 停止并删除容器（downloads/ 里文件保留）
docker compose up -d --build    # 改了代码后重新构建
```

### 2. 纯 docker 命令（没有 compose 插件时）

```bash
cd /path/to/musicdl_linux

docker build -t soundtrack-music-player:latest .

docker run -d \
  --name soundtrack \
  --restart unless-stopped \
  -p 5000:5000 \
  -v "$(pwd)/downloads:/app/downloads" \
  -e TZ=Asia/Shanghai \
  soundtrack-music-player:latest
```

```bash
docker logs -f soundtrack
docker restart soundtrack
docker stop soundtrack && docker rm soundtrack
```

### 3. 国内网络构建

Dockerfile 支持通过 build-arg 换 pip 镜像源：

```bash
docker compose build --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
# 或
docker build --build-arg PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/ -t soundtrack-music-player:latest .
```

如果网关按 User-Agent 拦截 pip（表现为装依赖时 403），把 `tools/pip_install.py` 这个短 UA 包装器复制到镜像里代替 `pip install`，本地部署则直接：

```bash
python tools/pip_install.py install -r requirements.txt
python tools/pip_install.py install --no-deps -e ./repo
```

### 4. 持久化与端口

- `./downloads` 挂载到容器 `/app/downloads`，下载的文件在宿主机可见，删除容器不会丢
- 改端口：编辑 `docker-compose.yml` 的 `ports` 与 `environment.PORT`，或启动时加 `-p 8080:5000`（此时容器内 `PORT` 仍是 5000）
- 健康检查已内置：每 30 秒请求一次首页，失败 3 次标记 unhealthy

---

## 功能验证

服务起来后逐项确认（把 `<IP>` 换成服务器地址）：

```bash
curl -s http://<IP>:5000/ -o /dev/null -w "首页 %{http_code}\n"
curl -s http://<IP>:5000/api/sources | python3 -c \
  "import sys,json; d=json.load(sys.stdin); print('音源',len(d['sources']),'组',len(d['groups']),'不可用',len(d['unavailable']))"
```

期望：`首页 200`、`音源 52 组 5 不可用 5`。

歌单导入验证（直接在浏览器「导入歌单」里粘贴，或用 curl）：

```bash
curl -s -X POST http://<IP>:5000/api/playlist/import \
  -H 'Content-Type: application/json' \
  -d '{"text":"https://163cn.tv/bmMW5N2c"}' | python3 -m json.tool
```

期望返回 `job_id`、`name: 日推`、`total: 70`。SSE 匹配接口：

```bash
curl -N http://<IP>:5000/api/playlist/<job_id>/stream
```

实际回归结果：「日推」70 首，4 音源并发匹配 69 首可播放，耗时约 140 秒。

---

## 排障

| 现象 | 原因与处理 |
|---|---|
| 搜索一直 0 条 | 服务器出口 IP 被该音源拦截，换音源或给服务器配代理；代码本身已兼容 musicdl 2.14.2 |
| 歌单导入报「短链打不开」 | 服务器无法访问 `163cn.tv`，改用完整 `https://music.163.com/playlist?id=xxx` 或直接粘贴曲目文本 |
| 私密歌单读不到 | 公开接口只能读公开歌单；在网易云 App 里把歌单设为公开，或导出文本粘贴 |
| 页面一直转圈不刷新 | Nginx 没关 `proxy_buffering`，见上面的反代配置 |
| pip 安装 403 | 网关按长 UA 拦截，用 `tools/pip_install.py` 或换 pip 镜像源 |
| 下载文件中文名乱码 | 服务器缺中文字体/locale，`export LANG=zh_CN.UTF-8` 或 `LC_ALL=C.UTF-8` |
| 下载失败 / 权限拒绝 | 确认运行用户对 `DOWNLOAD_DIR` 有写权限；Docker 挂载目录需 `chmod 777 downloads`（或改成该用户属主） |
| 容器启动后连不上 | 确认 `HOST=0.0.0.0`、端口映射正确、健康检查状态 `docker inspect --format '{{.State.Health.Status}}' soundtrack` |

---

## 重要提示

- **服务默认没有登录鉴权**。部署到公网务必用 Nginx 加 Basic Auth / IP 白名单，或只监听内网，不要裸奔在公网上。
- 本项目只做公开音源的搜索与播放/下载，**请遵守当地法律法规，仅用于个人合法使用**。
- 歌单接口使用网易云公开 API，接口变更或风控可能导致失效；届时可在浏览器粘贴曲目文本作为兜底。
- 单次导入上限 300 首，超过会提示；更大歌单请分批导入。

---

## 本地校验状态

交付前已在本机完成静态校验：

- `app.py` Python 语法编译通过
- `docker-compose.yml` YAML 解析通过、`install.sh` / `start.sh` `bash -n` 通过
- 用与 Windows 版相同的虚拟环境试运行 Linux 版 `app.py`：首页 200、`/api/sources` 返回 52 音源 / 5 组 / 5 不可用、歌单导入「日推」70 首正常
- **本机未安装 Docker，镜像未实际构建**；Dockerfile 与 compose 配置按标准写法给出，首次构建时若遇依赖编译问题请按上表排障
