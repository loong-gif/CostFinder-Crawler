from __future__ import annotations

import fcntl
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from scripts import run_monitor_price_sync as runner
from utils import isolated_call, monitor_event_budget as budget
from utils.monitor_price_retry import RetryLimits
from utils.monitor_price_store import atomic_json, read_json, run_lock
from utils.state_db import all_records

# 子进程按顶层模块导入测试目标：虚拟环境里可能另有名为 tests 的第三方包
TARGETS = "isolated_call_targets"
SNAPSHOT = {"promotions": [], "offers": [], "items": [], "services": [], "businesses": [],
            "confirmations": [], "audit": [], "service_names": []}


@pytest.fixture(autouse=True)
def targets_on_child_path(monkeypatch):
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parent))


def setup_event(root: Path, event_id: str, url: str) -> Path:
    path = root / "events" / (event_id + ".json")
    atomic_json(path, {"event_id": event_id, "status": "pending", "url": url,
                       "created_at": datetime.now(timezone.utc).isoformat()})
    return path


def set_deadline(monkeypatch, seconds: float) -> None:
    monkeypatch.setenv("COSTFINDER_RUN_DEADLINE", repr(time.time() + seconds))


def use_isolated_target(monkeypatch, name: str) -> None:
    # 缓存未命中：事件交给独立进程组里的目标函数
    monkeypatch.setattr(runner, "prepare_event", lambda path, *a, cache_only=False: None)
    monkeypatch.setattr(runner, "EVENT_TARGET", f"{TARGETS}:{name}")
    monkeypatch.setattr(budget, "MIN_EVENT_LIMIT_SECONDS", 1)
    monkeypatch.setattr(budget, "MAX_EVENT_LIMIT_SECONDS", 1)
    monkeypatch.setattr(budget, "EVENT_KILL_GRACE_SECONDS", 1)


def pending_renderer(rendered):
    def render(plan, protections, state_dir):
        path = Path(state_dir) / "pending_sql" / f"{len(rendered)}_{plan['event_id']}.sql"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("-- plan\n")
        rendered.append(plan["event_id"])
        return {"status": "pending_sql", "sql_path": str(path)}
    return render


def test_isolated_call_returns_result_and_cleans_temporary_files(tmp_path):
    result = isolated_call.call(f"{TARGETS}:echo", [1, "a"], limit_seconds=30, grace_seconds=1, work_dir=tmp_path)
    assert result == ("ok", [1, "a"])
    assert list(tmp_path.iterdir()) == []


def test_isolated_call_timeout_ends_the_whole_process_group(tmp_path):
    pid_file = tmp_path / "pids"
    result = isolated_call.call(f"{TARGETS}:sleep_with_grandchild", [str(pid_file)], limit_seconds=10,
                                grace_seconds=1, work_dir=tmp_path / "work")
    assert result == ("timeout", None)
    for pid in map(int, pid_file.read_text().split()):
        for _ in range(50):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.1)
        else:
            pytest.fail(f"process {pid} survived the group stop")


def test_isolated_call_reports_nonzero_exit(tmp_path):
    result = isolated_call.call(f"{TARGETS}:exit_three", [], limit_seconds=30, grace_seconds=1, work_dir=tmp_path)
    assert result == ("failed", {"exit_code": 3, "error": None})
    assert list(tmp_path.iterdir()) == []


def test_isolated_call_reports_the_uncaught_exception_of_the_child(tmp_path):
    status, value = isolated_call.call("operator:truediv", [1, 0], limit_seconds=30, grace_seconds=1,
                                       work_dir=tmp_path)
    assert status == "failed" and value["exit_code"] == 1
    assert value["error"]["reason"] == "ZeroDivisionError" and value["error"]["location"]
    assert list(tmp_path.iterdir()) == []


def test_estimate_and_event_limit_bounds():
    assert budget.estimate(None) == budget.DEFAULT_ESTIMATE_SECONDS
    assert budget.estimate(7) == 7
    assert budget.event_limit(None) == budget.MIN_EVENT_LIMIT_SECONDS
    assert budget.event_limit(1) == budget.MIN_EVENT_LIMIT_SECONDS
    assert budget.event_limit(500) == 1000
    assert budget.event_limit(5000) == budget.MAX_EVENT_LIMIT_SECONDS


