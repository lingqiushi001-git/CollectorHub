---
title: collector-hub 项目介绍
domain: 采集器架构
source_bot: DeepSeek Harness
type: 项目文档
status: 待验收
date: 2026-12-13
---

# collector-hub 项目介绍

## 一、项目定位

**collector-hub** 是一个**双节点跨网域内容采集编排系统**，用于统一管理和调度 10 个内容平台的自动化采集任务，并提供完整的运维监控与内容资产索引能力。

### 核心特点
- 🌍 **跨网域协同**：Windows 国内节点 + Mac mini 海外节点双机协作
- 📦 **Monorepo 架构**：10 个平台采集器共享编排器，各自独立开发环境
- 🔒 **零外部依赖**：纯 Python ≥3.9 标准库实现
- 📋 **契约驱动**：5 份完整契约文档，统一退出码与 JSON 信封
- 🛡️ **安全优先**：12 种密钥脱敏模式，防注入，防路径遍历

---

## 二、系统架构

### 2.1 双节点拓扑

```
┌─────────────────────────────────────────────────────────────────┐
│                        OneDrive 共享存储                          │
│  ┌────────────────┐  ┌──────────────┐  ┌──────────────────┐    │
│  │ 01-采集产物/   │  │ 02-运行摘要/ │  │ 03-脚本配置/     │    │
│  │  - 公众号/     │  │  - ops/      │  │  - layout_map    │    │
│  │  - 知乎/       │  │  - catalog/  │  │  - schema_ver    │    │
│  │  - 小红书/     │  │              │  │                  │    │
│  └────────────────┘  └──────────────┘  └──────────────────┘    │
└─────────────────────────────────────────────────────────────────┘
         ▲                        ▲                        ▲
         │                        │                        │
    ┌────┴────┐              ┌───┴────┐              ┌───┴────┐
    │ win-cn  │              │ sync   │              │汇总聚合 │
    │国内节点  │              │写入分区 │              │mac-intl │
    └─────────┘              └────────┘              └────────┘
```

### 2.2 节点职责分工

| 节点 | 区域 | 负责平台 | 执行时间 | VPN要求 |
|------|------|----------|----------|---------|
| **win-cn** | 国内 | 微信公众号、知乎、小红书、抖音、视频号 | 每日 09:30 | ❌ 不需要 |
| **mac-intl** | 海外 | YouTube、Quora、X、Instagram、TikTok | 每日 06:00 | ✅ 全局 TUN |

### 2.3 双数据底座

#### 📊 运维监控底座 (`ops/`)
- **运行流水**：`ops/runs/{node}/{year-month}.jsonl` - JSONL 流式追加
- **节点快照**：`ops/nodes/{node}/node_profile.json` - 环境信息（Python 版本、Git 分支、venv 状态）
- **脱敏报错包**：`ops/nodes/{node}/errors/{run_id}_{platform}.json` - 保留 30 天或最多 100 个
- **全局状态**：`ops/snapshot/latest_status.json` - 由 `mac-intl` 单端汇总

#### 📚 内容资产底座 (`catalog/`)
- **分片索引**：`catalog/shards/{node}/{platform}.jsonl` - 每个平台独立分片
- **统一目录**：`catalog/unified_catalog.jsonl` - 由 `mac-intl` 合并生成

---

## 三、平台接入现状

### 3.1 已接入平台（3个）

| 平台 | ID | 节点 | 适配器 | 源码目录 | 状态 |
|------|----|----- |--------|----------|------|
| 微信公众号 | `wechat` | win-cn | `wechat` | `collectors/cn/wechat` | ✅ 生产运行 |
| 知乎 | `zhihu` | win-cn | `zhihu` | `collectors/cn/zhihu` | ✅ 生产运行 |
| 小红书 | `xhs` | win-cn | `xhs` | `collectors/cn/xhs` | ✅ 生产运行 |

### 3.2 规划中平台（7个）

| 平台 | ID | 节点 | 适配器 | 源码目录 | 状态 |
|------|----|----- |--------|----------|------|
| 抖音 | `douyin` | win-cn | `generic_v2` | `collectors/cn/douyin` | ⚪ 规划中 |
| 微信视频号 | `channels` | win-cn | `generic_v2` | `collectors/cn/channels` | ⚪ 规划中 |
| YouTube | `youtube` | mac-intl | `generic_v2` | `collectors/intl/youtube` | ⚪ 规划中 |
| Quora | `quora` | mac-intl | `generic_v2` | `collectors/intl/quora` | ⚪ 规划中 |
| X (Twitter) | `x` | mac-intl | `generic_v2` | `collectors/intl/x` | ⚪ 规划中 |
| Instagram | `instagram` | mac-intl | `generic_v2` | `collectors/intl/instagram` | ⚪ 规划中 |
| TikTok | `tiktok` | mac-intl | `generic_v2` | `collectors/intl/tiktok` | ⚪ 规划中 |

