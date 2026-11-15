"""监控主机上 Windows 定时任务调用的 shell 启动脚本，由 deploy_monitor_price_sync.py 部署。

每个任务经 run-task 运行：运行记录与输出写入 state/costfinder.db（runs、run_output），不再写 logs/*.log。
"""
from __future__ import annotations

from utils.egress_proxy import CONTROLLER, NO_PROXY, PROXY_URL
from utils.monitor_host import BASE

_SHELL = '#!/bin/sh\nset -eu\n'
_ENV = 'BASE="'+BASE+'"\nPY="$BASE/.venv/bin/python"\nexport BASE PY PYTHONUNBUFFERED=1\n'
_HEADER = _SHELL + _ENV
# 访问网页的任务经本机 mihomo 出网（utils/egress_proxy.py）：被网站屏蔽的域名走住宅代理，其余直连；
# 本机服务（Firecrawl、OCR、CPA）与 tailnet 地址不经代理
_PROXY_ENV = (f'export HTTP_PROXY={PROXY_URL} HTTPS_PROXY={PROXY_URL} http_proxy={PROXY_URL} '
              f'https_proxy={PROXY_URL} NO_PROXY={NO_PROXY} no_proxy={NO_PROXY}\n')
_WEB_HEADER = _HEADER + _PROXY_ENV


def run_task(task: str, command: str, *, notify: bool = False) -> str:
    """exec run-task 运行 command（shell 词法，可引用 $BASE、$PY）。"""
    return ('exec "$PY" "$BASE/scripts/promo_pipeline.py" run-task --state-dir "$BASE/state" --task '+task
            + (' --notify' if notify else '') + ' -- '+command+'\n')


def monitor_launcher(run_type: str, extra_args: str, *, yield_to_running: bool = False) -> bytes:
    """Run the monitor, then send the Feishu run summary; the task keeps the monitor's exit code.

    yield_to_running: 完整 monitor 持有锁时本次直接结束，不留运行记录（重试任务的工作由正在运行的完整 monitor 覆盖）。
    """
    yield_check = ('flock -n "$BASE/state/.monitor.lock" true || exit 0\n' if yield_to_running else '')
    return (_WEB_HEADER + 'mkdir -p "$BASE/state"\n' + yield_check + run_task(
        run_type, '"$PY" "$BASE/scripts/promo_pipeline.py" monitor --state-dir "$BASE/state"'+extra_args,
        notify=True)).encode()


def data_quality_launcher() -> bytes:
    """Daily deactivate-expired, quality, then state-retention; the host has no Supabase CLI, so quality runs its
    read.sql through the Supabase Management API read-only endpoint.

    Triggered hourly in server (Pacific) time; only the 09:00 Shanghai hour runs, so DST cannot shift it.
    The other hours exit 0 and overwrite the task's last result, so a failed run is reported to Feishu.
    """
    return (_SHELL + '[ "$(TZ=Asia/Shanghai date +%H)" = "09" ] || exit 0\n' + _ENV + _PROXY_ENV
            + 'mkdir -p "$BASE/state"\n' + run_task(
                "data_quality",
                "sh -c '\"$PY\" \"$BASE/scripts/promo_pipeline.py\" deactivate-expired "
                "--out-dir \"$BASE/state/pending_sql\" && \"$PY\" \"$BASE/scripts/promo_pipeline.py\" quality "
                "--state-dir \"$BASE/state\" --management-api --recheck && \"$PY\" \"$BASE/scripts/promo_pipeline.py\" "
                "state-retention --base \"$BASE\" --apply'", notify=True)).encode()


def discovery_launcher() -> bytes:
    return (_WEB_HEADER + 'mkdir -p "$BASE/state/tmp"\nexport TMPDIR="$BASE/state/tmp"\ncd "$BASE"\n'
            + run_task("scheduled_discovery", '"$PY" scripts/promo_pipeline.py scheduled-discovery')).encode()


def crawl_due_launcher() -> bytes:
    return (_WEB_HEADER + 'cd "$BASE"\n'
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
