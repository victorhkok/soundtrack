# 声轨 Soundtrack

基于 musicdl 的网页音乐播放器：搜索、歌单导入与匹配、播放、下载、歌词。

## 运行

```bash
docker compose up -d --build
```

默认端口 `5001`，打开 `http://localhost:5001`。

## 鉴权

账号密码通过环境变量 `AUTH_USERS` 配置，格式为 `用户名:密码,用户名:密码`，
例如：

```bash
AUTH_USERS=test01:123456,test02:123456
```

登录成功后服务端签发 `st_auth` Cookie，会话可用于 SSE 流、音频流和封面
（iOS Safari 的 EventSource 不会附带 Basic Auth，所以必须走 Cookie）。

## 说明

- 默认搜索音源为 JBSou（聚合源）：服务器出口在海外，大陆直连音源
  （咪咕 / 网易云 / QQ / 酷狗 / 酷我）大多因地区版权锁拿不到音频，
  聚合源是目前能出声的路。
- 网易云短链与歌单解析走 curl_cffi（Chrome TLS 指纹），裸 requests
  会被握手层掐断。
- 界面为响应式：桌面三栏播放器，手机端单列、列表卡片化、播放器两行，
  输入框 16px（防止 iOS Safari 聚焦时自动放大页面）。
- 歌单匹配较慢（聚合源单首约 40–50 秒），大歌单建议分批导入前 50 首。

## 目录

- `app.py`：Flask 应用（鉴权、搜索、导入、匹配、播放流、封面、下载）
- `static/`：前端（`index.html` / `app.js` / `style.css`）
- `repo/`：musicdl 库源码（vendored；其中 `modules/wvds/*.wvd` 是
  SoundCloud 解密用的二进制设备文件，未进 Git 仓库，从本机部署包恢复）
- `Dockerfile` / `docker-compose.yml` / `requirements.txt`
