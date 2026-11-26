from __future__ import annotations

from datetime import datetime, timedelta, timezone

from utils import state_docs
from utils.monitor_event_queue import enqueue_manual_rechecks, manual_recheck_urls
from utils.monitor_price_store import atomic_json, now
from utils.qa_dashboard_actions import submit_recheck
from utils.state_db import all_records

URL = "https://clinic.example/specials"


def request(root, offer_id=1, url=URL, note="price changed"):
    offer = {"id": offer_id, "source_url": url, "business_id": 7, "promotion_id": 3, "membership_plan_id": None,
             "promotion": {"promotion_id": 3}, "membership_source_urls": []}
    return submit_recheck(root, offer, note, "reviewer@example.com")


def evidence(root, name, url=URL, captured_at=None):
    atomic_json(root / "evidence" / f"{name}.json",
                {"url": url, "captured_at": captured_at or now(), "markdown": "Specials"})


def events(root):
    return [event for _, event in state_docs.items(root / "events")]


def test_requested_urls_are_listed(tmp_path):
    assert manual_recheck_urls(tmp_path) == set()
    request(tmp_path, 1)
    request(tmp_path, 2, "https://clinic.example/offers")
    assert manual_recheck_urls(tmp_path) == {URL, "https://clinic.example/offers"}


def test_a_newer_capture_creates_the_event_records_and_removes_the_request(tmp_path):
    path = request(tmp_path)
    # 同一来源的不同写法按归一化地址匹配，取最新一份
    evidence(tmp_path, "first", URL + "/")
    evidence(tmp_path, "second", "https://www.clinic.example/specials")
    assert enqueue_manual_rechecks(tmp_path) == 1
    [event] = events(tmp_path)
    assert event["url"] == URL and event["status"] == "pending" and event["change_type"] == "data_quality_recheck"
    assert event["artifact_id"] == "second"
    assert event["artifact_path"] == str(tmp_path / "evidence" / "second.json")
    assert event["quality_reasons"] == ["manual_qa", "price changed"] and event["created_at"]
    [record] = all_records(tmp_path, "qa_recheck_request")
    assert record["event_id"] == event["event_id"] and record["offer_id"] == 1
    assert record["requested_at"] == event["quality_requested_at"]
    assert not path.exists() and manual_recheck_urls(tmp_path) == set()
    assert enqueue_manual_rechecks(tmp_path) == 0


def test_a_request_without_a_note_has_only_the_manual_reason(tmp_path):
    request(tmp_path, note=None)
    evidence(tmp_path, "fresh")
    assert enqueue_manual_rechecks(tmp_path) == 1
    assert events(tmp_path)[0]["quality_reasons"] == ["manual_qa"]


def test_requests_wait_until_their_source_is_captured_again(tmp_path):
    evidence(tmp_path, "before", captured_at=(datetime.now(timezone.utc) - timedelta(hours=1)).isoformat())
    path = request(tmp_path)
    evidence(tmp_path, "other", "https://clinic.example/offers")
    assert enqueue_manual_rechecks(tmp_path) == 0
    assert path.exists() and events(tmp_path) == [] and all_records(tmp_path, "qa_recheck_request") == []
    evidence(tmp_path, "after")
    assert enqueue_manual_rechecks(tmp_path) == 1
    assert not path.exists() and events(tmp_path)[0]["artifact_id"] == "after"


def test_requests_for_one_source_are_each_consumed_oldest_first(tmp_path):
    request(tmp_path, 1, note="first")
    request(tmp_path, 2, note="second")
    evidence(tmp_path, "fresh")
    assert enqueue_manual_rechecks(tmp_path) == 2
    ordered = sorted(events(tmp_path), key=lambda event: event["created_at"])
    assert [event["quality_reasons"][1] for event in ordered] == ["first", "second"]
    assert [row["offer_id"] for row in all_records(tmp_path, "qa_recheck_request")] == [1, 2]
