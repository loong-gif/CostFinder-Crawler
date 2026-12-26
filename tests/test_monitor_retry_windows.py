from datetime import datetime, timedelta

from utils.monitor_event_budget import MAX_EVENT_LIMIT_SECONDS, estimate, event_limit
from utils.monitor_event_queue import PAUSED_INTERVAL, PAUSED_RETRY_LIMIT, usable_capture
from utils.monitor_price_store import atomic_json, now
from utils.monitor_review_policy import TRANSIENT, UNPROCESSED, gate_status
from utils.pipeline_db import EVIDENCE_MAX_AGE
from utils.monitor_event_outcome import stop_event


def test_budget_cannot_permanently_skip_the_longest_recorded_event():
    # monitor_event_budget 记录的最长事件耗时为 54 分钟。
    assert estimate(54 * 60) == MAX_EVENT_LIMIT_SECONDS
    assert event_limit(54 * 60) == MAX_EVENT_LIMIT_SECONDS


def test_evidence_windows_across_retry_runs():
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


def test_budget_deferral_preserves_fresh_scrape_reason(tmp_path):
    path = tmp_path / "event.json"
    atomic_json(path, {
        "event_id": "e1", "url": "https://example.com/a", "status": "retryable",
        "retry_reason": "fresh_scrape_required", "fresh_evidence_after": "2026-12-25T02:00:00+00:00",
    })
    row = stop_event(path, "run_budget_exhausted")
    event = __import__("json").loads(path.read_text())
    assert row["status"] == "retryable"
    assert event["retry_reason"] == "fresh_scrape_required"
    assert event["budget_deferred_at"]
    assert event["fresh_evidence_after"] == "2026-12-25T02:00:00+00:00"
