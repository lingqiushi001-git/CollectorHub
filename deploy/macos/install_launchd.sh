#!/usr/bin/env bash
set -euo pipefail

# macOS (Mac mini) 海外节点 launchd 安装脚本（零硬编码绝对路径 + 事务化校验/回滚）
# 用法示例：
#   bash deploy/macos/install_launchd.sh \
#     --deliverable-root "/path/to/90-自动运行" \
#     --sync-time "06:00" \
#     --agg-times "12:00,22:00"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
PYTHON_BIN="$(command -v python3 || true)"
DELIVERABLE_ROOT="${COLLECTOR_DELIVERABLE_ROOT:-}"
SYNC_TIME="${COLLECTOR_SCHEDULE_TIME:-06:00}"
AGG_TIMES="12:00,22:00"
WEEKLY_DAY="0"
WEEKLY_TIME="21:00"
ENABLE_SYNC="false"
UNINSTALL="false"

xml_escape() {
  local s="$1"
  s="${s//&/&amp;}"
  s="${s//</&lt;}"
  s="${s//>/&gt;}"
  s="${s//\"/&quot;}"
  s="${s//\'/&apos;}"
  printf '%s' "${s}"
}

validate_hhmm() {
  local val="$1"
  local label="$2"
  if [[ ! "${val}" =~ ^([01]?[0-9]|2[0-3]):[0-5][0-9]$ ]]; then
    echo "错误：${label} 时间格式非法 '${val}'，要求 HH:MM (00:00-23:59)" >&2
    exit 2
  fi
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --deliverable-root)
      [[ $# -ge 2 ]] || { echo "错误：$1 缺少参数值" >&2; exit 2; }
      DELIVERABLE_ROOT="$2"; shift 2 ;;
    --sync-time)
      [[ $# -ge 2 ]] || { echo "错误：$1 缺少参数值" >&2; exit 2; }
      SYNC_TIME="$2"; shift 2 ;;
    --agg-times)
      [[ $# -ge 2 ]] || { echo "错误：$1 缺少参数值" >&2; exit 2; }
      AGG_TIMES="$2"; shift 2 ;;
    --python)
      [[ $# -ge 2 ]] || { echo "错误：$1 缺少参数值" >&2; exit 2; }
      PYTHON_BIN="$2"; shift 2 ;;
    --enable-sync)
      ENABLE_SYNC="true"; shift ;;
    --uninstall)
      UNINSTALL="true"; shift ;;
    *) echo "未知参数: $1" >&2; exit 2 ;;
  esac
done

AGENTS_DIR="${HOME}/Library/LaunchAgents"
LOG_DIR="${HOME}/.local/state/collector-hub/launchd-logs"
GUI_DOMAIN="gui/$(id -u)"
SYNC_NAME="com.collectorhub.mac-intl.sync.plist"
AGG_DAILY_NAME="com.collectorhub.aggregate.daily.plist"
AGG_WEEKLY_NAME="com.collectorhub.aggregate.weekly.plist"

if [[ "${UNINSTALL}" == "true" ]]; then
  for name in "${SYNC_NAME}" "${AGG_DAILY_NAME}" "${AGG_WEEKLY_NAME}"; do
    target="${AGENTS_DIR}/${name}"
    if [[ -f "${target}" ]]; then
      launchctl bootout "${GUI_DOMAIN}" "${target}" 2>/dev/null || launchctl unload "${target}" 2>/dev/null || true
      rm -f "${target}"
    fi
  done
  echo "已卸载全部 collector-hub macOS launchd 任务"
  exit 0
fi

if [[ -z "${DELIVERABLE_ROOT}" ]]; then
  echo "错误：必须传入 --deliverable-root 或设置 COLLECTOR_DELIVERABLE_ROOT" >&2
  exit 2
fi
if [[ ! -d "${DELIVERABLE_ROOT}" ]]; then
  echo "错误：--deliverable-root 目录不存在: ${DELIVERABLE_ROOT}" >&2
  exit 2
fi
DELIVERABLE_ROOT="$(cd "${DELIVERABLE_ROOT}" && pwd)"

if [[ -z "${PYTHON_BIN}" || ! -x "${PYTHON_BIN}" ]]; then
  echo "错误：Python 解释器不可执行或未找到: ${PYTHON_BIN}" >&2
  exit 2
fi
if ! "${PYTHON_BIN}" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 9) else 1)" 2>/dev/null; then
  echo "错误：要求 Python >= 3.9，当前不可用: ${PYTHON_BIN}" >&2
  exit 2
fi
PYTHON_BIN="$(cd "$(dirname "${PYTHON_BIN}")" && pwd)/$(basename "${PYTHON_BIN}")"

validate_hhmm "${SYNC_TIME}" "--sync-time"
validate_hhmm "${WEEKLY_TIME}" "weekly-time"
IFS="," read -ra TIMES_ARR <<< "${AGG_TIMES}"
if [[ "${#TIMES_ARR[@]}" -eq 0 ]]; then
  echo "错误：--agg-times 不能为空" >&2
  exit 2
