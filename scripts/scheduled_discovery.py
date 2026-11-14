"""定时发现：不带子命令时恢复全部批次并按日程开始到期城市（监控主机每 5 分钟运行）。

topic：在监控主机上建立主题搜索批次并立即启动定时任务，之后定时任务依次完成主题搜索与登记、页面发现、审核、渲染、
抓取、页面抽取、offer 抽取、服务关联与激活。每一阶段的 SQL 写入监控主机 state/pending_sql/，由本机 pending-sql --apply
拉回执行，执行后进入下一阶段。命令每 5 分钟打印一次批次阶段与已生成的 SQL 文件，批次完成时退出（--no-follow 建立后即退出）。
status：打印批次的阶段与 SQL 文件；--follow 持续跟踪到批次完成。
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from utils.monitor_host import remote_powershell, remote_venv_python
from utils.scheduled_discovery import run, run_batch
from utils.topic_search_run import add_topic_arguments, topic_from_args

FOLLOW_INTERVAL_S = 300
FINAL_STAGES = ("done", "idle")


def create_remote(topic: dict, reuse_search: str | None) -> str:
    code = ("from utils.scheduled_discovery import create_topic_batch\n"
            f"print(create_topic_batch({topic!r}, reuse_search={reuse_search!r}).name)\n")
    name = remote_venv_python(code).strip()
    # 定时任务设为 IgnoreNew：正在运行时这次启动被忽略，5 分钟内的下一次运行处理新批次
    remote_powershell("schtasks /run /tn CostFinderScheduledDiscovery | Out-Null")
    return name


def remote_status(name: str) -> dict:
    code = ("import json\nfrom utils.scheduled_discovery import ROOT, batch_status\n"
            f"print(json.dumps(batch_status(ROOT / {name!r})))\n")
    return json.loads(remote_venv_python(code))


def follow(name: str) -> dict:
    shown = None
    while True:
        status = remote_status(name)
        if status != shown:
            print(time.strftime("%Y-%m-%d %H:%M:%S"), json.dumps(status, ensure_ascii=False, indent=1), flush=True)
            shown = status
        if status["stage"] in FINAL_STAGES:
            return status
        time.sleep(FOLLOW_INTERVAL_S)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="action")
    topic = commands.add_parser("topic", help="create a topic-search batch on the monitor host")
    add_topic_arguments(topic)
    topic.add_argument("--no-follow", action="store_true", help="exit after the batch is created")
    topic.add_argument("--reuse-search", metavar="BATCH",
                       help="reuse the search hits and Google Maps lookups of an earlier topic batch; only match and "
                            "register again under this batch's conditions")
    status = commands.add_parser("status", help="stage and SQL files of a batch on the monitor host")
    status.add_argument("batch")
    status.add_argument("--follow", action="store_true", help="keep reporting until the batch is done")
    batch = commands.add_parser("batch", help="advance one batch directory (run by the scheduled run, one process each)")
    batch.add_argument("path", type=Path)
    args = parser.parse_args()
    if args.action is None:
        run()
    elif args.action == "batch":
        print(f"{args.path}: {run_batch(args.path)}", flush=True)
    elif args.action == "topic":
        name = create_remote(topic_from_args(args), args.reuse_search)
        print(f"batch {name}", flush=True)
        if not args.no_follow:
            follow(name)
    elif args.follow:
        follow(args.batch)
    else:
        print(json.dumps(remote_status(args.batch), ensure_ascii=False, indent=1))
    return 0
