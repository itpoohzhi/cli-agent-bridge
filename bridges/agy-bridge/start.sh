#!/usr/bin/env bash
# Запуск моста agy-bridge (DSH → Antigravity CLI `agy`).
# Ключ читается из окружения или ~/.dsh/.env; значение не печатается и не логируется.
# Транспорт — канонический лончер ~/.config/agy-launch/agy-cli.sh (egress-пиннинг
# Амстердам :10815, резерв hy2 :10811; прямой вызов запрещён — гео РФ).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin:${PATH:-}"
export AGY_BRIDGE_HOST="${AGY_BRIDGE_HOST:-127.0.0.1}"
export AGY_BRIDGE_PORT="${AGY_BRIDGE_PORT:-9887}"
if [[ -z "${AGY_BRIDGE_KEY:-}" && -f "$HOME/.dsh/.env" ]]; then
  _k="$(grep -E '^AGY_BRIDGE_KEY=' "$HOME/.dsh/.env" | cut -d= -f2- || true)"
  [[ -n "$_k" ]] && export AGY_BRIDGE_KEY="$_k"
fi
: "${AGY_BRIDGE_KEY:?AGY_BRIDGE_KEY is required}"
unset _k 2>/dev/null || true
# core.watchdog живёт в корне репозитория cli-agent-bridge: при симлинке деплоя server.py
# находит его сам (parents[2]); PYTHONPATH — страховка на случай копии вместо симлинка.
_RELEASE_REPO_ROOT="$(cd -P "$ROOT/../.." && pwd)"
if [[ -n "${CLI_AGENT_BRIDGE_ROOT:-}" ]]; then
  REPO_ROOT="$CLI_AGENT_BRIDGE_ROOT"
elif [[ -f "$_RELEASE_REPO_ROOT/deploy/bridge_start.py" ]]; then
  REPO_ROOT="$_RELEASE_REPO_ROOT"
else
  REPO_ROOT="$HOME/work/src/cli-agent-bridge"
fi
unset _RELEASE_REPO_ROOT 2>/dev/null || true
export PYTHONPATH="$REPO_ROOT${PYTHONPATH:+:$PYTHONPATH}"
mkdir -p "$ROOT/logs" "$ROOT/workspace"
cd "$ROOT"
# Phase 1 (CLM-01/CLM-02/OPEN-11): common env и runtime-квитанция загружаются только через Python-загрузчик без shell source/eval.
if [[ -n "${BRIDGE_COMMON_ENV_FILE:-}" || -n "${BRIDGE_RUNTIME_RECEIPT_PATH:-}" || "${BRIDGE_START_VIA_BOOTSTRAP:-0}" = "1" || -n "${BRIDGE_START_SERVER_CMD:-}" || -n "${BRIDGE_DURABLE_RETRY_LEDGER:-}" || $# -gt 0 ]]; then
  PYTHON_BIN="${PYTHON_BIN:-$HOME/.local/bin/python3}"
  [[ -x "$PYTHON_BIN" ]] || PYTHON_BIN="$(command -v python3)"
  _bs_args=(--profile agy --root "$ROOT" --python "$PYTHON_BIN" --exec)
  if [[ -n "${BRIDGE_START_SERVER_CMD:-}" ]]; then
    read -r -a _bs_cmd <<< "$BRIDGE_START_SERVER_CMD"
    _bs_args+=(--server-cmd "${_bs_cmd[@]}")
  elif [[ $# -gt 0 ]]; then
    if [[ "$1" = "--" || "$1" = "--server-cmd" || "$1" = --server-cmd=* ]]; then
      _bs_args+=("$@")
    else
      _bs_args+=(-- "$@")
    fi
  fi
  exec "$PYTHON_BIN" "$REPO_ROOT/deploy/bridge_start.py" "${_bs_args[@]}"
fi
PYTHON_BIN="${PYTHON_BIN:-$HOME/.local/bin/python3}"
[[ -x "$PYTHON_BIN" ]] || PYTHON_BIN="$(command -v python3)"
exec "$PYTHON_BIN" server.py
