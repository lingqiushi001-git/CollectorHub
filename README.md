# collector-hub

双节点跨网域（Windows 国内节点 `win-cn` + Mac mini 海外节点 `mac-intl`）统一内容采集编排、运维遥测与内容资产索引中枢。纯 Python ≥ 3.9 标准库实现（零外部依赖），零绝对路径硬编码。

> **单写者分区 + 单端汇总原则**：OneDrive 对多机并发写同一文件极易产生冲突副本，因此 `01-采集产物/`、`ops/nodes/`、`ops/runs/` 与 `catalog/shards/` 严格按节点分区独占写入；`latest_status.json`、`unified_catalog.jsonl` 与日报/周报默认仅由 `mac-intl` 单端汇总生成。

---

## 1. 文档与契约导航

| 文档 / 目录 | 用途说明 |
| :--- | :--- |
| [contracts/schema_version.md](contracts/schema_version.md) | 双数据底座（`ops/` 运维监控 + `catalog/` 内容资产）版本总清单 |
| [contracts/cli_contract_v2.md](contracts/cli_contract_v2.md) | `collector/v2` 标准动作、退出码、JSON 输出信封与脱敏红线 |
| [contracts/content_frontmatter.md](contracts/content_frontmatter.md) | 10 平台采集正文统一 YAML Frontmatter 规范 |
| [contracts/telemetry_ops.schema.json](contracts/telemetry_ops.schema.json) | `ops-run/v1`、`node-profile/v1`、`error-bundle/v1`、`latest-status/v1` JSON Schema |
| [contracts/unified_catalog.schema.json](contracts/unified_catalog.schema.json) | `catalog-item/v1` 统一内容资产目录 JSON Schema |
| [registry/collectors.yaml](registry/collectors.yaml) | 2 节点 + 10 平台采集器唯一注册表 |
| [registry/node.example.yaml](registry/node.example.yaml) | 本机私有配置模板（复制为 `node.local.yaml`，严禁入库） |

---

## 2. 10 平台接入现状与 Monorepo 架构

本仓库采用**彻底 Monorepo 单仓多包隔离**：10 个平台共享顶层编排器 `src/hub/` 与 `contracts/` 契约，各采集器保留独立代码目录与独立 `.venv` 虚拟环境。

| 平台 | ID | 所属节点 | 适配器 | 当前状态 | 源码目录（相对仓库根） |
| :--- | :--- | :--- | :--- | :--- | :--- |
| 微信公众号 | `wechat` | `win-cn` | `wechat` | ✅ 已接入 | `collectors/cn/wechat` |
| 知乎 | `zhihu` | `win-cn` | `zhihu` | ✅ 已接入 | `collectors/cn/zhihu` |
| 小红书 | `xhs` | `win-cn` | `xhs` | ✅ 已接入 | `collectors/cn/xhs` |
| 抖音 | `douyin` | `win-cn` | `generic_v2` | ⚪ 规划中 | `collectors/cn/douyin` |
| 微信视频号 | `channels` | `win-cn` | `generic_v2` | ⚪ 规划中 | `collectors/cn/channels` |
| YouTube / Quora / X / Instagram / TikTok | `youtube` 等 5 项 | `mac-intl` | `generic_v2` | ⚪ 规划中 | `collectors/intl/<id>` |

### 双分支发布与跨机排障
- **双分支发布隔离**：`main` 用于 Mac mini 开发迭代；Windows 生产节点仅签出 `release/win-prod`。Mac 端完成第 5 节全量验收后，再手动合并推送至 `release/win-prod`。
- **跨机无盲区排障**：`win-cn` 每次运行自动向 `02-运行摘要/内容采集/ops/nodes/win-cn/` 回传环境快照 `node_profile.json` 与脱敏报错包 `errors/<run_id>_<platform>.json`（自动保留最近 30 天/100 个），Mac 端可直接读取定位故障。

---

## 3. 从零部署与存量接管指南

### 前置条件（双机必做）
1. **OneDrive 本地常驻**：在 Windows 与 Mac 的 OneDrive 中，将共享根目录 `90-自动运行` 设为**「始终保留在此设备上」**，避免云端占位符导致写入失败。
2. **Python ≥ 3.9**：确认终端可执行 `python3 --version`（macOS）或 `python --version`（Windows）。

### 步骤 A：本机私有配置（零硬编码，配置不入库）
配置优先级从高到低：`CLI 参数` > `环境变量` > `registry/node.local.yaml`（或 `COLLECTOR_HUB_CONFIG`）。

```bash
cp registry/node.example.yaml registry/node.local.yaml
```
编辑 `registry/node.local.yaml`（Windows 路径请用单引号 `'C:\Users\...\90-自动运行'` 或正斜杠 `C:/Users/.../90-自动运行`，避免双引号反斜杠转义）：
- `node_id`：国内 Windows 填 `"win-cn"`，海外 Mac mini 填 `"mac-intl"`。
- `deliverable_root`：填写本机 OneDrive 下 `90-自动运行` 的绝对路径。

也可直接用环境变量注入：`COLLECTOR_NODE_ID`、`COLLECTOR_DELIVERABLE_ROOT`、`COLLECTOR_STATE_ROOT`（可选）、`COLLECTOR_SCHEDULE_TIME`（可选）。

### 步骤 B：为国内 3 个采集器创建独立 `.venv` 并完成存量接管（仅 `win-cn`）
`collector-hub` 会自动将 3 个采集器的运行态隔离在 `<state_root>/profiles/<id>`（Windows 默认为 `%LOCALAPPDATA%\collector-hub\profiles\<id>`）：

