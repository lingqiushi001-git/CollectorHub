---
title: 小红书采集器（xhs-collector）全面去点点化升级方案摘要
domain: 采集器架构升级
source_bot: Antigravity
type: 架构升级规划
status: 待验收
date: 2026-12-16
---

# 小红书采集器（`xhs-collector`）全面去点点化升级方案摘要

> 本摘要用于在新对话中直接承接开发实施，已锁定全部核心技术选型与风控/一致性红线。

---

## 一、背景与当前基线

- **仓库**：`collector-hub`（`collector-hub/` 仓库根）
- **当前生产基线**：`v0.2.1`（`main` = `release/win-prod` = tag `v0.2.1` = `7ed0b9b`），GitHub Actions 三平台（`ubuntu-latest` / `macos-latest` / `windows-latest`）CI 全绿，包含 Windows PowerShell 5.1 BOM/AST 守卫。
- **核心痛点**：
  - 当前 `xhs-collector` 依赖小红书第一方点点 AI（`/ai_chat`、`DianDianProvider`）提取视频逐字稿与图文原文，受制于每日 36 次上限（`daily_call_cap`）、高频操作 `/ai_chat` 的账号风控暴露面，以及网页 DOM 改版失效风险。
  - 图文笔记干货大量分布在轮播图片中（表格、双栏对比、流程图、截图批注），单纯依赖正文文字或传统本地 OCR 效果不足。
- **升级目标**：全面脱离点点 AI 依赖（保留 `dd` 作为可选兼容模式/默认可关闭），建立 **「本地直抓/本地 GPU ASR + WorkBuddy 多模态优先消耗积分 + DeepSeek 官方多模态 API 自动兜底」** 的无人值守闭环。

---

## 二、已锁定的核心技术决策

| 维度 | 锁定方案 | 说明与依据 |
| :--- | :--- | :--- |
| **WorkBuddy 主通道模型** | **图文：`deepseek-v4.1-flash`<br>视频：`GLM-5.3-Flash`** | 图文继续使用 `deepseek-v4.1-flash`（CED 原生读图/DocVQA 极强）；视频采用智谱 `GLM-5.3-Flash`（原生支持 MP4/MKV/MOV 视频直传与 1M 上下文），优先消耗 WorkBuddy 签到积分。 |
| **API 自动兜底通道** | **DeepSeek / 智谱 GLM 多模态 API**（OpenAI 兼容协议） | 支持按模态配置独立端点与模型（`llm.base_url` / `llm.model` 负责图文，`llm.video_base_url` / `llm.video_model` 可选独立指向智谱 `GLM-5.3-Flash`）；仅在 WorkBuddy 未执行、401 掉登录或处理失败时触发兜底。 |
| **图文处理策略** | **方案 2B：直抓正文 + 直接多模态 VLM 读图** | 在现有已登录浏览器会话内直接读取图文笔记正文 `desc` 并下载轮播图至本地暂存目录（`state_root/staging/<note_id>/`），不采用 Windows 原生 OCR，保留图表/流程图/红框批注完整语义。 |
| **视频处理策略** | **方案 2C（零显卡依赖）：直抓正文 + 视频 `.mp4` 直传多模态 VLM** | 全面放弃本地 GPU/CUDA 重依赖，复用已登录浏览器会话直接抓取视频正文 `desc` 与 `.mp4` 至本地私有暂存目录（不进 OneDrive），统一进入 `summary_queue` 由 WorkBuddy（`GLM-5.3-Flash`）直读视频提炼原文/逐字稿与核心总结，入库即删 `.mp4`；预留 `local_asr` 作为未来可选扩展。 |

### 核心调度架构（时间错峰 + 本地 SQLite 队列状态机）

```text
【09:30  Windows 计划任务：collector-hub (xhs) — 免点点、0 模型费】
  ├─ 同步小红书收藏夹（复用现有浏览器会话 + 安全闸门）
  ├─ 图文笔记：直接抓取正文 desc + 下载轮播图至本地暂存目录（不进 OneDrive）
  └─ 视频笔记：拉取音轨 -> 本机 NVIDIA GPU 跑 local_asr 生成逐字稿（音频转完即删）
  └─ 统一写入 SQLite 待处理队列（status=pending）

【10:00  WorkBuddy 定时自动化 — 主通道：优先消耗 WorkBuddy 积分】
  ├─ 调受控 CLI 导出待处理批次（含 note_id、正文/逐字稿、暂存图片路径）
  ├─ WorkBuddy 使用 deepseek-v4.1-flash 直接读图 + 读正文/逐字稿，生成原文提取与核心总结
  └─ 调受控 CLI 原子回写（过 quality_gate 校验 + 原子发布台账 + 自动清理临时图片）

【11:30  Windows 计划任务：API 自动兜底 — 仅在 WorkBuddy 失效时触发】
  ├─ 调受控 CLI 检查超时未消费的 pending 队列（如 `fallback-api --stale-minutes 60`）
  ├─ 若 10:00 WorkBuddy 已处理完 -> 队列为空 -> 退出码 0（0 API 费用）
  └─ 若 WorkBuddy 未开 / 401 掉登录 / 积分不足 / 单条报错 -> 仍有滞留 pending
       -> 自动调用扩展支持多模态的 `llm_openai.py`（DeepSeek 官方多模态 API）补齐
       -> 走同一套 quality_gate + 原子发布落盘，遥测记录 `summary_source=api_fallback`
```

### 安全与一致性红线

