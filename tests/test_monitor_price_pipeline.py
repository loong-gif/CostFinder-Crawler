from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from scripts.firecrawl_self_hosted_monitor import run_monitor
from scripts.run_monitor_price_sync import prepare_event
from utils.monitor_event_queue import enqueue_expired_campaign_checks, retry_failed_scrape_urls, verified_batch_results
from utils.monitor_price_extract import _text_with_variant_evidence, extract_evidence
from utils import state_docs
from utils.monitor_price_store import atomic_json, manual_protections, read_json, run_lock
from utils.monitor_rendered_checks import promotion_images, resources_complete

SERVICE_NAMES = ["Botox", "Dermal Filler", "Others"]
# Firecrawl 监控判定的一次变化（utils/monitor_changes 的变化说明）
CHANGE = {"change_type": "firecrawl_changed", "check_id": "check-1"}


def test_empty_response_and_retry_payloads_saved_without_event(tmp_path,monkeypatch):
    from scripts.firecrawl_self_hosted_monitor import ScrapeFailure
    class Monitor:
        calls=0
        def __init__(self,*args): pass
        def scrape_document(self,url):
            Monitor.calls+=1
            raise ScrapeFailure("firecrawl_empty_markdown",{"success":True,"data":{"markdown":""},"attempt":Monitor.calls})
    monkeypatch.setattr("scripts.firecrawl_self_hosted_monitor.SelfHostedMonitor",Monitor)
    monkeypatch.setattr("scripts.firecrawl_self_hosted_monitor.time.sleep",lambda _:None)
    report=run_monitor({"monitors":{"daily":{"targets":[{"urls":["https://a.test"]}]}}},"daily",api_url="x",
                       api_key="",state_dir=tmp_path,timeout=1,limit=None,workers=1,
                       changes={"https://a.test":CHANGE})
    assert report["error"] == 1
    assert not state_docs.items(tmp_path / "events")
    [(_, captured)]=state_docs.items(tmp_path / "failed_evidence")
    assert [attempt["raw_response"]["attempt"] for attempt in captured["failed_attempts"]] == [1,2]


def test_hourly_scrape_retry_selects_only_failures_newer_than_success(tmp_path):
    atomic_json(tmp_path / "failed_evidence" / "a.json", {
        "url":"https://a.test","captured_at":"2026-10-11T01:00:00+00:00"})
    atomic_json(tmp_path / "evidence" / "a.json", {
        "url":"https://a.test","captured_at":"2026-10-11T00:00:00+00:00"})
    atomic_json(tmp_path / "failed_evidence" / "b.json", {
        "url":"https://b.test","captured_at":"2026-10-11T00:00:00+00:00"})
    atomic_json(tmp_path / "evidence" / "b.json", {
        "url":"https://b.test","captured_at":"2026-10-11T01:00:00+00:00"})
    config={"monitors":{"daily":{"targets":[{"urls":["https://a.test","https://b.test","https://c.test"]}]}}}
    assert retry_failed_scrape_urls(tmp_path,config) == {"https://a.test"}


def test_hourly_retry_fetches_new_evidence_for_retired_unstarted_plan(tmp_path):
    atomic_json(tmp_path / "events/1.json",{"event_id":"1","status":"retryable",
                "url":"https://a.test","retry_reason":"fresh_scrape_required"})
    config={"monitors":{"daily":{"targets":[{"urls":["https://a.test"]}]}}}
    assert retry_failed_scrape_urls(tmp_path,config) == {"https://a.test"}


