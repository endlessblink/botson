#!/bin/bash
# Which commit does Botson run? Prints the full sha, or nothing and exit 1. Reads only.
#   botson-live.sh --host <ssh target>
# It reads what the bot wrote about itself when it started, not the folder: a folder that moved without a restart is not live.
set -euo pipefail
[ "${1:-}" = --host ] && [ -n "${2:-}" ] || { echo "live: --host is required" >&2; exit 2; }
sha=$(ssh -o BatchMode=yes -o ConnectTimeout=20 "$2" bash -s < <(cat <<'EOF'
cd "${BOTSON_REPO_DIR:-/opt/robotnik}" && systemctl is-active --quiet botson && kill -0 "$(cat data/bot.pid)" || exit 1
git -c safe.directory='*' rev-parse --verify -q "$(head -1 data/bot.version)^{commit}"
EOF
)) || { echo "live: the bot is not running, or does not say its commit" >&2; exit 1; }
[[ "$sha" =~ ^[0-9a-f]{40}$ ]] || { echo "live: no commit came back" >&2; exit 1; }
echo "$sha"
