import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

from scripts import notify_monitor_run, run_task
from scripts.run_task import TIMEOUT_EXIT, run
from utils import monitor_launchers
from utils.run_records import output_tail
from utils.state_db import MIGRATIONS, transaction

ROOT = Path(__file__).resolve().parents[1]


def _runs(state):
    with transaction(state) as db:
        return [dict(row) for row in db.execute("select * from runs order by id")]


def test_a_run_and_its_output_are_recorded_in_order(tmp_path):
    code = run(tmp_path, "crawl_due", ["sh", "-c", "echo first; echo second >&2; echo third; exit 3"], False, None)
    [row] = _runs(tmp_path)
    assert code == 3 and row["task"] == "crawl_due" and row["exit_code"] == 3 and row["ended_at"]
    assert output_tail(tmp_path, row["id"], 10) == ["first", "second", "third"]


def test_the_child_sees_its_run_id(tmp_path):
    run(tmp_path, "crawl_due", ["sh", "-c", 'echo "run $COSTFINDER_RUN_ID"'], False, None)
    [row] = _runs(tmp_path)
    assert output_tail(tmp_path, row["id"], 1) == [f"run {row['id']}"]


def test_a_background_process_holding_the_output_pipe_does_not_keep_the_run_open(tmp_path):
    pid_file = tmp_path / "background.pid"
    started = time.monotonic()
    code = run(tmp_path, "services", ["sh", "-c", f"sleep 60 & echo $! > {pid_file}; echo started"], False, None)
    assert code == 0 and time.monotonic() - started < 15
    assert _runs(tmp_path)[0]["exit_code"] == 0
    # 命令结束时组里留下的进程一并结束；setsid 启动的常驻进程不在组里，不受影响
    time.sleep(0.5)
    assert not _alive(int(pid_file.read_text()))


def test_the_child_sees_a_deadline_before_the_hard_limit(tmp_path):
    started = time.time()
    run(tmp_path, "crawl_due", ["sh", "-c", 'echo "$COSTFINDER_RUN_DEADLINE"'], False, 30)
    [row] = _runs(tmp_path)
    deadline = float(output_tail(tmp_path, row["id"], 1)[0])
    # 30 分钟上限，子进程看到的截止时间提前 3 分钟（上限的 10%，不超过 5 分钟）
    assert started + 27 * 60 - 5 < deadline < time.time() + 27 * 60


def test_a_resident_service_gets_no_deadline(tmp_path, monkeypatch):
    monkeypatch.setenv("COSTFINDER_RUN_DEADLINE", "1")
    run(tmp_path, "ocr_service", ["sh", "-c", 'echo "deadline=${COSTFINDER_RUN_DEADLINE:-none}"'], False, None)
    assert output_tail(tmp_path, 1, 1) == ["deadline=none"]


def test_a_one_off_limit_above_two_hours_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr("sys.argv", ["run-task", "--state-dir", str(tmp_path), "--task", "backlog",
                                     "--timeout-minutes", "121", "--", "true"])
    with pytest.raises(SystemExit) as stopped:
        run_task.main()
    assert stopped.value.code == 2 and _runs(tmp_path) == []


def test_every_scheduled_limit_is_at_most_two_hours():
    assert all(limit is None or limit <= 120 for limit in run_task.TASK_TIMEOUT_MINUTES.values())
    assert [task for task, limit in run_task.TASK_TIMEOUT_MINUTES.items() if limit is None] == ["ocr_service", "qa_dashboard"]


