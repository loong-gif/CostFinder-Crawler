import os
import subprocess
import time
from pathlib import Path

from utils.monitor_price_store import read_json


def echo(*args):
    return list(args)


def sleep_long():
    time.sleep(600)


def sleep_with_grandchild(pid_file):
    # 记下自己与孙进程的进程号，再一直等待：超时后整个进程组都要被结束
    grandchild = subprocess.Popen(["sleep", "600"])
    Path(pid_file).write_text(f"{os.getpid()} {grandchild.pid}")
    time.sleep(600)


def exit_three(*arguments):
    os._exit(3)


def ready_plan(path):
    event = read_json(Path(path))
    return {"status": "ready", "operations": [], "review": [], "event_id": event["event_id"]}


def slow_event(path, root, snapshot_path):
    time.sleep(60)
    return {"plan": ready_plan(path), "steps": {"total": 60.0}}


def fast_event(path, root, snapshot_path):
    return {"plan": ready_plan(path), "steps": {"render": 0.6, "extract": 0.3, "plan": 0.1, "total": 1.0}}


def mixed_event(path, root, snapshot_path):
    # url 含 slow 的事件较晚完成，完成时留下标记文件
    if "slow" in read_json(Path(path))["url"]:
        time.sleep(3)
        (Path(root) / "slow_done").write_text("done")
    return {"plan": ready_plan(path), "steps": {"render": 0.6, "extract": 0.3, "plan": 0.1, "total": 1.0}}
