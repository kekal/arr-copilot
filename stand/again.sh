#!/bin/sh
# Run some tests on the stand after run.sh, with the present code but without a reset of the services.
# Name them: test_1_story.py needs an empty library, so the whole suite passes only through run.sh.
set -eu
[ $# -gt 0 ] || { echo "usage: stand/again.sh TESTS..., the whole suite is stand/run.sh" >&2; exit 2; }
cd "$(dirname "$0")/.."
export MCP_TOKEN=stand QBITTORRENT_USERNAME=stand QBITTORRENT_PASSWORD=stand
SERVER_ADDRESS=$(sed -n 's/^SERVER_ADDRESS=//p' .env 2>/dev/null || true)
export SERVER_ADDRESS
stand() { docker compose -f stand/compose.yaml "$@"; }
trap 'stand stop -t 5' EXIT
stand build -q
stand up -d --quiet-pull
stand --profile tests run --rm tests pytest -p no:cacheprovider "$@"
