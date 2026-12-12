---
title: collector-hub EGM 审计问题清单（按优先级分类）
domain: 安全审计
source_bot: DeepSeek Harness (egm-auditor)
type: 问题清单
status: 待验收
date: 2026-12-12
---

# collector-hub EGM 审计问题清单（按优先级分类）

**审计日期**：2026-12-12  
**总问题数**：13 项（🔴 阻塞 2 项 | 🟡 重大 5 项 | 🟢 次要 6 项）

---

## 🔴 阻塞级问题（P0 - 必须立即修复）

### P0-1：YAML 注入风险（环境变量展开）

**严重性**：🔴 高危 - 信息泄露 + 配置污染  
**影响范围**：`src/hub/yaml_lite.py`  
**发现来源**：大象视角 - 代码安全审计

**问题描述**：  
`yaml_lite.py` 中的 `_expand_env` 函数会自动展开 YAML 配置中的 `${VAR}` 占位符，攻击者可通过构造恶意配置读取任意环境变量，例如：

```yaml
# 恶意 registry/node.local.yaml
deliverable_root: "${HOME}/${AWS_SECRET_ACCESS_KEY}"
```

这将导致密钥暴露到文件路径或日志中。

**受影响代码**：
```python
# src/hub/yaml_lite.py:19-25
_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")

def _expand_env(value: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        return os.environ.get(match.group(1), "")  # ⚠️ 无白名单限制
    return _ENV_PATTERN.sub(_replace, value)
```

**修复方案**：

1. **白名单机制**（推荐）：
```python
_SAFE_ENV_VARS = {
    "HOME", "USERPROFILE", "TEMP", "TMP", 
    "LOCALAPPDATA", "APPDATA", "XDG_STATE_HOME"
}

def _expand_env(value: str, *, allow_all: bool = False) -> str:
    def _replace(match: re.Match[str]) -> str:
        var_name = match.group(1)
        if not allow_all and var_name not in _SAFE_ENV_VARS:
            raise ValueError(f"环境变量 {var_name} 不在白名单中")
        return os.environ.get(var_name, "")
    return _ENV_PATTERN.sub(_replace, value)
```

2. **审计日志**：
```python
# 记录所有环境变量展开行为
def _expand_env_with_audit(value: str, audit_log: Optional[Path] = None) -> str:
    expanded_vars = _ENV_PATTERN.findall(value)
    if audit_log and expanded_vars:
        audit_log.append({"vars": expanded_vars, "at": datetime.now().isoformat()})
    return _expand_env(value)
```

**验证方法**：
```bash
# 创建测试用例
echo 'node_id: "${AWS_SECRET_ACCESS_KEY}"' > /tmp/test.yaml
python3 -c "from hub.yaml_lite import loads_yaml_or_json; print(loads_yaml_or_json(open('/tmp/test.yaml').read()))"
# 修复后应抛出 ValueError
```

**预估工作量**：4 小时  
**责任人**：待分配  
**截止日期**：2026-12-19（7 天内）

---

### P0-2：缺少 macOS launchd 配置文件

**严重性**：🔴 阻塞部署 - mac-intl 节点无法自动运行  
**影响范围**：`deploy/macos/` 目录缺失  
**发现来源**：大象视角 - 部署成熟度审计

**问题描述**：  
README.md 中提到 mac-intl 节点需要定时调度，但仓库中没有提供 launchd plist 配置文件，导致用户无法快速部署。

**修复方案**：

创建 `deploy/macos/com.apollo.collector-hub.plist`：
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
        <key>COLLECTOR_NODE_ID</key>
        <string>mac-intl</string>
        <key>PYTHONUTF8</key>
        <string>1</string>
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
    
    <key>KeepAlive</key>
    <false/>
</dict>
</plist>
```

同时更新 README.md 部署章节：
```markdown
### macOS 自动调度部署

1. 复制 plist 到 LaunchAgents 目录：
   \`\`\`bash
   cp deploy/macos/com.apollo.collector-hub.plist ~/Library/LaunchAgents/
   \`\`\`

2. 编辑 plist 中的路径（WorkingDirectory 和 COLLECTOR_DELIVERABLE_ROOT）

3. 加载并启动：
   \`\`\`bash
   launchctl load ~/Library/LaunchAgents/com.apollo.collector-hub.plist
   launchctl start com.apollo.collector-hub
   \`\`\`

4. 验证状态：
   \`\`\`bash
   launchctl list | grep collector-hub
   tail -f ~/.local/state/collector-hub/logs/mac-intl.log
   \`\`\`
```