def test_replanning_retired_journal_requires_new_scrape_not_fresh_prepared_timestamp(tmp_path,monkeypatch):
    url="https://a.test/specials";old=tmp_path/"evidence/old.json";event_path=tmp_path/"events/1.json"
    old_time=(datetime.now(timezone.utc)-timedelta(days=7)).isoformat()
    atomic_json(old,{"url":url,"captured_at":old_time,"markdown":"old quote"})
    atomic_json(event_path,{"event_id":"1","url":url,"artifact_path":str(old),"status":"retryable",
                "retry_reason":"fresh_scrape_required","fresh_evidence_after":old_time})
    snapshot={"promotions":[],"services":[],"service_names":SERVICE_NAMES,"businesses":[{"business_id":1,"website":"a.test"}]}
    calls=[]
    monkeypatch.setattr("scripts.run_monitor_price_sync.render_page",lambda *a, **k:calls.append("browser") or {"accessible":True,"final_url":url})
    monkeypatch.setattr("scripts.run_monitor_price_sync.extract_evidence",lambda artifact,*a:calls.append(artifact["markdown"]) or {})
    monkeypatch.setattr("scripts.run_monitor_price_sync.build_plan",lambda *a, **k:{"status":"ready","operations":[],"review":[]})
    plan=prepare_event(event_path,snapshot,{},tmp_path)
    assert [{k: i[k] for k in ("reason","step")} for i in plan["review"]] == [{"reason":"fresh_scrape_required","step":"fresh_evidence"}] and not calls
    assert read_json(event_path)["status"] == "retryable"
    fresh=tmp_path/"evidence/new.json"
    atomic_json(fresh,{"url":url,"captured_at":datetime.now(timezone.utc).isoformat(),"markdown":"fresh quote"})
    snapshot.update(offers=[],items=[],terms=[])
    plan=prepare_event(event_path,snapshot,{},tmp_path)
    assert plan["status"] == "ready" and calls == ["browser","fresh quote"]
    assert read_json(event_path)["artifact_path"] == str(fresh)


def test_expired_campaign_queues_one_check_only_after_fresh_scrape(tmp_path):
    root=tmp_path
    artifact=root/"evidence"/"fresh.json"
    atomic_json(artifact,{"url":"https://clinic.example/specials",
                          "captured_at":datetime.now(timezone.utc).isoformat(),"markdown":"Specials"})
    config={"monitors":{"daily":{"targets":[{"urls":["https://clinic.example/specials"]}]}}}
    snapshot={"promotions":[{"promotion_id":3,"source_url":"https://clinic.example/specials",
                              "is_active":True,"campaign_end_date":(date.today()-timedelta(days=1)).isoformat()}]}
    assert enqueue_expired_campaign_checks(root,snapshot,config) == 1
    assert enqueue_expired_campaign_checks(root,snapshot,config) == 0
    [(_, event)]=state_docs.items(root/"events")
    assert event["change_type"] == "campaign_expiry_check"
    assert event["artifact_path"] == str(artifact)


def test_a_change_whose_capture_failed_is_queued_by_the_next_successful_capture(tmp_path,monkeypatch):
    from scripts.firecrawl_self_hosted_monitor import ScrapeFailure
    class Monitor:
        calls=0
        def __init__(self,*args): pass
        def scrape_document(self,url):
            Monitor.calls+=1
            if Monitor.calls==1:
                raise ScrapeFailure("firecrawl_empty_markdown",{"attempt":1,"markdown":""})
            return {"success":True,"data":{"markdown":"Botox special $10/unit"},"attempt":Monitor.calls}
    monkeypatch.setattr("scripts.firecrawl_self_hosted_monitor.SelfHostedMonitor",Monitor)
    monkeypatch.setattr("scripts.firecrawl_self_hosted_monitor.time.sleep",lambda _:None)
    for _ in range(2):
        run_monitor({"monitors":{"daily":{"targets":[{"urls":["https://a.test"]}]}}},"daily",api_url="x",
                    api_key="",state_dir=tmp_path,timeout=1,limit=None,workers=1,changes={"https://a.test":CHANGE})
    [(_, failure)]=state_docs.items(tmp_path / "failed_evidence")
    assert failure["failed_attempts"][0]["raw_response"]["attempt"] == 1
    successes=[body["raw_response"]["attempt"] for _, body in state_docs.items(tmp_path / "evidence")]
    assert sorted(successes) == [2,3]
    assert len(state_docs.items(tmp_path / "events")) == 1


