from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from firecrawl_state_support import firecrawl_changes
from monitor_health_support import monitor_services  # noqa: F401
from scripts import run_monitor_price_sync as runner
from scripts.run_monitor_price_sync import main, process_events
from test_monitor_price_retry import paused_processing
from utils.monitor_capture import capture_urls
from utils.monitor_capture_record import enqueue
from utils.monitor_changes import CHANGED
from utils.monitor_event_queue import PAUSED_RETRY_LIMIT
from utils.monitor_event_selection import select_events
from utils.monitor_price_retry import RetryLimits
from utils.monitor_price_store import atomic_json, read_json
from utils.state_db import all_records, latest_record

URL = "https://a.test/specials"
SNAPSHOT = {"promotions": [], "offers": [], "items": [], "services": [], "terms": [], "memberships": [],
            "businesses": [{"business_id": 1, "website": "a.test"}, {"business_id": 2, "website": "b.test"}],
            "confirmations": [], "audit": [], "service_names": ["Botox", "Others"]}


def captured_event(root, event_id="1", url=URL):
    artifact = root / "evidence" / f"{event_id}.json"
    atomic_json(artifact, {"url": url, "captured_at": datetime.now(timezone.utc).isoformat(), "markdown": "Botox $12"})
    path = root / "events" / f"{event_id}.json"
    atomic_json(path, {"event_id": event_id, "status": "pending", "url": url, "artifact_path": str(artifact),
                       "created_at": datetime.now(timezone.utc).isoformat()})
    return path


def broken_render(*args, **kwargs):
    raise KeyError("price")


def test_same_unexpected_error_three_times_pauses_the_source_without_review(tmp_path, monkeypatch):
    path = captured_event(tmp_path)
    monkeypatch.setattr(runner, "render_page", broken_render)
    for count in range(1, 4):
        [row] = process_events(tmp_path, SNAPSHOT)["sources"]
        assert row["status"] == "retryable" and row["review"][-1]["reason"] == "KeyError"
        assert RetryLimits(tmp_path).get("processing", URL)["consecutive_failures"] == count
    assert RetryLimits(tmp_path).paused("processing", URL)
    assert read_json(path)["status"] == "retryable" and "retry_reason" not in read_json(path)
    assert len(all_records(tmp_path, "dispatch_request")) == 1


def test_two_pages_with_the_same_unexpected_error_request_one_dispatch(tmp_path, monkeypatch):
    captured_event(tmp_path)
    captured_event(tmp_path, "2", "https://b.test/specials")
    monkeypatch.setattr(runner, "render_page", broken_render)
    process_events(tmp_path, SNAPSHOT)
    [request] = all_records(tmp_path, "dispatch_request")
    assert request["task"] == "monitor" and request["reason"] == "KeyError" and request["location"]
    assert {"event_id", "url", "plan_path"} <= set(request["context"])


def test_write_refused_by_a_code_error_counts_up_to_the_pause(tmp_path, monkeypatch):
    path = captured_event(tmp_path)
    monkeypatch.setattr(runner, "prepare_event", lambda *a: {"status": "ready", "operations": [], "review": []})
    location = "utils/monitor_price_writer_plan.py:1:validate_plan"
    monkeypatch.setattr(runner, "render_pending",
                        lambda *a: {"status": "review", "category": "invalid_fields", "location": location})
    for count in range(1, 4):
        [row] = process_events(tmp_path, SNAPSHOT)["sources"]
        assert row["review"] == [{"reason": "invalid_fields", "location": location, "step": "write"}]
        assert RetryLimits(tmp_path).get("processing", URL)["consecutive_failures"] == count
    event = read_json(path)
    assert event["status"] == "retryable" and event["retry_reason"] == "invalid_fields"
    assert RetryLimits(tmp_path).paused("processing", URL)
    [request] = all_records(tmp_path, "dispatch_request")
    assert request["location"] == location


def test_protected_row_on_a_missing_page_reaches_human_review(tmp_path, monkeypatch):
    path = captured_event(tmp_path)
    shot = tmp_path / "screenshot.png"
    shot.write_bytes(b"png")
    monkeypatch.setattr(runner, "render_page", lambda url, *a, **k: {
        "accessible": False, "final_url": url, "http_status": 404, "scroll_complete": True,
        "screenshot_path": str(shot), "text": "Oops! Nothing here."})
    atomic_json(tmp_path / "manual_protections.json", {"promotion_ids": [3]})
    snapshot = {**SNAPSHOT, "promotions": [{"promotion_id": 3, "business_id": 1, "source_url": URL, "is_active": True}]}
    [row] = process_events(tmp_path, snapshot)["sources"]
    assert row["status"] == "review" and row["review"][-1]["reason"] == "protected_row_or_cascade"
    assert read_json(path)["status"] == "review"
    assert all_records(tmp_path, "dispatch_request") == []


