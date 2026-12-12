#!/usr/bin/env bash
# macOS launchd 自动部署脚本

set -euo pipefail

# 颜色输出
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

# 配置参数（可通过命令行参数覆盖）
DELIVERABLE_ROOT="/Users/apollo/OneDrive-个人/90-自动运行"
REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
LAUNCHD_DIR="$HOME/Library/LaunchAgents"
LOG_DIR="$HOME/.local/state/collector-hub/logs"

usage() {
    cat <<EOF
用法: $0 [选项]

选项:
    --deliverable-root PATH    OneDrive 交付物根目录 (默认: $DELIVERABLE_ROOT)
    --repo-root PATH          collector-hub 仓库根目录 (默认: $REPO_ROOT)
    --sync-time HH:MM         每日同步时间 (默认: 06:00)
    --agg-times HH:MM,HH:MM   每日汇总时间 (默认: 12:00,22:00)
    --uninstall               卸载现有任务
    -h, --help                显示此帮助信息

示例:
    $0 --deliverable-root "/path/to/90-自动运行"
    $0 --sync-time "08:00" --agg-times "14:00,20:00"
    $0 --uninstall
EOF
    exit 1
}

# 解析命令行参数
UNINSTALL=false
SYNC_TIME="06:00"
AGG_TIMES="12:00,22:00"

while [[ $# -gt 0 ]]; do
    case $1 in
        --deliverable-root)
            DELIVERABLE_ROOT="$2"
            shift 2
            ;;
        --repo-root)
            REPO_ROOT="$2"
            shift 2
            ;;
        --sync-time)
            SYNC_TIME="$2"
            shift 2
            ;;
        --agg-times)
            AGG_TIMES="$2"
            shift 2
            ;;
        --uninstall)
            UNINSTALL=true
            shift
            ;;
        -h|--help)
            usage
            ;;
        *)
            echo -e "${RED}未知参数: $1${NC}"
            usage
            ;;
    esac
done

# 卸载函数
uninstall_tasks() {
    echo -e "${YELLOW}卸载现有任务...${NC}"
    
    for label in com.apollo.collector-hub.sync com.apollo.collector-hub.aggregate; do
        plist_path="$LAUNCHD_DIR/$label.plist"
        
        if launchctl list | grep -q "$label"; then
            echo "  停止 $label"
            launchctl stop "$label" 2>/dev/null || true
            launchctl unload "$plist_path" 2>/dev/null || true
        fi
        
        if [[ -f "$plist_path" ]]; then
            echo "  删除 $plist_path"
            rm "$plist_path"
        fi
    done
    
    echo -e "${GREEN}✓ 卸载完成${NC}"
}

# 如果指定 --uninstall，执行卸载后退出
if [[ "$UNINSTALL" == "true" ]]; then
    uninstall_tasks
    exit 0
fi

# 验证路径
if [[ ! -d "$REPO_ROOT" ]]; then
    echo -e "${RED}错误: 仓库根目录不存在: $REPO_ROOT${NC}"
    exit 1
fi

if [[ ! -d "$DELIVERABLE_ROOT" ]]; then
    echo -e "${RED}错误: 交付物根目录不存在: $DELIVERABLE_ROOT${NC}"
    echo "请先创建目录或挂载 OneDrive"
    exit 1
fi

# 创建日志目录
mkdir -p "$LOG_DIR"

echo -e "${GREEN}collector-hub macOS 自动部署${NC}"
echo "  仓库根目录: $REPO_ROOT"
echo "  交付物根目录: $DELIVERABLE_ROOT"
echo "  同步时间: $SYNC_TIME"
echo "  汇总时间: $AGG_TIMES"
echo ""

# 解析时间
SYNC_HOUR="${SYNC_TIME%%:*}"
SYNC_MINUTE="${SYNC_TIME##*:}"

# 创建临时 plist（带实际路径）
TEMP_DIR=$(mktemp -d)
trap "rm -rf $TEMP_DIR" EXIT

# 生成 sync plist
cat > "$TEMP_DIR/com.apollo.collector-hub.sync.plist" <<'PLIST_EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.apollo.collector-hub.sync</string>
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
    <string>REPO_ROOT_PLACEHOLDER</string>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PYTHONPATH</key>
        <string>REPO_ROOT_PLACEHOLDER/src</string>
        <key>COLLECTOR_DELIVERABLE_ROOT</key>
        <string>DELIVERABLE_ROOT_PLACEHOLDER</string>
        <key>COLLECTOR_NODE_ID</key>
        <string>mac-intl</string>
        <key>PYTHONUTF8</key>
        <string>1</string>
        <key>PYTHONIOENCODING</key>
        <string>utf-8</string>
    </dict>
    <key>StartCalendarInterval</key>
    <dict>
        <key>Hour</key>
        <integer>SYNC_HOUR_PLACEHOLDER</integer>
        <key>Minute</key>
        <integer>SYNC_MINUTE_PLACEHOLDER</integer>
    </dict>
    <key>StandardOutPath</key>
    <string>LOG_DIR_PLACEHOLDER/mac-intl-sync.log</string>
    <key>StandardErrorPath</key>
    <string>LOG_DIR_PLACEHOLDER/mac-intl-sync.error.log</string>
    <key>KeepAlive</key>
    <false/>
    <key>RunAtLoad</key>
    <false/>
