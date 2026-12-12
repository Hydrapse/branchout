#!/usr/bin/env bash
set -euo pipefail
here="$(cd -- "$(dirname -- "$0")" && pwd)"
[[ -f "$here/.venv/pyvenv.cfg" ]] || { echo 'First run bash setup.sh' >&2; exit 2; }
export PATH="$here/node_modules/.bin:$here/.venv/bin:$PATH"
export PYTHONPATH="$here" PYTHONDONTWRITEBYTECODE=1 PYTHONNOUSERSITE=1
exec "$here/.venv/bin/python" -m branchout "$@"
