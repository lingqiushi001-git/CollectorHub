---
title: 内容采集双数据底座 Schema 版本声明
domain: 采集器架构契约
source_bot: Antigravity
type: 版本清单
status: 待验收
date: 2026-12-11
---

# 内容采集双数据底座 Schema 版本声明

本文件可同步存放于 `<deliverable_root>/03-脚本配置/内容采集/schema_version.md`，用于声明当前 OneDrive 共享区双数据底座（**运维监控底座 `ops/`** 与 **内容资产底座 `catalog/`**）的契约版本，供未来个人工作台读取校验。

## 契约版本清单

| 契约模块 | 当前版本 | 规范文档路径 | 运行时数据路径（相对于 `<deliverable_root>`） |
| :--- | :--- | :--- | :--- |
| 注册表 | `registry/v1` | `collector-hub/registry/collectors.yaml` | —（仓库内置） |
| 布局映射 | `layout-map/v1` | `collector-hub/registry/layout_map.example.yaml` | `03-脚本配置/内容采集/layout_map.yaml` |
| CLI 执行契约 | `collector/v2` | `collector-hub/contracts/cli_contract_v2.md` | —（进程接口契约） |
| 正文元数据规范 | `frontmatter/v1` | `collector-hub/contracts/content_frontmatter.md` | `01-采集产物/<平台>/**/*.md` |
| 运维运行流水 | `ops-run/v1` | `collector-hub/contracts/telemetry_ops.schema.json` | `02-运行摘要/内容采集/ops/runs/<node>/YYYY-MM.jsonl` |
| 节点环境快照 | `node-profile/v1` | `collector-hub/contracts/telemetry_ops.schema.json` | `02-运行摘要/内容采集/ops/nodes/<node>/node_profile.json` |
| 脱敏报错包 | `error-bundle/v1` | `collector-hub/contracts/telemetry_ops.schema.json` | `02-运行摘要/内容采集/ops/nodes/<node>/errors/<run_id>_<platform>.json` |
| 全局状态快照 | `latest-status/v1` | `collector-hub/contracts/telemetry_ops.schema.json` | `02-运行摘要/内容采集/ops/snapshot/latest_status.json` |
| 内容资产索引 | `catalog-item/v1` | `collector-hub/contracts/unified_catalog.schema.json` | `02-运行摘要/内容采集/catalog/unified_catalog.jsonl` |

## 版本演进与兼容性说明

- **为什么 CLI 为 `collector/v2`**：早期的 `wechat-collector` 使用 `collector/v1`（仅包含 6 个基础退出码且无 `lock_busy`/`env_unavailable`/`state_corrupted`/`persist_failed`/`provider_error` 细分）。`collector-hub` 统一后升级为 `collector/v2`，并由 `src/hub/adapters.py` 为存量 3 个国内采集器做向后兼容归一化。
- **兼容性规则**：同一主版本号（如 `v1`/`v2`）内允许新增可选字段，禁止删除或重命名已发布必填字段；破坏性变更须提升主版本号并同步更新本清单与 `contracts/*.schema.json`。

## 变更记录 (Changelog)

- **2026-12-13**：
  - `contracts/telemetry_ops.schema.json`：新增根级 `oneOf` 校验入口（覆盖 `run_record` / `node_profile` / `error_bundle` / `latest_status`），并在 `ops-run/v1` 中增加可选字段 `dry_run`（布尔值）用于隔离预演记录。
  - `catalog-shard-manifest/v1`：随分片 `<platform>.jsonl` 配套生成 `<platform>.manifest.json`（含 `item_count`、`read_errors`、`complete` 与 `sha256`），用于部分读取失败保护与完整性核验。
  - `node-profile/v1` & `error-bundle/v1`：新增可选诊断字段 `collectors.<id>.last_doctor_at`、`nodes.<id>.clock_skew` 以及报错包 `stdout_truncated` / `stderr_truncated` 标记。
