from __future__ import annotations

import hashlib
import json
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

import pglast
import pytest

from utils.discovery_review_evidence import decoded, encoded
from utils.discovery_review_packet import date_mentions, packet, snapshot_tables
from utils.discovery_sql_review import parse_discovery_name
from utils.monitor_price_store import atomic_json
from utils.pipeline_db import snapshot_query
from utils.raw_file_store import RawFileStore

BATCH = "20261216T124508320436Z"
NOW = datetime(2026, 12, 31, 8, 0, tzinfo=timezone.utc)
URL = "https://clinic.example/specials"
KEPT = "Botox Tuesday\n$10 per unit every Tuesday."
GONE = "Holiday Facial\n$99 facial until December 24."


def shard(key) -> str:
    return hashlib.sha256(str(key).encode()).hexdigest()[:16]


PAGE = f"{BATCH}_pages_0_1_{shard('clinic.example/specials')}.sql"
OFFER = f"{BATCH}_offers_0_1_{shard(URL)}.sql"
LINK = f"{BATCH}_link_0_1_{shard(7)}.sql"
REGISTRATION = f"{BATCH}_registration_20261216T124600000000Z.sql"


def page_entry(action: str, url: str, key: str, content: list[str]) -> dict:
    return {"kind": "promotion", "action": action, "business_id": 7, "source_url": url, "title": "Specials | Clinic",
            "content": content, "campaign_start_date": None, "campaign_end_date": None, "reason": "row_differs",
            "evidence_at": "2026-12-31T02:00:00+00:00", "promotion_id": 40, "target_key": {"source_url_key": key}}


@pytest.fixture
def state(tmp_path) -> Path:
    """监控主机状态目录里的一个批次：计划、抓取结果、渲染结果与登记记录。"""
    batch = tmp_path / "state" / "scheduled_discovery" / BATCH
    plans = {"pages": {"entries": [page_entry("update", URL, "clinic.example/specials", [KEPT]),
                                   page_entry("unchanged", URL, "clinic.example/specials", []),
                                   page_entry("insert", "https://other.example/", "other.example", ["Other"])]},
             "offers": {"sources": [
                 {"table": "clinic_promotions", "id": 40, "business_id": 7, "source_url": URL, "offers": [
                     {"action": "insert", "master": {"business_id": 7, "promotion_id": 40, "offer_raw_text": "$10 per unit",
                                                     "price_model": "per_unit", "discount_price": 10.0, "is_package": False},
                      "items": [{"item_name": "Botox", "unit_price": 10, "delivered_units": None}]}]},
                 {"table": "clinic_promotions", "id": 41, "business_id": 7, "source_url": URL, "offers": []}]},
             "link": {"services_to_create": [{"key": "7:Botox:None", "service_name": "Botox"}], "items": [
                 {"offer_item_id": 501, "business_id": 7, "item_name": "Botox", "basis": "deterministic",
                  "action": "create_and_link", "service_id": None, "create_key": "7:Botox:None", "current_service_id": None},
                 {"offer_item_id": 502, "business_id": 7, "item_name": "Peel", "basis": "decision", "action": "link",
                  "service_id": 61, "create_key": None, "current_service_id": 60},
                 {"offer_item_id": 503, "business_id": 7, "item_name": "Facial", "action": "unresolved", "create_key": None}]}}
    for stage, plan in plans.items():
        path = batch / "plans" / "0" / stage / "1" / "plan.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(plan))
    raw = tmp_path / "raw"
    RawFileStore(raw).insert_rows("firecrawl_scrape_raw", [
        {"source_url": URL, "success": True, "updated_at": "2026-12-31T02:00:00+00:00", "request_fingerprint": "f",
         "markdown": "[Botox Tuesday](https://clinic.example/b)\n$10 per unit every Tuesday. Holiday Facial $99 facial until December 24."}])
    atomic_json(batch / "state.json", {"stage": "pages_wait", "raw_dir": str(raw)})
    render = batch / "plans" / "0" / "pages" / "1" / "visibility_render" / "attempt1" / "out0.json"
    render.parent.mkdir(parents=True)
    render.write_text(json.dumps({"results": [
        {"url": URL, "checked_at": "2026-12-31T02:05:00Z", "result": {"texts": ["Botox Tuesday", "$10 per unit every Tuesday."]}},
        {"url": "https://other.example/", "error": "timeout"}]}))
    (batch / "registration.json").write_text(json.dumps({
        "city": "Bluffdale", "state": "UT", "expected_updates": {"8": {"review_count": 58}}, "expected_inserts": {
            "ChIJone": {"name": "Sundara Medical", "address": "14629 Porter Rockwell Blvd", "city": "Bluffdale",
                        "category": "Facial spa", "website": "http://www.sacredbeebeauty.com/", "score": 5.0, "review_count": 58}}}))
    return tmp_path / "state"


@pytest.fixture
def collected(state):
    refs = {name: parse_discovery_name(name) for name in (PAGE, OFFER, LINK, REGISTRATION)}
    return refs, decoded(encoded(state, BATCH, [asdict(ref) for ref in refs.values()]))


