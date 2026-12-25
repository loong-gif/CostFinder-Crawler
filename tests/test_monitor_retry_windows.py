from datetime import datetime, timedelta

from utils.monitor_event_budget import estimate, event_limit
from utils.monitor_event_queue import PAUSED_INTERVAL, PAUSED_RETRY_LIMIT, usable_capture
from utils.monitor_review_policy import TRANSIENT, UNPROCESSED, gate_status
from utils.pipeline_db import EVIDENCE_MAX_AGE


def test_budget_cannot_permanently_skip_the_longest_recorded_event():
    # monitor_event_budget 记录的最长事件耗时为 54 分钟。
    assert estimate(54 * 60) == event_limit(54 * 60) == 40 * 60


def test_evidence_windows_across_retry_runs():
    # 7384 结束、7417 结束与 7430 运行期间的快照时间。
    after = datetime.fromisoformat("2026-12-25T10:58+08:00")
    previous = datetime.fromisoformat("2026-12-25T12:08+08:00")
    at = datetime.fromisoformat("2026-12-25T04:57:29+00:00")
    assert usable_capture(previous, after, at)
    assert not usable_capture(previous, previous, at)
    assert not usable_capture(at, after, previous)
    assert usable_capture(previous, after, previous + EVIDENCE_MAX_AGE)
    assert not usable_capture(previous, after, previous + EVIDENCE_MAX_AGE + timedelta(seconds=1))
    assert PAUSED_INTERVAL < EVIDENCE_MAX_AGE
    assert PAUSED_RETRY_LIMIT * (PAUSED_INTERVAL // timedelta(hours=1)) >= 266
    assert gate_status("breakpoint_coverage_incomplete") == ("retryable", True)


def test_deferred_retries_do_not_resolve_reviews():
    assert {"retry_upstream_deferred", "fresh_scrape_required", "run_budget_exhausted"} <= TRANSIENT & UNPROCESSED
