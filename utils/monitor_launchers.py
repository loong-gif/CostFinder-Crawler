"""监控主机上 Windows 定时任务调用的 shell 启动脚本，由 deploy_monitor_price_sync.py 部署。"""
from __future__ import annotations

from utils.monitor_host import BASE


def monitor_launcher(log: str, run_type: str, extra_args: str, *, yield_to_running: bool = False) -> bytes:
    """Run the monitor, then send the Feishu run summary; the task keeps the monitor's exit code.

    yield_to_running: 完整 monitor 持有锁时本次直接结束（重试任务的工作由正在运行的完整 monitor 覆盖）。
    """
    yield_check = ('flock -n "$BASE/state/.monitor.lock" true || { echo "monitor running, skipped"; exit 0; }\n'
                   if yield_to_running else '')
    return (
        '#!/bin/sh\nset -eu\nBASE="'+BASE+'"\nmkdir -p "$BASE/logs" "$BASE/state"\n'
        'exec >>"$BASE/logs/'+log+'" 2>&1\ndate -u\n' + yield_check +
        'export PYTHONUNBUFFERED=1\n'
        'PY="$BASE/.venv/bin/python"\nSTARTED="$(date -u +%Y-%m-%dT%H:%M:%S+00:00)"\nCODE=0\n'
        '"$PY" "$BASE/scripts/promo_pipeline.py" monitor --state-dir "$BASE/state"'+extra_args+' || CODE=$?\n'
        '"$PY" "$BASE/scripts/promo_pipeline.py" notify-run --state-dir "$BASE/state" '
        '--run-type '+run_type+' '
        '--started-at "$STARTED" --exit-code "$CODE" --log "$BASE/logs/'+log+'"\n'
        'exit "$CODE"\n').encode()


def data_quality_launcher() -> bytes:
    """Daily deactivate-expired and quality; the host has no Supabase CLI, so quality runs its read.sql through
    the Supabase Management API read-only endpoint.

    Triggered hourly in server (Pacific) time; only the 09:00 Shanghai hour runs, so DST cannot shift it.
    The other hours exit 0 and overwrite the task's last result, so a failed run is reported to Feishu.
    """
    return (
        '#!/bin/sh\nset -eu\n[ "$(TZ=Asia/Shanghai date +%H)" = "09" ] || exit 0\nBASE="'+BASE+'"\n'
        'mkdir -p "$BASE/logs" "$BASE/state"\nexec >>"$BASE/logs/data_quality.log" 2>&1\ndate -u\n'
        'export PYTHONUNBUFFERED=1\nPY="$BASE/.venv/bin/python"\n'
        'STARTED="$(date -u +%Y-%m-%dT%H:%M:%S+00:00)"\nCODE=0\n'
        '"$PY" "$BASE/scripts/promo_pipeline.py" deactivate-expired --out-dir "$BASE/state/pending_sql" && '
        '"$PY" "$BASE/scripts/promo_pipeline.py" quality --state-dir "$BASE/state" --management-api --recheck '
        '|| CODE=$?\n'
        '[ "$CODE" -eq 0 ] || "$PY" "$BASE/scripts/promo_pipeline.py" notify-run --state-dir "$BASE/state" '
        '--run-type data_quality --started-at "$STARTED" --exit-code "$CODE" --log "$BASE/logs/data_quality.log"\n'
        'exit "$CODE"\n').encode()


def discovery_launcher() -> bytes:
    return (
        '#!/bin/sh\nset -eu\nBASE="'+BASE+'"\nmkdir -p "$BASE/logs" "$BASE/state/tmp"\n'
        'exec >>"$BASE/logs/scheduled_discovery.log" 2>&1\ndate -u\n'
        'export PYTHONUNBUFFERED=1 TMPDIR="$BASE/state/tmp"\ncd "$BASE"\n'
        'exec "$BASE/.venv/bin/python" scripts/promo_pipeline.py scheduled-discovery\n').encode()
