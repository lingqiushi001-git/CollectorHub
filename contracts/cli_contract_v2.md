---
title: collector/v2 统一 CLI 与退出码契约
domain: 采集器架构契约
source_bot: Antigravity
type: 技术契约
status: 待验收
date: 2026-12-11
---

# collector/v2 统一 CLI 与退出码契约

本契约定义 `collector-hub` 下所有 10 个平台采集器（现有 3 个通过 `src/hub/adapters.py` 适配兼容，后续 7 个新平台直接遵循本契约）对外暴露的标准命令语义、输入环境变量、退出码与 JSON 输出结构。

## 1. 标准动作（Subcommands）

每个采集器须映射以下 4 个标准动作（均支持 `--json`，标准输出 `stdout` 仅输出单个 JSON 对象，调试堆栈写入 `stderr`）：

| 标准动作 | 用途 | 是否允许写入交付物 | 现有 3 平台适配器映射 |
| :--- | :--- | :--- | :--- |
| `doctor` | 只读体检（配置、目录可写性、浏览器/密钥布尔检查） | 否 | `wechat`: `doctor --json`<br>`xhs`: `--json doctor`<br>`zhihu`: `status --json` |
| `auth` | 检查登录态或开放平台凭证状态（只读） | 否 | `wechat`: 通过 `doctor` 源可用性判断<br>`xhs`: `--json auth status`<br>`zhihu`: `check --json` |
| `sync` | 每日增量采集（支持 `--dry-run` 预演） | 是（预演除外） | `wechat`: `sync --json`<br>`xhs`: `--json run daily`（`--dry-run` 时退化为只读 `doctor`）<br>`zhihu`: `sync --max 30 --json` |
| `report` | 输出当前累计归档数、待办积压、死信队列与配额消耗 | 否 | `wechat`: `report --json`<br>`xhs`: `--json report`<br>`zhihu`: `status --json` |

## 2. 标准输入参数与环境变量约定

由 `src/hub/adapters.py` 在调用各平台子进程时统一注入：

| 变量 / 参数 | 说明 |
| :--- | :--- |
| `COLLECTOR_OUTPUT_DIR` | 平台交付物绝对目录（如 `<deliverable_root>/01-采集产物/YouTube`），供 `generic_v2` 采集器写入 |
| `COLLECTOR_STATE_DIR` | 平台私有运行态与登录态目录（`<state_root>/profiles/<platform>`），禁止写入 OneDrive |
| `PYTHONUTF8=1` / `PYTHONIOENCODING=utf-8` | 编排器强制注入，确保 Windows CP936 环境下子进程 `stdout`/`stderr` 恒为 UTF-8 |

## 3. 统一退出码与状态机

| 退出码 | 标准状态 (`status`) | 语义说明 | 编排器 (`src/hub/runner.py`) 处理策略 |
| :--- | :--- | :--- | :--- |
| `0` | `ok` / `no_change` | 有新增/更新产物为 `ok`；无新条目为 `no_change` | 均视为当日成功；开启单日幂等锁的节点写入当日完成标记 |
| `10` | `auth_required` | Cookie/扫码登录态过期或凭证失效 | 停止本平台重试；生成脱敏报错包；日报置顶“需人工重新登录” |
| `11` | `env_unavailable` | VPN 门禁未通过、浏览器不可用或依赖缺失 | 若为 Mac mini VPN 门禁触发，熔断跳过本节点全部海外任务 |
| `12` | `lock_busy` | 节点或平台已有另一进程持有写锁 | 跳过本次执行，**不生成报错包**，不视为严重错误 |
| `20` | `rate_limited` | 触发平台限流或日调用额度耗尽 | 读取 `retry_at` / `retry_after_seconds` 写入遥测，等待冷却 |
| `30` | `blocked` | 触发安全闸拦截（防误覆写）或反爬风控 | 停止写入，生成脱敏报错包，日报标红人工介入 |
| `40` | `partial` | 部分成功（存在失败条目、死信新增或待办未清完） | 记录成功与失败计数，日报标黄提示积压/死信 |
| `50` | `invalid` | 参数、配置、目录权限或环境变量无效 | 生成脱敏报错包，日报标红 |
| `51` | `state_corrupted` | 本机状态文件损坏 | 停止写入，提示离线修复或对账 |
| `52` | `persist_failed` | 磁盘/OneDrive 写入失败（如云盘占位符或文件被占用） | 提示确认「始终保留在此设备上」或关闭占用程序 |
| `53` | `provider_error` | 上游服务异常或未捕获异常 | 生成脱敏报错包供 Mac 端 Agent 跨机诊断 |

