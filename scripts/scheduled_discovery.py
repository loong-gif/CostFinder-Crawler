# topic 与 area 批次的定时任务依次完成发现与登记、页面发现、审核、渲染、抓取、页面抽取、offer 抽取、服务关联与激活。
# 每一阶段的 SQL 写入监控主机 state/pending_sql/，由本机 pending-sql --apply 拉回执行，执行后进入下一阶段。
from __future__ import annotations

import argparse
import os
import sys
import json
import time
from pathlib import Path

from utils.area_discovery import add_area_arguments, area_from_args
from utils.gmaps_scraper_host import powershell
from utils.monitor_host import remote_powershell, remote_venv_python
from utils.scheduled_discovery import (COMMAND, ROOT, claims, ids_args, load,
                                       run, run_batch, run_parallel, save)
from utils.run_deadline import fits, wait_flock, run_group, item_limit
from utils.discovery_snapshot import DISCOVERY_TABLES, load_snapshot
from utils.topic_search_run import add_topic_arguments, topic_from_args

FOLLOW_INTERVAL_S = 300
FINAL_STAGES = ("done", "idle")


def create_remote(call: str) -> str:
    """在监控主机上执行 utils.scheduled_discovery 里建立批次的调用 call，返回批次名。"""
    code = ("from utils.scheduled_discovery import create_area_batch, create_topic_batch\n"
            f"print({call}.name)\n")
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
        # 暂停的批次要等新版本部署或下一次试探，跟随到此结束，状态里带有失败原因
        if status["stage"] in FINAL_STAGES or status.get("paused"):
            return status
        time.sleep(FOLLOW_INTERVAL_S)


def site_capacity(*, wait: bool = True) -> bool:
    # WSL1 内的进程统计不包含宿主机浏览器，直接读取 Windows 总负载。
    while fits(180):
        cpu, free = json.loads(powershell(
            r"ConvertTo-Json -Compress -InputObject (Get-Counter -Counter '\Processor(_Total)\% Processor Time','\Memory\Available MBytes').CounterSamples.CookedValue"
        ))
        if cpu < 80 and free >= 8192:
            return True
        print(f"waiting for host capacity: cpu={cpu:.1f}% free={free:.0f}MB", flush=True)
        if not wait:
            return False
        time.sleep(30)
    return False


def site_stages(args) -> int:
    snapshot = args.snapshot.resolve(strict=True)
    businesses = {r["business_id"] for r in load_snapshot(snapshot, DISCOVERY_TABLES)["businesses"]}
    paths = [ROOT / name for name in args.batches]
    if any(p.resolve().parent != ROOT or not p.is_dir() for p in paths) or len(paths) != len(set(paths)):
        raise ValueError("invalid discovery batches")
    env = dict(os.environ, COSTFINDER_DISCOVERY_SNAPSHOT=str(snapshot), TMPDIR=str(ROOT.parent / "tmp"))
    def advance(path):
        state = load(path)
        for current, action, after in (("discover", "discover-pages", "review"), ("review", "review-pages", "render"),
                                       ("render", "render-pages", "crawl")):
            if state["stage"] != current or not fits(180):
                continue
            command = [sys.executable, str(COMMAND), action, "--batch-dir", str(path / "pages")]
            if current == "discover":
                ids = state["business_ids"]
                if not ids or not set(ids) <= businesses:
                    raise ValueError(path.name)
                command.extend(["--limit", str(len(ids)), *ids_args(ids)])
            if current == "render":
                command.extend(["--shards", "2"])
            code, timeout = run_group(command, item_limit(2400), 60, env=env, line_prefix=f"[{path.name}] ")
            if code or timeout:
                return code or 124
            state["stage"] = after
            state.pop("failure", None)
            save(path, state)
        return 0
    with (ROOT / ".lock").open("a") as lock:
        wait_flock(lock, "scheduled_discovery")
        todo = [p for p in paths if load(p)["stage"] in ("discover", "review", "render")]
        failed, left = run_parallel(todo, claims, advance, 2, site_capacity)
        print(json.dumps(dict(failed=failed, remaining=left)))
        return int(bool(failed))


def main() -> int:
    parser = argparse.ArgumentParser(description="定时发现：不带子命令时恢复全部批次并按日程开始到期城市；topic 建立主题搜索批次；area 建立坐标区域批次；status 打印批次阶段与 SQL 文件")
    commands = parser.add_subparsers(dest="action")
    sites = commands.add_parser("sites", help="discover, review and render pages using one read-only snapshot")
    sites.add_argument("--snapshot", required=True, type=Path)
    sites.add_argument("batches", nargs="+")
    topic = commands.add_parser("topic", help="create a topic-search batch on the monitor host")
    add_topic_arguments(topic)
    topic.add_argument("--no-follow", action="store_true", help="exit after the batch is created")
    topic.add_argument("--reuse-search", metavar="BATCH",
                       help="reuse the search hits and Google Maps lookups of an earlier topic batch; only match and "
                            "register again under this batch's conditions")
    area = commands.add_parser("area", help="create a batch on the monitor host that registers every Google Maps "
                                            "place within a radius and processes it end to end")
    area.add_argument("--name", required=True, help="area name, e.g. the city at the center")
    area.add_argument("--state", required=True, help="two-letter state code")
    add_area_arguments(area)
    area.add_argument("--no-follow", action="store_true", help="exit after the batch is created")
    status =commands.add_parser("status", help="stage and SQL files of a batch on the monitor host")
    status.add_argument("batch")
    status.add_argument("--follow", action="store_true", help="keep reporting until the batch is done")
    batch = commands.add_parser("batch", help="advance one batch directory (run by the scheduled run, one process each)")
    batch.add_argument("path", type=Path)
    args = parser.parse_args()
    if args.action is None:
        run()
    elif args.action == "sites":
        return site_stages(args)
    elif args.action == "batch":
        print(f"{args.path}: {run_batch(args.path)}", flush=True)
    elif args.action in ("topic", "area"):
        if args.action == "topic":
            name = create_remote(f"create_topic_batch({topic_from_args(args)!r}, reuse_search={args.reuse_search!r})")
        else:
            name = create_remote(f"create_area_batch({area_from_args(args, args.name, args.state)!r})")
        print(f"batch {name}", flush=True)
        if not args.no_follow:
            follow(name)
    elif args.follow:
        follow(args.batch)
    else:
        print(json.dumps(remote_status(args.batch), ensure_ascii=False, indent=1))
    return 0
