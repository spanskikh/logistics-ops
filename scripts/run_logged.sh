#!/usr/bin/env bash
# Requires GNU/Linux bash and GNU coreutils (date -Iseconds, env, mkfifo, tee, tail).
# Combined .log appends stdout/stderr concurrently; use .stdout/.stderr for exact stream isolation.
set -euo pipefail
export PAGER=cat GIT_PAGER=cat GH_PAGER=cat

if [ $# -lt 3 ] || [ "$2" != "--" ]; then
  echo "Usage: $0 <task_name> -- <command...>" >&2
  exit 2
fi

TASK_NAME="$1"
shift 2

SAFE_NAME="$(printf '%s' "${TASK_NAME}" | tr -cs 'A-Za-z0-9._-' '_' | sed 's/\.\./_/g; s/^[._]*//; s/[._]*$//')"
if [ -z "${SAFE_NAME}" ]; then
  SAFE_NAME="task"
fi

MAX_TAIL_LINES="${RUN_LOGGED_MAX_LINES:-15}"
if ! [[ "${MAX_TAIL_LINES}" =~ ^[0-9]+$ ]]; then
  MAX_TAIL_LINES=15
fi

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOG_DIR="${ROOT_DIR}/logs"
mkdir -p "${LOG_DIR}"

STAMP="$(date +%Y%m%d-%H%M%S)"
PREFIX="${LOG_DIR}/${STAMP}-$$_${SAFE_NAME}"
OUT_FILE="${PREFIX}.stdout"
ERR_FILE="${PREFIX}.stderr"
ALL_FILE="${PREFIX}.log"
OUT_FIFO="${PREFIX}.out.fifo"
ERR_FIFO="${PREFIX}.err.fifo"

CHILD_PID=""
OUT_TEE_PID=""
ERR_TEE_PID=""

cleanup_fifos() {
  local pid
  if [ -n "${CHILD_PID}" ] && kill -0 "${CHILD_PID}" 2>/dev/null; then
    kill -TERM "${CHILD_PID}" 2>/dev/null || true
    wait "${CHILD_PID}" 2>/dev/null || true
  fi
  CHILD_PID=""
  for pid in "${OUT_TEE_PID}" "${ERR_TEE_PID}"; do
    if [ -n "${pid}" ] && kill -0 "${pid}" 2>/dev/null; then
      kill "${pid}" 2>/dev/null || true
      wait "${pid}" 2>/dev/null || true
    fi
  done
  OUT_TEE_PID=""
  ERR_TEE_PID=""
  rm -f "${OUT_FIFO}" "${ERR_FIFO}"
}

handle_signal() {
  local sig="$1"
  local code="$2"
  if [ -n "${CHILD_PID}" ] && kill -0 "${CHILD_PID}" 2>/dev/null; then
    kill "-${sig}" "${CHILD_PID}" 2>/dev/null || true
    if [ "${sig}" = "INT" ]; then
      kill -TERM "${CHILD_PID}" 2>/dev/null || true
    fi
    wait "${CHILD_PID}" 2>/dev/null || true
  fi
  CHILD_PID=""
  cleanup_fifos
  exit "${code}"
}

trap cleanup_fifos EXIT
trap 'handle_signal INT 130' INT
trap 'handle_signal TERM 143' TERM

mkfifo "${OUT_FIFO}" "${ERR_FIFO}"
: > "${OUT_FILE}"
: > "${ERR_FILE}"

START_ISO="$(date -Iseconds)"
START_EPOCH="$(date +%s)"

{
  echo "=== RUN START: ${START_ISO} | TASK: ${TASK_NAME} ==="
  echo "CMD: $*"
} | tee -a "${ALL_FILE}"

tee -a "${OUT_FILE}" "${ALL_FILE}" < "${OUT_FIFO}" >/dev/null &
OUT_TEE_PID=$!
tee -a "${ERR_FILE}" "${ALL_FILE}" < "${ERR_FIFO}" >/dev/null &
ERR_TEE_PID=$!

set +e
env --default-signal=INT,QUIT -- "$@" >"${OUT_FIFO}" 2>"${ERR_FIFO}" &
CHILD_PID=$!
wait "${CHILD_PID}"
EXIT_CODE=$?
CHILD_PID=""

wait "${OUT_TEE_PID}"
OUT_TEE_RC=$?
OUT_TEE_PID=""
wait "${ERR_TEE_PID}"
ERR_TEE_RC=$?
ERR_TEE_PID=""
set -e

if [ "${OUT_TEE_RC}" -ne 0 ] || [ "${ERR_TEE_RC}" -ne 0 ]; then
  echo "[run_logged] Error: tee log capture failed (stdout_rc=${OUT_TEE_RC}, stderr_rc=${ERR_TEE_RC})" >&2
  if [ "${EXIT_CODE}" -eq 0 ]; then
    EXIT_CODE=1
  fi
fi

emit_capped() {
  local file="$1"
  local label="$2"
  if [ ! -s "${file}" ]; then
    return 0
  fi
  if [ "${MAX_TAIL_LINES}" -eq 0 ]; then
    return 0
  fi
  local line_count
  line_count="$(awk 'END{print NR}' "${file}")"
  if [ "${line_count}" -gt "${MAX_TAIL_LINES}" ]; then
    echo "[run_logged] ${label} truncated: showing last ${MAX_TAIL_LINES} of ${line_count} lines (full: ${file})"
    tail -n "${MAX_TAIL_LINES}" "${file}"
  else
    cat "${file}"
  fi
  if [ "$(tail -c 1 "${file}" | wc -l)" -eq 0 ]; then
    printf '\n'
  fi
}

emit_capped "${OUT_FILE}" "stdout"
emit_capped "${ERR_FILE}" "stderr" >&2

END_ISO="$(date -Iseconds)"
END_EPOCH="$(date +%s)"
DURATION="$((END_EPOCH - START_EPOCH))"

if [ -s "${ALL_FILE}" ] && [ "$(tail -c 1 "${ALL_FILE}" | wc -l)" -eq 0 ]; then
  printf '\n' >> "${ALL_FILE}"
fi

{
  echo "=== RUN END: ${END_ISO} | DURATION: ${DURATION}s | EXIT_CODE: ${EXIT_CODE} ==="
  echo "ARTIFACTS: ${OUT_FILE} | ${ERR_FILE} | ${ALL_FILE}"
} | tee -a "${ALL_FILE}"

exit "${EXIT_CODE}"
