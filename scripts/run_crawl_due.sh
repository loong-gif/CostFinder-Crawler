#!/bin/sh
# Daily scheduled crawl: plan due businesses (and keep the Firecrawl crawl monitors covering every scheduled business
# page), turn the Firecrawl checks of their pages into results, then record them into the schedule.
# Started by run_crawl_due.sh at the deploy root (utils/monitor_launchers.crawl_due_launcher), which records the
# run and its output in state/costfinder.db.
set -eu
BASE="${COSTFINDER_BASE:-/home/loong/costfinder_monitor}"
CAP="${CRAWL_DUE_CAP:-30}"
export PYTHONUNBUFFERED=1
cd "$BASE"
PY="$BASE/.venv/bin/python"

"$PY" scripts/promo_pipeline.py crawl-schedule plan --management-api --apply --cap "$CAP" --monitor-state-dir state
"$PY" scripts/promo_pipeline.py crawl-record --due state/crawl_schedule/due.json --monitor-state-dir state \
  --out state/crawl_schedule/results.json
"$PY" scripts/promo_pipeline.py crawl-schedule record --results state/crawl_schedule/results.json --apply
