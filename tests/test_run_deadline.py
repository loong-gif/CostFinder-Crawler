import fcntl
import os
import time

import pytest

from utils import run_deadline
from utils.run_deadline import DEADLINE_ENV, fits, item_limit, remaining, reserve, run_group, wait_flock


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_without_run_task_there_is_no_deadline(monkeypatch):
    monkeypatch.delenv(DEADLINE_ENV, raising=False)
    assert remaining() is None and fits(10 ** 9) and item_limit(600) == 600


def test_an_item_starts_only_when_its_estimate_fits(monkeypatch):
    monkeypatch.setenv(DEADLINE_ENV, repr(time.time() + 100))
    assert fits(90) and not fits(110)
    assert 95 < item_limit(600) <= 100 and item_limit(30) == 30


def test_reserve_moves_the_deadline_for_later_children(monkeypatch):
    monkeypatch.setenv(DEADLINE_ENV, repr(time.time() + 1000))
    reserve(600)
    assert 395 < remaining() <= 400


def test_an_item_past_its_limit_is_stopped_with_its_whole_group(tmp_path):
    pid_file = tmp_path / "grandchild.pid"
    started = time.monotonic()
    code, timed_out = run_group(["sh", "-c", f"sleep 300 & echo $! > {pid_file}; sleep 300"], 1.0, 1.0)
    assert timed_out and code != 0 and time.monotonic() - started < 10
    assert not _alive(int(pid_file.read_text()))


def test_processes_left_behind_by_a_finished_item_are_stopped(tmp_path):
    pid_file = tmp_path / "left.pid"
    code, timed_out = run_group(["sh", "-c", f"sleep 300 & echo $! > {pid_file}"], 30.0, 1.0)
    assert (code, timed_out) == (0, False)
    time.sleep(0.3)
    assert not _alive(int(pid_file.read_text()))


def test_an_item_output_is_prefixed_line_by_line(capsys):
    started = time.monotonic()
    # 留在后台的进程也持有输出管道：组结束后管道关闭，不会一直等下去
    code, timed_out = run_group(["sh", "-c", "echo one; echo two >&2; sleep 300 &"], 30.0, 1.0, line_prefix="[b1] ")
    assert (code, timed_out) == (0, False) and time.monotonic() - started < 10
    assert capsys.readouterr().out.splitlines() == ["[b1] one", "[b1] two"]


def test_a_busy_lock_is_waited_for_until_the_deadline(tmp_path, monkeypatch):
    monkeypatch.setattr(run_deadline, "LOCK_POLL_SECONDS", 0.1)
    with (tmp_path / ".lock").open("a") as holder, (tmp_path / ".lock").open("a") as waiter:
        fcntl.flock(holder, fcntl.LOCK_EX)
        monkeypatch.setenv(DEADLINE_ENV, repr(time.time() + 0.5))
        with pytest.raises(RuntimeError, match="lock_wait_timeout:demo"):
            wait_flock(waiter, "demo")
        monkeypatch.delenv(DEADLINE_ENV)
        with pytest.raises(RuntimeError, match="lock_busy:demo"):
            wait_flock(waiter, "demo", wait_without_deadline=False)
        fcntl.flock(holder, fcntl.LOCK_UN)
        monkeypatch.setenv(DEADLINE_ENV, repr(time.time() + 5))
        wait_flock(waiter, "demo")