</dict>
</plist>
PLIST_EOF

# 替换占位符
sed -i '' "s|REPO_ROOT_PLACEHOLDER|$REPO_ROOT|g" "$TEMP_DIR/com.apollo.collector-hub.sync.plist"
sed -i '' "s|DELIVERABLE_ROOT_PLACEHOLDER|$DELIVERABLE_ROOT|g" "$TEMP_DIR/com.apollo.collector-hub.sync.plist"
sed -i '' "s|LOG_DIR_PLACEHOLDER|$LOG_DIR|g" "$TEMP_DIR/com.apollo.collector-hub.sync.plist"
sed -i '' "s|SYNC_HOUR_PLACEHOLDER|$SYNC_HOUR|g" "$TEMP_DIR/com.apollo.collector-hub.sync.plist"
sed -i '' "s|SYNC_MINUTE_PLACEHOLDER|$SYNC_MINUTE|g" "$TEMP_DIR/com.apollo.collector-hub.sync.plist"

# 生成 aggregate plist
cat > "$TEMP_DIR/com.apollo.collector-hub.aggregate.plist" <<'PLIST_EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.apollo.collector-hub.aggregate</string>
    <key>ProgramArguments</key>
    <array>
        <string>/usr/local/bin/python3</string>
        <string>-B</string>
        <string>-m</string>
        <string>hub</string>
        <string>--node</string>
        <string>mac-intl</string>
        <string>aggregate</string>
    </array>
    <key>WorkingDirectory</key>
    <string>REPO_ROOT_PLACEHOLDER</string>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PYTHONPATH</key>
        <string>REPO_ROOT_PLACEHOLDER/src</string>
        <key>COLLECTOR_DELIVERABLE_ROOT</key>
        <string>DELIVERABLE_ROOT_PLACEHOLDER</string>
        <key>COLLECTOR_NODE_ID</key>
        <string>mac-intl</string>
        <key>PYTHONUTF8</key>
        <string>1</string>
        <key>PYTHONIOENCODING</key>
        <string>utf-8</string>
    </dict>
    <key>StartCalendarInterval</key>
    <array>
        <dict>
            <key>Hour</key>
            <integer>12</integer>
            <key>Minute</key>
            <integer>0</integer>
        </dict>
        <dict>
            <key>Hour</key>
            <integer>22</integer>
            <key>Minute</key>
            <integer>0</integer>
        </dict>
    </array>
    <key>StandardOutPath</key>
    <string>LOG_DIR_PLACEHOLDER/mac-intl-aggregate.log</string>
    <key>StandardErrorPath</key>
    <string>LOG_DIR_PLACEHOLDER/mac-intl-aggregate.error.log</string>
    <key>KeepAlive</key>
    <false/>
    <key>RunAtLoad</key>
    <false/>
</dict>
</plist>
PLIST_EOF

sed -i '' "s|REPO_ROOT_PLACEHOLDER|$REPO_ROOT|g" "$TEMP_DIR/com.apollo.collector-hub.aggregate.plist"
sed -i '' "s|DELIVERABLE_ROOT_PLACEHOLDER|$DELIVERABLE_ROOT|g" "$TEMP_DIR/com.apollo.collector-hub.aggregate.plist"
sed -i '' "s|LOG_DIR_PLACEHOLDER|$LOG_DIR|g" "$TEMP_DIR/com.apollo.collector-hub.aggregate.plist"

# 验证 plist 格式
echo -e "${YELLOW}验证 plist 格式...${NC}"
plutil -lint "$TEMP_DIR/com.apollo.collector-hub.sync.plist" >/dev/null
plutil -lint "$TEMP_DIR/com.apollo.collector-hub.aggregate.plist" >/dev/null
echo -e "${GREEN}✓ plist 格式验证通过${NC}"

# 卸载旧任务
uninstall_tasks

# 安装新任务
echo -e "${YELLOW}安装新任务...${NC}"
mkdir -p "$LAUNCHD_DIR"

cp "$TEMP_DIR/com.apollo.collector-hub.sync.plist" "$LAUNCHD_DIR/"
cp "$TEMP_DIR/com.apollo.collector-hub.aggregate.plist" "$LAUNCHD_DIR/"

launchctl load "$LAUNCHD_DIR/com.apollo.collector-hub.sync.plist"
launchctl load "$LAUNCHD_DIR/com.apollo.collector-hub.aggregate.plist"

echo -e "${GREEN}✓ 安装完成${NC}"
echo ""
echo -e "${GREEN}已注册的任务：${NC}"
launchctl list | grep collector-hub || echo "  (未找到运行中的任务，将在指定时间自动启动)"

echo ""
echo -e "${YELLOW}查看日志：${NC}"
echo "  tail -f $LOG_DIR/mac-intl-sync.log"
echo "  tail -f $LOG_DIR/mac-intl-aggregate.log"

echo ""
echo -e "${YELLOW}手动触发任务：${NC}"
echo "  launchctl start com.apollo.collector-hub.sync"
echo "  launchctl start com.apollo.collector-hub.aggregate"

echo ""
echo -e "${YELLOW}卸载任务：${NC}"
echo "  $0 --uninstall"
