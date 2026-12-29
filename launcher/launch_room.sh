#!/usr/bin/env bash
# GPT × Gemini 会议室 · 启动与唤回脚本（无终端黑框，复用已有实例）
set -euo pipefail

export PATH="${PATH:-}:${HOME}/.gemini/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

PROJECT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
HOST="127.0.0.1"
PORT="${DUAL_ROOM_PORT:-8843}"
URL="http://${HOST}:${PORT}/"
export DUAL_ROOM_DATA_DIR="${DUAL_ROOM_DATA_DIR:-${PROJECT_DIR}/data}"
LOG_DIR="${DUAL_ROOM_DATA_DIR}/logs"
LOG_FILE="${LOG_DIR}/server.log"
PROFILE_DIR="${DUAL_ROOM_DATA_DIR}/chrome_app_profile"

mkdir -p "${LOG_DIR}" "${PROFILE_DIR}"

alert_error() {
  local msg="$1"
  echo "[双模会议室 错误] ${msg}" >&2
  if [ "${DUAL_ROOM_NO_OPEN:-0}" != "1" ]; then
    osascript -e 'on run argv' -e 'display dialog (item 1 of argv) with title "双模会议室" buttons {"确定"} with icon stop' -e 'end run' "$msg" >/dev/null 2>&1 || true
  fi
  exit 1
}

if [ ! -d "${PROJECT_DIR}/app" ]; then
  alert_error "未找到应用源码目录：${PROJECT_DIR}/app，请确认项目文件夹未被移动。"
fi

PYTHON_BIN=""
for cand in "${DUAL_ROOM_PYTHON_BIN:-}" "${PROJECT_DIR}/.venv/bin/python3" "$(command -v python3 2>/dev/null || true)"; do
  if [ -n "${cand}" ] && [ -x "${cand}" ]; then
    if "${cand}" -c "import starlette, uvicorn, PIL, pypdfium2, docx, openpyxl" >/dev/null 2>&1; then
      PYTHON_BIN="${cand}"
      break
    fi
  fi
done

if [ -z "${PYTHON_BIN}" ]; then
  alert_error "缺少可用的 Python 运行环境（需要 starlette、uvicorn、Pillow、pypdfium2、python-docx、openpyxl）。"
fi

open_or_raise_window() {
  if [ "${DUAL_ROOM_NO_OPEN:-0}" = "1" ]; then
    return 0
  fi

  local chrome_bin="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
  if [ -x "${chrome_bin}" ]; then
    # Launch (or forward to existing dedicated Chrome app process via ProcessSingleton) without requiring Accessibility permission
    nohup "${chrome_bin}" \
      "--app=${URL}" \
      "--user-data-dir=${PROFILE_DIR}" \
      "--no-first-run" \
      "--no-default-browser-check" \
      "--window-size=1220,840" \
      >>"${LOG_DIR}/window.log" 2>&1 </dev/null &
    return 0
  fi

  # 3. Fallback to default macOS browser (e.g. Safari)
  open "${URL}"
}

room_is_ready() {
  curl --noproxy '*' -fsS --max-time 1 "${URL}api/health" 2>/dev/null |
    "${PYTHON_BIN}" -c 'import json,sys; sys.exit(json.load(sys.stdin).get("service") != "dual-model-meeting-room")' 2>/dev/null
}

if room_is_ready; then
  open_or_raise_window
  exit 0
fi

cd "${PROJECT_DIR}"
export PYTHONPATH="${PROJECT_DIR}"

if [ "${DUAL_ROOM_FOREGROUND:-0}" = "1" ]; then
  exec "${PYTHON_BIN}" -m app.main --host "${HOST}" --port "${PORT}"
fi

# Start detached background server (no terminal window left behind)
nohup "${PYTHON_BIN}" -m app.main --host "${HOST}" --port "${PORT}" >>"${LOG_FILE}" 2>&1 </dev/null &

for _ in $(seq 1 50); do
  if room_is_ready; then
    open_or_raise_window
    exit 0
  fi
  sleep 0.2
done

alert_error "双模会议室服务启动超时（端口 ${PORT}）。请查看日志：${LOG_FILE}"
