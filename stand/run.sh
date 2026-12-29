#!/bin/sh
# Bring the stand to its initial state and run the tests: stand/run.sh [pytest arguments]
set -eu
cd "$(dirname "$0")/.."
# compose.yaml demands these; the stand sets its own values.
export MCP_TOKEN=stand QBITTORRENT_USERNAME=stand QBITTORRENT_PASSWORD=stand
SERVER_ADDRESS=$(sed -n 's/^SERVER_ADDRESS=//p' .env 2>/dev/null || true)
export SERVER_ADDRESS
stand() { docker compose -f stand/compose.yaml "$@"; }
stand --profile tests down -v --remove-orphans
# The ports are open to the network and the passwords are known, so nothing keeps running after the tests.
trap 'stand stop -t 5' EXIT
stand build -q
stand up -d --quiet-pull
stand --profile tests run --rm tests pytest -p no:cacheprovider "$@"
