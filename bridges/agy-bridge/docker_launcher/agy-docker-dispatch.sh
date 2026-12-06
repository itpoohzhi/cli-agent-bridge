#!/usr/bin/env bash
set -euo pipefail

LAB="$(cd "$(dirname "$0")" && pwd)"
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:${PATH:-}"
export AGY_LAUNCH_ROOT="${AGY_LAUNCH_ROOT:-$LAB}"

PY="${AGY_PYTHON_BIN:-}"
if [[ -z "$PY" || ! -x "$PY" ]]; then
  PY="/opt/homebrew/bin/python3"
fi
if [[ ! -x "$PY" ]]; then
  PY="$(command -v python3 || true)"
fi
if [[ -z "$PY" || ! -x "$PY" ]]; then
  echo "agy-docker-dispatch: no usable python3 interpreter found" >&2
  exit 1
fi

exec "$PY" "$LAB/dispatch_main.py" "$@"
