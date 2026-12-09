# Roadmap

`media-insight` 的目标是从“单平台 B 站字幕总结脚本”演进为**纯无头部署、多端接入的跨平台音视频 / 播客 / 内容深度情报引擎**。

---

## Phase 1：仓库统一与无头服务端底座（已完成）

- 合并原独立 Skill 与服务端到统一仓库 `media-insight`
- **无头服务端与客户端解耦**：服务端以独立守护进程（macOS `launchd` / Linux `systemd`）运行，可选 macOS 菜单栏 `MediaInsight.app` 作为纯 HTTP 薄客户端
- **数据目录去 TCC 化**：默认数据目录迁至 `~/.local/share/media-insight/`（`notes/`、`media_cache/`、`tasks.db`、`credentials/`、`logs/`），彻底消除远程部署与升级时的 macOS 弹窗阻塞
- 建立平台无关的 `core/` 核心抽象层（`ContentItem` / `CreatorProfile` / `CommunitySignals` / `InsightReport` / `SourceAdapter` / `Transcriber`）
- 保持以成熟 Agent CLI（`pi` / `opencode` / `agy`）作为主力执行引擎，避免重复造 Agent harness

---

## Phase 2：B 站深度情报升级、本地双轨 ASR/OCR 与飞书式阅读体验（已完成）

从“客观字幕复述”升级为“**全链路采集 + 事实提取 + 信息组合 + AI 价值研判 + 意图拆解**”，并打通远程无人值守运维与桌面/移动阅读闭环：

1. **创作者画像与全景上下文（`context.json`）** — 已完成
   - 采集 UP 主粉丝数、签名、官方认证与近期投稿轨迹（内置 412 重试、IPv4 优先与多接口降级）
   - 补齐播放、点赞、投币、收藏、转发、弹幕、评论数与含金量比值（点赞率、收藏率、投币/点赞比）
   - 提取 Tags、所属合集、简介/置顶外链（自动标识商业/开源链接）与置顶/高赞热评
2. **Apple Silicon 本地双轨采集（ASR + 画面 OCR）与共享缓存** — 已完成
   - 有 B 站 AI/CC 字幕直接拉取；无字幕时自动并行运行 **MLX Whisper（`whisper-large-v3-turbo`，含 `hf-mirror` 自动回退）+ macOS Vision 原生 Swift OCR**（帧差跳帧、水印过滤、多语硬字幕优先中文、相对口播增量提取 `ocr_notes.txt`）
   - 支持后台多 Worker 并发处理、同视频单飞共享音视频下载缓存（`media_cache/`）及每日 0 点按 TTL 自动清理
3. **自适应深度研报引擎（`auto` 默认模式 + `insight.json` + 可控内容形态枚举）** — 已完成
   - 入口极简，去掉手动模板/OCR/复用开关，自动复用已有字幕与上下文
   - 固定输出「内容精要 + AI 独立研判 + 幕后视角（UP 主画像与发片意图/利益表）」，通过可控增量枚举文件 `content_styles.json` 统一分类标签
   - 按任务隔离日志（`events_<task_id>.jsonl`）与简洁枚举进度展示
4. **飞书式 PWA 阅读器 + 远程 B 站扫码登录** — 已完成
   - **「深度研报 / 数据与热评」**双 Tab 无重复视图，顶部精简结论条，支持内容识别来源徽章
   - 仿飞书左上角悬停浮窗 + 点击固定左侧任务列表（支持 `⌘ + \`）、横屏左侧可收起目录、桌面正文宽度切换（`默认 / 较宽 / 全宽`）
   - 可拖拽悬浮视频播放器（点击正文时间戳自动弹出定位、跨 Tab 连续播放、支持大小窗切换）与右下角带阅读进度环的回到顶部按钮
   - Mermaid 暗色定制主题 + 点击全屏缩放/拖拽/导出 SVG 灯箱
   - 网页端内置 B 站扫码登录，使用时按需 24h 自动续期，彻底告别桌面钥匙串弹窗

---

## Phase 3：多平台扩展与知识库联动（规划中）

1. **多平台适配器（`core/sources/`）**
   - **B 站纯音频 / 播客类长视频**（结合可选 `SenseVoice` / `sherpa-onnx` 超长中文音频极速转写通道）
   - **YouTube**（多语字幕 / 本地 Whisper 转写 + 频道画像 + 热评）
   - **播客生态**：机核网（GCORES）、喜马拉雅、小宇宙及通用 Podcast RSS
   - **小红书**：图文笔记 / 短视频 + 博主信息 + 热评
2. **跨内容知识库联动 & 通知推送**
   - 创作者档案累积（多次分析同一 UP 主 / 播客主播时自动串联历史作品）
   - 长任务完成 Webhook 推送（飞书 / Telegram / Bark）
   - 仅在纯容器 / 无本地 CLI 环境部署需求出现时，按需补充轻量的单次 OpenAI 兼容 HTTP 适配器（不做重型自研 harness）
