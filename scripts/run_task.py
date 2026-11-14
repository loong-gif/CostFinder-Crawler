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


def _pump(stream, lines: queue.Queue) -> None:
    for raw in iter(stream.readline, b""):
        text = raw.decode("utf-8", errors="replace").rstrip("\n")
        sys.stdout.write(text + "\n")
        sys.stdout.flush()
        lines.put((now(), text))
    lines.put(None)


def run(state_dir: Path, task: str, command: list[str], notify: bool) -> int:
    run_id = start_run(state_dir, task, shlex.join(command))
    started_at = now()
    child = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             env={**os.environ, RUN_ID_ENV: str(run_id), RUN_STATE_ENV: str(Path(state_dir).resolve())})
    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(signum, lambda number, _frame: child.send_signal(number))
    lines: queue.Queue = queue.Queue()
    threading.Thread(target=_pump, args=(child.stdout, lines), daemon=True).start()
    batch, flushed, ended, exited_at = [], time.monotonic(), False, None
    while not ended:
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
    parser.add_argument("command", nargs=argparse.REMAINDER, help="-- command [args ...]")
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("missing command after --")
    return run(args.state_dir, args.task, command, args.notify)


if __name__ == "__main__":
    raise SystemExit(main())
