# 由 deploy_monitor_price_sync.py 部署。每个任务经 run-task 运行，运行记录与输出写入 state/costfinder.db（runs、run_output），不写 logs/*.log
from __future__ import annotations

from utils.egress_proxy import CONTROLLER
from utils.monitor_host import BASE

_SHELL = '#!/bin/sh\nset -eu\n'
# 任务默认直连，不设 HTTP(S)_PROXY；被屏蔽的诊所域名由 Firecrawl、ego-lite 与 egress_proxy.clinic_proxies 经 mihomo
_ENV = ('BASE="'+BASE+'"\nPY="$BASE/.venv/bin/python"\nexport BASE PY PYTHONUNBUFFERED=1\n'
        'unset HTTP_PROXY HTTPS_PROXY ALL_PROXY http_proxy https_proxy all_proxy\n')
_HEADER = _SHELL + _ENV


def run_task(task: str, command: str, *, notify: bool = False) -> str:
    """exec run-task 运行 command（shell 词法，可引用 $BASE、$PY）。"""
    return ('exec "$PY" "$BASE/scripts/promo_pipeline.py" run-task --state-dir "$BASE/state" --task '+task
            + (' --notify' if notify else '') + ' -- '+command+'\n')


def monitor_launcher(run_type: str, extra_args: str, *, yield_to_running: bool = False) -> bytes:
    """Run the monitor, then send the Feishu run summary; the task keeps the monitor's exit code.

    yield_to_running: 完整 monitor 持有锁时本次直接结束，不留运行记录（重试任务的工作由正在运行的完整 monitor 覆盖）。
    """
    yield_check = ('flock -n "$BASE/state/.monitor.lock" true || exit 0\n' if yield_to_running else '')
    return (_HEADER + 'mkdir -p "$BASE/state"\n' + yield_check + run_task(
        run_type, '"$PY" "$BASE/scripts/promo_pipeline.py" monitor --state-dir "$BASE/state"'+extra_args,
        notify=True)).encode()


def data_quality_launcher() -> bytes:
    """Daily deactivate-expired and quality; the host has no Supabase CLI, so quality runs its
    read.sql through the Supabase Management API read-only endpoint.

    Triggered hourly in server (Pacific) time; only the 09:00 Shanghai hour runs, so DST cannot shift it.
    The other hours exit 0 and overwrite the task's last result, so a failed run is reported to Feishu.
    """
    return (_SHELL + '[ "$(TZ=Asia/Shanghai date +%H)" = "09" ] || exit 0\n' + _ENV
            + 'mkdir -p "$BASE/state"\n' + run_task(
                "data_quality",
                "sh -c '\"$PY\" \"$BASE/scripts/promo_pipeline.py\" deactivate-expired "
                "--out-dir \"$BASE/state/pending_sql\" && \"$PY\" \"$BASE/scripts/promo_pipeline.py\" quality "
                "--state-dir \"$BASE/state\" --management-api --recheck'", notify=True)).encode()


def state_retention_launcher() -> bytes:
    return (_HEADER + 'mkdir -p "$BASE/state"\n' + run_task(
        "state_retention", '"$PY" "$BASE/scripts/promo_pipeline.py" state-retention --base "$BASE" --apply --scheduled',
        notify=True)).encode()


def discovery_launcher() -> bytes:
    return (_HEADER + 'mkdir -p "$BASE/state/tmp"\nexport TMPDIR="$BASE/state/tmp"\ncd "$BASE"\n'
            + run_task("scheduled_discovery", '"$PY" scripts/promo_pipeline.py scheduled-discovery')).encode()


def crawl_due_launcher() -> bytes:
    return (_HEADER + 'cd "$BASE"\n'
            + run_task("crawl_due", 'sh "$BASE/scripts/run_crawl_due.sh"')).encode()


def services_launcher() -> bytes:
    """loong 登录后以 root 启动出网分流的 mihomo（127.0.0.1:7891）与 WSL 中的 dockerd，
    再启动 Firecrawl（3002，经 mihomo 出网）与 CPA（8317）的容器。

    WSL1 的 /run 不随主机重启清空：dockerd 未运行时先删除上次留下的 pid、socket 与 containerd 运行目录，
    否则容器启动报 "failed to start shim: ... file exists"。
    """
    steps = (
        'sh "$BASE/infra/egress_proxy/install.sh"\n'
        '"$PY" "$BASE/scripts/promo_pipeline.py" egress-proxy config --state-dir "$BASE/state"\n'
        f'if ! curl -s -m 5 {CONTROLLER}/version >/dev/null; then\n'
        '  setsid /home/loong/egress_proxy/mihomo -d "$BASE/state/egress" -f "$BASE/state/egress/config.yaml" '
        '>>/var/log/mihomo.log 2>&1 </dev/null &\n'
        '  tries=0\n'
        f'  until curl -s -m 5 {CONTROLLER}/version >/dev/null; do\n'
        '    tries=$((tries + 1)); [ "$tries" -le 30 ] || { echo mihomo_not_ready; exit 1; }; sleep 1\n'
        '  done\n'
        'fi\n'
        'if ! docker info >/dev/null 2>&1; then\n'
        '  rm -rf /var/run/docker.pid /var/run/docker.sock /var/run/docker/containerd /run/containerd\n'
        '  setsid dockerd >>/var/log/dockerd.log 2>&1 </dev/null &\n'
        '  tries=0\n'
        '  until docker info >/dev/null 2>&1; do\n'
        '    tries=$((tries + 1)); [ "$tries" -le 90 ] || { echo dockerd_not_ready; exit 1; }; sleep 2\n'
        '  done\n'
        'fi\n'
        'cd /home/loong/firecrawl && docker compose up -d\n'
        'cd /home/loong/cliproxyapi && docker compose up -d\n'
        'docker ps --format "{{.Names}} {{.Status}}"\n')
    return (_HEADER + run_task("services", "sh -c '" + steps + "'")).encode()


def ocr_service_launcher() -> bytes:
    """PaddleOCR 服务：独立的 Python 3.12 环境（/home/loong/ocr_service），只监听本机 127.0.0.1:8082。"""
    return (_HEADER + 'OCR=/home/loong/ocr_service\nexport LD_LIBRARY_PATH="$OCR/lib_root/usr/lib/x86_64-linux-gnu"\n'
            'cd "$BASE"\n' + run_task("ocr_service", '"$OCR/venv/bin/python" -m utils.ocr_service')).encode()


def qa_dashboard_launcher() -> bytes:
    """offer QA 看板常驻服务（docs/qa_dashboard.md），监听主机的 Tailscale 地址。"""
    return (_HEADER + 'cd "$BASE"\n' + run_task(
        "qa_dashboard", '"$PY" "$BASE/scripts/promo_pipeline.py" qa-dashboard --state-dir "$BASE/state"')).encode()
