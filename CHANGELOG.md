# 变更日志（collector-hub）

本文档记录 `collector-hub` 顶层编排器及双端部署基础设施的主要变更。

## [0.4.1] - 2026-12-18

### 修复与加固

- **小红书（`xhs-collector` 0.3.1）去点点化核心止血**：
  - 修复图文与视频直抓 `Page.navigate` 异步竞态与全页关键词误判失效的问题，避免跨笔记串内容与正常笔记被误标为永久跳过。
  - 视频直抓优先按 `h264` 与 `480p–720p` 清晰度排序拉流，对齐 `60 MB` 下载与 API 上限；超限视频直接标为 `needs_review` 并清理暂存文件。
  - 队列新增 `queue export --claim` 租约、`queue apply` 已完成幂等跳过、`queue fallback-api` 缺失媒体防降级与最多 3 次重试上限；多模态 API 读文件前先验体积并按模态设置独立超时与指数退避重试。
- **Hub 控制面收口与排序优化**：
  - 将 `xhs` 调整为 `order: 5`（09:30 首位执行），避免前序任务拖慢 10:00 WorkBuddy 窗口。
  - 新增 `hub run --action drain`，将 Windows 11:30 `xhs-fallback` 正式收编进 `hub` 互斥锁、环境变量白名单、`ops/` 遥测、报错包与资产目录分片刷新；修复 `run_win_cn.ps1` 日志分拆、无控制台句柄容错，以及 `register_task.ps1` `-Uninstall` / `-SkipFallback` 清理。
  - 加固 `redact.py` 引号密钥/`Authorization: Token`/列表嵌套与非主盘路径脱敏；`vpn_gate.py` 强制 `https://` 直连并禁用代理/重定向；`catalog.py` 兼容微信尖括号图片并落地 `.manifest.json` 分片完整性校验；`adapters.py` 消除 `exit_code=0` 与失败状态分裂；`aggregator.py` 防止 `lock_busy` 抹除红灯并在日报/周报默认折叠未启用规划平台。
- **知乎（`zhihu-sync-cli`）与运维/CI 对齐**：
  - 区分知乎 `OpenAPIError`（鉴权/限流/网络异常）退出码映射，修复 `rc=3` stdout 脱敏、`urllib`/`curl` 代理与重定向携带 `Authorization` 风险，加固 `build_stem` 路径安全与 UTF-8 字节截断，补全 `zhihu/plugin.json` 版本号。
  - 新增 `deploy/macos/run_mac_intl.sh` 实现 `launchd` 日志按天轮转与 30 天自动清理，默认暂停空转的 `mac-intl` 同步任务；同步 `src/hub/__init__.py` 与 `pyproject.toml` 版本至 `0.4.1`，主仓 CI 接入全量三大采集器测试。

### 升级指引

- **Windows (`win-cn`)**：拉取代码后请重新执行 `deploy\windows\register_task.ps1` 更新 11:30 兜底任务定义（现通过 `hub run --action drain` 调度）。
- **macOS (`mac-intl`)**：拉取代码后请重新执行 `bash deploy/macos/install_launchd.sh --deliverable-root ...` 启用按天轮转日志包装脚本并停用空闲 `sync` 任务。

## [0.4.0] - 2026-12-16

- 小红书采集器去点点化直抓图文/视频、WorkBuddy 队列接力 CLI 与多模态 API 兜底上线。

## [0.2.1] - 2026-12-14

- 修复 Windows PowerShell 5.1 参数传递与 CI 守卫。

## [0.2.0] - 2026-12-13

- 解决初轮 EGM 审计 P0/P1/P2 问题，加固双节点原子写、脱敏与 macOS `launchd` 部署。