@pytest.mark.parametrize("reason,receipt,status", [
    ("PermissionError", None, "retryable"),
    ("ambiguous_offer_match", None, "review"),
    (None, {"status": "review", "category": "invalid_fields"}, "retryable"),
    (None, {"status": "review", "category": "protected_row_or_cascade"}, "review"),
])
def test_stored_review_events_outside_the_three_categories_are_retried(tmp_path, reason, receipt, status):
    plan_path = tmp_path / "sync/1/plan.json"
    atomic_json(plan_path, {"status": "review" if reason else "ready", "review": [{"reason": reason}] if reason else []})
    path = tmp_path / "events/1.json"
    atomic_json(path, {"event_id": "1", "status": "review", "url": URL, "created_at": "1", "plan_path": str(plan_path),
                       **({"receipt": receipt} if receipt else {})})
    _, selected = select_events(tmp_path, RetryLimits(tmp_path), retryable_only=True, configured_urls=None,
                                probes=set())
    assert read_json(path)["status"] == status
    assert selected == ([path] if status == "retryable" else [])


@pytest.mark.parametrize("new_event", [False, True])
def test_recapture_survives_skipped_round_until_processing_fails_again(tmp_path, new_event):
    url = "https://www.laseraway.com/promotions/"
    source = "https://laseraway.com/promotions"
    limits = RetryLimits(tmp_path)
    for _ in range(3):
        limits.failed("processing", source, "extraction_rate_limited")
    old = tmp_path / "events/3807.json"
    atomic_json(old, {"event_id": old.stem, "url": source, "status": "retryable",
                      "created_at": limits.get("processing", source)["last_failed_at"]})
    artifact = tmp_path / "evidence/laseraway.json"
    atomic_json(artifact, {"url": url, "captured_at": datetime.now(timezone.utc).isoformat(), "markdown": "Botox $10"})
    expected = old
    if new_event:
        expected = tmp_path / "events/3808.json"
        enqueue(tmp_path, {"url": url}, CHANGED, expected.stem, artifact.stem, artifact)

    def selected(limit=PAUSED_RETRY_LIMIT):
        return select_events(tmp_path, RetryLimits(tmp_path), retryable_only=True,
                             configured_urls={url}, probes=set(), recovery_limit=limit)[1]

    assert selected(0) == []
    assert selected() == [expected]
    if new_event:
        assert read_json(old)["status"] == "superseded"
    limits.failed("processing", url, "event_timeout")
    assert selected() == []


def test_removed_source_does_not_take_the_last_recapture_slot(tmp_path):
    at = datetime.now(timezone.utc)
    removed = "https://www.nakedmd.com/collections/specials"
    configured = "https://www.laseraway.com/promotions/"
    recorded = "https://laseraway.com/promotions"
    config = {"monitors": {"daily": {"targets": [{"urls": [removed, configured]}]}}}
    paused_processing(tmp_path, removed, at - timedelta(days=5), at - timedelta(days=5))
    paused_processing(tmp_path, recorded, at - timedelta(days=3), at - timedelta(days=3))
    atomic_json(tmp_path / "monitor_removals.json", {"entries": [
        {"url": removed, "next_recheck_at": (at + timedelta(days=30)).isoformat()}]})

    def selected(limit):
        return capture_urls(tmp_path, config, set(), {}, retry_only=True, capture_all=False,
                            started=at, paused_retry_limit=limit)

    assert selected(1) == {configured}
    atomic_json(tmp_path / "failed_evidence/laseraway.json",
                {"url": recorded, "captured_at": (at - timedelta(days=2)).isoformat(), "error": "HTTPError"})
    assert selected(0) == set()
    assert selected(1) == {configured}
    atomic_json(tmp_path / "failed_evidence/laseraway_recent.json",
                {"url": recorded, "captured_at": (at - timedelta(hours=1)).isoformat(), "error": "HTTPError"})
    assert selected(1) == set()


def test_expired_recapture_does_not_resume_a_paused_event(tmp_path):
    url = "https://www.nakedmd.com/collections/specials"
    at = datetime.now(timezone.utc)
    limits = RetryLimits(tmp_path)
    for _ in range(3):
        limits.failed("processing", url, "unsupported_price_evidence")
    limits.get("processing", url)["last_failed_at"] = (at - timedelta(days=2)).isoformat()
    limits.save()
    artifact = tmp_path / "evidence/nakedmd.json"
    atomic_json(artifact, {"url": url, "captured_at": (at - timedelta(hours=25)).isoformat(),
                           "markdown": "Naked TOX non-member 10 units $79.90; member $69.90"})
    enqueue(tmp_path, {"url": url}, CHANGED, "58", artifact.stem, artifact)
    assert select_events(tmp_path, limits, retryable_only=True, configured_urls={url}, probes=set())[1] == []


def capture_browser_unavailable(*args,**kwargs):
    # 抓取阶段的 ego-lite 渲染在测试中不可用：页面只有爬虫正文
    raise RuntimeError("rendered_browser_unavailable")