**预估工作量**：2 小时  
**责任人**：待分配  
**截止日期**：2026-12-19（7 天内）

---

## 🟡 重大问题（P1 - 强烈建议 2 周内修复）

### P1-1：subprocess 未显式禁用 shell

**严重性**：🟡 中危 - 潜在命令注入风险  
**影响范围**：`src/hub/runner.py:98-110`  
**发现来源**：大象视角 - 代码安全审计

**问题描述**：  
`_git_info` 函数中的 `subprocess.run` 未显式声明 `shell=False`，虽然 Python 3.9+ 默认为 False，但明确声明是安全编码最佳实践。

**受影响代码**：
```python
# src/hub/runner.py:102-108
proc = subprocess.run(
    ["git", "-C", str(repo_root), *args],
    capture_output=True,
    text=True,
    timeout=5,
    check=False,
)
```

**修复方案**：
```python
proc = subprocess.run(
    ["git", "-C", str(repo_root), *args],
    shell=False,  # ✅ 显式禁用 shell
    capture_output=True,
    text=True,
    timeout=5,
    check=False,
)
```

同样修改 `runner.py:347` 中的采集器子进程调用（已通过 `runner` 参数传递，确认默认值）。

**预估工作量**：1 小时  
**截止日期**：2026-12-26（14 天内）

---

### P1-2：Windows 路径脱敏不完整

**严重性**：🟡 中危 - 隐私泄露风险  
**影响范围**：`src/hub/redact.py:36-40`  
**发现来源**：大象视角 - 敏感信息脱敏审计

**问题描述**：  
`redact_text` 仅替换了 `Path.home()` 路径（如 `C:\Users\<username>`），但未覆盖：
- `%LOCALAPPDATA%` → `C:\Users\<username>\AppData\Local`
- `%APPDATA%` → `C:\Users\<username>\AppData\Roaming`
- `%TEMP%` → `C:\Users\<username>\AppData\Local\Temp`

错误包中可能暴露这些路径。

**受影响代码**：
```python
# src/hub/redact.py:36-40
home_str = str(Path.home())
if home_str and len(home_str) > 3:
    masked = masked.replace(home_str, "~")
    masked = masked.replace(home_str.replace("\\", "/"), "~")
```

**修复方案**：
```python
# 扩展脱敏范围到 Windows 常见用户目录
sensitive_paths = [
    str(Path.home()),
    os.environ.get("LOCALAPPDATA", ""),
    os.environ.get("APPDATA", ""),
    os.environ.get("TEMP", ""),
    os.environ.get("TMP", ""),
]

for path in sensitive_paths:
    if path and len(path) > 3:
        # 替换反斜杠和正斜杠两种形式
        masked = masked.replace(path, "~")
        masked = masked.replace(path.replace("\\", "/"), "~")
        
        # 额外处理可能的 8.3 短路径（如 C:\Users\APOLLO~1）
        if sys.platform.startswith("win"):
            try:
                import ctypes
                buf = ctypes.create_unicode_buffer(260)
                if ctypes.windll.kernel32.GetShortPathNameW(path, buf, 260):
                    masked = masked.replace(buf.value, "~")
            except Exception:
                pass
```

**测试用例**：
```python
# tests/test_redact.py
def test_windows_path_redaction():
    text = "Error at C:\\Users\\apollo\\AppData\\Local\\collector-hub\\state.json"
    redacted = redact_text(text)
    assert "apollo" not in redacted
    assert "AppData" not in redacted
```

**预估工作量**：2 小时  
**截止日期**：2026-12-26（14 天内）

---

### P1-3：异常捕获过于宽泛

**严重性**：🟡 中危 - 静默失败，难以排障  
**影响范围**：`src/hub/runner.py` 多处  
**发现来源**：大象视角 - 错误处理审计

**问题位置**：
1. `runner.py:139-142` - 清理旧报错包时 bare `except OSError`
2. `runner.py:155-157` - 读取旧 node_profile 时吞掉所有错误

