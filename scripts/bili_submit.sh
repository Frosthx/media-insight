#!/usr/bin/env bash
set -euo pipefail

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

CLIENT_HOST="${BILI_SERVER_HOST:-127.0.0.1}"
if [[ "${CLIENT_HOST}" == "0.0.0.0" || "${CLIENT_HOST}" == "::" ]]; then
  CLIENT_HOST="127.0.0.1"
fi
SERVER_URL="${MEDIA_INSIGHT_SERVER_URL:-${BILI_SERVER_URL:-http://${CLIENT_HOST}:${BILI_SERVER_PORT:-8787}}}"
API_TOKEN="${BILI_API_TOKEN:-}"
PROMPT=""
CLI=""
MODEL=""
OPEN_UI=0
NOTIFY=0
SOURCE=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    -p|--prompt)
      [[ $# -ge 2 ]] || { echo "错误：$1 缺少参数值" >&2; exit 2; }
      PROMPT="$2"; shift 2 ;;
    -c|--cli)
      [[ $# -ge 2 ]] || { echo "错误：$1 缺少参数值" >&2; exit 2; }
      CLI="$2"; shift 2 ;;
    -m|--model)
      [[ $# -ge 2 ]] || { echo "错误：$1 缺少参数值" >&2; exit 2; }
      MODEL="$2"; shift 2 ;;
    --open) OPEN_UI=1; shift ;;
    --notify) NOTIFY=1; shift ;;
    -h|--help)
      echo "用法: $0 [B站链接或分享文案] [--prompt auto] [--cli pi] [--model NAME] [--open] [--notify]"
      echo "不传链接时自动读取 macOS 剪贴板 (pbpaste)。"
      exit 0 ;;
    *)
      if [[ -z "${SOURCE}" ]]; then SOURCE="$1"; else SOURCE="${SOURCE} $1"; fi
      shift ;;
  esac
done

if [[ -z "${SOURCE}" ]]; then
  if command -v pbpaste >/dev/null 2>&1; then
    SOURCE="$(pbpaste)"
  fi
fi

if [[ -z "${SOURCE// /}" ]]; then
  echo "错误：未提供视频链接，且剪贴板为空。" >&2
  exit 1
fi

RESPONSE="$(BILI_SRC="${SOURCE}" BILI_URL="${SERVER_URL}" BILI_TOK="${API_TOKEN}" \
  BILI_P="${PROMPT}" BILI_C="${CLI}" BILI_M="${MODEL}" python3 - <<'PY'
import json, os, sys, urllib.error, urllib.request

payload = {"source": os.environ["BILI_SRC"]}
if os.environ["BILI_P"]: payload["prompt"] = os.environ["BILI_P"]
if os.environ["BILI_C"]: payload["cli"] = os.environ["BILI_C"]
if os.environ["BILI_M"]: payload["model"] = os.environ["BILI_M"]

headers = {"Content-Type": "application/json"}
if os.environ["BILI_TOK"]:
    headers["X-API-Key"] = os.environ["BILI_TOK"]

req = urllib.request.Request(
    os.environ["BILI_URL"].rstrip("/") + "/api/tasks",
    data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
    headers=headers,
    method="POST",
)
try:
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))
except urllib.error.HTTPError as e:
    body = e.read().decode("utf-8", errors="replace")
    print(f"提交失败 ({e.code}): {body}", file=sys.stderr)
    sys.exit(1)
except Exception as e:
    print(f"无法连接服务 ({os.environ['BILI_URL']}): {e}", file=sys.stderr)
    sys.exit(1)

task = data.get("task", {})
prefix = "已复用进行中任务" if data.get("deduplicated") else "已入队"
print(f"{prefix}: {task.get('task_id')} | status={task.get('status')} | bvid={task.get('bvid') or '待解析'}")
PY
)"

echo "${RESPONSE}"
if [[ "${NOTIFY}" -eq 1 ]] && command -v osascript >/dev/null 2>&1; then
  osascript \
    -e 'on run argv' \
    -e 'display notification (item 1 of argv) with title "B站视频总结助手"' \
    -e 'end run' \
    -- "${RESPONSE}" >/dev/null 2>&1 || true
fi
if [[ "${OPEN_UI}" -eq 1 ]] && command -v open >/dev/null 2>&1; then
  open "${SERVER_URL}"
fi
