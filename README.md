# media-insight

自托管的**跨平台音视频 / 播客 / 内容深度情报引擎**。采用 **Headless Server-First（纯无头长期守护服务端 + 跨端薄客户端）** 架构，适合部署在常开 PC / Mac / Linux 主机上，通过手机、平板、电脑多端随时接入。

不止于生成“课代表式字幕总结”——项目旨在将多平台媒体内容（当前已支持 Bilibili 视频，规划支持 B 站纯音频、YouTube、小红书、喜马拉雅、机核网 GCORES、小宇宙等）统一转化为高价值的结构化知识与洞察报告：

- **内容精要**：自适应识别视频形态，纠错清洗字幕、逻辑分段大纲与秒级跳转时间戳；
- **创作者画像**：自动采集 UP 主背景、粉丝/认证与近期投稿轨迹；
- **作品信息组合**：完整统计指标（播放/赞/币/藏比）、标签合集、外链分类与置顶/高赞热评；
- **AI 价值研判与创作动机拆解**：独立评估信息增量、盲区与 UP 主发片动机（附证据与置信度），输出结构化 `insight.json` 驱动前端情报卡片；
- **远程无头运维**：独立无头守护服务 + 网页端 B 站扫码登录（零桌面钥匙串依赖）+ 内置 PWA + 可选 macOS 菜单栏薄客户端 + Agent Skill。

详细演进计划见 [docs/ROADMAP.md](./docs/ROADMAP.md)。

---

## 目录结构

```text
media-insight/
├── core/                    # 平台无关核心抽象（统一数据模型、SourceAdapter、Transcriber、Analyzer）
├── skills/bili-summarizer/  # Agent Skill 与当前 B 站采集/总结执行流水线
├── server/                  # FastAPI 无头后端、SQLite (WAL) 任务队列与后台 Worker
├── static/                  # 移动端友好的内置 PWA 前端
├── macos_app/               # 可选的 macOS 菜单栏薄客户端（纯 HTTP 客户端，不托管后端进程）
├── scripts/                 # 剪贴板快捷提交脚本与无头 LaunchAgent 管理脚本
├── docs/ROADMAP.md          # 多平台与深度情报演进路线图
├── pyproject.toml           # Python 依赖配置（uv 管理）
└── .env.example             # 环境变量配置模板
```

---

## 快速开始

### 1. 环境准备

- Python `>= 3.13` 与 [`uv`](https://docs.astral.sh/uv/)
- [`yt-dlp`](https://github.com/yt-dlp/yt-dlp)（`brew install yt-dlp`）
- 至少一个可用的 AI CLI：`pi`、`opencode` 或 `agy`（直接复用成熟的 Agent CLI 能力，不重复造轮子）

### 2. 安装依赖并启动无头服务端（推荐）

数据默认存放在 `~/.local/share/media-insight/`（含 `notes/`、`tasks.db`、`credentials/`、`logs/`），避开 macOS `~/Documents` TCC 授权弹窗，远程部署与重启零干扰：

```bash
cd ~/Projects/media-insight
uv sync

# macOS 安装并启动独立无头后台守护进程（开机自启、崩溃自动拉起）
./scripts/install_launchd.sh

# 查看实时日志
tail -f ~/.local/share/media-insight/logs/server.log

# 卸载守护进程
./scripts/uninstall_launchd.sh
```

也可以直接在前台运行（适用于调试或 Linux / systemd）：

```bash
uv run python -m server.main
```

浏览器打开 `http://127.0.0.1:8787` 即可使用。

### 3. 作为 Agent Skill 使用（命令行 / AI Agent）

将仓库内置 Skill 软链到全局 Skill 目录，修改源码即实时生效：

```bash
ln -s ~/Projects/media-insight/skills/bili-summarizer ~/.agents/skills/bili-summarizer
```

直接命令行调用：

```bash
uv run skills/bili-summarizer/scripts/summarize.py "https://www.bilibili.com/video/BV1xxxxxxxx" \
  --cli pi \
  --prompt default
```

### 4. 可选：macOS 菜单栏薄客户端

菜单栏 App 仅作为远程/本机 HTTP 薄客户端（状态检测、一键提交剪贴板、打开 Web UI / 笔记 / 日志），**不托管后端进程**，退出或重编都不会中断服务：

```bash
./macos_app/build_app.sh
open /Applications/BiliSummarizer.app
```

### 5. 手机与多端远程接入（Tailscale Serve + PWA / iOS 快捷指令）

```bash
tailscale serve --bg http://127.0.0.1:8787
tailscale serve status
```

- 手机连上同一 Tailscale 账号，访问 `https://<你的Mac名>.<tailnet>.ts.net/` 并「添加到主屏幕」即可作为独立 PWA App 使用。
- iOS 快捷指令可向 `/api/tasks` 发送 `POST {"source": "<分享文本或链接>"}`（开启 `BILI_API_TOKEN` 时附带 `X-API-Key` 头），实现一键提交。

### 6. 本机快捷提交脚本

```bash
# 直接传入链接或分享文案
./scripts/bili_submit.sh "https://www.bilibili.com/video/BV1xxxxxxxx"

# 不传参数：读取剪贴板并弹出系统通知
./scripts/bili_submit.sh --notify
```

---

## 常用环境变量

参考 [`.env.example`](./.env.example)。将自定义配置写入 `~/.config/media-insight/env` 后重新运行 `./scripts/install_launchd.sh` 即可生效。

---

## API 速览

- `GET /api/health` — 健康检查
- `GET /api/config` — 可用模板与 CLI 列表
- `POST /api/tasks` — 异步提交任务（支持分享文案 / 短链 / BV 号，自动防重）
- `GET /api/tasks?q=&status=` — 查询与搜索历史任务
- `GET /api/tasks/{task_id}` — 轮询任务状态与阶段进度
- `GET /api/tasks/{task_id}/result` — 获取分析报告 Markdown
- `GET /api/tasks/{task_id}/download` — 下载 `.md` 文件
- `GET /api/tasks/{task_id}/events` — 查看任务事件流
- `POST /api/tasks/{task_id}/rerun` — 更换模板 / CLI 重跑
- `POST /api/tasks/{task_id}/cancel` — 中止进行中任务
- `DELETE /api/tasks/{task_id}` — 仅删除任务记录（保留本地笔记文件）
- `POST /api/sync-notes` — 触发笔记目录扫描导入
- `GET /api/auth/bilibili/status` — 查询 B 站远程登录凭证状态
- `POST /api/auth/bilibili/qr` — 生成 B 站网页扫码登录二维码（离线 SVG）
- `GET /api/auth/bilibili/qr/poll` — 轮询扫码结果并自动落盘为 `bilibili_cookies.txt`
- `DELETE /api/auth/bilibili` — 清除已保存的 B 站扫码凭证
