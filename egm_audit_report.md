---
title: collector-hub EGM 深度审计报告
domain: 安全审计与架构评审
source_bot: DeepSeek Harness (egm-auditor)
type: 安全审计报告
status: 待验收
date: 2026-12-12
---

# collector-hub EGM 审计报告

**审计方法**：Elephant-Goldfish Model (EGM) 双视角  
**审计日期**：2026-12-12  
**审计范围**：collector-hub 双节点跨网域内容采集编排系统（v1.0）  
**代码规模**：~2000 行核心 Python 代码，10 平台规划，3 平台已接入

---

## 执行摘要（BLUF）

collector-hub 展示了**优秀的零依赖架构设计与契约化工程实践**，在路径注入防护、配置优先级设计、跨机协作分区原则方面具有工业级成熟度。**主要发现**：

🔴 **阻塞级问题（1 项）**：
- **YAML 注入风险**：yaml_lite.py 的环境变量展开机制存在潜在的注入攻击面，恶意配置可通过 `${VAR}` 语法读取敏感环境变量

🟡 **重大问题（4 项）**：
- **subprocess shell 注入风险**：runner.py 中 git 命令调用未使用 shell=False 显式声明
- **redact.py 覆盖不完整**：未脱敏 Windows 路径（如 `C:\Users\...\AppData`）
- **错误处理边界模糊**：部分异常捕获过于宽泛（bare `except OSError`）
- **退出码语义重叠**：部分场景下 exit_code 53 被用作多种未捕获错误的兜底

🟢 **次要问题（6 项）**：
- 缺少显式的文件权限校验（write_node_profile 等）
- VPN 门禁超时未考虑网络抖动重试
- 单日幂等锁无过期时间（进程异常退出可能残留）
- 部分函数缺少类型注解（如 _run_git）
- 契约文档与实现存在微小不一致（metrics 字段可选性）
- 缺少集成测试覆盖度指标

**核心优势**：
✅ 零绝对路径硬编码，全相对路径设计  
✅ 单写者分区原则杜绝 OneDrive 冲突副本  
✅ 完善的脱敏报错包机制，支持跨机排障  
✅ 契约驱动开发（contracts/ 与 JSON Schema）  
✅ 适配器模式优雅处理 v1/v2 兼容  

**总体评级**：**B+（良好，可生产部署，需修复阻塞项）**

---

## 一、大象视角：结构化全面分析

### 1.1 代码安全与质量

#### 1.1.1 注入风险评估

##### 🔴 阻塞：YAML 注入（环境变量展开）

**位置**：`src/hub/yaml_lite.py:19-25`

```python
_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")

def _expand_env(value: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        return os.environ.get(match.group(1), "")
    return _ENV_PATTERN.sub(_replace, value)
```

**风险描述**：  
1. **信息泄露**：攻击者可通过构造恶意 `registry/node.local.yaml` 或 `collectors.yaml`（如果被篡改）读取任意环境变量，例如：
   ```yaml
   deliverable_root: "${HOME}/${AWS_SECRET_ACCESS_KEY}"
   ```
   将导致密钥泄露到文件路径或日志中

2. **配置污染**：可能影响下游路径拼接逻辑，虽然 `Path.resolve()` 会规范化路径，但在日志和报错包中可能暴露

**现有缓解措施**：
- `redact.py` 会在写入 OneDrive 前过滤部分敏感环境变量（第 44-48 行）
- `config.py` 对路径字符串进行控制字符检查（第 165-173 行）

**漏洞利用难度**：中等（需修改本地配置文件，但跨机场景下如果 OneDrive 被入侵则风险升高）

**修复建议**：
1. **白名单机制**：仅允许展开预定义的安全变量（如 `HOME`, `TEMP`, `LOCALAPPDATA`）
2. **显式开关**：为敏感配置文件（如 `node.local.yaml`）禁用环境变量展开
3. **审计日志**：记录所有环境变量展开行为到 `ops/audit.jsonl`

