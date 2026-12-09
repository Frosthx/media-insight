#!/usr/bin/env bash
set -euo pipefail

LABEL="com.local.media-insight"
LEGACY_LABEL="com.local.bili-summarizer"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
PLIST_DIR="${HOME}/Library/LaunchAgents"
PLIST_PATH="${PLIST_DIR}/${LABEL}.plist"
UID_NUM="$(id -u)"

# Optionally load ~/.config/media-insight/env (or legacy path) as defaults
for ENV_FILE in "${HOME}/.config/media-insight/env" "${HOME}/.config/bili-summarizer-server/env"; do
  if [[ -f "${ENV_FILE}" ]]; then
    while IFS= read -r raw_line || [[ -n "${raw_line}" ]]; do
      line="${raw_line#"${raw_line%%[![:space:]]*}"}"
      [[ -z "${line}" || "${line}" == \#* ]] && continue
      if [[ "${line}" == *=* ]]; then
        key="${line%%=*}"
        val="${line#*=}"
        key="${key%"${key##*[![:space:]]}"}"
        val="${val#"${val%%[![:space:]]*}"}"
        if [[ -n "${key}" && -z "${!key:-}" ]]; then
          export "${key}=${val}"
        fi
      fi
    done < "${ENV_FILE}"
    break
  fi
done

DATA_DIR="${MEDIA_INSIGHT_DATA_DIR:-${HOME}/.local/share/media-insight}"
DATA_DIR="${DATA_DIR/#\~/${HOME}}"
LOG_DIR="${DATA_DIR}/logs"

UV_BIN="$(command -v uv || true)"
if [[ -z "${UV_BIN}" && -x "${HOME}/.local/share/mise/installs/uv/latest/uv-aarch64-apple-darwin/uv" ]]; then
  UV_BIN="${HOME}/.local/share/mise/installs/uv/latest/uv-aarch64-apple-darwin/uv"
fi

VENV_PYTHON="${PROJECT_DIR}/.venv/bin/python"
if [[ ! -x "${VENV_PYTHON}" ]]; then
  if [[ -n "${UV_BIN}" ]]; then
    (cd "${PROJECT_DIR}" && "${UV_BIN}" sync)
  else
    echo "错误：未找到 ${VENV_PYTHON}，请先运行 uv sync。" >&2
    exit 1
  fi
fi

HOST="${BILI_SERVER_HOST:-127.0.0.1}"
PORT="${BILI_SERVER_PORT:-8787}"
DEFAULT_CLI="${BILI_DEFAULT_CLI:-pi}"
DEFAULT_PROMPT="${BILI_DEFAULT_PROMPT:-auto}"
COOKIES_BROWSER="${BILI_COOKIES_FROM_BROWSER:-edge}"
API_TOKEN="${BILI_API_TOKEN:-}"
COOKIES_FILE="${BILI_COOKIES_FILE:-}"
MAX_WORKERS="${MEDIA_INSIGHT_MAX_WORKERS:-${BILI_MAX_WORKERS:-2}}"
MEDIA_TTL_DAYS="${MEDIA_INSIGHT_MEDIA_TTL_DAYS:-3}"
CLEANUP_HOUR="${MEDIA_INSIGHT_CLEANUP_HOUR:-0}"
OCR_MAX_DURATION="${MEDIA_INSIGHT_OCR_MAX_DURATION:-3600}"
LOG_FILE="${BILI_LOG_FILE:-${LOG_DIR}/server.log}"

# Build explicit PATH so launchd can find python/uv/yt-dlp/pi/opencode/agy/node
UV_DIR=""
if [[ -n "${UV_BIN}" ]]; then
  UV_DIR="$(dirname "${UV_BIN}"):"
fi
SERVICE_PATH="${PROJECT_DIR}/.venv/bin:${HOME}/.local/bin:${HOME}/.opencode/bin:${HOME}/.local/share/mise/installs/python/3.13/bin:${UV_DIR}/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

mkdir -p "${PLIST_DIR}" "${LOG_DIR}" "${DATA_DIR}/notes" "${DATA_DIR}/credentials"
chmod 700 "${DATA_DIR}/credentials"

# Clean up legacy LaunchAgent if present
launchctl bootout "gui/${UID_NUM}/${LEGACY_LABEL}" >/dev/null 2>&1 || true
rm -f "${PLIST_DIR}/${LEGACY_LABEL}.plist"

cat > "${PLIST_PATH}" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>${VENV_PYTHON}</string>
    <string>-m</string>
    <string>server.main</string>
  </array>
  <key>WorkingDirectory</key>
  <string>${PROJECT_DIR}</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>${SERVICE_PATH}</string>
    <key>HOME</key>
    <string>${HOME}</string>
    <key>MEDIA_INSIGHT_DATA_DIR</key>
    <string>${DATA_DIR}</string>
    <key>BILI_SERVER_HOST</key>
    <string>${HOST}</string>
    <key>BILI_SERVER_PORT</key>
    <string>${PORT}</string>
    <key>BILI_DEFAULT_CLI</key>
    <string>${DEFAULT_CLI}</string>
    <key>BILI_DEFAULT_PROMPT</key>
    <string>${DEFAULT_PROMPT}</string>
    <key>BILI_COOKIES_FROM_BROWSER</key>
    <string>${COOKIES_BROWSER}</string>
    <key>BILI_API_TOKEN</key>
    <string>${API_TOKEN}</string>
    <key>BILI_COOKIES_FILE</key>
    <string>${COOKIES_FILE}</string>
    <key>MEDIA_INSIGHT_MAX_WORKERS</key>
    <string>${MAX_WORKERS}</string>
    <key>BILI_MAX_WORKERS</key>
    <string>${MAX_WORKERS}</string>
    <key>MEDIA_INSIGHT_MEDIA_TTL_DAYS</key>
    <string>${MEDIA_TTL_DAYS}</string>
    <key>MEDIA_INSIGHT_CLEANUP_HOUR</key>
    <string>${CLEANUP_HOUR}</string>
    <key>MEDIA_INSIGHT_OCR_MAX_DURATION</key>
    <string>${OCR_MAX_DURATION}</string>
    <key>BILI_LOG_FILE</key>
    <string>${LOG_FILE}</string>
    <key>BILI_LOG_TO_CONSOLE</key>
    <string>0</string>
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <dict>
    <key>SuccessfulExit</key>
    <false/>
  </dict>
  <key>StandardOutPath</key>
  <string>${LOG_DIR}/launchd.out.log</string>
  <key>StandardErrorPath</key>
  <string>${LOG_DIR}/launchd.err.log</string>
</dict>
</plist>
EOF

launchctl bootout "gui/${UID_NUM}/${LABEL}" >/dev/null 2>&1 || true
for _ in $(seq 1 15); do
  if ! launchctl print "gui/${UID_NUM}/${LABEL}" >/dev/null 2>&1; then
    break
  fi
  sleep 0.3
done
launchctl bootstrap "gui/${UID_NUM}" "${PLIST_PATH}"
launchctl kickstart -k "gui/${UID_NUM}/${LABEL}"

echo "已安装并启动无头后台服务 (LaunchAgent): ${LABEL}"
echo "服务地址: http://${HOST}:${PORT}"
echo "数据目录: ${DATA_DIR}"
echo "运行日志: ${LOG_FILE}"