fi
for t in "${TIMES_ARR[@]}"; do
  validate_hhmm "${t}" "--agg-times"
done

AGENTS_DIR="${HOME}/Library/LaunchAgents"
LOG_DIR="${HOME}/.local/state/collector-hub/launchd-logs"
mkdir -p "${AGENTS_DIR}" "${LOG_DIR}"
PATH_VAL="$(dirname "${PYTHON_BIN}"):/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
RUNNER_SH="${REPO_ROOT}/deploy/macos/run_mac_intl.sh"

REPO_ROOT_XML="$(xml_escape "${REPO_ROOT}")"
PYTHONPATH_XML="$(xml_escape "${REPO_ROOT}/src")"
DELIVERABLE_XML="$(xml_escape "${DELIVERABLE_ROOT}")"
PYTHON_XML="$(xml_escape "${PYTHON_BIN}")"
RUNNER_SH_XML="$(xml_escape "${RUNNER_SH}")"
LOG_DIR_XML="$(xml_escape "${LOG_DIR}")"
PATH_XML="$(xml_escape "${PATH_VAL}")"

STAGE_DIR="$(mktemp -d)"
BACKUP_DIR="$(mktemp -d)"
cleanup() {
  rm -rf "${STAGE_DIR}" "${BACKUP_DIR}"
}
trap cleanup EXIT

ACTIVE_PLISTS=("${AGG_DAILY_NAME}" "${AGG_WEEKLY_NAME}")
if [[ "${ENABLE_SYNC}" == "true" ]]; then
  ACTIVE_PLISTS=("${SYNC_NAME}" "${AGG_DAILY_NAME}" "${AGG_WEEKLY_NAME}")
fi

if [[ "${ENABLE_SYNC}" == "true" ]]; then
  IFS=":" read -r SYNC_H SYNC_M <<< "${SYNC_TIME}"
  cat > "${STAGE_DIR}/${SYNC_NAME}" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.collectorhub.mac-intl.sync</string>
  <key>WorkingDirectory</key>
  <string>${REPO_ROOT_XML}</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>${PATH_XML}</string>
    <key>PYTHONUTF8</key>
    <string>1</string>
    <key>PYTHONPATH</key>
    <string>${PYTHONPATH_XML}</string>
    <key>COLLECTOR_NODE_ID</key>
    <string>mac-intl</string>
    <key>COLLECTOR_DELIVERABLE_ROOT</key>
    <string>${DELIVERABLE_XML}</string>
    <key>COLLECTOR_LAUNCHD_LOG_DIR</key>
    <string>${LOG_DIR_XML}</string>
  </dict>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>${RUNNER_SH_XML}</string>
    <string>sync</string>
    <string>--</string>
    <string>${PYTHON_XML}</string>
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
  <string>${LOG_DIR_XML}/sync.launchd.log</string>
  <key>StandardErrorPath</key>
  <string>${LOG_DIR_XML}/sync.launchd.err</string>
</dict>
</plist>
EOF
fi

{
cat <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.collectorhub.aggregate.daily</string>
  <key>WorkingDirectory</key>
  <string>${REPO_ROOT_XML}</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>${PATH_XML}</string>
    <key>PYTHONUTF8</key>
    <string>1</string>
    <key>PYTHONPATH</key>
    <string>${PYTHONPATH_XML}</string>
    <key>COLLECTOR_NODE_ID</key>
    <string>mac-intl</string>
    <key>COLLECTOR_DELIVERABLE_ROOT</key>
    <string>${DELIVERABLE_XML}</string>
    <key>COLLECTOR_LAUNCHD_LOG_DIR</key>
    <string>${LOG_DIR_XML}</string>
  </dict>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>${RUNNER_SH_XML}</string>
    <string>aggregate-daily</string>
    <string>--</string>
    <string>${PYTHON_XML}</string>
    <string>-B</string>
    <string>-m</string>
    <string>hub</string>
    <string>aggregate</string>
  </array>
  <key>StartCalendarInterval</key>
  <array>
EOF
for t in "${TIMES_ARR[@]}"; do
  IFS=":" read -r H M <<< "${t}"
  echo "    <dict><key>Hour</key><integer>$((10#${H}))</integer><key>Minute</key><integer>$((10#${M}))</integer></dict>"
done
cat <<EOF
  </array>
  <key>StandardOutPath</key>
  <string>${LOG_DIR_XML}/aggregate-daily.launchd.log</string>
  <key>StandardErrorPath</key>
  <string>${LOG_DIR_XML}/aggregate-daily.launchd.err</string>
</dict>
</plist>
EOF
} > "${STAGE_DIR}/${AGG_DAILY_NAME}"