**问题代码**：
```python
# runner.py:139-142
try:
    files = [p for p in errors_dir.iterdir() if p.is_file() and p.suffix == ".json"]
except OSError:
    return  # ⚠️ 静默失败，无日志
```

**风险**：  
权限拒绝、磁盘满等严重错误被完全忽略，管理员无法从日志中追踪失败原因。

**修复方案**：
```python
import sys

try:
    files = [p for p in errors_dir.iterdir() if p.is_file() and p.suffix == ".json"]
except OSError as exc:
    # 记录到 stderr，但不阻塞主流程
    print(f"WARNING: Failed to clean old error bundles in {errors_dir}: {exc}", 
          file=sys.stderr)
    return
```

类似修改所有 bare `except` 语句，至少记录警告日志。

**预估工作量**：2 小时  
**截止日期**：2026-12-26（14 天内）

---

### P1-4：退出码语义重叠

**严重性**：🟡 中危 - 可维护性问题  
**影响范围**：`src/hub/adapters.py`, `contracts/cli_contract_v2.md`  
**发现来源**：大象视角 - 退出码一致性审计

**问题描述**：  
退出码 53 (`provider_error`) 被用于多种不同错误：
- 上游平台 API 故障
- 本地未捕获的 Python 异常
- 进程超时

无法从退出码区分故障类型，增加排障难度。

**示例代码**：
```python
# adapters.py:366-371
except subprocess.TimeoutExpired as exc:
    norm = NormalizedResult(
        status="provider_error",  # ❌ 应为独立状态
        exit_code=53,
        ...
    )
```

**修复方案**：

1. 更新 `contracts/cli_contract_v2.md`，新增退出码：
   - `54` → `timeout` - 进程执行超时
   - `55` → `unhandled_exception` - 未捕获的 Python 异常

2. 更新 `adapters.py:EXIT_STATUS_MAP`：
```python
EXIT_STATUS_MAP: Dict[int, str] = {
    0: "ok",
    10: "auth_required",
    11: "env_unavailable",
    12: "lock_busy",
    20: "rate_limited",
    30: "blocked",
    40: "partial",
    50: "invalid",
    51: "state_corrupted",
    52: "persist_failed",
    53: "provider_error",
    54: "timeout",           # ✅ 新增
    55: "unhandled_exception",  # ✅ 新增
}
```

3. 修改超时处理：
```python
except subprocess.TimeoutExpired as exc:
    norm = NormalizedResult(
        status="timeout",
        exit_code=54,
        message=f"执行超时 ({spec.timeout_sec}s)",
        ...
    )
```

**预估工作量**：3 小时  
**截止日期**：2026-12-26（14 天内）

---

### P1-5：单日幂等锁无过期时间

**严重性**：🟡 中危 - 进程异常退出后残留锁  
**影响范围**：`src/hub/runner.py:296-311`  
**发现来源**：金鱼视角 - 奇怪的代码模式

**问题描述**：  
如果进程在写入单日幂等锁后异常退出（如 Ctrl+C、系统重启），锁文件会残留，导致同一天内无法再次运行该平台采集。

**受影响代码**：
```python
# runner.py:300-311
marker = _daily_marker_path(cfg, spec.id, today_key)
if action == "sync" and not dry_run and not force and idempotent_lock and marker.is_file():
    # ⚠️ 未检查锁是否过期或进程是否存活
    record = {...}
    runs.append(record)
    continue
```

**修复方案 A（推荐）**：记录 PID 并检查进程存活性
```python
def _is_marker_valid(marker: Path) -> bool:
    """检查单日幂等锁是否有效（进程仍存活）"""
    if not marker.is_file():
        return False
    
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
        pid = data.get("pid")
        if not pid:
            return True  # 旧格式无 PID，保守认为有效
        
        # 检查进程是否存活
        if sys.platform.startswith("win"):
            # Windows: 使用 tasklist
            result = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                capture_output=True, text=True, check=False
            )
            return str(pid) in result.stdout
        else:
            # Unix: 发送信号 0
            try:
                os.kill(pid, 0)
                return True
            except OSError:
                return False
    except (OSError, json.JSONDecodeError):
        return False

# 写入时记录 PID
if norm.exit_code == 0 and action == "sync" and not dry_run and idempotent_lock:
    atomic_write_json(marker, {
        "run_id": run_id,
        "completed_at": now_local(cfg.timezone).isoformat(),
        "pid": os.getpid()  # ✅ 新增
    })
```

