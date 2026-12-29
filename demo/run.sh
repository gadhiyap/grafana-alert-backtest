#!/bin/sh
# Load the sample metrics into a local Prometheus and replay the sample plan.
# Extra arguments go to the tool, for example: demo/run.sh --format markdown
set -eu
cd "$(dirname "$0")/.."

if [ ! -s demo/data/metrics.om ]; then
  mkdir -p demo/data
  python3 demo/generate.py > demo/data/metrics.tmp
  mv demo/data/metrics.tmp demo/data/metrics.om
fi
docker compose up -d --wait prometheus >&2

python3 -m grafana_alert_backtest demo/plan.json \
  --prometheus-url http://localhost:9090 \
  --incidents demo/incidents.csv \
  --from 2026-12-01T06:00:00Z --to 2026-12-15T00:00:00Z \
  "$@"