def test_a_timeout_is_reported_even_without_notify(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(notify_monitor_run, "send_text", lambda text: sent.append(text) or "message")
    monkeypatch.setattr(run_task, "KILL_GRACE_SECONDS", 1.0)
    code = run(tmp_path, "scheduled_discovery", ["sh", "-c", "sleep 300"], False, 0.02)
    assert code == TIMEOUT_EXIT and len(sent) == 1 and "run_task_timeout" in sent[0]


def test_a_failed_data_quality_run_sends_the_output_tail(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(notify_monitor_run, "send_text", lambda text: sent.append(text) or "message")
    code = run(tmp_path, "data_quality", ["sh", "-c", "echo AttributeError: boom; exit 1"], True, None)
    assert code == 1 and len(sent) == 1
    assert "退出码 1" in sent[0] and "AttributeError: boom" in sent[0]


def test_a_successful_data_quality_run_sends_nothing(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(notify_monitor_run, "send_text", lambda text: sent.append(text) or "message")
    assert run(tmp_path, "data_quality", ["sh", "-c", "echo ok"], True, None) == 0 and sent == []


def test_notify_run_reports_a_recorded_run(tmp_path, monkeypatch, capsys):
    run(tmp_path, "full_monitor", ["sh", "-c", "echo Traceback; exit 1"], False, None)
    monkeypatch.setattr("sys.argv", ["notify-run", "--state-dir", str(tmp_path), "--run-id", "1", "--dry-run"])
    notify_monitor_run.main()
    out = capsys.readouterr().out
    assert "运行异常终止，退出码 1" in out and "Traceback" in out


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_a_run_past_its_limit_is_stopped_with_everything_it_started_and_reported(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(notify_monitor_run, "send_text", lambda text: sent.append(text) or "message")
    pid_file = tmp_path / "grandchild.pid"
    started = time.monotonic()
    code = run(tmp_path, "data_quality", ["sh", "-c", f"sleep 300 & echo $! > {pid_file}; echo working; sleep 300"],
               True, 0.03)
    assert code == TIMEOUT_EXIT and time.monotonic() - started < 30
    [row] = _runs(tmp_path)
    assert row["exit_code"] == TIMEOUT_EXIT
    assert output_tail(tmp_path, row["id"], 5)[-1] == "run_task_timeout: task data_quality exceeded 0.03 minutes; terminating"
    # 命令派生的后台进程一并结束
    time.sleep(0.5)
    assert not _alive(int(pid_file.read_text()))
    assert len(sent) == 1 and "run_task_timeout" in sent[0]


def test_a_timeout_also_stops_items_running_in_their_own_process_groups(tmp_path, monkeypatch):
    monkeypatch.setattr(notify_monitor_run, "send_text", lambda text: "message")
    monkeypatch.setattr(run_task, "KILL_GRACE_SECONDS", 1.0)
    pid_file = tmp_path / "item.pid"
    # 命令用 run_group 启动单项（自己的进程组），单项再派生孙进程；整个任务超时后它们都要结束
    item = f"sleep 300 & echo $! > {pid_file}; sleep 300"
    script = (f"import sys; sys.path.insert(0, {str(ROOT)!r}); from utils.run_deadline import run_group; "
              f"run_group(['sh', '-c', {item!r}], 600, 1)")
    code = run(tmp_path, "crawl_due", [sys.executable, "-c", script], False, 0.02)
    assert code == TIMEOUT_EXIT
    time.sleep(0.5)
    assert not _alive(int(pid_file.read_text()))


def test_a_command_ignoring_sigterm_is_killed_after_the_grace_period(tmp_path, monkeypatch):
    monkeypatch.setattr(notify_monitor_run, "send_text", lambda text: "message")
    monkeypatch.setattr(run_task, "KILL_GRACE_SECONDS", 1.0)
    started = time.monotonic()
    code = run(tmp_path, "crawl_due", ["sh", "-c", "trap '' TERM; while :; do sleep 1; done"], False, 0.02)
    assert code == TIMEOUT_EXIT and time.monotonic() - started < 30


def test_every_scheduled_task_has_a_run_limit(tmp_path, monkeypatch):
    launchers = [monitor_launchers.monitor_launcher("full_monitor", ""),
                 monitor_launchers.monitor_launcher("failure_retry", " --retry-transient-only", yield_to_running=True),
                 monitor_launchers.data_quality_launcher(), monitor_launchers.discovery_launcher(),
                 monitor_launchers.state_retention_launcher(),
                 monitor_launchers.crawl_due_launcher(), monitor_launchers.services_launcher(),
                 monitor_launchers.ocr_service_launcher(), monitor_launchers.qa_dashboard_launcher()]
    tasks = {re.search(r"--task (\w+)", launcher.decode())[1] for launcher in launchers}
    assert tasks == set(run_task.TASK_TIMEOUT_MINUTES)
    # 不在表里的任务必须给出上限，否则不运行
    monkeypatch.setattr("sys.argv", ["run-task", "--state-dir", str(tmp_path), "--task", "adhoc", "--", "true"])
    with pytest.raises(SystemExit) as stopped:
        run_task.main()
    assert stopped.value.code == 2 and _runs(tmp_path) == []


def test_a_new_database_is_migrated_to_the_latest_version(tmp_path):
    with transaction(tmp_path) as db:
        assert db.execute("pragma user_version").fetchone()[0] == len(MIGRATIONS)
        tables = {row[0] for row in db.execute("select name from sqlite_master where type = 'table'")}
    assert {"runs", "run_output", "records"} <= tables


def test_concurrent_processes_write_without_losing_or_corrupting_rows(tmp_path):
    # 监控主机（WSL1）上 SQLite 默认的字节范围锁并发写入会损坏数据库；所有进程都经 state_db 的 flock 串行
    writer = ("import sys; sys.path.insert(0, sys.argv[1]); from pathlib import Path;"
              "from utils.run_records import add_output, start_run;"
              "state = Path(sys.argv[2]); run_id = start_run(state, 'load', 'x');"
              "[add_output(state, run_id, [('t', str(i))]) for i in range(150)]")
    procs = [subprocess.Popen([sys.executable, "-c", writer, str(ROOT), str(tmp_path)]) for _ in range(4)]
    assert [proc.wait() for proc in procs] == [0, 0, 0, 0]
    with transaction(tmp_path) as db:
        assert db.execute("pragma integrity_check").fetchone()[0] == "ok"
        counts = [row[0] for row in db.execute("select count(*) from run_output group by run_id")]
    assert counts == [150, 150, 150, 150]
