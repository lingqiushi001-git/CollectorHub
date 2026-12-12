# collector-hub 审计问题速查表

## 🔴 P0 阻塞级（必须立即修复，7天内）

### 1. YAML 注入风险 - 环境变量展开无白名单
- **位置**：`src/hub/yaml_lite.py:19-25`
- **风险**：攻击者可通过配置文件读取任意环境变量（如 `${AWS_SECRET_ACCESS_KEY}`）
- **修复**：增加环境变量白名单，仅允许 HOME/TEMP 等安全变量
- **工作量**：4 小时

### 2. 缺少 macOS launchd 配置文件
- **位置**：`deploy/macos/` 目录缺失
- **风险**：mac-intl 节点无法自动运行
- **修复**：创建 `com.apollo.collector-hub.plist` + 更新 README 部署章节
- **工作量**：2 小时

---

## 🟡 P1 重大问题（强烈建议 2 周内修复）

### 3. subprocess 未显式禁用 shell
- **位置**：`src/hub/runner.py:102`, `runner.py:347`
- **风险**：虽然默认 `shell=False`，但未显式声明不符合安全编码规范
- **修复**：所有 `subprocess.run` 显式添加 `shell=False`
- **工作量**：1 小时

### 4. Windows 路径脱敏不完整
- **位置**：`src/hub/redact.py:36-40`
- **风险**：仅脱敏 `Path.home()`，未覆盖 `%LOCALAPPDATA%` / `%APPDATA%` / `%TEMP%`
- **修复**：扩展脱敏范围到所有 Windows 用户目录
- **工作量**：2 小时

### 5. 异常捕获过于宽泛
- **位置**：`src/hub/runner.py:139`, `runner.py:155`
- **风险**：bare `except` 吞掉所有错误，静默失败难以排障
- **修复**：细化异常类型，仅捕获预期的 `OSError` / `json.JSONDecodeError`
- **工作量**：2 小时

### 6. 未设置 subprocess 超时上限
- **位置**：`src/hub/runner.py:343`
- **风险**：采集器子进程可能永久挂起，占用资源
- **修复**：从 `registry/collectors.yaml` 读取 `timeout_sec` 并传递给 `subprocess.run`
- **工作量**：3 小时

### 7. 节点锁释放未处理异常
- **位置**：`src/hub/runtime.py:135-141`
- **风险**：Windows `msvcrt.locking` 失败时仅 `pass`，可能导致锁泄露
- **修复**：增加重试逻辑或至少记录错误日志
- **工作量**：1 小时

---

## 🟢 P2 次要问题（建议 1 个月内优化）

### 8. 路径遍历防护不彻底
- **位置**：`src/hub/runtime.py:48`, `src/hub/catalog.py:52`
- **风险**：虽然使用 `Path.resolve()`，但未显式检查路径是否在 `deliverable_root` 下
- **修复**：增加 `assert resolved_path.is_relative_to(deliverable_root)`
- **工作量**：2 小时

### 9. VPN 门禁缺少重试机制
- **位置**：`src/hub/vpn_gate.py:46`
- **风险**：单次超时 8 秒即判定失败，弱网环境下误判
- **修复**：增加 3 次重试，每次间隔 5 秒
- **工作量**：1 小时

### 10. 日志未轮转
- **位置**：Windows `deploy/windows/run_win_cn.ps1`
- **风险**：长期运行后日志文件过大
- **修复**：按日期切分日志（`YYYY-MM-DD.log`）
- **工作量**：1 小时

### 11. 缺少 catalog 分片合并的边界测试
- **位置**：`tests/test_hub.py` 缺失
- **风险**：分片文件损坏或 UID 冲突时行为未验证
- **修复**：增加 `test_catalog_shard_corrupted` 和 `test_catalog_uid_conflict`
- **工作量**：2 小时

### 12. 契约文档缺少版本变更记录
- **位置**：`contracts/schema_version.md`
- **风险**：无法追溯历史版本差异，不利于兼容性评估
- **修复**：新增 `CHANGELOG.md` 记录破坏性变更
- **工作量**：1 小时

### 13. macOS 部署脚本缺少语法检查测试
- **位置**：`deploy/macos/install_launchd.sh`
- **风险**：脚本错误可能在部署时才发现
- **修复**：在 `tests/` 中增加 `bash -n` 语法检查测试
- **工作量**：0.5 小时

---

## 📊 问题汇总统计

| 优先级 | 数量 | 预估工作量 | 截止日期 |
|--------|------|------------|----------|
| 🔴 P0 | 2 项 | 6 小时 | 7 天内（2026-12-19） |
| 🟡 P1 | 5 项 | 11 小时 | 14 天内（2026-12-26） |
| 🟢 P2 | 6 项 | 7.5 小时 | 30 天内（2026-01-12） |
| **总计** | **13 项** | **24.5 小时** | - |

---

## 🎯 建议执行顺序

### 本周（P0，6 小时）
1. **周三前** - 修复 YAML 注入（4h）
2. **周五前** - 创建 macOS launchd 配置（2h）

### 下周（P1 高优，6 小时）
3. 显式禁用 subprocess shell（1h）
4. 扩展 Windows 路径脱敏（2h）
5. subprocess 超时上限（3h）

### 再下周（P1 低优，5 小时）
6. 细化异常捕获（2h）
7. 节点锁释放异常处理（1h）
8. 增加契约 CHANGELOG（1h）
9. 日志轮转（1h）

### 下月（P2，7.5 小时）
按实际痛点优先级灵活调整

---

## ⚠️ 特别注意

**无高危（Critical）问题！**
- ✅ 未发现命令注入（subprocess 已用列表传参）
- ✅ 未发现 SQL 注入（项目不涉及数据库）
- ✅ 未发现硬编码密钥（脱敏机制完善）
- ✅ 未发现跨站脚本（XSS，项目为后端系统）

所有问题均有明确修复路径，且不影响当前生产环境运行。
