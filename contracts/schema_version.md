---
title: 内容采集双数据底座 Schema 版本声明
domain: 采集器架构契约
source_bot: Antigravity
type: 版本清单
status: 待验收
date: 2026-12-07
---

# 内容采集双数据底座 Schema 版本声明

本文件可同步存放于 `<deliverable_root>/03-脚本配置/内容采集/schema_version.md`，用于声明当前 OneDrive 共享区数据底座的契约版本，供未来个人工作台读取校验。

| 契约模块 | 当前版本 | 对应文件 / 路径 |
| :--- | :--- | :--- |
| 注册表 | `registry/v1` | `collector-hub/registry/collectors.yaml` |
| 布局映射 | `layout-map/v1` | `03-脚本配置/内容采集/layout_map.yaml` |
| CLI 执行契约 | `collector/v2` | `collector-hub/contracts/cli_contract_v2.md` |
| 运维运行流水 | `ops-run/v1` | `02-运行摘要/内容采集/ops/runs/<node>/YYYY-MM.jsonl` |
| 节点环境快照 | `node-profile/v1` | `02-运行摘要/内容采集/ops/nodes/<node>/node_profile.json` |
| 脱敏报错包 | `error-bundle/v1` | `02-运行摘要/内容采集/ops/nodes/<node>/errors/<run_id>.json` |
| 全局状态快照 | `latest-status/v1` | `02-运行摘要/内容采集/ops/snapshot/latest_status.json` |
| 内容资产索引 | `catalog-item/v1` | `02-运行摘要/内容采集/catalog/unified_catalog.jsonl` |
