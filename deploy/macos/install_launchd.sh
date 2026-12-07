#!/usr/bin/env bash
set -euo pipefail

# macOS (Mac mini) 海外节点 launchd 安装脚本（零硬编码绝对路径）
# 用法示例：
#   bash deploy/macos/install_launchd.sh \
#     --deliverable-root "/path/to/90-自动运行" \
#     --sync-time "06:00" \
#     --agg-times "12:00,22:00"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
PYTHON_BIN="$(command -v python3)"
DELIVERABLE_ROOT="${COLLECTOR_DELIVERABLE_ROOT:-}"
SYNC_TIME="${COLLECTOR_SCHEDULE_TIME:-06:00}"
AGG_TIMES="12:00,22:00"
WEEKLY_DAY="0"
WEEKLY_TIME="21:00"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --deliverable-root) DELIVERABLE_ROOT="$2"; shift 2 ;;
    --sync-time) SYNC_TIME="$2"; shift 2 ;;
    --agg-times) AGG_TIMES="$2"; shift 2 ;;
    --python) PYTHON_BIN="$2"; shift 2 ;;
    *) echo "未知参数: $1" >&2; exit 2 ;;
  esac
done

AGENTS_DIR="${HOME}/Library/LaunchAgents"
LOG_DIR="${HOME}/.local/state/collector-hub/launchd-logs"
mkdir -p "${AGENTS_DIR}" "${LOG_DIR}"

IFS=":" read -r SYNC_H SYNC_M <<< "${SYNC_TIME}"

SYNC_PLIST="${AGENTS_DIR}/com.collectorhub.mac-intl.sync.plist"
cat > "${SYNC_PLIST}" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.collectorhub.mac-intl.sync</string>
  <key>WorkingDirectory</key>
  <string>${REPO_ROOT}</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PYTHONPATH</key>
    <string>${REPO_ROOT}/src</string>
    <key>COLLECTOR_NODE_ID</key>
    <string>mac-intl</string>
    <key>COLLECTOR_DELIVERABLE_ROOT</key>
    <string>${DELIVERABLE_ROOT}</string>
  </dict>
  <key>ProgramArguments</key>
  <array>
    <string>${PYTHON_BIN}</string>
    <string>-B</string>
    <string>-m</string>
    <string>hub</string>
    <string>run</string>
    <string>--action</string>
    <string>sync</string>
  </array>
  <key>StartCalendarInterval</key>
  <dict>
    <key>Hour</key><integer>$((10#${SYNC_H}))</integer>
    <key>Minute</key><integer>$((10#${SYNC_M}))</integer>
  </dict>
  <key>StandardOutPath</key>
  <string>${LOG_DIR}/sync.stdout.log</string>
  <key>StandardErrorPath</key>
  <string>${LOG_DIR}/sync.stderr.log</string>
</dict>
</plist>
EOF

AGG_PLIST="${AGENTS_DIR}/com.collectorhub.aggregate.plist"
{
cat <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.collectorhub.aggregate</string>
  <key>WorkingDirectory</key>
  <string>${REPO_ROOT}</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PYTHONPATH</key>
    <string>${REPO_ROOT}/src</string>
    <key>COLLECTOR_NODE_ID</key>
    <string>mac-intl</string>
    <key>COLLECTOR_DELIVERABLE_ROOT</key>
    <string>${DELIVERABLE_ROOT}</string>
  </dict>
  <key>ProgramArguments</key>
  <array>
    <string>${PYTHON_BIN}</string>
    <string>-B</string>
    <string>-m</string>
    <string>hub</string>
    <string>aggregate</string>
    <string>--weekly</string>
  </array>
  <key>StartCalendarInterval</key>
  <array>
EOF
IFS="," read -ra TIMES_ARR <<< "${AGG_TIMES}"
for t in "${TIMES_ARR[@]}"; do
  IFS=":" read -r H M <<< "${t}"
  echo "    <dict><key>Hour</key><integer>$((10#${H}))</integer><key>Minute</key><integer>$((10#${M}))</integer></dict>"
done
IFS=":" read -r WH WM <<< "${WEEKLY_TIME}"
cat <<EOF
    <dict><key>Weekday</key><integer>${WEEKLY_DAY}</integer><key>Hour</key><integer>$((10#${WH}))</integer><key>Minute</key><integer>$((10#${WM}))</integer></dict>
  </array>
  <key>StandardOutPath</key>
  <string>${LOG_DIR}/aggregate.stdout.log</string>
  <key>StandardErrorPath</key>
  <string>${LOG_DIR}/aggregate.stderr.log</string>
</dict>
</plist>
EOF
} > "${AGG_PLIST}"

launchctl unload "${SYNC_PLIST}" 2>/dev/null || true
launchctl load "${SYNC_PLIST}"
launchctl unload "${AGG_PLIST}" 2>/dev/null || true
launchctl load "${AGG_PLIST}"

echo "已安装并加载 launchd 任务："
echo "  - ${SYNC_PLIST} (每日 ${SYNC_TIME})"
echo "  - ${AGG_PLIST} (每日 ${AGG_TIMES} + 周日 ${WEEKLY_TIME})"
