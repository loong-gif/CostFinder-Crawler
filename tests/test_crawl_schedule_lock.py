import fcntl

import pytest

from utils.crawl_schedule_state import schedule_lock


def test_schedule_lock_gives_up_at_the_run_deadline(tmp_path, monkeypatch):
    import time
    monkeypatch.setenv("COSTFINDER_RUN_DEADLINE", repr(time.time() + 1))
    with (tmp_path / ".lock").open("a+") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        with pytest.raises(RuntimeError, match="lock_wait_timeout:crawl_schedule"):
            with schedule_lock(tmp_path):
                pass


def test_schedule_lock_excludes_other_writers(tmp_path):
    with schedule_lock(tmp_path):
        with (tmp_path / ".lock").open("a+") as other:
            with pytest.raises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
    with (tmp_path / ".lock").open("a+") as other:
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
