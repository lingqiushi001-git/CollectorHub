# collector-hub

双节点跨网域（Windows 国内节点 `win-cn` + Mac mini 海外节点 `mac-intl`）统一内容采集编排、运维遥测与交付物内容资产索引中枢。纯 Python ≥ 3.9 标准库实现（零外部依赖），零绝对路径硬编码。

## 1. 核心架构与发布隔离

- **单私有仓多包隔离**：10 个平台（国内：公众号、知乎、小红书、抖音、视频号；海外：YouTube、Quora、X、Instagram、TikTok）共享顶层编排器 `hub/` 与 4 份契约，各采集器保留独立代码目录与独立 `.venv` 虚拟环境。
- **双分支发布隔离**：
  - `main`：Mac mini 开发迭代、优化与修订 Skill 的分支。
  - `release/win-prod`：Windows 生产节点专用的稳定分支。只有 Mac 端验证稳定后才手动合并发布到 `release/win-prod`，保护 Windows 日常线上采集不受开发波动影响。
- **跨机无盲区排障**：Windows 每次运行自动向 `02-运行摘要/内容采集/ops/nodes/win-cn/` 回传环境快照 `node_profile.json` 与脱敏报错包 `errors/*.json`，Mac 端 Agent 可直接读取并精准定位 Windows 问题。

## 2. 零硬编码配置（不入库）

仓库内严禁写入本机绝对路径或密钥。部署时复制模板并按本机实际目录填写：

```bash
cp registry/node.example.yaml registry/node.local.yaml
```

也可直接通过环境变量注入：
- `COLLECTOR_NODE_ID`：`win-cn` 或 `mac-intl`
- `COLLECTOR_DELIVERABLE_ROOT`：指向 OneDrive 共享根下的 `90-自动运行`
- `COLLECTOR_STATE_ROOT`（可选）：覆盖系统默认本机私有状态目录（绝不进 Git 与 OneDrive）
- `COLLECTOR_SCHEDULE_TIME`（可选）：定时窗口（`HH:MM`）

## 3. OneDrive `90-自动运行/` 分区写入规范

- `01-采集产物/`：严格按节点独占写入（国内 5 平台仅 `win-cn` 写；海外 5 平台仅 `mac-intl` 写），存量文件零搬迁零重命名。
- `02-运行摘要/内容采集/`：
  - `ops/`：`nodes/`、`runs/` 按节点分区写入；`snapshot/latest_status.json` 仅由 `mac-intl` 汇总生成。
  - `catalog/`：`shards/` 按节点写入；`unified_catalog.jsonl` 仅由 `mac-intl` 汇总，全部采用相对路径，直接对接未来个人工作台内容看板。
  - `reports/`：`daily/YYYY-MM/YYYY-MM-DD_采集日报.md` 与 `weekly/YYYY-Www_采集周报.md`。
- `03-脚本配置/内容采集/`：仅存放非敏感的 `layout_map.yaml` 与 `schema_version.md`（可通过 `collector-hub init-shared-config` 同步）。

## 4. 常用命令

```bash
# 零安装直接运行（在仓库根目录）
PYTHONPATH=src python3 -B -m hub --node win-cn --deliverable-root "<90-自动运行路径>" doctor
PYTHONPATH=src python3 -B -m hub --node win-cn --deliverable-root "<90-自动运行路径>" run --action sync --dry-run
PYTHONPATH=src python3 -B -m hub --node mac-intl vpn-check
PYTHONPATH=src python3 -B -m hub --node mac-intl --deliverable-root "<90-自动运行路径>" aggregate --weekly
```

## 5. 测试验收

```bash
python3 -B -m compileall -q src tests
PYTHONPATH=src python3 -B -m unittest discover -s tests -v
bash -n deploy/macos/install_launchd.sh
```
