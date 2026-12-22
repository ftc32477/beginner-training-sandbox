#!/usr/bin/env bash
# 在技能目录内创建隔离虚拟环境并安装 Ruix 依赖。
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SKILL_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
VENV_DIR="${RUIX_VENV:-${SKILL_DIR}/.venv}"
PYTHON_BIN="${RUIX_PYTHON:-python3}"

if ! command -v "${PYTHON_BIN}" >/dev/null 2>&1; then
  echo "未找到 Python 解释器：${PYTHON_BIN}" >&2
  exit 1
fi

if [ ! -x "${VENV_DIR}/bin/python" ]; then
  echo "创建虚拟环境：${VENV_DIR}"
  "${PYTHON_BIN}" -m venv "${VENV_DIR}"
fi

"${VENV_DIR}/bin/python" -m pip install --upgrade pip
"${VENV_DIR}/bin/python" -m pip install -r "${SCRIPT_DIR}/requirements.txt"

echo "Ruix 环境已就绪：${VENV_DIR}/bin/python"
echo "示例：${VENV_DIR}/bin/python ${SCRIPT_DIR}/ruix.py doctor"