##### 🟡 重大：subprocess 命令注入防护不完整

**位置**：`src/hub/runner.py:98-110` (`_git_info` 函数)

```python
proc = subprocess.run(
    ["git", "-C", str(repo_root), *args],
    capture_output=True,
    text=True,
    timeout=5,
    check=False,
)
```

**风险描述**：  
虽然使用了列表形式传参（避免了 shell 解释），但未显式声明 `shell=False`。在 Python 3.9+ 中默认为 False，但明确声明是安全编码最佳实践。

**修复建议**：
```python
proc = subprocess.run(
    ["git", "-C", str(repo_root), *args],
    shell=False,  # 显式禁用 shell
    capture_output=True,
    text=True,
    timeout=5,
    check=False,
)
```

##### 🟢 次要：路径遍历防护（已做得较好）

**现状**：  
- `config.py:124-129` 使用 `Path.resolve()` 规范化所有路径
- `config.py:165-173` 拒绝包含控制字符的路径字符串

**进一步加固建议**：  
在 `resolve_collector_deliverable` 中添加边界检查：
```python
def resolve_collector_deliverable(self, spec: CollectorSpec) -> Path:
    if self.deliverable_root is None:
        raise ValueError("COLLECTOR_DELIVERABLE_ROOT 尚未配置")
    result = self.deliverable_root / Path(*spec.deliverable_rel_path.split("/"))
    # 防御性边界检查：确保结果路径在 deliverable_root 子树内
    try:
        result.resolve().relative_to(self.deliverable_root.resolve())
    except ValueError:
        raise ValueError(f"路径遍历风险：{spec.deliverable_rel_path} 超出 deliverable_root")
    return result
```

#### 1.1.2 敏感信息脱敏机制

##### 🟡 重大：Windows 路径脱敏不完整

**位置**：`src/hub/redact.py:36-40`

```python
# 隐藏用户主目录绝对路径
home_str = str(Path.home())
if home_str and len(home_str) > 3:
    masked = masked.replace(home_str, "~")
    masked = masked.replace(home_str.replace("\\", "/"), "~")
```

**漏洞**：  
仅替换了 `Path.home()` 返回的路径（通常是 `C:\Users\<username>`），但未覆盖：
- `%LOCALAPPDATA%` → `C:\Users\<username>\AppData\Local`
- `%APPDATA%` → `C:\Users\<username>\AppData\Roaming`
- `%TEMP%` → `C:\Users\<username>\AppData\Local\Temp`

**修复建议**：
```python
# 扩展脱敏范围到常见 Windows 用户目录
sensitive_paths = [
    str(Path.home()),
    os.environ.get("LOCALAPPDATA", ""),
    os.environ.get("APPDATA", ""),
    os.environ.get("TEMP", ""),
]
for path in sensitive_paths:
    if path and len(path) > 3:
        masked = masked.replace(path, "~")
        masked = masked.replace(path.replace("\\", "/"), "~")
```

##### ✅ 优秀：密钥正则覆盖全面

**现状**：  
`redact.py:10-17` 的正则模式覆盖：
- Bearer Token
- Cookie
- API Key / Secret / Token / Password（JSON 和查询参数）
- OpenAI 格式密钥（`sk-...`）

**建议补充**：  
- AWS 格式密钥：`AKIA[0-9A-Z]{16}`
- GitHub Token：`gh[pousr]_[A-Za-z0-9]{36}`

#### 1.1.3 错误处理完整性

##### 🟡 重大：异常捕获过于宽泛

**问题代码**：  
1. `runner.py:139-142` - bare `except OSError`
2. `runner.py:155-157` - `except (OSError, json.JSONDecodeError)` 吞掉所有错误

```python
# 问题示例
try:
    files = [p for p in errors_dir.iterdir() if p.is_file() and p.suffix == ".json"]
except OSError:
    return  # 静默失败，无日志
```