---

## 四、核心设计原则

### 4.1 单写者分区原则

> **OneDrive 对多机并发写同一文件极易产生冲突副本**

因此严格按节点分区独占写入：
- `01-采集产物/{平台}/` - 按平台分区，各节点只写自己负责的平台
- `ops/nodes/{node_id}/` - 按节点分区，每个节点只写自己的目录
- `ops/runs/{node_id}/` - 按节点分区，运行流水独立记录
- `catalog/shards/{node_id}/{platform}.jsonl` - 分片索引按节点分区

**汇总动作由 `mac-intl` 单端执行**：
- `latest_status.json`
- `unified_catalog.jsonl`
- 日报/周报生成

### 4.2 零绝对路径硬编码

所有路径通过配置注入，支持三级优先级：

```
CLI 参数 > 环境变量 > registry/node.local.yaml > 默认值
```

关键环境变量：
- `COLLECTOR_NODE_ID` - 节点标识（`win-cn` 或 `mac-intl`）
- `COLLECTOR_DELIVERABLE_ROOT` - OneDrive 下 `90-自动运行` 的绝对路径
- `COLLECTOR_STATE_ROOT` - 本机运行态目录（可选）
- `COLLECTOR_SCHEDULE_TIME` - 定时任务执行时间（可选）

### 4.3 契约驱动设计

#### 5 份核心契约文档

| 契约 | 版本 | 文件 |
|------|------|------|
| 注册表 | `registry/v1` | `registry/collectors.yaml` |
| CLI 执行契约 | `collector/v2` | `contracts/cli_contract_v2.md` |
| 正文元数据规范 | `frontmatter/v1` | `contracts/content_frontmatter.md` |
| 运维遥测 | `ops-run/v1` 等 | `contracts/telemetry_ops.schema.json` |
| 内容资产索引 | `catalog-item/v1` | `contracts/unified_catalog.schema.json` |

#### 统一退出码语义

| 退出码 | 状态 | 语义 | 编排器处理策略 |
|--------|------|------|----------------|
| 0 | `ok` / `no_change` | 成功（有/无新增） | 写入当日完成标记 |
| 10 | `auth_required` | 登录态过期 | 生成报错包，日报置顶 |
| 11 | `env_unavailable` | VPN 门禁失败 | 熔断跳过本节点全部海外任务 |
| 12 | `lock_busy` | 写锁被占用 | 跳过本次执行，不视为严重错误 |
| 20 | `rate_limited` | 触发限流 | 读取 `retry_at` 写入遥测 |
| 30 | `blocked` | 安全闸拦截 | 生成报错包，日报标红 |
| 40 | `partial` | 部分成功 | 记录成功与失败计数 |
| 50-53 | `invalid` / `state_corrupted` / `persist_failed` / `provider_error` | 配置/状态/磁盘/服务异常 | 生成报错包 |

---

## 五、关键技术亮点

### 5.1 适配器模式兼容遗留协议

`src/hub/adapters.py` 实现了 3 种旧协议到 `collector/v2` 的透明归一化：

| 采集器 | 旧协议版本 | 适配动作 |
|--------|-----------|----------|
| `wechat` | `v1` | 映射 `doctor` / `sync` / `report` 子命令 |
| `xhs` | 自定义 | 映射 `doctor` / `auth status` / `run daily` |
| `zhihu` | 自定义 | 映射 `status` / `check` / `sync` |

### 5.2 原子写入 + 指数退避

`src/hub/runtime.py` 中的 `atomic_write_text()` 实现：
1. 临时文件命名：`{path.name}.{pid}.{uuid}.tmp`
2. 写入临时文件
3. 原子替换：`tmp.replace(path)`
4. 失败重试 4 次：延迟 `0.05s → 0.1s → 0.2s → 0.4s`

应对 OneDrive 云同步短暂锁定。

### 5.3 12 种密钥脱敏模式

`src/hub/redact.py` 支持：
- `API_KEY`、`Bearer`、`Cookie`、`Authorization`
- URL Query 参数（`?token=`、`?key=`）
- JSON 字段（`"password"`、`"secret"`）
- 环境变量名包含敏感词
- 文件路径中的用户名