IFS=":" read -r WH WM <<< "${WEEKLY_TIME}"
cat > "${STAGE_DIR}/${AGG_WEEKLY_NAME}" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.collectorhub.aggregate.weekly</string>
  <key>WorkingDirectory</key>
  <string>${REPO_ROOT_XML}</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>${PATH_XML}</string>
    <key>PYTHONUTF8</key>
    <string>1</string>
    <key>PYTHONPATH</key>
    <string>${PYTHONPATH_XML}</string>
    <key>COLLECTOR_NODE_ID</key>
    <string>mac-intl</string>
    <key>COLLECTOR_DELIVERABLE_ROOT</key>
    <string>${DELIVERABLE_XML}</string>
    <key>COLLECTOR_LAUNCHD_LOG_DIR</key>
    <string>${LOG_DIR_XML}</string>
  </dict>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>${RUNNER_SH_XML}</string>
    <string>aggregate-weekly</string>
    <string>--</string>
    <string>${PYTHON_XML}</string>
    <string>-B</string>
    <string>-m</string>
    <string>hub</string>
    <string>aggregate</string>
    <string>--weekly</string>
  </array>
  <key>StartCalendarInterval</key>
  <dict>
    <key>Weekday</key><integer>${WEEKLY_DAY}</integer>
    <key>Hour</key><integer>$((10#${WH}))</integer>
    <key>Minute</key><integer>$((10#${WM}))</integer>
  </dict>
  <key>StandardOutPath</key>
  <string>${LOG_DIR_XML}/aggregate-weekly.launchd.log</string>
  <key>StandardErrorPath</key>
  <string>${LOG_DIR_XML}/aggregate-weekly.launchd.err</string>
</dict>
</plist>
EOF

# 清理超过 30 天的轮转日志及旧固定大日志
find "${LOG_DIR}" -name "mac-intl_*.log" -type f -mtime +30 -delete 2>/dev/null || true

# 在替换正式 plist 前校验全部 XML 语法
if command -v plutil >/dev/null 2>&1; then
  for name in "${ACTIVE_PLISTS[@]}"; do
    plutil -lint "${STAGE_DIR}/${name}" >/dev/null
  done
fi

# 备份既有正式 plist 以便失败回滚
for name in "${ACTIVE_PLISTS[@]}"; do
  if [[ -f "${AGENTS_DIR}/${name}" ]]; then
    cp -p "${AGENTS_DIR}/${name}" "${BACKUP_DIR}/${name}"
  fi
done

rollback_plists() {
  echo "警告：launchctl 加载失败，正在回滚原有 plist 配置..." >&2
  for name in "${ACTIVE_PLISTS[@]}"; do
    local target="${AGENTS_DIR}/${name}"
    launchctl bootout "${GUI_DOMAIN}" "${target}" 2>/dev/null || launchctl unload "${target}" 2>/dev/null || true
    if [[ -f "${BACKUP_DIR}/${name}" ]]; then
      cp -p "${BACKUP_DIR}/${name}" "${target}"
      launchctl bootstrap "${GUI_DOMAIN}" "${target}" 2>/dev/null || launchctl load "${target}" 2>/dev/null || true
    else
      rm -f "${target}"
    fi
  done
}

# 默认未启用海外平台时，自动移除既有空闲 sync 任务避免空转告警
if [[ "${ENABLE_SYNC}" != "true" && -f "${AGENTS_DIR}/${SYNC_NAME}" ]]; then
  launchctl bootout "${GUI_DOMAIN}" "${AGENTS_DIR}/${SYNC_NAME}" 2>/dev/null || launchctl unload "${AGENTS_DIR}/${SYNC_NAME}" 2>/dev/null || true
  rm -f "${AGENTS_DIR}/${SYNC_NAME}"
fi

# 清理旧版及历史命名 plist（若存在）
for legacy_name in \
  "com.collectorhub.aggregate.plist" \
  "com.apollo.collector-hub.sync.plist" \
  "com.apollo.collector-hub.aggregate.plist"; do
  legacy_plist="${AGENTS_DIR}/${legacy_name}"
  if [[ -f "${legacy_plist}" ]]; then
    launchctl bootout "${GUI_DOMAIN}" "${legacy_plist}" 2>/dev/null || launchctl unload "${legacy_plist}" 2>/dev/null || true
    rm -f "${legacy_plist}"
  fi
done

for name in "${ACTIVE_PLISTS[@]}"; do
  target="${AGENTS_DIR}/${name}"
  launchctl bootout "${GUI_DOMAIN}" "${target}" 2>/dev/null || launchctl unload "${target}" 2>/dev/null || true
  mv -f "${STAGE_DIR}/${name}" "${target}"
  if ! (launchctl bootstrap "${GUI_DOMAIN}" "${target}" 2>/dev/null || launchctl load "${target}"); then
    rollback_plists
    exit 1
  fi
done

echo "已安装并加载 launchd 任务："
if [[ "${ENABLE_SYNC}" == "true" ]]; then
  echo "  - ${AGENTS_DIR}/${SYNC_NAME} (每日 ${SYNC_TIME})"
else
  echo "  - (已暂停 mac-intl sync 任务：当前无已启用海外平台，如需开启请加 --enable-sync)"
fi
echo "  - ${AGENTS_DIR}/${AGG_DAILY_NAME} (每日 ${AGG_TIMES})"
echo "  - ${AGENTS_DIR}/${AGG_WEEKLY_NAME} (每周日 ${WEEKLY_TIME})"