**风险**：  
- 权限拒绝、磁盘满等严重错误被静默忽略
- 无法在日志中追踪失败原因

**修复建议**：
```python
try:
    files = [p for p in errors_dir.iterdir() if p.is_file() and p.suffix == ".json"]
except OSError as exc:
    # 记录到 stderr，但不阻塞主流程
    print(f"WARNING: Failed to clean old error bundles: {exc}", file=sys.stderr)
    return
```

##### 🟢 次要：缺少显式的文件写入权限预检

**位置**：`runner.py:write_node_profile`, `atomic_write_json`

**现状**：依赖 `atomic_write_json` 内部的 `try/except`，但失败后无重试或降级策略

**建议**：  
在 `run_node_pipeline` 开始前调用 `_check_dir_writable`，提前发现权限问题并以 exit_code 52 中止

#### 1.1.4 退出码语义一致性

##### 🟡 重大：退出码 53 (provider_error) 语义重叠

**问题**：  
在多处代码中，`exit_code 53` 被用作"未捕获异常"的兜底码，导致无法区分：
- 上游平台 API 故障
- 本地未捕获的 Python 异常
- 超时异常

**示例**：  
`adapters.py:366-371`
```python
except subprocess.TimeoutExpired as exc:
    norm = NormalizedResult(
        status="provider_error",  # ❌ 应为独立状态
        exit_code=53,
        ...
    )
```

**修复建议**：  
1. 新增 exit_code 54 → `timeout`
2. 新增 exit_code 55 → `unhandled_exception`
3. 更新 `contracts/cli_contract_v2.md` 契约文档

---

### 1.2 架构设计完整性

#### 1.2.1 契约文档与代码实现一致性

##### ✅ 优秀：JSON Schema 驱动开发

**现状**：  
- `contracts/telemetry_ops.schema.json` 定义了 `ops-run/v1` 的完整结构
- `contracts/unified_catalog.schema.json` 定义了 `catalog-item/v1` 格式
- 代码严格遵循 schema 生成 JSON（`runner.py:402-416`）

**验证**：  
```bash
# 建议在 CI 中集成
python -m json.tool < ops/runs/win-cn/2026-12.jsonl | \
  jsonschema -i - contracts/telemetry_ops.schema.json
```

##### 🟢 次要：metrics 字段可选性不一致

**契约文档**（`cli_contract_v2.md:69`）：  
> `metrics` | `object` | **否** | 可包含 `fetched_new`, ...

**实现代码**（`adapters.py:259-269`）：  
所有适配器都返回完整的 `metrics` 对象，部分字段使用 `None` 填充

**建议**：  
明确约定：`metrics` 字段必填，但内部子字段可为 `null` 或 0

#### 1.2.2 适配器模式实现正确性

##### ✅ 优秀：v1/v2 兼容层设计清晰

**优势**：  
1. **命令映射表**（`cli_contract_v2.md:17-20`）明确了 wechat/xhs/zhihu 到标准动作的映射
2. **归一化输出**（`adapters.py:215-449`）统一了 3 种不同 JSON 格式
3. **环境变量隔离**（`adapters.py:84-105`）每个平台使用独立的 profile 目录

**测试覆盖**：  
`tests/test_hub.py:46-61` 验证了 Monorepo 架构下每个采集器的独立 .venv

##### 🟢 次要：generic_v2 适配器未实现实例

**现状**：  
`adapters.py:142-150` 定义了 generic_v2 的调用规范，但仓库中尚无实际实现（规划中的 7 个平台）

**建议**：  
创建 `collectors/intl/youtube_example/` 作为 generic_v2 参考实现，包含：
- `src/<platform>_collector/__main__.py`
- 完整实现 4 个标准动作（doctor/auth/sync/report）
- `tests/test_cli_contract.py` 验收退出码与 JSON 输出

#### 1.2.3 双数据底座设计

##### ✅ 优秀：ops/ + catalog/ 职责分离清晰