编排器在写入 `ops/` 和 `errors/` 前强制脱敏。

### 5.4 跨平台节点互斥锁

| 平台 | 实现 | 锁定方式 |
|------|------|----------|
| Windows | `msvcrt.locking(LK_NBLCK)` | 非阻塞文件锁 |
| macOS | `fcntl.flock(LOCK_NB)` | 非阻塞文件锁 |

锁繁忙时返回退出码 `12`（`lock_busy`），不视为严重错误。

---

## 六、部署与运维

### 6.1 定时任务

#### Windows (`win-cn`)
使用包装脚本 `deploy/windows/run_win_cn.ps1` 隔离环境变量：
```powershell
powershell -ExecutionPolicy Bypass -File deploy\windows\register_task.ps1 \
  -DeliverableRoot "C:\Path\To\90-自动运行" \
  -SyncTime "09:30"
```

日志落盘到 `%LOCALAPPDATA%\collector-hub\logs\`。

#### macOS (`mac-intl`)
拆分为 3 个 `launchd` 任务：
```bash
bash deploy/macos/install_launchd.sh \
  --deliverable-root "/path/to/90-自动运行" \
  --sync-time "06:00" \
  --agg-times "12:00,22:00"
```

- **每日同步**：06:00
- **每日日报**：12:00 和 22:00
- **周日周报**：每周日汇总

### 6.2 双分支发布策略

| 分支 | 用途 | 合并策略 |
|------|------|----------|
| `main` | Mac mini 开发迭代 | 频繁提交 |
| `release/win-prod` | Windows 生产节点 | Mac 端完成第 5 节全量验收后，手动合并推送 |

避免未经验证的代码直接进入 Windows 生产环境。

### 6.3 跨机排障机制

#### Windows → Mac 自动回传
- **节点快照**：`ops/nodes/win-cn/node_profile.json` - 每次运行自动更新
- **脱敏报错包**：`ops/nodes/win-cn/errors/{run_id}_{platform}.json` - 保留最近 30 天或 100 个

#### Mac 端远程诊断
读取 `ops/nodes/win-cn/` 下的文件即可定位故障：
- Python 版本、Git 分支、venv 状态
- 完整 stdout/stderr（已脱敏）
- 退出码、耗时、重试信息

---

## 七、测试与验收

### 7.1 Hub 核心测试（15 个用例）

| 测试类别 | 覆盖内容 |
|----------|----------|
| 适配器归一化 | 3 个采集器的真实 JSON 输出解析 |
| 脱敏机制 | 12 种密钥模式匹配 |
| 时区处理 | UTC 转换与本地时区 |
| 幂等锁 | 节点互斥锁跨平台一致性 |
| VPN 门禁 | 海外 IP 校验与超时处理 |
| 端到端流水 | 完整的运行-报错-汇总流程 |

### 7.2 采集器安全测试

| 采集器 | 测试文件 | 检查内容 |
|--------|----------|----------|
| 微信公众号 | `test_security_hygiene.py` | 禁止硬编码路径、密钥、非标准库依赖 |
| 小红书 | `test_no_pii_leak.py` | 禁止用户路径、收藏 token、凭证泄露 |
| 知乎 | `test_core.py` | 退出码契约、登录态检查 |

### 7.3 验收门禁

合并至 `release/win-prod` 前必跑：
```bash
python3 -B -m compileall -q src tests
PYTHONPATH=src python3 -B -m unittest discover -s tests -v
bash -n deploy/macos/install_launchd.sh
```

---

## 八、使用场景

### 8.1 日常使用

```bash
# 只读体检并回传 node_profile.json
python3 -B -m hub doctor

# 串行执行采集动作（带幂等锁）
python3 -B -m hub run --action sync

# 强制跳过单日幂等锁
python3 -B -m hub run --action sync --force

# 仅重扫本节点交付物并刷新内容资产分片
python3 -B -m hub catalog

# 汇总双端遥测与资产目录（仅 mac-intl 可写）
python3 -B -m hub aggregate

