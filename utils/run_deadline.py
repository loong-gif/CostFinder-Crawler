# run-task 把本次运行的截止时间（Unix 秒）放进 COSTFINDER_RUN_DEADLINE；任务内部的循环在每项开始前比较剩余时间与这一项的预估用时，
# 单项在独立进程组中运行，到上限即整组结束（docs/monitor_run_records.md「运行上限」）。
# 命令在 run-task 建立的会话里运行，单项的进程组也在这个会话里：任务结束或超时时按会话结束全部进程
from __future__ import annotations

import fcntl
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import IO

import psutil

DEADLINE_ENV = "COSTFINDER_RUN_DEADLINE"
LOCK_POLL_SECONDS = 2.0
# 超时结束的运行记录的退出码
TIMEOUT_EXIT = 124
# 每日监控与小时重试有抓取失败或待重试来源时的退出码：运行完整结束，结果见运行报告与飞书通知
MONITOR_PARTIAL_EXIT = 2
# 每个定时任务的运行上限（分钟），依据 docs/monitor_run_records.md「运行上限」中的实测时长；None 为常驻服务。
# Windows 任务计划的时间上限比它多 WINDOWS_LIMIT_MARGIN_MINUTES（utils/monitor_host_tasks.py）
TASK_TIMEOUT_MINUTES = {
    "full_monitor": 120,
    # 每小时 41 分启动，45 分钟内结束：不跨过下一个 30 分启动的完整监控
    "failure_retry": 45,
    "data_quality": 120,
    "state_retention": 30,
    "scheduled_discovery": 120,
    "crawl_due": 30,
    "services": 20,
    "ocr_service": None,
    "qa_dashboard": None,
}
MAX_TIMEOUT_MINUTES = 120
assert all(limit is None or limit <= MAX_TIMEOUT_MINUTES for limit in TASK_TIMEOUT_MINUTES.values())
WINDOWS_LIMIT_MARGIN_MINUTES = 10


def deadline() -> float | None:
    value = os.environ.get(DEADLINE_ENV)
    return float(value) if value else None


def remaining() -> float | None:
    """距截止时间的秒数；不经 run-task 运行时为 None（不限）。"""
    end = deadline()
    return None if end is None else end - time.time()


def fits(estimate_seconds: float) -> bool:
    """剩余时间够不够开始一项预估用时为 estimate_seconds 的工作。"""
    left = remaining()
    return left is None or left >= estimate_seconds


def item_limit(limit_seconds: float) -> float:
    """单项上限，不超过剩余时间。"""
    left = remaining()
    return limit_seconds if left is None else max(0.0, min(limit_seconds, left))


def reserve(seconds: float) -> None:
    """给后续步骤留出 seconds：本进程与之后启动的子进程的截止时间提前。"""
    end = deadline()
    if end is not None:
        os.environ[DEADLINE_ENV] = repr(end - seconds)


def wait_flock(handle: IO, name: str, *, wait_without_deadline: bool = True) -> None:
    """取排他 flock。有截止时间时最多等到截止时间，仍未取得即抛出 lock_wait_timeout:<name>；
    没有截止时间时 wait_without_deadline 决定阻塞等待，还是立即抛出 lock_busy:<name>。"""
    if deadline() is None and wait_without_deadline:
        fcntl.flock(handle, fcntl.LOCK_EX)
        return
    while True:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            left = remaining()
            if left is None:
                raise RuntimeError(f"lock_busy:{name}") from None
            if left <= LOCK_POLL_SECONDS:
                raise RuntimeError(f"lock_wait_timeout:{name}") from None
            time.sleep(LOCK_POLL_SECONDS)


def lock_held(path: Path) -> bool:
    """别的进程是否持有 path 的排他 flock；本进程只试探，不保留锁。"""
    with path.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(handle, fcntl.LOCK_UN)
    return False