def test_host_side_returns_only_the_plan_entries_of_the_waiting_files(collected):
    _, found = collected
    [entry] = found["entries"][PAGE]
    assert entry["action"] == "update" and entry["content"] == [KEPT]
    assert [source["id"] for source in found["entries"][OFFER]] == [40]
    assert [(item["offer_item_id"], item["new_service"]) for item in found["entries"][LINK]] == [(501, "Botox"), (502, None)]
    assert found["entries"][REGISTRATION]["city"] == "Bluffdale"
    page = found["pages"]["clinic.example/specials"]
    assert page["scrape"].startswith("Botox Tuesday\n$10") and page["render"] == "Botox Tuesday\n$10 per unit every Tuesday."
    assert page["rendered_at"] == "2026-12-31T02:05:00Z"


def test_snapshot_reads_the_businesses_pages_and_items_of_the_files(collected):
    refs, found = collected
    text = snapshot_query(snapshot_tables(found["entries"], refs))
    pglast.parse_sql(text)
    for expected in ("%sacredbeebeauty.com%", "ChIJone", "sundara medical", "501", "502"):
        assert expected in text


def test_packet_shows_what_the_reviewer_compares(collected, tmp_path):
    refs, found = collected
    queue = tmp_path / "pending_sql"
    (queue / "rejected").mkdir(parents=True)
    for file in refs:
        (queue / file).write_text("-- extract-pages apply\n-- plan sha256 abc\ndo $$ begin end $$;\n")
    earlier = PAGE.replace("20261216T124508320436Z", "20261201T000000000000Z")
    (queue / "rejected" / earlier).write_text("-- extract-pages apply\n-- plan sha256 abc\ndo $$ begin end $$;\n")
    (queue / "rejected" / f"{earlier}.error.txt").write_text("review_rejected: 旧内容还在页面上")
    db = {"businesses": [{"business_id": 7, "name": "Clinic", "city": "Lehi", "address": "1 Main St", "category": "Medical spa",
                          "website": "https://clinic.example/", "google_place_id": "ChIJclinic"},
                         {"business_id": 9, "name": "Sacred Bee Beauty", "city": "Herriman", "address": "2 Main St",
                          "category": "Facial spa", "website": "http://sacredbeebeauty.com/", "google_place_id": "ChIJbee"}],
          "promotions": [{"promotion_id": 40, "business_id": 7, "source_url": "http://www.clinic.example/specials/",
                          "promotion_content": [KEPT, GONE], "campaign_end_date": None, "is_active": True}],
          "memberships": [], "services": [{"service_id": 60, "business_id": 7, "service_name": "Chemical Peel"},
                                          {"service_id": 61, "business_id": 7, "service_name": "VI Peel"},
                                          {"service_id": 90, "business_id": 9, "service_name": "Microneedling"}],
          "items": [{"offer_item_id": 502, "item_name": "Peel", "delivered_units": None, "is_active": True,
                     "offer_raw_text": "VI Peel $299"}]}
    text = packet(found["entries"], refs, db, found["pages"], directory=queue,
                  dropped={"ChIJone": "网址属于别家"}, now=NOW)
    sections = {part.split("\n", 1)[0]: part for part in text.split("\n## ")[1:]}
    assert list(sections) == [REGISTRATION, PAGE, OFFER, LINK]
    page = sections[PAGE]
    assert "证据还剩 18.0 小时" in page and "7 Clinic [Lehi]" in page
    assert "卡片（库里已有）：Botox Tuesday" in page and "本次去掉 1 张" in page
    assert "Holiday Facial / $99 facial until December 24.（页面上：抓取有、渲染没有）" in page
    assert "库里的服务：Chemical Peel、VI Peel\n" in sections[LINK]
    assert "until December 24" in page.split("页面上的日期")[1]
    assert "被拒（内容与本次相同）：review_rejected: 旧内容还在页面上" in page
    assert '"offer_raw_text": "$10 per unit"' in sections[OFFER] and '"item_name": "Botox"' in sections[OFFER]
    assert "「Botox」→ 新建服务 Botox" in sections[LINK]
    assert "「Peel」→ VI Peel（原为 Chemical Peel）" in sections[LINK] and "VI Peel $299" in sections[LINK]
    registration = sections[REGISTRATION]
    assert "以前审阅时没有登记：网址属于别家" in registration
    assert "库里相近：9 Sacred Bee Beauty" in registration and "库里相近：7" not in registration


def test_date_mentions_show_every_date_once_with_its_context():
    padding = "Our studio is open every weekday and most Saturdays, please call ahead to book. "
    text = f"Offer ends December 24, 2026. {padding}{padding}Offer ends December 24, 2026. {padding}Valid 1/15 to 2/29. {padding}"
    found = date_mentions(text)
    assert len(found) == 2 and "Offer ends December 24, 2026" in found[0] and "Valid 1/15 to 2/29" in found[1]
    assert date_mentions("Call 801-347-6725 for 20% off") == []
