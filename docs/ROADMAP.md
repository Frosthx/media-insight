# Roadmap

`media-insight` 的目标是从“单平台 B 站字幕总结脚本”演进为**纯无头部署、多端接入的跨平台音视频 / 播客 / 内容深度情报引擎**。

---

## Phase 1：仓库统一与无头服务端底座（已完成）

- 合并原 `~/.agents/skills/bili-summarizer` 与 `bili-summarizer-server` 到统一仓库 `media-insight`
- **无头服务端与客户端解耦**：服务端以独立守护进程（macOS `launchd` / Linux `systemd`）运行，macOS 菜单栏 App 降级为纯 HTTP 薄客户端
- **数据目录去 TCC 化**：默认数据目录迁至 `~/.local/share/media-insight/`（`notes/`、`tasks.db`、`credentials/`、`logs/`），彻底消除远程部署与升级时的 macOS 弹窗阻塞
- 建立平台无关的 `core/` 核心抽象层（`ContentItem` / `CreatorProfile` / `CommunitySignals` / `InsightReport` / `SourceAdapter` / `Transcriber`）
- 保持以成熟 Agent CLI（`pi` / `opencode` / `agy`）作为主力执行引擎，避免重复造 Agent harness

---

## Phase 2：B 站深度情报升级 + 远程凭证管理（已完成）

从“客观字幕复述”升级为“**事实提取 + 信息组合 + AI 价值研判 + 动机拆解**”，并打通远程无人值守运维闭环：

1. **创作者画像与全景上下文（`context.json`）** — 已完成
   - 采集 UP 主粉丝数、签名、官方认证与最近 8 条投稿轨迹（内置 412 重试与多接口降级）
   - 补齐播放、点赞、投币、收藏、转发、弹幕、评论数与含金量比值（点赞率、收藏率、投币/点赞比）
   - 提取 Tags、所属合集、简介/置顶外链（自动标识商业/开源链接）与置顶/高赞热评
2. **自适应深度情报引擎（`auto` 默认模式 + `insight.json`）** — 已完成
   - 去掉前端手动选模板负担，由 AI 按内容形态自适应组织大纲，固定输出 UP 主画像、信息组合、AI 价值研判与发片动机拆解（附证据与置信度）
   - 复用现有 Agent CLI（`pi` / `opencode` / `agy`），同步产出纯净 Markdown 报告与结构化 `insight.json`
3. **Web / PWA 情报视图 + 远程 B 站扫码登录** — 已完成
   - 详情页顶部展示情报总览卡片（价值分、观看建议、UP 主画像、数据条、发片动机、盲区提醒），并支持切换「深度研报 / UP 主与热评」Tab
   - 列表页展示价值评分与主发片动机徽章
   - 网页端内置 B 站扫码登录，独立落盘 `~/.local/share/media-insight/credentials/bilibili_cookies.txt`（`0600`），彻底告别桌面钥匙串弹窗
   - *(后续可选增强：长任务完成 Webhook 推送至飞书 / Telegram / Bark)*

---

## Phase 3：ASR 音频转写底座 & 多平台扩展

1. **一等公民 ASR 转写层（`core/transcribers/`）**
   - Apple Silicon 本地高速转写（`mlx-whisper` / `faster-whisper` / `SenseVoice`），零 API 成本处理 1~2 小时播客与无字幕视频
   - 可选云端 ASR API 兜底
2. **音频与多平台适配器（`core/sources/`）**
   - **B 站纯音频 & 无字幕视频**（音频流拉取 + ASR）
   - **YouTube**（字幕 / 音频 + 频道画像 + 评论）
   - **播客生态**：机核网（GCORES）、喜马拉雅、小宇宙及通用 Podcast RSS
   - **小红书**：图文笔记 / 短视频 + 博主信息 + 热评
3. **跨内容知识库联动 & 可选无 CLI 部署**
   - 创作者档案累积（多次分析同一 UP 主 / 播客主播时自动串联历史作品）
   - 仅在纯容器 / 无本地 CLI 环境部署需求出现时，按需补充轻量的单次 OpenAI 兼容 HTTP 适配器（不做重型自研 harness）
