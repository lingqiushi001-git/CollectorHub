---
title: collector/v2 统一 CLI 与退出码契约
domain: 采集器架构契约
source_bot: Antigravity
type: 技术契约
status: 待验收
date: 2026-12-07
---

# collector/v2 统一 CLI 与退出码契约

本契约定义 `collector-hub` 下所有 10 个平台采集器（现有 3 个通过适配器兼容，后续 7 个直接遵循本契约）对外暴露的标准命令语义、退出码与 JSON 输出结构。

## 1. 标准动作（Subcommands）

每个采集器须映射以下 4 个标准动作（均支持 `--json`，标准输出 `stdout` 仅输出单个 JSON 对象，调试堆栈写入 `stderr`）：

| 标准动作 | 用途 | 是否允许写入交付物 | 现有 3 平台适配器映射 |
| :--- | :--- | :--- | :--- |
| `doctor` | 只读体检（配置、目录可写性、浏览器/密钥布尔检查） | 否 | `wechat`: `doctor --json`<br>`xhs`: `--json doctor`<br>`zhihu`: `status --json` |
| `auth` | 检查登录态或开放平台凭证状态（只读） | 否 | `wechat`: 通过 `doctor` 源可用性判断<br>`xhs`: `--json auth status`<br>`zhihu`: `check --json` |
| `sync` | 每日增量采集（支持 `--dry-run` 预演） | 是（预演除外） | `wechat`: `sync --json`<br>`xhs`: `--json run daily`<br>`zhihu`: `sync --max 30 --json` |
| `report` | 输出当前累计归档数、待办积压、死信队列与配额消耗 | 否 | `wechat`: `report --json`<br>`xhs`: `--json report`<br>`zhihu`: `status --json` |

## 2. 统一退出码与状态机

| 退出码 | 标准状态 (`status`) | 语义说明 | 编排器 (`runner.py`) 处理策略 |
| :--- | :--- | :--- | :--- |
| `0` | `ok` / `no_change` | 执行成功或无新条目 | 正常记录遥测；开启单日幂等锁的节点写入当日完成标记 |
| `10` | `auth_required` | Cookie/扫码登录态过期或凭证失效 | 停止本平台重试；生成脱敏报错包；日报置顶“需人工重新登录” |
| `11` | `env_unavailable` | VPN 门禁未通过、浏览器不可用或依赖缺失 | 若为 Mac mini VPN 门禁触发，熔断跳过本节点全部海外任务 |
| `12` | `lock_busy` | 本平台已有另一进程持有写锁 | 跳过本次执行，不记为严重错误 |
| `20` | `rate_limited` | 触发平台限流或日调用额度耗尽 | 读取 `retry_at` / `retry_after_seconds` 写入遥测，等待冷却 |
| `30` | `blocked` | 触发安全闸拦截（防误覆写）或反爬风控 | 停止写入，生成脱敏报错包，日报标红人工介入 |
| `40` | `partial` | 部分成功（存在失败条目、死信新增或待办未清完） | 记录成功与失败计数，日报标黄提示积压/死信 |
| `50` | `invalid` | 参数、配置、目录权限或环境变量无效 | 生成脱敏报错包，日报标红 |
| `51` | `state_corrupted` | 本机状态文件损坏 | 停止写入，提示离线修复或对账 |
| `52` | `persist_failed` | 磁盘/OneDrive 写入失败（如云盘占位符或文件被占用） | 提示确认「始终保留在此设备上」或关闭占用程序 |
| `53` | `provider_error` | 上游服务异常或未捕获异常 | 生成脱敏报错包供 Mac 端 Agent 跨机诊断 |

## 3. 路径与脱敏红线

1. **零绝对路径入库**：JSON 产物中的 `artifacts`、`deliverable_rel_path` 一律使用以 `<deliverable_root>` 为基准的正斜杠（`/`）相对路径。
2. **强制脱敏**：写入 `02-运行摘要/内容采集/ops/nodes/<node>/errors/` 的报错包必须经过 `redact()` 过滤，掩码所有密钥（`*_KEY`、`*_SECRET`、`*_TOKEN`、`Bearer ...`、`Cookie: ...`）及用户主目录绝对路径。
