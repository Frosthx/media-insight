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
      line="${raw_line%$'\r'}"
      line="${line#"${line%%[![:space:]]*}"}"
      [[ -z "${line}" || "${line}" == \#* ]] && continue
      if [[ "${line}" == *=* ]]; then
        key="${line%%=*}"
        val="${line#*=}"
        key="${key%"${key##*[![:space:]]}"}"
        val="${val#"${val%%[![:space:]]*}"}"
        val="${val%"${val##*[![:space:]]}"}"
        # Strip matching single or double quotes
        if [[ "${#val}" -ge 2 ]]; then
          if [[ "${val:0:1}" == '"' && "${val: -1}" == '"' ]] || [[ "${val:0:1}" == "'" && "${val: -1}" == "'" ]]; then
            val="${val:1:${#val}-2}"
          fi
        fi
        if [[ "${key}" =~ ^[A-Za-z_][A-Za-z0-9_]*$ && -z "${!key:-}" ]]; then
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
SERVICE_PATH="${PROJECT_DIR}/.venv/bin:${HOME}/.local/bin:${HOME}/.opencode/bin:${HOME}/.local/share/mise/shims:${UV_DIR}/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

mkdir -p "${PLIST_DIR}" "${LOG_DIR}" "${DATA_DIR}/notes" "${DATA_DIR}/credentials"
chmod 700 "${DATA_DIR}/credentials"

# Clean up legacy LaunchAgent if present
launchctl bootout "gui/${UID_NUM}/${LEGACY_LABEL}" >/dev/null 2>&1 || true
rm -f "${PLIST_DIR}/${LEGACY_LABEL}.plist"

# Generate valid XML plist via Python plistlib with 0600 permissions (no XML injection)
(
  umask 077
  PLIST_PATH="${PLIST_PATH}" \
  PLIST_LABEL="${LABEL}" \
  PLIST_VENV_PYTHON="${VENV_PYTHON}" \
  PLIST_PROJECT_DIR="${PROJECT_DIR}" \
  PLIST_SERVICE_PATH="${SERVICE_PATH}" \
  PLIST_DATA_DIR="${DATA_DIR}" \
  PLIST_LOG_DIR="${LOG_DIR}" \
  PLIST_LOG_FILE="${LOG_FILE}" \
  PLIST_HOST="${HOST}" \
  PLIST_PORT="${PORT}" \
  PLIST_DEFAULT_CLI="${DEFAULT_CLI}" \
  PLIST_DEFAULT_PROMPT="${DEFAULT_PROMPT}" \
  PLIST_COOKIES_BROWSER="${COOKIES_BROWSER}" \
  PLIST_API_TOKEN="${API_TOKEN}" \
  PLIST_COOKIES_FILE="${COOKIES_FILE}" \
  PLIST_MAX_WORKERS="${MAX_WORKERS}" \
  PLIST_MEDIA_TTL_DAYS="${MEDIA_TTL_DAYS}" \
  PLIST_CLEANUP_HOUR="${CLEANUP_HOUR}" \
  PLIST_OCR_MAX_DURATION="${OCR_MAX_DURATION}" \
  "${VENV_PYTHON}" - <<'PY'
import os, plistlib
from pathlib import Path

env_vars = {
    "PATH": os.environ["PLIST_SERVICE_PATH"],
    "HOME": os.environ["HOME"],
    "MEDIA_INSIGHT_DATA_DIR": os.environ["PLIST_DATA_DIR"],
    "BILI_SERVER_HOST": os.environ["PLIST_HOST"],
    "BILI_SERVER_PORT": os.environ["PLIST_PORT"],
    "BILI_DEFAULT_CLI": os.environ["PLIST_DEFAULT_CLI"],
    "BILI_DEFAULT_PROMPT": os.environ["PLIST_DEFAULT_PROMPT"],
    "BILI_COOKIES_FROM_BROWSER": os.environ["PLIST_COOKIES_BROWSER"],
    "BILI_API_TOKEN": os.environ["PLIST_API_TOKEN"],
    "BILI_COOKIES_FILE": os.environ["PLIST_COOKIES_FILE"],
    "MEDIA_INSIGHT_MAX_WORKERS": os.environ["PLIST_MAX_WORKERS"],
    "BILI_MAX_WORKERS": os.environ["PLIST_MAX_WORKERS"],
    "MEDIA_INSIGHT_MEDIA_TTL_DAYS": os.environ["PLIST_MEDIA_TTL_DAYS"],
    "MEDIA_INSIGHT_CLEANUP_HOUR": os.environ["PLIST_CLEANUP_HOUR"],
    "MEDIA_INSIGHT_OCR_MAX_DURATION": os.environ["PLIST_OCR_MAX_DURATION"],
    "BILI_LOG_FILE": os.environ["PLIST_LOG_FILE"],
    "BILI_LOG_TO_CONSOLE": "0",
}
# Forward optional documented env overrides when set
for opt_key in (
    "BILI_NOTES_DIR",
    "BILI_DB_PATH",
    "MEDIA_INSIGHT_SKILL_DIR",
    "BILI_SKILL_DIR",
    "MEDIA_INSIGHT_MEDIA_CACHE_DIR",
    "MEDIA_INSIGHT_ASR_MODEL",
    "MEDIA_INSIGHT_PREFER_IPV4",
    "BILI_HEARTBEAT_INTERVAL",
    "BILI_IDLE_TIMEOUT",
    "BILI_TIMEOUT",
    "HF_ENDPOINT",
):
    val = os.environ.get(opt_key, "")
    if val != "":
        env_vars[opt_key] = val

plist_obj = {
    "Label": os.environ["PLIST_LABEL"],
    "ProgramArguments": [os.environ["PLIST_VENV_PYTHON"], "-m", "server.main"],
    "WorkingDirectory": os.environ["PLIST_PROJECT_DIR"],
    "EnvironmentVariables": env_vars,
    "RunAtLoad": True,
    "KeepAlive": {"SuccessfulExit": False},
    "StandardOutPath": f"{os.environ['PLIST_LOG_DIR']}/launchd.out.log",
    "StandardErrorPath": f"{os.environ['PLIST_LOG_DIR']}/launchd.err.log",
}
plist_path = Path(os.environ["PLIST_PATH"])
with plist_path.open("wb") as fh:
    plistlib.dump(plist_obj, fh, sort_keys=False)
PY
)
chmod 600 "${PLIST_PATH}"

launchctl bootout "gui/${UID_NUM}/${LABEL}" >/dev/null 2>&1 || true
for _ in $(seq 1 15); do
  if ! launchctl print "gui/${UID_NUM}/${LABEL}" >/dev/null 2>&1; then
    break
  fi
  sleep 0.3
done
launchctl bootstrap "gui/${UID_NUM}" "${PLIST_PATH}"

echo "已安装并启动无头后台服务 (LaunchAgent): ${LABEL}"
echo "服务地址: http://${HOST}:${PORT}"
echo "数据目录: ${DATA_DIR}"
echo "运行日志: ${LOG_FILE}"
