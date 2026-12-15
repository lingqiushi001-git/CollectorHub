---
name: xhs-collector
description: 同步小红书收藏，分发视频逐字稿与图文直抓，支持 WorkBuddy 多模态队列接力与 API 自动兜底，诊断产物目录冲突、查询状态并预演或应用台账修复。
---

# 收藏同步、图文直抓与队列接力

用 `xhs-collector --json <命令>` 或 `python -m xhs_collector --json <命令>` 获取单个版本化 JSON 对象。未安装时可用 `PYTHONPATH="<plugin_dir>/src" python -m xhs_collector --json <命令>`。通过 `stages`、`stop_reason` 和 `retry_at` 判断后续操作。

用 `xhs-collector --json --version` 查询 `metrics.version`。

## 核心子命令

- `doctor` 只读检查本地配置、浏览器、凭据变量及产物目录归属。通过 `metrics.capabilities`、`metrics.llm` 与 `metrics.local.output_directory_writable` 分别检查能力开关、模型端点配置与产物目录可写性。`metrics.local.output_owner_conflict` 为 `true` 时返回 `50 CONFIG_INVALID`，`stop_reason` 为 `OUTPUT_DIR_OWNED_BY_OTHER_PROFILE`。
- `init` 初始化 profile，并返回 `metrics.output_configured` 和 `metrics.usable`。尚未设置 `output_dir` 时，初始化仍成功，两项均为 `false`。`auth login` 人工扫码绑定，`auth status` 查询绑定。
- `sync --mode incremental|full` 同步收藏，`run daily` 在同一浏览器会话内同步和分发。
  独立 `sync` 检测到中断发布时，完成续发后返回 `resumed_publication: true` 并直接退出，本次不抓新页。`run daily` 会先续发，再继续同步与分发。
- `dispatch [--max-notes N] [--max-calls N]` 分发待处理稿件。图文与视频设为 `direct_vlm` 时均直接复用已登录会话抓取正文及轮播图/视频 `.mp4` 至本机私有暂存目录（不消耗点点配额、不写入 OneDrive）；`summary: queue` 时统一写入本地 SQLite 待总结队列。
- `queue export [--limit N] [--include-failed]` 只读导出待总结批次（含 `note_id`、`note_type`、`title`、`author`、`raw_text`、`recommended_model`、本机暂存图片列表 `image_paths` 与视频路径 `video_path`）。
- `queue apply (--input <json_file> | --stdin)` 受控原子回写总结结果：执行 `quality_gate` 质检（拦截 `<think>` / 思考过程 / 占位符 / 拒答文案）、原子写入 Markdown 草稿、更新 `ledger.md` 与 `ledger.xlsx`，并立即清理本机暂存图片与 `.mp4`。
- `queue fallback-api [--stale-minutes 60] [--limit N] [--include-failed]` 自动兜底超时未消费的队列条目，按模态调用 OpenAI 兼容多模态 API（图文走 DeepSeek 多模态 API，视频可独立配置智谱 `GLM-5.3-Flash` API）补齐原文提炼与核心总结并原子落盘（`summary_source=api_fallback`）；队列为空时直接返回 `0`（0 API 费用）。
- `report [--run-id ID]` 只读查询积压、质量、点点预算、待总结队列统计（`summary_queue`）与运行记录。
- `repair --what reconcile|normalize|summary|transcript|meta [--note-id ID] [--dry-run|--apply]` 分别执行对账、清洗、补总结、重试提取或挂封面。默认只读预演，显式 `--apply` 才写入。

## WorkBuddy 多模态自动化接力规范（标准流程）

当 WorkBuddy 执行定时任务消费待处理队列时（推荐图文用 `deepseek-v4.1-flash`、视频用 `GLM-5.3-Flash`，字段 `recommended_model` 会给出建议模型），必须严格遵循以下三步：

1. **导出任务**：运行 `xhs-collector --json queue export --limit 20`。若 `metrics.count == 0`，直接结束本次任务。
2. **多模态读图/读视频与提炼**：
   - 图文任务：读取 `raw_text` 与 `image_paths` 中的全部本地图片（保留图表、表格、流程图、截图批注中的硬信息）。
   - 视频任务：使用 `GLM-5.3-Flash` 直接读取 `video_path` 指向的本地 `.mp4` 与 `raw_text` 简介，提取完整字幕/口播要点与画面干货。
   - 为每条笔记生成结构化对象：
     ```json
     {
       "items": [
         {
           "note_id": "<note_id>",
           "raw_text": "<融合正文与全部配图/视频画面后的完整原文或逐字稿>",
           "summary": "<一句不超过40字的概括 + 3-6条硬信息要点>",
           "ai_model": "GLM-5.3-Flash",
           "summary_source": "workbuddy"
         }
       ]
     }
     ```
   - 严禁在 `raw_text` 或 `summary` 中输出 `<think>`、思考过程、开场白、结束语或占位符。
3. **受控回写（安全红线）**：
   - 将 JSON 写入临时文件或经标准输入传给 `xhs-collector --json queue apply --input <path>`（或 `--stdin`）。
   - **严禁直接修改 OneDrive 下的 Markdown 草稿、`ledger.md` 或 `ledger.xlsx`**，必须通过 `queue apply` 过质检与哈希校验原子落盘。
   - 若返回 `40 PARTIAL_SUCCESS` 或单条失败，上报失败 `note_id` 与 `metrics.reasons`，留待下次或 `queue fallback-api` 兜底。

## 存量接管与排障

同一 `XHS_HOME` 下，不同 `--profile` 的产物目录必须互不重叠。新设备使用自己的私有目录，将 `output_dir` 指向已有产物，依次执行 `init`、`repair --what reconcile --dry-run` 和 `repair --what reconcile --apply`，从原台账与稿件恢复本机状态。

纯 Python 多模态总结器读取 `XHS_LLM_BASE_URL`、`XHS_LLM_MODEL` 和 `XHS_LLM_API_KEY`。密钥可由系统凭据提供。已有合格原文时，用 `repair --what summary --apply` 从本地补总结。

`capabilities.video_transcript` 的 `local_asr` 为下一期（`v0.4.0`）本地 GPU ASR 预留，当前使用 `dd` 或 `disabled`。

排障时，遇到 `53 PROVIDER_ERROR`（`UNEXPECTED_OPERATION_FAILURE`）或 `PRIVATE_DIRECTORY_UNAVAILABLE`，可用 `--debug` 或 `XHS_DEBUG=1` 重跑，`stdout` 仍为单行 JSON。未处理异常的脱敏堆栈写入 `stderr`。若返回 `PRIVATE_DIRECTORY_UNAVAILABLE`，检查 `XHS_HOME` 对应的私有目录、上级路径及访问权限。

退出码为 `0` 成功、`10` 需登录、`11` 浏览器不可用、`12` 锁占用、`20` 限额或限流、`30` 安全闸拦截、`40` 部分成功、`50` 配置错误、`51` 状态损坏、`52` 写入失败、`53` 数据来源错误。收到冷却或日额度的 `20` 时按 `retry_at` 安排重试。