def signal_group(pgid: int, signum: int) -> None:
    # 组里只剩僵尸进程时 macOS 返回 EPERM：没有可结束的进程
    try:
        os.killpg(pgid, signum)
    except (ProcessLookupError, PermissionError):
        pass


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def stop_group(pgid: int, grace_seconds: float) -> None:
    """结束进程组里仍在运行的全部进程：先 SIGTERM，grace_seconds 秒后仍在的 SIGKILL。"""
    if not _group_alive(pgid):
        return
    signal_group(pgid, signal.SIGTERM)
    ends = time.monotonic() + grace_seconds
    while time.monotonic() < ends and _group_alive(pgid):
        time.sleep(0.2)
    signal_group(pgid, signal.SIGKILL)


def session_processes(sid: int) -> list[psutil.Process]:
    """会话 sid 中仍在运行的进程（不含僵尸进程）。父进程已退出、被 init 收养的进程仍在原会话里。"""
    found = []
    for process in psutil.process_iter():
        try:
            if os.getsid(process.pid) == sid and process.status() != psutil.STATUS_ZOMBIE:
                found.append(process)
        except (ProcessLookupError, PermissionError, psutil.NoSuchProcess, psutil.AccessDenied):
            # 枚举期间已退出的进程，以及其他用户的进程
            continue
    return found


def signal_session(sid: int, signum: int) -> None:
    for process in session_processes(sid):
        try:
            process.send_signal(signum)
        except psutil.NoSuchProcess:
            continue


def stop_session(sid: int, grace_seconds: float) -> None:
    """结束会话里仍在运行的全部进程，包括各单项自己的进程组：先 SIGTERM，grace_seconds 秒后仍在的 SIGKILL。"""
    if not session_processes(sid):
        return
    signal_session(sid, signal.SIGTERM)
    ends = time.monotonic() + grace_seconds
    while time.monotonic() < ends and session_processes(sid):
        time.sleep(0.2)
    signal_session(sid, signal.SIGKILL)


def _copy_lines(stream: IO[bytes], prefix: str) -> None:
    for line in iter(stream.readline, b""):
        sys.stdout.write(prefix + line.decode(errors="replace"))
        sys.stdout.flush()


def run_group(command: list[str], limit_seconds: float, grace_seconds: float, *, line_prefix: str | None = None,
              **popen_kwargs) -> tuple[int, bool]:
    """在独立进程组中运行 command，最多 limit_seconds 秒；返回 (退出码, 是否超时)。
    进程组留在 run-task 建立的会话里：整个任务超时时 run-task 按会话结束，单项的进程组一并结束。
    结束后（正常退出或超时）组里留下的进程一并结束，不占用浏览器、锁与端口。
    line_prefix：输出的每行加上前缀再写到本进程的标准输出（几项同时运行时区分各项的输出）。"""
    if line_prefix is not None:
        popen_kwargs.update(stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    child = subprocess.Popen(command, process_group=0, **popen_kwargs)
    copier = None
    if line_prefix is not None:
        copier = threading.Thread(target=_copy_lines, args=(child.stdout, line_prefix), daemon=True)
        copier.start()
    try:
        return _wait_group(child, limit_seconds, grace_seconds)
    finally:
        if copier is not None:
            # 组里的进程都已结束，管道随之关闭，复制线程读完剩余输出后退出
            copier.join(timeout=grace_seconds)
            child.stdout.close()


def _wait_group(child: subprocess.Popen, limit_seconds: float, grace_seconds: float) -> tuple[int, bool]:
    try:
        code = child.wait(timeout=limit_seconds)
        timed_out = False
    except subprocess.TimeoutExpired:
        stop_group(child.pid, grace_seconds)
        code = child.wait()
        timed_out = True
    finally:
        if child.poll() is None:
            # 父进程自身被中断（KeyboardInterrupt 等）时不留下子进程组
            stop_group(child.pid, grace_seconds)
            child.wait()
    stop_group(child.pid, grace_seconds)
    return code, timed_out
