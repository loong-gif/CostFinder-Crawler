"""Run one scheduled task and record it in <state-dir>/costfinder.db (runs, run_output) instead of a log file.

The command's stdout and stderr are saved line by line and echoed. The child gets COSTFINDER_RUN_ID and
COSTFINDER_RUN_STATE, so the records it saves (utils/state_db.add_record) belong to this run and this database.
--notify sends the Feishu run notice for --task once the command ends (see scripts/notify_monitor_run.py).
"""
from __future__ import annotations

import argparse
import os
import queue
import shlex
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from utils.run_records import add_output, finish_run, output_tail, start_run  # noqa: E402
from utils.state_db import RUN_ID_ENV, RUN_STATE_ENV, now  # noqa: E402

FLUSH_SECONDS = 1.0
FLUSH_LINES = 200
PIPE_GRACE_SECONDS = 5.0
NOTIFY_TAIL_LINES = 15
# 每个定时任务的运行上限（分钟），依据 docs/monitor_run_records.md「运行上限」中的实测时长；None 为常驻服务。
# 超时后整个进程组先收 SIGTERM，KILL_GRACE_SECONDS 秒后 SIGKILL，运行记为 TIMEOUT_EXIT。
TASK_TIMEOUT_MINUTES = {
    "full_monitor": 12 * 60,
    "failure_retry": 55,
    "data_quality": 120,
    "scheduled_discovery": 120,
    "crawl_due": 30,
    "services": 20,
    "ocr_service": None,
}
KILL_GRACE_SECONDS = 60.0
TIMEOUT_EXIT = 124


def _pump(stream, lines: queue.Queue) -> None:
    for raw in iter(stream.readline, b""):
        text = raw.decode("utf-8", errors="replace").rstrip("\n")
        sys.stdout.write(text + "\n")
        sys.stdout.flush()
        lines.put((now(), text))
    lines.put(None)


def _signal_group(child: subprocess.Popen, signum: int) -> None:
    try:
        os.killpg(child.pid, signum)
    except ProcessLookupError:
        pass


def run(state_dir: Path, task: str, command: list[str], notify: bool, timeout_minutes: float | None) -> int:
    run_id = start_run(state_dir, task, shlex.join(command))
    started_at = now()
    # 独立进程组：超时与转发的信号送到命令派生的全部进程（批次子进程、浏览器等）
    child = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True,
                             env={**os.environ, RUN_ID_ENV: str(run_id), RUN_STATE_ENV: str(Path(state_dir).resolve())})
    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(signum, lambda number, _frame: _signal_group(child, number))
    lines: queue.Queue = queue.Queue()
    threading.Thread(target=_pump, args=(child.stdout, lines), daemon=True).start()
    deadline = None if timeout_minutes is None else time.monotonic() + timeout_minutes * 60
    terminated_at = None
    batch, flushed, ended, exited_at = [], time.monotonic(), False, None
    while not ended:
        if deadline is not None and terminated_at is None and time.monotonic() >= deadline and child.poll() is None:
            message = f"run_task_timeout: task {task} exceeded {timeout_minutes:g} minutes; terminating"
            print(message, flush=True)
            batch.append((now(), message))
            _signal_group(child, signal.SIGTERM)
            terminated_at = time.monotonic()
        if terminated_at is not None and time.monotonic() - terminated_at >= KILL_GRACE_SECONDS:
            _signal_group(child, signal.SIGKILL)
        try:
            item = lines.get(timeout=FLUSH_SECONDS)
        except queue.Empty:
            item = ()
        if item is None:
            ended = True
        elif item:
            batch.append(item)
        # 命令留下的后台进程（如 setsid dockerd）可能继承输出管道：命令结束后最多再收 PIPE_GRACE 秒
        if exited_at is None and child.poll() is not None:
            exited_at = time.monotonic()
        if exited_at is not None and time.monotonic() - exited_at >= PIPE_GRACE_SECONDS:
            ended = True
        if batch and (ended or len(batch) >= FLUSH_LINES or time.monotonic() - flushed >= FLUSH_SECONDS):
            add_output(state_dir, run_id, batch)
            batch, flushed = [], time.monotonic()
    code = child.wait()
    if terminated_at is not None:
        code = TIMEOUT_EXIT
    finish_run(state_dir, run_id, code)
    if notify:
        from scripts.notify_monitor_run import notify as send_notice
        send_notice(state_dir, task, started_at, code, output_tail(state_dir, run_id, NOTIFY_TAIL_LINES))
    return code


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--task", required=True)
    parser.add_argument("--notify", action="store_true")
    parser.add_argument("--timeout-minutes", type=float,
                        help="run limit for a task not listed in TASK_TIMEOUT_MINUTES (one-off commands)")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="-- command [args ...]")
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("missing command after --")
    if args.task in TASK_TIMEOUT_MINUTES:
        if args.timeout_minutes is not None:
            parser.error(f"task {args.task} has its limit in TASK_TIMEOUT_MINUTES")
        timeout = TASK_TIMEOUT_MINUTES[args.task]
    elif args.timeout_minutes is None:
        parser.error(f"task {args.task} has no run limit: add it to TASK_TIMEOUT_MINUTES or pass --timeout-minutes")
    else:
        timeout = args.timeout_minutes
    return run(args.state_dir, args.task, command, args.notify, timeout)


if __name__ == "__main__":
    raise SystemExit(main())