# 校验海外出口 IP 与连通性
python3 -B -m hub vpn-check
```

### 8.2 子命令速查

| 命令 | 说明 |
|------|------|
| `doctor` | 只读体检并回传 `node_profile.json` |
| `run --action {sync,auth,report}` | 串行执行采集动作 |
| `catalog` | 仅重扫本节点交付物并刷新内容资产分片 |
| `aggregate` | 汇总双端遥测与资产目录（默认仅 `mac-intl` 可写） |
| `vpn-check` | 校验海外出口 IP 与连通性 |
| `init-shared-config` | 同步 `layout_map.yaml` 与 `schema_version.md` 到 `03-脚本配置/` |

---

## 九、文档导航

| 文档 / 目录 | 用途说明 |
|-------------|----------|
| [README.md](README.md) | 项目概览、部署指南、子命令速查 |
| [contracts/schema_version.md](contracts/schema_version.md) | 双数据底座版本总清单 |
| [contracts/cli_contract_v2.md](contracts/cli_contract_v2.md) | `collector/v2` 标准动作、退出码、JSON 输出信封 |
| [contracts/content_frontmatter.md](contracts/content_frontmatter.md) | 10 平台采集正文统一 YAML Frontmatter 规范 |
| [contracts/telemetry_ops.schema.json](contracts/telemetry_ops.schema.json) | `ops-run/v1`、`node-profile/v1` 等 JSON Schema |
| [contracts/unified_catalog.schema.json](contracts/unified_catalog.schema.json) | `catalog-item/v1` 统一内容资产目录 JSON Schema |
| [registry/collectors.yaml](registry/collectors.yaml) | 2 节点 + 10 平台采集器唯一注册表 |
| [registry/node.example.yaml](registry/node.example.yaml) | 本机私有配置模板（复制为 `node.local.yaml`） |

---

## 十、EGM 审计评级

根据 2026-12-13 的 EGM (Elephant-Goldfish Model) 深度审计：

**整体评级**：**A-（优秀）**

### 核心优势
- ✅ **代码质量**：A（未发现高危安全漏洞）
- ✅ **架构设计**：A+（契约驱动，适配器模式实现正确）
- ✅ **协作可靠性**：A（单写者分区严格实施）
- ✅ **运维成熟度**：A（零绝对路径硬编码，定时任务脚本安全）
- ✅ **测试覆盖**：A-（15 个核心测试用例全部通过）

### 待改进项
- 🔴 P0（立即修复）：2 个中风险问题（预估 20 分钟）
- 🟡 P1（短期优化）：3 个协作/运维/架构改进（预估 3.5 小时）
- 🟢 P2（中期改进）：8 个低风险优化建议（预估 7.5 小时）

详见 [egm_audit_report.md](egm_audit_report.md) 和 [egm_findings_prioritized.md](egm_findings_prioritized.md)。

---

## 十一、技术栈

| 组件 | 技术选型 | 版本要求 |
|------|----------|----------|
| 编程语言 | Python | ≥ 3.9 |
| 外部依赖 | **零依赖** | 仅标准库 |
| 配置格式 | YAML（自研 `yaml_lite.py`） | 安全子集（禁止对象反序列化） |
| 数据格式 | JSON / JSONL | 标准库 `json` 模块 |
| 文件同步 | OneDrive | 本地常驻（非云端占位符） |
| 定时任务 | Windows 任务计划程序 / macOS launchd | 系统自带 |
| 版本控制 | Git | 双分支发布策略 |

---

## 十二、常见问题

### Q1: 为什么不使用 pip 安装外部依赖？
**A**: 避免跨机环境差异（Windows/macOS 包管理差异），降低部署复杂度，提升可移植性。

### Q2: 如何避免 OneDrive 冲突副本？
**A**: 严格执行单写者分区原则，使用原子写入 + 指数退避，确保「始终保留在此设备上」。

### Q3: 如何新增一个采集器？
**A**: 
1. 在 `collectors/cn/` 或 `collectors/intl/` 下创建新目录
2. 实现 `collector/v2` 契约的 4 个标准动作
3. 在 `registry/collectors.yaml` 中注册
4. 在目标节点创建独立 `.venv` 并完成首次初始化

### Q4: 双分支发布流程具体步骤？
**A**:
1. 在 `main` 分支开发迭代
2. 完成第 5 节全量验收（编译检查 + 15 个测试用例 + Shell 脚本语法）
3. 手动合并 `main` → `release/win-prod`
4. 推送至远程仓库
5. Windows 节点拉取 `release/win-prod` 分支

### Q5: 如何排查 Windows 节点故障？
**A**: 在 Mac 端读取 `ops/nodes/win-cn/` 下的文件：
- `node_profile.json` - 环境快照
- `errors/{run_id}_{platform}.json` - 脱敏报错包

---

**项目创建日期**：约 2026-12-07  
**最后更新日期**：2026-12-13  
**维护者**：Apollo（财务产品专家）