**修复方案 B**：使用文件锁（flock）代替标记文件
```python
import fcntl  # Unix only

# 使用 flock 自动释放
lock_file = cfg.state_root / "locks" / f"daily_{cfg.node_id}_{spec.id}_{today_key}.lock"
with open(lock_file, "w") as f:
    try:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        # 执行采集
    except BlockingIOError:
        # 锁被持有，跳过
        pass
```

**预估工作量**：4 小时  
**截止日期**：2026-12-26（14 天内）

---

## 🟢 次要问题（P2 - 建议 1 个月内优化）

### P2-1：路径遍历防护加固

**严重性**：🟢 低危 - 防御性编程  
**影响范围**：`src/hub/config.py:124-129`  
**发现来源**：大象视角 - 路径注入审计

**建议方案**：
```python
def resolve_collector_deliverable(self, spec: CollectorSpec) -> Path:
    if self.deliverable_root is None:
        raise ValueError("COLLECTOR_DELIVERABLE_ROOT 尚未配置")
    result = self.deliverable_root / Path(*spec.deliverable_rel_path.split("/"))
    
    # ✅ 防御性边界检查
    try:
        result.resolve().relative_to(self.deliverable_root.resolve())
    except ValueError:
        raise ValueError(f"路径遍历风险：{spec.deliverable_rel_path} 超出 deliverable_root")
    
    return result
```

**预估工作量**：2 小时

---

### P2-2：VPN 门禁无重试机制

**严重性**：🟢 低危 - 网络抖动误报  
**影响范围**：`src/hub/vpn_gate.py`（未在提供的文件中）  
**发现来源**：金鱼视角 - 隐含依赖审计

**建议方案**：
```python
def check_vpn_gate(..., max_retries: int = 2) -> VpnGateResult:
    """检查 VPN 门禁，支持指数退避重试"""
    for attempt in range(max_retries):
        result = _do_check_vpn_gate(...)
        if result.ok or attempt == max_retries - 1:
            return result
        
        # 指数退避：1s, 2s
        delay = 2 ** attempt
        time.sleep(delay)
    
    return result
```

**预估工作量**：3 小时

---

### P2-3：catalog 分片无版本号

**严重性**：🟢 低危 - schema 升级困难  
**影响范围**：`src/hub/catalog.py`  
**发现来源**：大象视角 - 架构设计审计

**建议方案**：  
分片路径改为 `catalog/shards/<node>/<schema_version>/<platform>.jsonl`

示例：
```python
def node_catalog_shards_dir(self, node_id: Optional[str] = None) -> Path:
    version = "v1"  # 从 schema_version.md 读取当前版本
    return self.catalog_root / "shards" / (node_id or self.node_id) / version
```

**预估工作量**：2 小时

---

### P2-4：缺少配置校验工具

**严重性**：🟢 低危 - 用户体验问题  
**影响范围**：新增功能  
**发现来源**：大象视角 - 部署成熟度审计

**建议方案**：  
实现 `python -m hub config validate` 子命令：
```python
def validate_config(cfg: HubConfig) -> Dict[str, Any]:
    issues = []
    
    # 检查目录可写性
    if not _check_dir_writable(cfg.ops_root):
        issues.append({"level": "error", "message": "ops_root 不可写"})
    
    # 检查采集器源码
    for spec in cfg.collectors_for_node(only_enabled=True):
        if cfg.resolve_collector_source(spec) is None:
            issues.append({
                "level": "error",
                "platform": spec.id,
                "message": f"源码目录不存在：{spec.source_rel_path}"
            })
    
    # 检查 VPN 门禁配置
    if cfg.vpn_gate.get("enabled"):
        probe_urls = cfg.vpn_gate.get("probe_urls", [])
        if not probe_urls:
            issues.append({"level": "warning", "message": "VPN 门禁已启用但无探测 URL"})
    
    return {"ok": len([i for i in issues if i["level"] == "error"]) == 0, "issues": issues}
```

