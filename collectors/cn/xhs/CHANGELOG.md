# 变更日志

本文档记录各版本的主要变更，采用 Keep a Changelog 格式。

## [0.3.0] - 2026-12-16

### 新增

- 新增视频去点点化直抓 Provider（`providers/direct_video.py`），支持 `capabilities.video_transcript: direct_vlm`（零显卡依赖），复用已登录会话下载 `.mp4` 至本机私有暂存目录并统一入队。
- 升级 SQLite 至 v6（`summary_queue.video_path`），`queue export` 新增 `video_path` 与 `recommended_model`（视频默认建议 `GLM-5.3-Flash`），`queue apply` 与 `queue fallback-api` 落盘后自动清理 `.mp4`。
- 扩展 `providers/llm_openai.py` 新增 `extract_and_summarize_video`（`video_url` Base64 内联），并支持独立视频端点配置（`llm.video_base_url`、`llm.video_model`、`llm.video_api_key_env`）。

## [0.2.0] - 2026-12-16

### 新增

- 新增图文去点点化直抓 Provider（`providers/direct_image.py`），支持 `capabilities.image_extract: direct_vlm`，复用已登录浏览器会话抓取正文与轮播图至本机私有暂存目录（不消耗点点每日配额、不写入 OneDrive）。
- 扩展 `providers/llm_openai.py` 支持 OpenAI 兼容多模态输入（`text` + `image_url` Base64 内联）与单次调用结构化产出原文提炼与核心总结。
- 新增 SQLite v5 `summary_queue` 本地待总结队列、受控队列服务（`core/queue_service.py`）及 CLI 子命令：`queue export`、`queue apply`、`queue fallback-api`。
- 新增 `capabilities.summary: queue` 模式，支持图文直抓与视频逐字稿统一入队，优先由 WorkBuddy 消费并在超时后自动触发 API 兜底。
- 更新 `SKILL.md` 增加 WorkBuddy 多模态自动化接力规范与安全红线。

## [0.1.4] - 2026-12-04

### 新增

- `doctor` 报告 `metrics.capabilities`、`metrics.llm` 布尔配置状态与 `metrics.local.output_directory_writable`。
- 新增 `CHANGELOG.md` 及版本守护测试，持续集成（CI）增加 `python -m compileall -q src tests`。

## [0.1.3] - 2026-12-04

### 新增

- 新增 `__version__`、`--version` 与 `--json --version`。
- `--json <子命令> --help` 精准返回对应子命令的帮助，并区分选项值与子命令名。
- `init` 返回 `output_configured` 与 `usable`。
- `README.md` 新增「排障」小节与 `stop_reason` 表，同步更新 `SKILL.md`，并添加文档关键词与三方版本一致性测试。

### 变更

- Windows JavaScript 测试超时放宽至 20 秒。

## [0.1.2] - 2026-12-03

### 新增

- 新增脱敏 `--debug` / `XHS_DEBUG`，同步更新 `SKILL.md` 并新增退出码一致性测试。

### 变更

- CI 增加超时、去重与 `wheel` 打包隔离安装校验。

### 修复

- `doctor` 在私有目录不可达时返回 `PRIVATE_DIRECTORY_UNAVAILABLE`，并统一 `_doctor_metrics()` 异常兜底输出结构。
- 支持 `--json=` 前缀的错误输出。

## [0.1.1] - 2026-12-03

### 新增

- 增加 GitHub Actions 双平台 CI 与 `python -m xhs_collector` 入口。

### 变更

- 放宽开发依赖至 `pytest>=8`。

### 修复

- 修复 Windows 缺少家目录环境变量时提前求值 `Path.home()` 的问题。
- 修复分发尾项被 `adopt` 跳过的问题。

## [0.1.0] - 2026-12-03

### 新增

- 首个公开版本。支持 Windows / macOS 本地优先收藏同步、双通道提取与纯 Python 总结器、质量门禁、原子发布 Markdown / XLSX 七列台账、多 `--profile` 冲突保护、换机时通过 `repair --what reconcile` 接管产物，以及标准 Antigravity Plugin 封装。
