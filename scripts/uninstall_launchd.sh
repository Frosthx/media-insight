#!/usr/bin/env bash
set -euo pipefail

UID_NUM="$(id -u)"
for LABEL in "com.local.media-insight" "com.local.bili-summarizer"; do
  PLIST_PATH="${HOME}/Library/LaunchAgents/${LABEL}.plist"
  launchctl bootout "gui/${UID_NUM}/${LABEL}" >/dev/null 2>&1 || true
  if [[ -f "${PLIST_PATH}" ]]; then
    rm -f "${PLIST_PATH}"
    echo "已停止并移除 LaunchAgent: ${LABEL}"
  fi
done