1. **严禁外带 WorkBuddy 内部令牌**：不抓包、不读取 WorkBuddy 认证凭证；通过本地队列是否超时未消费判断兜底触发。
2. **严禁 Agent 裸改交付物**：`output_service.py` 对 `ledger.md`、`ledger.xlsx` 与草稿文件有严格哈希校验，WorkBuddy 只能通过 `xhs-collector` 受控回写 CLI 落盘，绝不直接覆写 OneDrive 文件。
3. **暂存资产本地隔离**：临时轮播图与临时音轨仅放在 `%LOCALAPPDATA%\collector-hub\profiles\xhs\staging\`，严禁写入 OneDrive；入库完成后自动清理。
4. **质检与脱敏不变**：所有生成内容必须经过 `quality_gate.py`（拦截 `<think>` / 思考过程、占位符、拒答文案）与 `xsec_token` / 路径脱敏。

---

## 三、分期实施路线（供新对话直接开工）

### 第一期（目标版本 `v0.3.0`）：图文去点点化 + 队列接力 CLI + 多模态 API 兜底

1. **新增直抓图文 Provider**：`collectors/cn/xhs/src/xhs_collector/providers/direct_image.py`
   - 在已登录浏览器会话内直接读取图文详情（`desc` + 轮播图 URL），下载轮播图至本机暂存目录，失败或受限时遵循现有退出码契约。
2. **扩展 OpenAI 多模态客户端**：`collectors/cn/xhs/src/xhs_collector/providers/llm_openai.py`
   - 支持 OpenAI 兼容多模态消息格式（`content` 数组含 `text` + `image_url` Base64 内联），支持在单次调用中同时产出结构化原文提炼与核心总结（并兼容纯文本逐字稿总结）。
3. **队列接力与安全回写 CLI**：`collectors/cn/xhs/src/xhs_collector/core/dispatch_service.py`、`store/db.py`、`cli.py`
   - 新增受控队列子命令：`queue export`（导出待处理任务与暂存路径）、`queue apply`（校验 JSON / 过 `quality_gate` / 原子写入 Markdown 与台账 / 清理暂存图）、`queue fallback-api`（超时未完成条目走 DeepSeek API 兜底）。
   - 同步支持视频逐字稿与图文统一走自有总结队列，不再只依赖点点顺带生成总结。
4. **配置与编排器适配**：
   - 更新 `collectors/cn/xhs/config/config.schema.json`、`config.py`、`config/example.config.yaml`（支持 `image_extract: direct_vlm`、`summary: queue` / `openai_compat` 及兜底开关）。
   - 更新 `src/hub/adapters.py`（保持 `collector/v2` 契约与既有 `--dry-run` 只读约束）。
5. **配套 WorkBuddy Skill 模板**：
   - 在 `collectors/cn/xhs/skills/` 新增或更新接力指引，定义 WorkBuddy 自动化调用 `queue export` -> `deepseek-v4.1-flash` 识图总结 -> `queue apply` 的标准指令与故障上报规范。

### 第二期（目标版本 `v0.4.0`）：视频直抓 + `WorkBuddy (GLM-5.3-Flash)` 主通道 + GLM API 兜底（全面关闭点点，零显卡依赖）

1. **新增视频直抓 Provider**：`collectors/cn/xhs/src/xhs_collector/providers/direct_video.py`
   - 复用已登录浏览器会话读取视频详情（正文 `desc` + 视频流 URL），校验域名白名单并原子下载 `.mp4` 至本机私有暂存目录 `staging/<note_id>/video.mp4`（不消耗点点配额、不进 OneDrive）。
2. **队列与多模态 API 视频支持**：
   - `store/db.py` 升级至 v6（`summary_queue` 增加 `video_path`），`queue export` 导出本地 `video_path`，`queue apply` 原子落盘并立即清理 `.mp4`。
   - `providers/llm_openai.py` 新增 `extract_and_summarize_video` 支持 `video_url` Base64 内联及可选独立视频端点（`llm.video_base_url` / `llm.video_model` / `llm.video_api_key_env`），超时自动由 `queue fallback-api` 兜底。
3. **Windows 调度补全**：更新 `deploy/windows/run_win_cn.ps1` 与 `register_task.ps1`，支持 `-Action xhs-fallback` 及注册 11:30 每日 API 兜底补漏计划任务。

---

## 四、新对话开工前前置核验清单（约 2 分钟）

1. **WorkBuddy 读图实测**：在 Windows 的 WorkBuddy 中选用 `deepseek-v4.1-flash`，喂入 1 篇带 3–5 张本地路径图片的小红书图文，确认客户端可正确传入本地图片且返回不含 `<think>` 过程标签。
2. **NVIDIA 显卡信息核验**：在 `win-cn` 终端执行 `nvidia-smi`，记录显卡型号、显存大小与 CUDA 版本，供第二期决定默认采用 `faster-whisper (large-v3-turbo)` 还是 `SenseVoice-Small`。
3. **DeepSeek API 核验**：确认 DeepSeek 官方多模态 API 实际可用模型标识（如 `deepseek-v4.1-flash` / `deepseek-flash` 等）与 `DEEPSEEK_API_KEY` 余额正常。

---

## 五、交付与验收门禁要求

- 所有新变更需保持以下检查全绿：
  - `python3 -B -m compileall -q src tests`
  - `PYTHONPATH=src python3 -B -m unittest discover -s tests -v`
  - `PYTHONPATH=collectors/cn/xhs/src python3 -B -m unittest discover -s collectors/cn/xhs/tests -v`（含 `test_no_pii_leak.py`）
  - GitHub Actions 三平台 CI（含 `windows-latest` 的 PowerShell 5.1 守卫）绿灯后再合并推进 `release/win-prod`。