def test_a_change_stays_pending_when_its_event_cannot_be_written(tmp_path,monkeypatch):
    from utils.monitor_capture import capture
    from utils.monitor_changes import STATE_FILE, pending
    url="https://a.test"
    atomic_json(tmp_path / STATE_FILE, {"collected_through":{}, "buckets":{"daily_01":{
        "monitor_id":"m1","kind":"promotion","urls":[url]}}, "pages":{url:{"status":"changed","last_change":{
        "check_id":"c1","monitor_id":"m1","finished_at":"2026-11-15T06:01:00+00:00"}}}})
    class Monitor:
        def __init__(self,*args): pass
        def scrape_document(self,url): return {"success":True,"data":{"markdown":"Botox special $12/unit"}}
    monkeypatch.setattr("scripts.firecrawl_self_hosted_monitor.SelfHostedMonitor",Monitor)
    def fail(path,value):
        if path.parent.name == "events": raise OSError("disk full")
        atomic_json(path,value)
    monkeypatch.setattr("utils.monitor_capture_record.atomic_json",fail)
    config={"monitors":{"daily_01":{"scan_images":False,"targets":[{"urls":[url]}]}}}
    changes=pending(tmp_path,("daily",))
    with pytest.raises(OSError):
        capture(tmp_path,config,["daily_01"],{url},limit=None,changes=changes,run_monitor=run_monitor)
    assert set(pending(tmp_path,("daily",))) == {url}


def test_overlapping_run_rejected(tmp_path):
    with run_lock(tmp_path):
        with pytest.raises(RuntimeError,match="lock_busy:monitor"):
            with run_lock(tmp_path): pass


def test_protections_keep_only_manual_file_entries():
    assert manual_protections()["entries"] == []
    previous={"entries":[{"table":"promo_offer_master","id":8,"reason":"manual"}],"offer_ids":[9]}
    result=manual_protections(previous)
    assert result["entries"] == previous["entries"] and result["offer_ids"] == [9]
    assert result["promotion_ids"] == []


class FakeLLM:
    def __init__(self,offers,empty=None): self.offers,self.empty=offers,empty
    def create_json_response(self,*args,**kwargs):
        return {"offers":self.offers,"all_offers_extracted":True,"no_current_offers_quote":self.empty}


def test_page_text_reaches_the_model_without_unicode_escapes(tmp_path):
    sent=[]
    class Recorder(FakeLLM):
        def create_json_response(self,messages,**kwargs):
            sent.append(messages[1]["content"])
            return super().create_json_response()
    extract_evidence({"url":"https://a.test"},{"accessible":True,"complete":True,"image_review_required":False,
        "text":"Buy 20 units of Xeomin® – We’re open"},tmp_path,Recorder([]),SERVICE_NAMES)
    # 转义成 ® 的原文让模型在抄写时陷入无尽的 \n
    assert "Xeomin® – We’re open" in sent[0] and "\\u00ae" not in sent[0]


def test_selected_variant_text_survives_a_plain_recommended_section():
    page_text = "Hydrafacial\nChoose a treatment\nYou may also like\nGift card $50"
    quote = "Hydrafacial Deluxe Sale $199"
    assert _text_with_variant_evidence(page_text, quote) == "Hydrafacial\nChoose a treatment\n" + quote


def test_offer_text_may_summarize_but_its_amounts_must_be_on_the_page(tmp_path):
    browser={"accessible":True,"complete":True,"image_review_required":False,
             "text":"Xeomin® Package – 20 Units\n$\n199.80\nBuy 20 units of Xeomin and get 5 units FREE\n"
                    "Total 25 units for $199.80 / $7.99 per unit"}
    summary="Buy 20 Xeomin units and get 5 units free: 25 units for $199.80, $7.99 per unit."
    invented="Buy 20 Xeomin units and get 5 units free: 25 units for $149.00."
    evidence=extract_evidence({"url":"https://a.test"},browser,tmp_path,
        FakeLLM([{"offer_raw_text":summary,"items":[]},{"offer_raw_text":invented,"items":[]}]),SERVICE_NAMES)
    assert [o["visibility"] for o in evidence["offers"]] == ["visible_match","unverified"]


def test_hidden_markdown_price_cannot_pass_visibility(tmp_path):
    evidence=extract_evidence({"url":"https://a.test","markdown":"Botox special $10/unit"},
        {"accessible":True,"complete":True,"text":"No current specials","image_review_required":False},tmp_path,
        FakeLLM([{"offer_raw_text":"Botox special $10/unit","items":[]}]),SERVICE_NAMES)
    assert evidence["offers"][0]["visibility"] == "unverified"
    assert evidence["complete"] is False