1. **创建各采集器独立虚拟环境**（在各自目录 `collectors/cn/<id>` 下执行）：
   ```powershell
   # 以知乎为例（wechat / xhs 同理）
   cd collectors\cn\zhihu
   py -3 -m venv .venv
   .\.venv\Scripts\python.exe -m pip install --upgrade pip
   .\.venv\Scripts\python.exe -m pip install -e .
   ```
2. **完成首次初始化与登录/接管**（注意注入对应隔离状态目录）：
   - **微信公众号（`wechat`）**：配置 `WECHAT_COLLECTOR_HOME=%LOCALAPPDATA%\collector-hub\profiles\wechat` 与 `WECHAT_COLLECTOR_DATA_DIR=<90-自动运行>\01-采集产物\公众号`，执行 `init`、`subscribe add`（及存量 `import-legacy`）。
   - **知乎（`zhihu`）**：配置用户环境变量 `ZHIHU_ACCESS_SECRET`，务必显式传入独立配置文件 `--config %LOCALAPPDATA%\collector-hub\profiles\zhihu\config.json --state-dir %LOCALAPPDATA%\collector-hub\profiles\zhihu --output-dir <90-自动运行>\01-采集产物\知乎` 执行 `init` 与 `login`（若需覆盖既有配置须加 `--force`）。
   - **小红书（`xhs`）**：配置 `XHS_HOME=%LOCALAPPDATA%\collector-hub\profiles\xhs`、`XHS_OUTPUT_DIR=<90-自动运行>\01-采集产物\小红书`、`XHS_LAYOUT=custom`（并在配置中映射存量四路径）及 `XHS_LLM_*`，依次执行 `init` -> `repair --what reconcile --apply` -> `auth login`。

### 步骤 C：首跑验收与注册定时任务
1. **方式一（零安装直接运行）**：在仓库根目录执行 `PYTHONPATH=src python3 -B -m hub ...`。
2. **方式二（可编辑安装 CLI）**：执行 `python3 -m pip install -e .` 后可直接运行 `collector-hub ...`。
> 说明：`collector-hub` 为 Monorepo 编排器，运行时须定位仓库内的 `registry/` 与 `collectors/cn/`，仅支持在仓库根目录直接运行或 `pip install -e .` 可编辑安装；Windows 若在独立 `.venv` 外直接运行采集器或测试，请先执行 `pip install tzdata`。

**首跑验收（按端复制）**：
- **Windows (`win-cn`, PowerShell)**：
  ```powershell
  $env:PYTHONPATH = "src"
  python -B -m hub --node win-cn doctor
  python -B -m hub --node win-cn run --action sync --dry-run
  ```
  > 注：`zhihu` 的 Hub `--dry-run` 预演已降级为只读 `status --json`，不会修改台账与队列状态。

- **macOS (`mac-intl`, Bash/Zsh)**：
  ```bash
  PYTHONPATH=src python3 -B -m hub --node mac-intl init-shared-config
  PYTHONPATH=src python3 -B -m hub --node mac-intl vpn-check
  PYTHONPATH=src python3 -B -m hub --node mac-intl aggregate
  ```

**常见退出码速查**：`0` 成功/无新增、`10` 需重新登录授权、`11` 环境或 VPN 门禁未就绪、`12` 锁忙跳过、`40` 部分成功/仍有积压、`50` 配置或 `--platform` 参数非法、`52` 持久化写入失败、`53` 采集器协议或未知异常。

**注册定时任务**：
- **Windows (`win-cn`)**：使用包装脚本隔离环境变量并记录日志到 `%LOCALAPPDATA%\collector-hub\logs\`：
  ```powershell
  powershell -ExecutionPolicy Bypass -File deploy\windows\register_task.ps1 -DeliverableRoot "C:\Path\To\90-自动运行" -SyncTime "09:30"
  ```
- **macOS (`mac-intl`)**：拆分为每日同步、每日日报、周日周报 3 个 `launchd` 任务：
  ```bash
  bash deploy/macos/install_launchd.sh --deliverable-root "/path/to/90-自动运行" --sync-time "06:00" --agg-times "12:00,22:00"
  ```

---

## 4. 子命令速查

| 命令 | 说明 |
| :--- | :--- |
| `python3 -B -m hub doctor [--platform <id>]` | 只读体检并回传 `node_profile.json` |
| `python3 -B -m hub run --action {sync,auth,report} [--dry-run] [--force] [--platform <id>]` | 串行执行采集动作；`--force` 可跳过单日幂等锁 |
| `python3 -B -m hub catalog [--platform <id>]` | 仅重扫本节点交付物并刷新内容资产分片 |
| `python3 -B -m hub aggregate [--weekly] [--allow-non-aggregator]` | 汇总双端遥测与资产目录（默认仅 `mac-intl` 可写） |
| `python3 -B -m hub vpn-check` | 校验海外出口 IP 与连通性 |
| `python3 -B -m hub init-shared-config` | 同步 `layout_map.yaml` 与 `schema_version.md` 到 `03-脚本配置/内容采集/` |

---

## 5. 测试验收（合并至 `release/win-prod` 前必跑）

```bash
python3 -B -m compileall -q src tests
PYTHONPATH=src python3 -B -m unittest discover -s tests -v
bash -n deploy/macos/install_launchd.sh
```
