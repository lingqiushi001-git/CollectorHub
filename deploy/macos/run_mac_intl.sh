#!/usr/bin/env bash
set -euo pipefail

# macOS launchd 任务运行包装脚本：按日期轮转日志并自动清理 30 天前历史日志

if [[ $# -lt 3 ]]; then
  echo "用法: run_mac_intl.sh <job-tag> -- <command...>" >&2
  exit 2
fi

JOB_TAG="$1"
shift
if [[ "$1" != "--" ]]; then
  echo "用法错误：缺少 '--' 分隔符" >&2
  exit 2
fi
shift

LOG_DIR="${COLLECTOR_LAUNCHD_LOG_DIR:-${HOME}/.local/state/collector-hub/launchd-logs}"
mkdir -p "${LOG_DIR}"

SAFE_TAG="${JOB_TAG//[^A-Za-z0-9_-]/_}"
TODAY="$(date +%Y-%m-%d)"
LOG_FILE="${LOG_DIR}/mac-intl_${SAFE_TAG}_${TODAY}.log"

# 清理超过 30 天的轮转日志与遗留固定文件名日志
find "${LOG_DIR}" -name "mac-intl_*.log" -type f -mtime +30 -delete 2>/dev/null || true

{
  echo "=== [$(date -u +%Y-%m-%dT%H:%M:%SZ)] start: ${SAFE_TAG} ==="
  "$@"
  RC=$?
  echo "=== [$(date -u +%Y-%m-%dT%H:%M:%SZ)] exit=${RC} ==="
  exit "${RC}"
} >>"${LOG_FILE}" 2>&1