def test_unverified_image_blocks_removal_but_text_claim_is_visible(tmp_path):
    evidence=extract_evidence({"url":"https://a.test","markdown":""},
        {"accessible":True,"complete":True,"text":"Botox special $10/unit","image_review_required":True},tmp_path,
        FakeLLM([{"offer_raw_text":"Botox special $10/unit","items":[]}]),SERVICE_NAMES)
    assert evidence["offers"][0]["visibility"] == "visible_match"
    assert evidence["complete"] is False


def test_complete_empty_extract_does_not_require_explicit_no_specials(tmp_path):
    browser={"accessible":True,"complete":True,"text":"No current specials","image_review_required":False}
    assert extract_evidence({"url":"https://a.test"},browser,tmp_path,FakeLLM([]),SERVICE_NAMES)["complete"]
    assert extract_evidence({"url":"https://a.test"},browser,tmp_path,FakeLLM([],"No current specials"),SERVICE_NAMES)["complete"]


def test_prior_verified_records_are_recognized_without_replaying_or_hiding_new_differences(tmp_path):
    receipt={"batch_id":"confirmed","url":"https://ready.test","verified_at":"2026-10-11T05:00:00+00:00",
             "records":[{"group":"offers","pk":"id","id":4,"values":{"discount_price":12,"is_active":True}}]}
    atomic_json(tmp_path / "verified_batch_receipts.json",[receipt])
    snapshot={"offers":[{"id":4,"discount_price":12,"is_active":True}]}
    result=verified_batch_results(tmp_path,snapshot)[0]
    assert result["status"] == "already_synchronized" and result["confirmed_records"] == [{"group":"offers","id":4}]
    snapshot["offers"][0]["discount_price"] = 13
    result=verified_batch_results(tmp_path,snapshot)[0]
    assert result["status"] == "changed_since_verification"
    assert result["changed_records"] == [{"group":"offers","id":4,"fields":["discount_price"]}]


def test_offer_image_is_required_even_when_text_also_has_a_promotion():
    frame={"ready":True,"unreviewed_regions":0,"backgrounds":[{"decoded":False,"network_failed":True}],
           "images":[{"alt":"Office lobby","loaded":False},{"alt":"","loaded":False}]}
    assert resources_complete([frame], promotion_images([frame]))
    poster = {"alt": "", "src": "https://clinic.example/black-friday-botox-special.jpg", "loaded": False}
    frame["images"].append(poster)
    offer_images = promotion_images([frame])
    assert offer_images == [poster]
    assert not resources_complete([frame], offer_images)
    assert not resources_complete([frame], offer_images, has_text_promotion=True)
    poster["loaded"] = True
    assert resources_complete([frame], offer_images)
    frame["unreviewed_regions"]=1
    assert not resources_complete([frame], offer_images)
    assert resources_complete([frame], offer_images, has_text_promotion=True)


def test_failed_visual_resource_allows_text_update_but_never_removal(tmp_path):
    from monitor_price_plan_support import SOURCE, _graph, _offer, _evidence
    from utils.monitor_price_plan import build_plan
    frame={"ready":True,"unreviewed_regions":0,"images":[{"alt":"Botox special","loaded":False}],"backgrounds":[]}
    complete = resources_complete([frame], promotion_images([frame]))
    assert not complete
    graph=_graph()
    extra=dict(graph["offers"][0],id=9)
    graph["offers"].append(extra)
    # A distinct old image offer must remain active when visual resources fail.
    graph["items"].append(dict(graph["items"][0],offer_item_id=10,offer_id=9,service_id=13,item_name="Dysport"))
    graph["services"].append({"service_id":13,"business_id":7,"service_name":"Dysport","service_area":None})
    evidence=_evidence([_offer()],complete=complete)
    plan=build_plan(SOURCE,graph,evidence,{})
    assert plan["status"] == "ready",plan
    assert not any(op["values"].get("is_active") is False for op in plan["operations"])
