#!/usr/bin/env bash
# Isolated installation, never modifies user's Codex or Claude configuration.
set -euo pipefail
cd "$(dirname "$0")"
for exe in node npm git uv; do command -v "$exe" >/dev/null || { echo "Missing $exe" >&2; exit 1; }; done
umask 077
mkdir -p deps
checkout() {
    local remote="$1" rev="$2" dir="$3"
    if [[ ! -d "$dir" ]]; then
        local partial
        partial=$(mktemp -d "$PWD/deps/install.XXXXXX")
        git init -q "$partial"
        git -C "$partial" remote add origin "$remote"
        git -C "$partial" fetch --depth 1 --quiet origin "$rev"
        git -C "$partial" checkout --quiet --detach FETCH_HEAD
        mv "$partial" "$dir"
    fi
    if [[ "$(git -C "$dir" rev-parse HEAD)" != "$rev" ]] || [[ -n "$(git -C "$dir" status --porcelain)" ]]; then
        echo "$dir should be an unmodified checkout of $rev" >&2; exit 1
    fi
}
checkout https://github.com/RISE-X-Lab/SPROUT.git 6b73b753d27d1829630f0f840e11d749f4f49dac deps/sprout
checkout https://github.com/psf/requests.git 147c8511ddbfa5e8f71bbf5c18ede0c4ceb3bba4 deps/requests
if [[ ! -x .venv/bin/python ]]; then uv venv --python 3.12 .venv; fi
export UV_LINK_MODE=copy
uv pip install --python .venv/bin/python -r requirements.txt -e ./deps/sprout
npm ci --ignore-scripts --include=optional --no-audit --no-fund
.venv/bin/python -c 'from branchout.state import Checkpointer;print("SPROUT", Checkpointer.__module__)'
node -p '"Claude Agent SDK "+require("./node_modules/@anthropic-ai/claude-agent-sdk/package.json").version'
node_modules/.bin/codex --version
