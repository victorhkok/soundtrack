# 声轨 Soundtrack

基于 musicdl 的网页音乐播放器：搜索、歌单导入与匹配、播放、下载、歌词。

> **出处与许可**：本项目基于 [CharlesPikachu/musicdl](https://github.com/CharlesPikachu/musicdl)（PolyForm Noncommercial License 1.0.0，仅限非商业 / 学习研究用途）二开；`repo/` 为原 musicdl 库源码；网页播放器本身（`app.py` / `static/`）源自 musicdl 仓库自带的示例 [`examples/claudeai-modern-web-music-player`](https://github.com/CharlesPikachu/musicdl/tree/master/examples/claudeai-modern-web-music-player)（标题就叫 Soundtrack · 声轨），并非本项目原创；本项目新增的改动是登录页、本地库、试听过滤、并行解析等（v3–v4.3）以及 Dockerfile / docker-compose 等部署文件。示例与库同属 musicdl 仓库，适用同一份 PolyForm Noncommercial 1.0.0 许可，原作者版权归 CharlesPikachu 所有。完整许可见根目录 [LICENSE](LICENSE)。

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

## 网易云 VIP 接入（v4.4）

只用你自己的网易云 VIP，不用开绿钻，也不改 QQ 那边的点歌卡片。

1. 浏览器登录 https://music.163.com，F12 → Application → Cookies → music.163.com，复制 `MUSIC_U` 的值。
2. 服务器上复制 `.env.example` 为 `.env`，填 `NETEASE_MUSIC_U=你复制的值`（只贴值，不要贴整个 Cookie 头）。`.env` 已在 `.gitignore` 里，不进仓库。
3. 重启：`docker compose up -d --build`（改 Cookie 必须重启，网易云客户端是进程内缓存的）。
4. 校验：登录后打开 `GET /api/netease/status`，应为 `configured=true、valid=true、vip=true`，还会返回你的昵称和 `vip_type`。接口永远不返回 Cookie 本身，只返回一个指纹前 8 位。

原理：填了之后，`NeteaseMusicClient` 在初始化时拿到你的 `MUSIC_U`，musicdl 会走网易云官方 EAPI 拿音频链接，按高音质到低音质试，VIP 歌和无损才能出声。不填时行为不变，还是默认共享 Cookie + 第三方解析。歌单导入时，私密歌单 /「我喜欢的音乐」也会带上你的 Cookie 去读。

回落规则（其他接口都保留）：网易云官方接口搜不到 / 拿不到链接时，不会直接失败——先回落到第三方解析站（网易云那路），再回落到 JBSou / 咪咕 / 波点 / TuneHub 这些源，歌单匹配时网易云是加进去的，不是替换原来的四个源。搜索本身就是多源并行跑的，一个源挂了不影响其他源出结果。

### v4.5：VIP 优先走官方接口（修复“填了 VIP 还是试听”）

v4.4 有个顺序问题：每首歌先跑第三方解析站（海外出口约 22 秒/首），再跑官方 EAPI（约 2 秒），而匹配时每个源每首歌只有 6 秒预算——网易云根本来不及出结果，歌单只能退到 JBSou / 波点这些只给 30 秒试听的源。v4.5 改成：填了 VIP Cookie 时先走官方 EAPI，出完整版链接就直接用，官方拿不到才回落第三方解析站；没填 Cookie 时顺序不变。另外搜索接口偶尔返回无 `result` 的错误包时不再整个报错，当作空结果处理，其他源照常出结果。

### v4.6：歌单分页

歌单最多 300 首，以前一次全渲染，又长又卡。v4.6 起歌单每页只显示 50 首，列表下方有上一页 / 下一页和页码（第 X / Y 页 · 本页 N 首 · 共 N 首），翻页后自动回到列表顶部。分页只影响显示：匹配仍在后台整单跑，新匹配到的歌照常升到最前面；播放全部不受分页影响。歌单少于 50 首时不显示分页条；搜索和本地库不变。

注意两点：`MUSIC_U` 是登录凭证，相当于密码，过期或退出登录后要重新复制；如果服务器出口在海外，网易云官方接口仍可能因地区锁返回空或试听，先用一首 VIP 歌实测再定。

## 登录页（v4.1）

打开首页未登录时不再弹浏览器原生登录框，而是显示声轨登录页
（`static/login.html`）：用户名 / 密码输入框 + 「登录」按钮，输错有
提示，登录成功进主界面；顶栏「退出」回到登录页，会话过期也会自动
跳回登录页。鉴权仍走 `AUTH_USERS`，账号密码不进代码、不进仓库；
Basic Auth 仍保留作 curl 等客户端的后备。
登录页顶部显示当前版本号，版本号只写在 `app.py` 的 `VERSION`
常量里，登录页由服务端从这个常量注入，不在 HTML 里写死，升级后
自动变（另有公开接口 `GET /api/version`）。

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

## 本地离线库（v3）

匹配成功 / 实际播放过的歌自动入库，存在 SQLite（`data/library.db`，
`./data` 已挂载到容器外，删容器、重建镜像都不会丢）：

- 匹配时先查库：已入库的歌直接返回，不再重新搜源。歌单匹配中断后
  重新导入、或点「继续匹配」，已匹配的部分秒回，只跑剩下的。
- 匹配流断开会自动重连 3 次，再不行就显示「继续匹配」按钮手动恢复。
- 顶栏「本地库」打开入库列表：可筛选、点行播放、下载、移出。
  库里歌曲的音频地址过期了，播放时会自动重新解析一次并更新入库记录。
- 歌单任务保留 6 小时（之前 1 小时），大歌单 + 多次中断也够用。

## 历史歌单（按账号保留，v3.1）

每次导入歌单都会记一条历史（账号、歌单名、总数、已匹配数、曲目列表），
存在本地库里，重启不丢。不同账号各看各的。导入弹窗底部「历史导入」
可以「重新匹配」（已匹配过的从本地库秒回）或删除记录。

## 匹配成功优先展示（v3.2）

歌单匹配时，每成功一首，该行立刻移到列表顶部；待匹配和未匹配的沉在下面。
播放顺序不变，仍按原歌单顺序。