def test_event_is_skipped_without_counting_a_failure_when_remaining_time_is_short(tmp_path, monkeypatch):
    path = setup_event(tmp_path, "1", "https://a.test/specials")
    RetryLimits(tmp_path).record_seconds("https://a.test/specials", 500)
    set_deadline(monkeypatch, 60)
    monkeypatch.setattr(runner, "prepare_event", lambda *a, **k: pytest.fail("No time to start"))
    report = runner.process_events(tmp_path, SNAPSHOT)
    assert report["budget_exhausted"] == 1 and report["selected_events"] == 1 and report["event_timeouts"] == []
    assert report["sources"] == [{"url": "https://a.test/specials", "status": "retryable",
                                  "review": [{"reason": "run_budget_exhausted", "blocking": False}]}]
    assert read_json(path)["status"] == "retryable" and read_json(path)["retry_reason"] == "run_budget_exhausted"
    assert RetryLimits(tmp_path).get("processing", "https://a.test/specials") == {}
    assert not (tmp_path / "tmp" / "event_snapshot.json").exists()


def test_event_timeout_counts_a_failure_and_three_in_a_row_pause_the_source(tmp_path, monkeypatch):
    url = "https://a.test/specials"
    path = setup_event(tmp_path, "1", url)
    set_deadline(monkeypatch, 3600)
    use_isolated_target(monkeypatch, "slow_event")
    monkeypatch.setattr(runner, "render_pending", lambda *a: pytest.fail("A stopped event has no plan"))
    for count in range(1, 4):
        report = runner.process_events(tmp_path, SNAPSHOT)
        assert report["event_timeouts"] == [url] and report["budget_exhausted"] == 0
        assert report["sources"][0]["review"] == [{"reason": "event_timeout", "blocking": False}]
        assert RetryLimits(tmp_path).get("processing", url)["consecutive_failures"] == count
        assert read_json(path)["status"] == "retryable" and read_json(path)["retry_reason"] == "event_timeout"
    assert RetryLimits(tmp_path).paused("processing", url)
    report = runner.process_events(tmp_path, SNAPSHOT)
    assert report["event_timeouts"] == [] and report["sources"] == []
    assert read_json(path)["status"] == "retryable"
    assert RetryLimits(tmp_path).get("processing", url)["consecutive_failures"] == 3


def test_timeout_shortened_by_the_run_deadline_is_budget_exhaustion_not_a_failure(tmp_path, monkeypatch):
    url = "https://a.test/specials"
    path = setup_event(tmp_path, "1", url)
    RetryLimits(tmp_path).record_seconds(url, 1)
    use_isolated_target(monkeypatch, "slow_event")
    monkeypatch.setattr(budget, "MIN_EVENT_LIMIT_SECONDS", 100)
    monkeypatch.setattr(budget, "MAX_EVENT_LIMIT_SECONDS", 100)
    set_deadline(monkeypatch, 4)
    report = runner.process_events(tmp_path, SNAPSHOT)
    assert report["budget_exhausted"] == 1 and report["event_timeouts"] == []
    assert read_json(path)["retry_reason"] == "run_budget_exhausted"
    assert RetryLimits(tmp_path).get("processing", url) == {}


def allow_child_to_finish(monkeypatch):
    monkeypatch.setattr(budget, "MIN_EVENT_LIMIT_SECONDS", 60)
    monkeypatch.setattr(budget, "MAX_EVENT_LIMIT_SECONDS", 60)


def test_failed_event_process_counts_one_failure_and_requests_a_dispatch(tmp_path, monkeypatch):
    url = "https://a.test/specials"
    path = setup_event(tmp_path, "1", url)
    set_deadline(monkeypatch, 3600)
    use_isolated_target(monkeypatch, "exit_three")
    allow_child_to_finish(monkeypatch)
    report = runner.process_events(tmp_path, SNAPSHOT)
    assert report["event_timeouts"] == []
    assert report["sources"][0]["review"] == [{"reason": "event_process_failed", "blocking": False},
                                              {"reason": "event_process_failed", "location": "exit 3"}]
    assert read_json(path)["retry_reason"] == "event_process_failed"
    assert RetryLimits(tmp_path).get("processing", url)["consecutive_failures"] == 1
    [request] = all_records(tmp_path, "dispatch_request")
    assert request["reason"] == "event_process_failed" and request["location"] == "exit 3"


def test_exception_of_a_child_process_is_attached_to_the_row_and_dispatched(tmp_path, monkeypatch):
    setup_event(tmp_path, "1", "https://a.test/specials")
    set_deadline(monkeypatch, 3600)
    use_isolated_target(monkeypatch, "exit_three")
    allow_child_to_finish(monkeypatch)
    # truediv 只接受两个参数，事件传三个：子进程以未捕获的 TypeError 退出
    monkeypatch.setattr(runner, "EVENT_TARGET", "operator:truediv")
    [row] = runner.process_events(tmp_path, SNAPSHOT)["sources"]
    assert [item["reason"] for item in row["review"]] == ["event_process_failed", "TypeError"]
    [request] = all_records(tmp_path, "dispatch_request")
    assert request["reason"] == "TypeError" and request["context"]["item"]["traceback"]