**预估工作量**：4 小时

---

### P2-5：缺少端到端集成测试

**严重性**：🟢 低危 - 回归风险  
**影响范围**：`tests/` 目录  
**发现来源**：大象视角 - 测试覆盖度审计

**建议方案**：  
创建 `tests/test_integration.py`，使用临时目录模拟双节点协作：
```python
def test_dual_node_pipeline():
    with tempfile.TemporaryDirectory() as tmpdir:
        deliverable_root = Path(tmpdir) / "deliverable"
        
        # 模拟 win-cn 运行
        cfg_win = load_hub_config(node_id_override="win-cn", deliverable_root_override=str(deliverable_root))
        result_win = run_node_pipeline(cfg_win, action="sync", dry_run=True)
        assert result_win["ok"]
        
        # 验证 win-cn 写入了 ops/nodes/win-cn/node_profile.json
        assert (deliverable_root / "02-运行摘要/内容采集/ops/nodes/win-cn/node_profile.json").exists()
        
        # 模拟 mac-intl 汇总
        cfg_mac = load_hub_config(node_id_override="mac-intl", deliverable_root_override=str(deliverable_root))
        agg_result = aggregate_all(cfg_mac)
        assert agg_result["ok"]
        
        # 验证生成了 latest_status.json
        assert (deliverable_root / "02-运行摘要/内容采集/ops/latest_status.json").exists()
```

**预估工作量**：8 小时

---

### P2-6：缺少遥测可视化工具

**严重性**：🟢 低危 - 运维效率问题  
**影响范围**：新增功能  
**发现来源**：大象视角 - 运维成熟度审计

**建议方案**：  
实现 `python -m hub ops report --month 2026-12` 子命令：
```python
def generate_ops_report(cfg: HubConfig, month: str) -> str:
    """生成月度运维报告（Markdown 格式）"""
    runs_file = cfg.node_runs_dir() / f"{month}.jsonl"
    runs = [json.loads(line) for line in runs_file.read_text().splitlines()]
    
    # 统计各平台成功率
    by_platform = {}
    for run in runs:
        pid = run["platform"]
        if pid not in by_platform:
            by_platform[pid] = {"ok": 0, "failed": 0, "duration": []}
        
        if run["exit_code"] in (0, 12):
            by_platform[pid]["ok"] += 1
        else:
            by_platform[pid]["failed"] += 1
        by_platform[pid]["duration"].append(run["duration_sec"])
    
    # 生成 Markdown 报告
    report = f"# {month} 运维月报\n\n"
    report += "| 平台 | 成功 | 失败 | 成功率 | 平均耗时 |\n"
    report += "|------|------|------|--------|----------|\n"
    
    for pid, stats in by_platform.items():
        total = stats["ok"] + stats["failed"]
        rate = f"{stats['ok'] / total * 100:.1f}%" if total > 0 else "N/A"
        avg_dur = f"{sum(stats['duration']) / len(stats['duration']):.1f}s" if stats["duration"] else "N/A"
        report += f"| {pid} | {stats['ok']} | {stats['failed']} | {rate} | {avg_dur} |\n"
    
    return report
```

**预估工作量**：6 小时

---

## 附录：快速修复检查清单

### 本周必做（P0）
- [ ] P0-1：修复 YAML 注入风险
- [ ] P0-2：创建 macOS launchd plist

### 两周内完成（P1）
- [ ] P1-1：显式禁用 subprocess shell
- [ ] P1-2：扩展 Windows 路径脱敏
- [ ] P1-3：记录异常到 stderr
- [ ] P1-4：新增退出码 54/55
- [ ] P1-5：修复单日幂等锁

### 一个月内优化（P2）
- [ ] P2-1：路径遍历防护加固
- [ ] P2-2：VPN 门禁重试机制
- [ ] P2-3：catalog 分片增加版本号
- [ ] P2-4：实现 config validate 命令
- [ ] P2-5：创建端到端集成测试
- [ ] P2-6：实现 ops report 命令

---

**总预估工作量**：43 小时  
**建议分配**：P0 (6h) + P1 (16h) = 22h 核心修复，可在 2 周内完成

**下次审计建议**：3 个月后（待 7 个新平台接入后复审）
