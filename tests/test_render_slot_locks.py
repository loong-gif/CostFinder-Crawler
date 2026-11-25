import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from utils.ego_browser import _ego_space_lock, browser_lock_dir
from utils.monitor_rendered_cdp import RENDER_SLOT_COUNT, _render_slot
from utils.state_db import RUN_STATE_ENV

PROJECT_ROOT = Path(__file__).resolve().parents[1]

# 子进程取得槽位后输出槽位号，持有到被结束
HOLD_SLOT = """
import sys, time
sys.path.insert(0, {root!r})
from utils.monitor_rendered_cdp import _render_slot
with _render_slot(time.monotonic() + 10) as slot:
    print(slot, flush=True)
    time.sleep(60)
"""

# 子进程取得 ego-lite 任务空间锁后输出 held，持有到被结束
HOLD_EGO = """
import sys, time
sys.path.insert(0, {root!r})
from utils.ego_browser import _ego_space_lock
with _ego_space_lock():
    print("held", flush=True)
    time.sleep(60)
"""


def spawn(script: str) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-c", script.format(root=str(PROJECT_ROOT))],
                            stdout=subprocess.PIPE, text=True, env=os.environ.copy())


def stop(*processes: subprocess.Popen) -> None:
    for process in processes:
        process.kill()
        process.wait()


@pytest.fixture(autouse=True)
def run_state(tmp_path, monkeypatch):
    monkeypatch.setenv(RUN_STATE_ENV, str(tmp_path))


def test_lock_dir_follows_run_state(tmp_path):
    assert browser_lock_dir() == tmp_path / "render_locks"
    assert browser_lock_dir().is_dir()


def test_two_processes_get_different_slots():
    first, second = spawn(HOLD_SLOT), spawn(HOLD_SLOT)
    try:
        slots = {int(first.stdout.readline()), int(second.stdout.readline())}
    finally:
        stop(first, second)
    assert slots == set(range(RENDER_SLOT_COUNT))


def test_all_slots_busy_raises_after_deadline():
    holders = [spawn(HOLD_SLOT) for _ in range(RENDER_SLOT_COUNT)]
    try:
        for holder in holders:
            holder.stdout.readline()
        with pytest.raises(RuntimeError, match="rendered_browser_unavailable: render slots busy"):
            with _render_slot(time.monotonic() + 1):
                pass
    finally:
        stop(*holders)


def test_slot_free_after_holder_killed():
    holders = [spawn(HOLD_SLOT) for _ in range(RENDER_SLOT_COUNT)]
    try:
        for holder in holders:
            holder.stdout.readline()
        holders[0].send_signal(signal.SIGKILL)
        holders[0].wait()
        with _render_slot(time.monotonic() + 5) as slot:
            assert slot in range(RENDER_SLOT_COUNT)
    finally:
        stop(*holders)


def test_released_slot_is_not_acquired_after_deadline():
    with _render_slot(time.monotonic() + 5):
        pass
    with pytest.raises(RuntimeError, match="render slots busy"):
        with _render_slot(time.monotonic() - 1):
            pass


def test_slots_exclusive_within_one_process():
    with _render_slot(time.monotonic() + 5) as first, _render_slot(time.monotonic() + 5) as second:
        assert first != second
        with pytest.raises(RuntimeError, match="render slots busy"):
            with _render_slot(time.monotonic() + 1):
                pass


def test_ego_space_lock_excludes_other_process():
    holder = spawn(HOLD_EGO)
    try:
        assert holder.stdout.readline().strip() == "held"
        with pytest.raises(RuntimeError, match="lock_wait_timeout:ego_browser"):
            # 有截止时间时最多等到截止时间
            os.environ["COSTFINDER_RUN_DEADLINE"] = repr(time.time() + 3)
            try:
                with _ego_space_lock():
                    pass
            finally:
                del os.environ["COSTFINDER_RUN_DEADLINE"]
        holder.send_signal(signal.SIGKILL)
        holder.wait()
        with _ego_space_lock():
            pass
    finally:
        stop(holder)