def test_a_crashed_event_counts_a_failure_even_when_its_limit_was_shortened(tmp_path, monkeypatch):
    url = "https://a.test/specials"
    path = setup_event(tmp_path, "1", url)
    use_isolated_target(monkeypatch, "exit_three")
    # 默认预估 120 秒放得进 300 秒的剩余时间，600 秒的单项上限被截短到剩余时间
    monkeypatch.setattr(budget, "MIN_EVENT_LIMIT_SECONDS", 600)
    monkeypatch.setattr(budget, "MAX_EVENT_LIMIT_SECONDS", 600)
    set_deadline(monkeypatch, 300)
    report = runner.process_events(tmp_path, SNAPSHOT)
    assert report["budget_exhausted"] == 0
    assert read_json(path)["retry_reason"] == "event_process_failed"
    assert RetryLimits(tmp_path).get("processing", url)["consecutive_failures"] == 1


def test_an_unprocessed_event_keeps_its_open_human_review():
    from utils.monitor_remediation_policy import review_actions
    url = "https://a.test/specials"
    outcomes = {url: {"url": url, "stage": "processing"}}
    last = {url: ("ambiguous_offer_match",)}
    for reason in ("run_budget_exhausted", "event_timeout", "event_process_failed"):
        row = {"url": url, "status": "retryable", "review": [{"reason": reason, "blocking": False}]}
        assert review_actions([row], outcomes, dict(last), datetime.now(timezone.utc)) == []


def test_ready_plan_renders_pending_sql_as_soon_as_its_event_finishes(tmp_path, monkeypatch):
    fast = setup_event(tmp_path, "fast", "https://fast.test/specials")
    slow = setup_event(tmp_path, "slow", "https://slow.test/specials")
    set_deadline(monkeypatch, 3600)
    use_isolated_target(monkeypatch, "mixed_event")
    monkeypatch.setattr(budget, "MIN_EVENT_LIMIT_SECONDS", 60)
    monkeypatch.setattr(budget, "MAX_EVENT_LIMIT_SECONDS", 60)
    rendered, slow_finished_at_render = [], {}
    render = pending_renderer(rendered)

    def tracked(plan, protections, state_dir):
        slow_finished_at_render[plan["event_id"]] = (tmp_path / "slow_done").exists()
        return render(plan, protections, state_dir)

    monkeypatch.setattr(runner, "render_pending", tracked)
    report = runner.process_events(tmp_path, SNAPSHOT)
    assert rendered == ["fast", "slow"]
    assert slow_finished_at_render == {"fast": False, "slow": True}
    assert report["source_status_counts"] == {"pending_sql": 2}
    assert read_json(fast)["status"] == "pending_sql" and read_json(slow)["status"] == "pending_sql"
    assert RetryLimits(tmp_path).last_seconds("https://fast.test/specials") == 1.0


def test_cache_hit_completes_in_process_without_a_child(tmp_path, monkeypatch):
    path = setup_event(tmp_path, "1", "https://a.test/specials")
    set_deadline(monkeypatch, 3600)
    monkeypatch.setattr(runner, "prepare_event", lambda p, *a, cache_only=False: {
        "status": "ready", "operations": [], "review": [], "event_id": "1"})
    monkeypatch.setattr(runner, "EVENT_TARGET", f"{TARGETS}:exit_three")
    rendered = []
    monkeypatch.setattr(runner, "render_pending", pending_renderer(rendered))
    limits = RetryLimits(tmp_path)
    limits.record_seconds("https://a.test/specials", 900.0)
    runner.process_events(tmp_path, SNAPSHOT)
    assert rendered == ["1"] and read_json(path)["status"] == "pending_sql"
    # 缓存命中不代表页面的处理用时，预估保持上次实际处理的用时
    assert RetryLimits(tmp_path).last_seconds("https://a.test/specials") == 900.0


def test_monitor_lock_fails_at_once_without_a_deadline_and_waits_until_it_with_one(tmp_path, monkeypatch):
    monkeypatch.delenv("COSTFINDER_RUN_DEADLINE", raising=False)
    tmp_path.mkdir(exist_ok=True)
    with (tmp_path / ".monitor.lock").open("a") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        with pytest.raises(RuntimeError, match="lock_busy:monitor"):
            with run_lock(tmp_path):
                pass
        set_deadline(monkeypatch, 1)
        with pytest.raises(RuntimeError, match="lock_wait_timeout:monitor"):
            with run_lock(tmp_path):
                pass