def test_latest_event_supersedes_old_price_before_any_write(tmp_path,monkeypatch):
    for i in (1,2):
        atomic_json(tmp_path / "events" / f"{i}.json", {"event_id":str(i),"status":"pending","url":"https://a.test", "created_at":str(i)})
    selected=[]
    def prepare(path,*args):
        selected.append(path.name)
        return {"status":"ready","operations":[],"review":[]}
    monkeypatch.setattr("scripts.run_monitor_price_sync.prepare_event",prepare)
    rendered=[]
    monkeypatch.setattr("scripts.run_monitor_price_sync.render_pending",
                        lambda plan,*a:rendered.append(plan) or {"status":"pending_sql","sql_path":"x.sql"})
    report=process_events(tmp_path,{"confirmations":[],"audit":[]})
    assert selected == ["2.json"] and len(rendered) == 1
    assert report["sources"][0]["status"] == "pending_sql"
    assert read_json(tmp_path / "events/1.json")["status"] == "superseded"


def test_membership_source_is_excluded_from_promotion_monitoring_and_never_selected_again(tmp_path,monkeypatch):
    url="https://a.test/specials/botox-membership"
    atomic_json(tmp_path / "events/1.json",{"event_id":"1","status":"pending","url":url,"created_at":"1"})
    snapshot={"promotions":[],"services":[],"businesses":[{"business_id":1,"website":"a.test"}],
              "memberships":[],"confirmations":[],"audit":[]}
    monkeypatch.setattr("scripts.run_monitor_price_sync.render_page",lambda *a,**k:pytest.fail("membership source must not render"))
    report=process_events(tmp_path,snapshot)
    assert report["sources"][0]["status"] == "excluded"
    assert read_json(tmp_path / "events/1.json")["status"] == "excluded"
    assert process_events(tmp_path,snapshot)["selected_events"] == 0


def test_failed_page_and_review_source_do_not_block_ready_source_write(tmp_path,monkeypatch,monitor_services):
    class Monitor:
        def __init__(self,*args): pass
        def scrape_document(self,url):
            if "failed" in url:
                raise RuntimeError("page_failed")
            return {"success":True,"data":{"markdown":"Botox special $12/unit"}}
    urls=["https://ready.test","https://failed.test"]
    config=tmp_path / "config.json"
    # review.test 在监控配置里、本轮没有变化：它的审查事件照常处理
    atomic_json(config,{"schema_version":1,"monitors":{"daily_01":{"targets":[{"urls":urls+["https://review.test"]}]}}})
    firecrawl_changes(tmp_path,"daily_01",urls)
    review_plan=tmp_path / "sync/review/plan.json"
    atomic_json(review_plan,{"status":"review","review":[{"reason":"ambiguous_offer_match","blocking":False}]})
    atomic_json(tmp_path / "events/review.json",{"event_id":"review","status":"review","plan_path":str(review_plan),
                "url":"https://review.test","created_at":"2026-10-09T00:00:00+00:00"})
    monkeypatch.setattr("scripts.firecrawl_self_hosted_monitor.SelfHostedMonitor",Monitor)
    monkeypatch.setattr("scripts.firecrawl_self_hosted_monitor.time.sleep",lambda _:None)
    monkeypatch.setattr("utils.monitor_rendered_browser.render_page",capture_browser_unavailable)
    monkeypatch.setattr("scripts.run_monitor_price_sync.database_snapshot",lambda:{"confirmations":[],"audit":[]})
    monkeypatch.setattr("scripts.run_monitor_price_sync.enqueue_expired_campaign_checks",lambda *a:0)
    monkeypatch.setattr("scripts.run_monitor_price_sync.prepare_event",lambda path,*a:
        {"status":"review","operations":[],"review":[{"reason":"ambiguous_offer_match"}]} if path.stem=="review"
        else {"status":"ready","operations":[{"id":4,"values":{"discount_price":12}}],"review":[]})
    writes=[]
    def render(plan,protections,state_dir):
        writes.extend(plan["operations"])
        return {"status":"pending_sql","sql_path":str(state_dir / "pending_sql" / "x.sql")}
    monkeypatch.setattr("scripts.run_monitor_price_sync.render_pending",render)
    monkeypatch.setattr("sys.argv",["sync","--state-dir",str(tmp_path),"--config",str(config)])
    assert main() == 2  # Failed page remains visible to the scheduler for retry.
    report=latest_record(tmp_path, "monitor_report", "full_monitor")
    assert writes == [{"id":4,"values":{"discount_price":12}}]
    assert "write_enabled" not in report
    assert report["scrape_failed_pages"] == 1
    assert report["source_status_counts"] == {"pending_sql":1,"review":1}
    assert report["failure_scope"] == "page_or_source_only"
    assert report["run_type"] == "full_monitor"
    assert not (tmp_path / "journals").exists()