## 4. JSON 输出顶层信封契约（`generic_v2` 标准）

遵循 `collector/v2` 的新平台采集器在 `--json` 模式下须向 `stdout` 输出单个 JSON 对象：

| 字段 | 类型 | 必填 | 说明 |
| :--- | :--- | :--- | :--- |
| `status` | `string` | 是 | 对应上表标准状态枚举 |
| `exit_code` | `integer` | 是 | 与进程退出码一致 |
| `message` | `string` | 是 | 面向运维的简短摘要（不得包含密钥或本地主目录绝对路径） |
| `metrics` | `object` | 否 | 可包含 `fetched_new`, `updated`, `skipped`, `failed`, `pending_queue`, `dead_letter`, `total_archived`, `quota_used` |
| `retry_at` | `string \| null` | 否 | ISO-8601 下次可重试时间（限流时建议返回） |
| `action_required` | `string \| null` | 否 | 需人工介入时的明确指引 |
| `artifacts` | `array<string>` | 否 | 新增/更新产物的相对路径列表（相对于 `<deliverable_root>`） |

**成功示例**：
```json
{
  "status": "ok",
  "exit_code": 0,
  "message": "synced 2 new items",
  "metrics": {
    "fetched_new": 2,
    "updated": 0,
    "skipped": 5,
    "failed": 0,
    "pending_queue": 0,
    "dead_letter": 0,
    "total_archived": 128,
    "quota_used": 2
  },
  "retry_at": null,
  "action_required": null,
  "artifacts": [
    "01-采集产物/YouTube/2026-12/2026-12-11_示例视频.md"
  ]
}
```

**限流示例（退出码 `20`）**：
```json
{
  "status": "rate_limited",
  "exit_code": 20,
  "message": "YouTube API quota exceeded",
  "metrics": {
    "fetched_new": 0,
    "failed": 1,
    "quota_used": 100
  },
  "retry_at": "2026-12-12T00:00:00+08:00",
  "action_required": "达到日配额上限，等待次日重置"
}
```

## 5. 路径、OneDrive 与脱敏红线

1. **零绝对路径入库**：JSON 产物中的 `artifacts`、`deliverable_rel_path` 一律使用以 `<deliverable_root>` 为基准的正斜杠（`/`）相对路径（例如 `01-采集产物/公众号/文章类/2026-12-07_示例.md`，严禁出现 `C:\Users\...` 或 `/Users/...`）。
2. **OneDrive 本地常驻**：两台机器的 `90-自动运行` 目录必须开启 OneDrive「始终保留在此设备上」，避免云端占位符引发读写阻塞或报错。
3. **强制脱敏职责边界**：由编排器（`src/hub/redact.py`）在写出 `ops/runs/*.jsonl` 与 `ops/nodes/<node>/errors/<run_id>_<platform>.json` 前统一执行 `redact_text()` / `redact_command()`，掩码所有密钥（`*_KEY`、`*_SECRET`、`*_TOKEN`、JSON 引号键值、URL Query 参数、`Bearer ...`、`Cookie: ...`）及用户主目录绝对路径；同时各采集器自身不得主动向 `stdout` 打印明文密钥。