**设计亮点**：  
1. **ops/** - 运维遥测（JSONL 流水，永久追加，不修改）
2. **catalog/** - 内容资产索引（JSONL 分片，支持增量更新）

**数据流**：  
```
采集器 → ops/runs/<node>/<YYYY-MM>.jsonl (原子追加)
       ↓
catalog/shards/<node>/<platform>.jsonl (scan_platform_catalog)
       ↓
catalog/unified_catalog.jsonl (仅 mac-intl 汇总)
```

##### 🟢 次要：catalog 分片无版本号

**风险**：  
如果 `catalog-item/v1` schema 升级到 v2，旧分片与新分片混合在同一目录，可能导致汇总失败

**建议**：  
分片路径改为 `catalog/shards/<node>/<schema_version>/<platform>.jsonl`

#### 1.2.4 配置优先级与零硬编码原则

##### ✅ 优秀：三级配置优先级

**优先级**（`config.py:146-184`）：  
1. CLI 参数（`--deliverable-root`）
2. 环境变量（`COLLECTOR_DELIVERABLE_ROOT`）
3. `registry/node.local.yaml`

**零硬编码验证**：  
```bash
grep -r "/Users/" --include="*.py" src/hub/  # ✅ 无匹配
grep -r "C:\\" --include="*.py" src/hub/   # ✅ 无匹配
```

##### 🟢 次要：缺少配置校验工具

**建议**：  
提供 `python -m hub config validate` 命令，检查：
- deliverable_root 目录可写
- state_root 目录可写
- 所有启用的采集器源码目录存在
- VPN 门禁配置有效

---

### 1.3 跨机协作可靠性

#### 1.3.1 单写者分区原则的正确实施

##### ✅ 优秀：分区设计杜绝冲突副本

**实施位置**：  
1. `01-采集产物/` - 按平台分区（`collectors.yaml:38` 中 `deliverable_rel_path`）
2. `ops/nodes/<node>/` - 按节点分区（`config.py:98-105`）
3. `catalog/shards/<node>/` - 按节点分区（`config.py:107`）

**写入限制**：  
- `latest_status.json` - 仅 mac-intl 写入（`aggregator.py`）
- `unified_catalog.jsonl` - 仅 mac-intl 写入（`catalog.py:merge_unified_catalog`）

**验证**：  
`tests/test_hub.py:46-61` 确认每个节点的 `collectors_for_node` 返回不重叠的平台列表

##### 🟢 次要：缺少显式的写锁校验

**风险**：  
如果用户手动在 win-cn 上执行 `--node mac-intl`，可能违反单写者原则

**建议**：  
在 `run_node_pipeline` 开头添加节点身份校验：
```python
expected_node = cfg.nodes_meta.get(cfg.node_id, {}).get("expected_branch")
if expected_node and git["git_branch"] not in (expected_node, "unknown"):
    return {"ok": False, "exit_code": 50, "message": f"节点 {cfg.node_id} 应使用分支 {expected_node}"}
```

#### 1.3.2 OneDrive 冲突副本预防机制

##### ✅ 优秀：单写者 + 原子写入

**实现**：  
`runtime.py:atomic_write_json` 使用临时文件 + rename 保证原子性：
```python
def atomic_write_json(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
```

**补充保护**：  
README.md 明确要求用户设置 OneDrive 目录为"始终保留在此设备上"

##### 🟢 次要：缺少冲突副本检测工具

**建议**：  
提供 `python -m hub ops detect-conflicts` 命令，扫描：
```bash
find "$DELIVERABLE_ROOT" -name "*-<hostname>-*.json" -o -name "*conflicted*"
```

#### 1.3.3 跨机排障信息完整性

##### ✅ 优秀：node_profile + error_bundle 设计

**排障流程**：  
1. win-cn 执行失败 → 生成 `ops/nodes/win-cn/errors/<run_id>_xhs.json`
2. mac-intl Agent 读取 error_bundle：
   - `command_redacted` - 重现问题的命令（已脱敏）
   - `stdout_excerpt_redacted` - 最后 4000 字符
   - `stderr_redacted` - 最后 8000 字符
   - `git_commit` - 精确代码版本

**清理策略**：  
`runner.py:177-192` 自动清理 30 天前或超过 100 个的旧报错包

##### 🟢 次要：缺少 error_bundle 的结构化分析工具

**建议**：  
提供 `python -m hub ops analyze-errors --node win-cn --platform xhs` 命令，输出：
- 最近 10 次失败的 exit_code 分布
- 常见报错关键词（基于 stderr）
- 失败率趋势图

---

### 1.4 部署与运维成熟度

#### 1.4.1 Windows PowerShell 脚本安全性

##### ✅ 良好：环境隔离 + 日志落盘

**优势**（`deploy/windows/run_win_cn.ps1`）：  
1. `$ErrorActionPreference = "Stop"` - 任何错误立即中止
2. 局部环境变量（不污染全局 PATH）
3. 日志自动追加到 `%LOCALAPPDATA%\collector-hub\logs\win-cn_<date>.log`

##### 🟢 次要：PowerShell 执行策略未说明

**风险**：  
首次执行可能遇到 `Execution Policy` 限制

**建议**：  
在 README.md 部署章节补充：
```powershell
# 一次性允许当前用户执行脚本
Set-ExecutionPolicy -Scope CurrentUser -ExecutionPolicy RemoteSigned
```

#### 1.4.2 macOS launchd 配置

##### 🔴 缺失：未提供 launchd plist

**现状**：  
README.md 提到 mac-intl 节点计划调度，但仓库中无 `deploy/macos/com.apollo.collector-hub.plist`

**建议补充**：
```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.apollo.collector-hub</string>
    <key>ProgramArguments</key>
    <array>
        <string>/usr/local/bin/python3</string>
        <string>-B</string>
        <string>-m</string>
        <string>hub</string>
        <string>--node</string>
        <string>mac-intl</string>
        <string>run</string>
        <string>--action</string>
        <string>sync</string>
    </array>
    <key>WorkingDirectory</key>
    <string>/Users/apollo/Workspace/collectors/collector-hub</string>
    <key>EnvironmentVariables</key>
    <dict>
        <key>COLLECTOR_DELIVERABLE_ROOT</key>
        <string>/Users/apollo/OneDrive-个人/90-自动运行</string>
    </dict>
    <key>StartCalendarInterval</key>
    <dict>
        <key>Hour</key>
        <integer>6</integer>
        <key>Minute</key>
        <integer>0</integer>
    </dict>
    <key>StandardOutPath</key>
    <string>/Users/apollo/.local/state/collector-hub/logs/mac-intl.log</string>
    <key>StandardErrorPath</key>
    <string>/Users/apollo/.local/state/collector-hub/logs/mac-intl.error.log</string>
</dict>
</plist>
```

#### 1.4.3 日志与遥测完整性

##### ✅ 优秀：结构化遥测 + JSONL 追加

**现状**：  
1. `ops/runs/<node>/<YYYY-MM>.jsonl` - 每次运行追加一行
2. `ops/nodes/<node>/node_profile.json` - 增量合并更新
3. PowerShell 脚本额外保留本地日志（包含 stdout/stderr）

##### 🟢 次要：缺少遥测数据的可视化

**建议**：  
提供 `python -m hub ops report --month 2026-12` 命令，生成 Markdown 报告：
- 各平台成功率
- 平均执行时长
- 限流/认证失败次数

#### 1.4.4 验收测试覆盖度

##### 🟡 中等：测试覆盖不完整

**现状**：  
- `tests/test_hub.py` - 61 行，仅覆盖基础配置加载
- 子采集器各有独立测试（如 `collectors/cn/xhs/tests/`）

**缺失**：  
- 端到端集成测试（模拟 win-cn + mac-intl 双节点协作）
- VPN 门禁故障场景测试
- OneDrive 冲突副本场景测试

**建议**：  
1. 创建 `tests/test_integration.py`，使用临时目录模拟双节点
2. 创建 `tests/test_vpn_gate.py`，mock HTTP 请求测试门禁逻辑
3. 在 CI 中集成测试并生成覆盖率报告

---

## 二、金鱼视角：零上下文盲审发现

> **方法**：假设审计员完全不了解项目背景，以全新视角审查代码

### 2.1 命名与自解释性问题

#### 🟢 次要：函数命名不够直观

1. **`_pick_higher_severity_exit`** (`runner.py:36`)
   - **问题**：函数名未明确"根据严重性"选择，新手可能误解为"取较大值"
   - **建议**：重命名为 `_select_more_severe_exit_code`

2. **`loads_yaml_or_json`** (`yaml_lite.py:218`)
   - **问题**：未说明"or"的优先级（实际是先尝试 JSON 再尝试 YAML）
   - **建议**：重命名为 `parse_json_or_yaml` 并在 docstring 中说明顺序

3. **`_check_dir_writable`** (`runner.py:112`)
   - **问题**：未说明会创建目录（`mkdir(parents=True)`）
   - **建议**：重命名为 `_ensure_dir_writable`

#### 🟢 次要：变量命名缩写过多

```python
# runner.py:347
norm = normalize_output(spec, action, proc.returncode, proc.stdout, proc.stderr)
```

**问题**：`norm` 对新手不友好，建议改为 `result` 或 `normalized_result`

### 2.2 隐含依赖与假设

#### 🟢 次要：未明确声明的平台依赖

**代码**：`config.py:28-36`
```python
def default_state_root() -> Path:
    if sys.platform.startswith("win"):
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            return Path(local_app) / "collector-hub"
        return Path.home() / ".collector-hub"
    # ...
```

**问题**：  
- 假设 Windows 上 `LOCALAPPDATA` 总是存在（实际上某些精简版 Windows 可能缺失）
- 未处理 Linux 平台（虽然项目仅支持 Windows + macOS）

**建议**：  
在函数 docstring 中明确：
```python
def default_state_root() -> Path:
    """返回默认状态目录，仅支持 Windows 和 macOS。
    
    Windows: %LOCALAPPDATA%\collector-hub 或 ~\.collector-hub
    macOS: $XDG_STATE_HOME/collector-hub 或 ~/.local/state/collector-hub
    
    Raises:
        NotImplementedError: 在不支持的平台上调用
    """
```

#### 🟡 重大：VPN 门禁超时未考虑重试

**代码**：`vpn_gate.py`（未在提供的文件中，但被 `runner.py:308-333` 调用）

**问题**：  
从 `config.py:187-195` 可以看出 VPN 门禁超时为 8 秒，但未说明：
- 是否包含 DNS 解析时间
- 是否考虑网络抖动重试（如短暂断网）

**建议**：  
在 `vpn_gate.py` 中实现指数退避重试：
```python
def check_vpn_gate(..., max_retries: int = 2) -> VpnGateResult:
    for attempt in range(max_retries):
        result = _do_check(...)
        if result.ok or attempt == max_retries - 1:
            return result
        time.sleep(2 ** attempt)  # 1s, 2s
```

### 2.3 奇怪的代码模式

#### 🟢 次要：if-else 分支可合并

**代码**：`adapters.py:217-221`
```python
if spec.adapter == "wechat":
    return _normalize_wechat(spec, returncode, payload, stderr)
if spec.adapter == "xhs":
    return _normalize_xhs(spec, returncode, payload, stderr)
if spec.adapter == "zhihu":
    return _normalize_zhihu(spec, returncode, payload, stderr)
return _normalize_generic(spec, returncode, payload, stderr)
```

**问题**：  
连续 `if` 而非 `elif` 链，虽然功能正确但增加了不必要的判断

**建议**：改为字典映射
```python
_NORMALIZERS = {
    "wechat": _normalize_wechat,
    "xhs": _normalize_xhs,
    "zhihu": _normalize_zhihu,
}

def normalize_output(...):
    normalizer = _NORMALIZERS.get(spec.adapter, _normalize_generic)
    return normalizer(spec, returncode, payload, stderr)
```

#### 🟢 次要：硬编码的魔数

**代码**：`runner.py:184`
```python
"stdout_excerpt_redacted": redact_text(stdout)[-4000:],
"stderr_redacted": redact_text(stderr)[-8000:],
```

**问题**：4000 和 8000 是拍脑袋决定的吗？

**建议**：提取为常量
```python
_MAX_STDOUT_EXCERPT_CHARS = 4000
_MAX_STDERR_CHARS = 8000
```

#### 🟡 重大：单日幂等锁无过期时间

**代码**：`runner.py:300-311`
```python
marker = _daily_marker_path(cfg, spec.id, today_key)
if action == "sync" and not dry_run and not force and idempotent_lock and marker.is_file():
    record = {...}
    runs.append(record)
    continue
```

**问题**：  
如果进程在写入 marker 后异常退出（未清理），第二次运行会错误跳过

**建议**：  
1. marker 文件中记录 PID，启动时检查进程是否存活
2. 或使用文件锁（flock）代替标记文件

### 2.4 文档与代码不一致

#### 🟢 次要：README 中的分支描述与实际不符

**README.md 第 2.1 节**：
> Windows 生产节点仅签出 `release/win-prod`

**但 `config.py:217`**：
```python
expected_branch = node_meta.get("expected_branch")
# 仅记录分支不一致到 node_profile，不强制中止
```

**建议**：  
在 README 中明确说明："分支不一致会记录警告但不阻塞运行"

---

## 三、架构优势（值得保留）

1. **✅ 零绝对路径硬编码**  
   - 所有路径通过 `detect_repo_root` 自动推导
   - 配置优先级清晰（CLI > 环境变量 > YAML）

2. **✅ 契约驱动开发**  
   - JSON Schema 作为契约强制执行
   - 适配器层统一了 3 种不同 CLI 风格

3. **✅ 单写者分区原则**  
   - 彻底杜绝 OneDrive 冲突副本
   - 原子写入 + 临时文件保证数据一致性

4. **✅ 跨机排障信息完整**  
   - node_profile + error_bundle 设计优秀
   - 自动脱敏 + 自动清理

5. **✅ 零外部依赖**  
   - 纯标准库实现，降低维护成本
   - yaml_lite 功能虽简单但满足需求

---

## 四、改进建议矩阵

| 优先级 | 问题描述 | 影响范围 | 建议方案 | 预估工作量 |
|--------|----------|----------|----------|------------|
| 🔴 P0 | YAML 注入（环境变量展开） | 安全 - 信息泄露 | 白名单机制 + 审计日志 | 4h |
| 🔴 P0 | 缺少 macOS launchd 配置 | 部署 - 无法自动运行 | 补充 plist 文件 | 2h |
| 🟡 P1 | subprocess 未显式禁用 shell | 安全 - 潜在命令注入 | 添加 `shell=False` | 1h |
| 🟡 P1 | Windows 路径脱敏不完整 | 安全 - 隐私泄露 | 扩展脱敏范围到 LOCALAPPDATA/TEMP | 2h |
| 🟡 P1 | 异常捕获过于宽泛 | 可维护性 - 静默失败 | 记录 OSError 到 stderr | 2h |
| 🟡 P1 | 退出码 53 语义重叠 | 可维护性 - 难以排障 | 新增 54/55 退出码 | 3h |
| 🟡 P1 | 单日幂等锁无过期时间 | 可靠性 - 异常退出残留 | 检查 PID 或改用 flock | 4h |
| 🟢 P2 | 路径遍历防护加固 | 安全 - 防御性编程 | 添加 relative_to 边界检查 | 2h |
| 🟢 P2 | VPN 门禁无重试机制 | 可靠性 - 网络抖动误报 | 实现指数退避重试 | 3h |
| 🟢 P2 | catalog 分片无版本号 | 可维护性 - schema 升级困难 | 路径改为 `.../<schema_version>/...` | 2h |
| 🟢 P2 | 缺少配置校验工具 | 用户体验 - 部署门槛高 | 实现 `config validate` 子命令 | 4h |
| 🟢 P2 | 缺少端到端集成测试 | 质量 - 回归风险 | 创建 test_integration.py | 8h |
| 🟢 P2 | 缺少遥测可视化工具 | 运维 - 人工分析成本高 | 实现 `ops report` 子命令 | 6h |

**总预估工作量**：43 小时（P0: 6h，P1: 16h，P2: 21h）

---

## 五、验收检查清单

### 5.1 阻塞项（必须修复）

- [ ] 修复 YAML 注入风险（白名单 + 审计）
- [ ] 补充 macOS launchd plist 配置文件
- [ ] 更新 README 部署章节（PowerShell 执行策略）

### 5.2 重大项（强烈建议修复）

- [ ] 显式声明 `subprocess.run(shell=False)`
- [ ] 扩展 redact.py 脱敏范围到 Windows 用户目录
- [ ] 记录 OSError 到 stderr（避免静默失败）
- [ ] 新增退出码 54/55，更新契约文档
- [ ] 单日幂等锁增加过期时间或 PID 检查

### 5.3 次要项（建议修复）

- [ ] 路径遍历防护（relative_to 边界检查）
- [ ] VPN 门禁实现重试机制
- [ ] catalog 分片路径增加 schema_version
- [ ] 实现 `config validate` 子命令
- [ ] 创建端到端集成测试
- [ ] 实现 `ops report` 遥测可视化

---

## 六、附录：代码度量

### 6.1 核心模块规模

| 模块 | 行数 | 职责 | 复杂度评估 |
|------|------|------|------------|
| cli.py | 175 | CLI 入口 | 低 |
| adapters.py | 449 | v1/v2 兼容层 | 中 |
| runner.py | 493 | 编排执行器 | 高 |
| config.py | 243 | 配置加载 | 中 |
| redact.py | 55 | 敏感信息脱敏 | 低 |
| catalog.py | 291 | 内容资产索引 | 中 |
| yaml_lite.py | 226 | YAML/JSON 解析 | 中 |

**总计**：~2000 行核心代码

### 6.2 测试覆盖度（估算）

- **config.py**：~60%（基础路径解析已测试）
- **adapters.py**：~40%（仅测试了命令构建，未测试归一化）
- **runner.py**：~20%（缺少端到端测试）
- **redact.py**：~0%（无单元测试）

**整体覆盖度**：~30%（估算）

---

## 七、总结与建议

### 核心结论

collector-hub 展示了**优秀的工程实践**：
- 零依赖架构降低了维护成本
- 契约驱动开发确保了多节点协作一致性
- 单写者分区原则杜绝了 OneDrive 冲突

**主要风险集中在**：
- 安全性（YAML 注入、脱敏不完整）
- 可靠性（异常处理、锁机制）
- 部署成熟度（缺少 macOS 自动化配置）

### 下一步行动

**立即执行（本周内）**：
1. 修复 YAML 注入风险（P0）
2. 补充 macOS launchd 配置（P0）
3. 扩展 Windows 路径脱敏（P1）

**短期计划（2 周内）**：
4. 新增退出码 54/55，更新契约文档（P1）
5. 修复单日幂等锁问题（P1）
6. 实现 `config validate` 子命令（P2）

**长期优化（1 个月内）**：
7. 创建端到端集成测试（P2）
8. 实现 `ops report` 遥测可视化（P2）
9. 提升测试覆盖度到 60%+

---

**审计员签名**：DeepSeek Harness (egm-auditor)  
**审计日期**：2026-12-12  
**下次审计建议**：3 个月后（待 7 个新平台接入后复审）
