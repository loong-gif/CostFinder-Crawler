from datetime import datetime, timezone

import pytest

from test_monitor_daily_summary import GEMINI_IMAGE
from utils.monitor_event_outcome import run_events
from utils.monitor_event_queue import retry_failed_scrape_urls
from utils.monitor_event_selection import select_events
from utils.monitor_price_retry import RetryLimits
from utils.monitor_price_store import atomic_json

URL = "https://peachskinlaser.com/tox-new-client-offer"
CONFIG = {"monitors": {"daily_01": {"targets": [{"urls": [URL]}]}}}


# Gemini 图片接口在退避：CPA 可用时三处入口都放行，CPA 也在退避时都继续等待
@pytest.mark.parametrize("cpa_down", [False, True])
def test_a_backed_off_gemini_image_event_is_admitted_only_while_cpa_is_available(tmp_path, monkeypatch, cpa_down):
    monkeypatch.setenv("CPA_API_KEY", "k")
    at = datetime.now(timezone.utc)
    limits = RetryLimits(tmp_path)
    limits.failed("processing", URL, "HTTPError", service=GEMINI_IMAGE, step="image",
                  details=[{"reason": "HTTPError", "service": GEMINI_IMAGE, "step": "image", "http_status": 503}])
    assert limits.upstreams("processing", URL) == {"gemini-image"}
    assert "retry_at" in limits.upstream_retries()["gemini-image"]
    if cpa_down:
        limits.record_upstream_result("cpa", at=at, succeeded=False)
    path = tmp_path / "events" / "1.json"
    atomic_json(path, {"event_id": "1", "url": URL, "status": "retryable", "retry_reason": "HTTPError",
                       "created_at": at.isoformat()})
    admitted = not cpa_down

    assert retry_failed_scrape_urls(tmp_path, CONFIG) == ({URL} if admitted else set())

    atomic_json(tmp_path / "evidence" / "1.json", {"url": URL, "captured_at": datetime.now(timezone.utc).isoformat()})
    _, selected = select_events(tmp_path, RetryLimits(tmp_path), retryable_only=True, configured_urls={URL}, probes=set())
    assert selected == ([path] if admitted else [])

    prepared = []

    def prepare(event_path, *args, **kwargs):
        prepared.append(event_path)
        return {"status": "review", "review": [{"reason": "evidence_incomplete"}]}

    result = run_events([path], root=tmp_path, snapshot={}, protections={}, limits=RetryLimits(tmp_path), probes=set(),
                        prepare=prepare, target="", render=None)
    assert prepared == ([path] if admitted else [])
    deferred = [row for row in result["results"] if row["review"][0]["reason"] == "retry_upstream_deferred"]
    assert len(deferred) == int(cpa_down)
