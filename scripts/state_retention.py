# --apply 时持有 monitor 运行锁与 scheduled discovery 锁，删除后把清单存为 state/costfinder.db 的 state_retention 记录。
from __future__ import annotations

import argparse
import fcntl
import json
import os
import shutil
import sys
import time
from collections import Counter
from contextlib import ExitStack
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from utils import state_docs  # noqa: E402
from utils.monitor_price_store import run_lock  # noqa: E402
from utils.run_deadline import fits, wait_flock  # noqa: E402
from utils.scheduled_discovery import RETENTION_WAITING_LOCK  # noqa: E402
from utils.state_db import add_record, db_path, latest_record, transaction, vacuum  # noqa: E402
from utils.state_retention import plan  # noqa: E402

# 每删一项与 vacuum 之前要求的剩余时间；不够就停止，剩下的由下一次运行接着删除
DELETE_STEP_RESERVE_SECONDS = 60
SHANGHAI = ZoneInfo("Asia/Shanghai")


def deferred(state: Path, previous: dict, reason: str, now: datetime) -> int:
    since = datetime.fromisoformat(previous["since"]) if "since" in previous else now
    elapsed = now - since
    alert = elapsed >= timedelta(days=1) and not previous.get("alerted")
    status = {"since": since.isoformat(), "reason": reason, "alerted": alert or previous.get("alerted", False)}
    add_record(state, "retention_schedule", status)
    print(json.dumps({"phase": "retention_deferred", **status}), flush=True)
    return int(alert)


def size(path: Path) -> int:
    """磁盘上的字节数；只存在于 costfinder.db 的记录计 0。"""
    if path.is_file() or path.is_symlink():
        return path.lstat().st_size
    return sum((Path(folder) / name).lstat().st_size for folder, _, names in os.walk(path) for name in names)


def summary(base: Path, paths: list[Path], known_sizes: dict[Path, int] | None = None) -> dict:
    """known_sizes 给出删除前取得的字节数；缺省时现场读取。"""
    groups: Counter = Counter()
    sizes: Counter = Counter()
    for path in paths:
        group = "/".join(path.relative_to(base).parts[:2])
        groups[group] += 1
        sizes[group] += known_sizes[path] if known_sizes else size(path)
    return {"paths": len(paths), "bytes": sum(sizes.values()),
            "groups": {group: {"paths": groups[group], "bytes": sizes[group]} for group in sorted(groups)}}


def main() -> int:
    parser = argparse.ArgumentParser(description="Delete history files the monitor host no longer needs (prints the list without --apply)")
    parser.add_argument("--base", type=Path, default=ROOT, help="deploy directory (default: this checkout)")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--scheduled", action="store_true", help="每天完成一次，锁冲突时下一小时补跑")
    args = parser.parse_args()
    base = args.base.resolve()
    state = base / "state"
    if not args.apply:
        print(json.dumps(summary(base, plan(base)), indent=1))
        return 0
    if args.scheduled:
        from scripts.scheduled_discovery import site_capacity

        previous = latest_record(state, "retention_schedule") or {}
        now = datetime.now(SHANGHAI)
        # 部署当天可能已由旧版质检任务完成了清理。
        with transaction(state) as db:
            last = db.execute("select r.created_at from records r join runs t on t.id=r.run_id "
                              "where r.kind=? and t.task=? and t.exit_code=0 order by r.id desc limit 1",
                              ("state_retention", "data_quality")).fetchone()
        if (previous.get("completed") == now.date().isoformat()
                or (last and datetime.fromisoformat(last[0]).astimezone(SHANGHAI).date() == now.date())):
            print("retention_already_completed")
            return 0
        if not site_capacity(wait=False):
            return deferred(state, previous, "host_capacity", now)
    discovery = state / "scheduled_discovery"
    discovery.mkdir(parents=True, exist_ok=True)
    # 等待期间持有 waiting：scheduled-discovery 不再开始新批次，进行中的批次结束后释放 .lock
    with ExitStack() as stack:
        if not args.scheduled:
            stack.enter_context(run_lock(state))
        waiting = stack.enter_context((discovery / RETENTION_WAITING_LOCK).open("a"))
        lock = stack.enter_context((discovery / ".lock").open("a"))
        if args.scheduled:
            # 定时清理最后才取监控锁，等待 .lock 期间不占用它
            monitor = stack.enter_context((state / ".monitor.lock").open("a"))
            for name, handle in (("state_retention", waiting), ("scheduled_discovery", lock), ("monitor", monitor)):
                until = time.monotonic() + (300 if name == "scheduled_discovery" else 0)
                while True:
                    try:
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= until or not fits(DELETE_STEP_RESERVE_SECONDS):
                            return deferred(state, previous, name, datetime.now(SHANGHAI))
                        time.sleep(2)
        else:
            wait_flock(waiting, "state_retention")
            wait_flock(lock, "scheduled_discovery")
        if args.scheduled and not site_capacity(wait=False):
            return deferred(state, previous, "host_capacity", datetime.now(SHANGHAI))
        paths = plan(base)
        deleted = []
        sizes = {}
        for path in paths:
            if not fits(DELETE_STEP_RESERVE_SECONDS):
                print(json.dumps({"phase": "state_retention_budget_exhausted",
                                  "remaining": len(paths) - len(deleted)}), flush=True)
                break
            sizes[path] = size(path)
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            elif path.exists() or path.is_symlink():
                path.unlink()
            # 记录（utils/state_docs）：单条记录，或目录下的全部记录
            state_docs.remove(path)
            deleted.append(path)
        # 数量与字节只统计实际删除的路径，大小在删除前取得
        result = summary(base, deleted, sizes)
    complete = len(deleted) == len(paths)
    if db_path(state).is_file():
        if fits(DELETE_STEP_RESERVE_SECONDS):
            vacuum(state)
        else:
            complete = False
            print(json.dumps({"phase": "state_retention_vacuum_skipped", "reason": "remaining_time_below_reserve"}),
                  flush=True)
    add_record(state, "state_retention", {**result, "deleted": [str(path.relative_to(base)) for path in deleted]})
    print(json.dumps(result, indent=1))
    if args.scheduled:
        if not complete:
            raise RuntimeError("state_retention_incomplete")
        add_record(state, "retention_schedule", {"completed": datetime.now(SHANGHAI).date().isoformat()})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
