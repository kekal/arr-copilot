#!/bin/sh
# Run tests on the stand as it is, without a reset: stand/again.sh [pytest arguments]
set -eu
cd "$(dirname "$0")/.."
export MCP_TOKEN=stand QBITTORRENT_USERNAME=stand QBITTORRENT_PASSWORD=stand
SERVER_ADDRESS=$(sed -n 's/^SERVER_ADDRESS=//p' .env 2>/dev/null || true)
export SERVER_ADDRESS
docker compose -f stand/compose.yaml --profile tests run --rm tests pytest -p no:cacheprovider "$@"
