#!/usr/bin/env bash
set -euo pipefail

PORT="${1:-8088}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
APP_ROOT="${REPO_ROOT}/app"
VENV_PY="${APP_ROOT}/.venv/bin/python"

if [[ ! -x "${VENV_PY}" ]]; then
  echo "[opsagent] Creating Python virtual environment under app/.venv ..."
  python3 -m venv "${APP_ROOT}/.venv"
  "${VENV_PY}" -m pip install --upgrade pip
  "${VENV_PY}" -m pip install -e "${APP_ROOT}/backend"
fi

if [[ ! -f "${APP_ROOT}/frontend/dist/index.html" ]]; then
  echo "[opsagent] Building frontend assets (app/frontend/dist not found)..."
  (cd "${APP_ROOT}/frontend" && npm install && npm run build)
fi

echo "[opsagent] Launching workbench on http://127.0.0.1:${PORT} ..."
exec "${VENV_PY}" -m opsagent.adapters.http --port "${PORT}"
