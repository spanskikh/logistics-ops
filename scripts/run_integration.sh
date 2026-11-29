#!/usr/bin/env bash
set -euo pipefail

export PAGER=cat
export GIT_PAGER=cat
export GH_PAGER=cat

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
REPO_SLUG="$(basename "${REPO_ROOT}" | tr '-' '_')"

cd "${REPO_ROOT}"

# CAPA-010: Python interpreter fallback chain
if [ -z "${PYTHON_BIN:-}" ]; then
  if [ -x "${REPO_ROOT}/.venv/bin/python" ]; then
    PYTHON_BIN="${REPO_ROOT}/.venv/bin/python"
  elif command -v python3 >/dev/null 2>&1; then
    PYTHON_BIN="$(command -v python3)"
  else
    PYTHON_BIN="python"
  fi
fi

if [[ -f ".env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source ".env"
  set +a
fi

exec "${SCRIPT_DIR}/run_logged.sh" "integration_${REPO_SLUG}" -- \
  "${PYTHON_BIN}" -m pytest -v -m integration "$@"
