# 子进程获得 COSTFINDER_RUN_ID 和 COSTFINDER_RUN_STATE，它保存的记录（utils/state_db.add_record）归属本次运行和本数据库。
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

from utils.run_deadline import (  # noqa: E402
    DEADLINE_ENV, MAX_TIMEOUT_MINUTES, TASK_TIMEOUT_MINUTES, TIMEOUT_EXIT, signal_session, stop_session,
)
from utils.run_records import add_output, finish_run, output_tail, start_run  # noqa: E402
from utils.state_db import RUN_ID_ENV, RUN_STATE_ENV, now  # noqa: E402

FLUSH_SECONDS = 1.0
FLUSH_LINES = 200
PIPE_GRACE_SECONDS = 5.0
NOTIFY_TAIL_LINES = 15
# 超时后整个进程组先收 SIGTERM，KILL_GRACE_SECONDS 秒后 SIGKILL，运行记为 TIMEOUT_EXIT。
KILL_GRACE_SECONDS = 60.0
# 子进程看到的截止时间比强制结束早 SOFT_MARGIN：留给它停止开始新项后写报告、生成 SQL、释放锁
SOFT_MARGIN_SECONDS = 300.0
SOFT_MARGIN_SHARE = 0.1


def _pump(stream, lines: queue.Queue) -> None:
    for raw in iter(stream.readline, b""):
        text = raw.decode("utf-8", errors="replace").rstrip("\n")
        sys.stdout.write(text + "\n")
        sys.stdout.flush()
        lines.put((now(), text))
    lines.put(None)


def _child_env(run_id: int, state_dir: Path, timeout_minutes: float | None) -> dict:
    env = {**os.environ, RUN_ID_ENV: str(run_id), RUN_STATE_ENV: str(Path(state_dir).resolve())}
    env.pop(DEADLINE_ENV, None)
    if timeout_minutes is not None:
        limit = timeout_minutes * 60
        env[DEADLINE_ENV] = repr(time.time() + limit - min(SOFT_MARGIN_SECONDS, limit * SOFT_MARGIN_SHARE))
    return env


def run(state_dir: Path, task: str, command: list[str], notify: bool, timeout_minutes: float | None) -> int:
    run_id = start_run(state_dir, task, shlex.join(command))
    started_at = now()
    # 独立会话：超时与转发的信号送到命令派生的全部进程，包括单项各自的进程组（事件、批次子进程、浏览器桥接等）
    child = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True,
                             env=_child_env(run_id, state_dir, timeout_minutes))
    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(signum, lambda number, _frame: signal_session(child.pid, number))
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
            signal_session(child.pid, signal.SIGTERM)
            terminated_at = time.monotonic()
        if terminated_at is not None and time.monotonic() - terminated_at >= KILL_GRACE_SECONDS:
            signal_session(child.pid, signal.SIGKILL)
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
    # 命令结束后会话里留下的进程（浏览器桥接、批次子进程等）一并结束，释放它们持有的锁、端口与浏览器空间
    stop_session(child.pid, KILL_GRACE_SECONDS)
    if terminated_at is not None:
        code = TIMEOUT_EXIT
    finish_run(state_dir, run_id, code)
    # 飞书与 Webhook 各自发送，任一方失败只告警，不影响另一方，也不改变任务退出码
    try:
        from scripts.report_webhook import report_run
        report_run(state_dir, task, run_id)
    except Exception as exc:
        print(f"webhook_warning: {type(exc).__name__}: {str(exc)[:200]}", file=sys.stderr, flush=True)
    # 超时一律通知，不带 --notify 的任务也通知
    if notify or code == TIMEOUT_EXIT:
        from scripts.notify_monitor_run import notify as send_notice
        try:
            send_notice(state_dir, task, started_at, code, output_tail(state_dir, run_id, NOTIFY_TAIL_LINES), run_id)
        except Exception as exc:
            print(f"feishu_warning: {type(exc).__name__}: {str(exc)[:200]}", file=sys.stderr, flush=True)
    return code


def main() -> int:
    parser = argparse.ArgumentParser(description="Run one scheduled task and record it in <state-dir>/costfinder.db (runs, run_output); --notify sends the Feishu run notice")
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
    elif not 0 < args.timeout_minutes <= MAX_TIMEOUT_MINUTES:
        parser.error(f"--timeout-minutes must be in (0, {MAX_TIMEOUT_MINUTES}]")
    else:
        timeout = args.timeout_minutes
    return run(args.state_dir, args.task, command, args.notify, timeout)


if __name__ == "__main__":
    raise SystemExit(main())
