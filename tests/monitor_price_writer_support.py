from copy import deepcopy
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.run_monitor_price_sync import snapshot_business_graph
from utils import monitor_price_writer_plan as writer
from utils.monitor_price_writer import render_apply
from utils.monitor_price_plan import build_plan

TERMS = writer.TERMS


def state():
    return {
        "promotions": [{"promotion_id": 10, "business_id": 7,
            "source_url": "https://www.clinic.example/specials/", "is_active": True,
            "is_offer_extracted": True, "promotion_content": ["Facial $100"],
            "campaign_end_date": None, "updated_at": "2026-10-01T00:00:00+00:00"}],
        "offers": [{"id": 20, "business_id": 7, "promotion_id": 10,
            "membership_plan_id": None, "discount_price": 100, "regular_price": None,
            "price_model": "total", "is_package": False, "conditions": [],
            "offer_raw_text": "Facial $100", "is_active": True, "updated_at": "2026-10-01T00:00:00+00:00"}],
        "items": [{"offer_item_id": 30, "offer_id": 20, "service_id": 40,
            "item_name": "Facial", "delivered_units": 1, "unit_price": 100, "updated_at": "2026-10-01T00:00:00+00:00"}],
        "terms": [],
        "services": [{"service_id": 40, "business_id": 7, "service_name": "Facial",
            "service_area": None, "source_url": "https://clinic.example/facial"}],
    }


SOURCE = {"business_id": 7, "url": "https://clinic.example/specials", "promotion_id": 10}
PREPARED_AT = "2026-11-12T08:00:00+00:00"


def plan_for(data=None, operations=None):
    data = data or state()
    before = writer.source_graph(snapshot_business_graph(data, 7), SOURCE)
    return {"schema_version": 1, "status": "ready", "source": dict(SOURCE), "before": before,
            "operations": operations or [
                {"table": "promo_offer_master", "action": "update", "id": 20, "values": {"discount_price": 80}},
                {"table": "promo_offer_items", "action": "update", "id": 30, "values": {"unit_price": 80}}],
            "evidence_summary": {"complete": True}, "review": [], "prepared_at": PREPARED_AT}


def terms_plan(*, existing=True, change_conditions=False, new_offer=False):
    """冻结一个真实规划器结果，包括仅 Terms 的修复。"""
    data = state()
    raw = "Facial 1 session Regular $125 Special $100. One per patient"
    master = data["offers"][0]
    master.update(offer_raw_text=raw, regular_price=125, discount_amount=None, discount_percent=None,
                  conditions=["One per patient"], is_membership_required=False, is_new_customer_required=False)
    data["promotions"][0]["promotion_content"] = [raw]
    if existing:
        terms = dict.fromkeys(writer.TABLES[TERMS][2])
        terms.update(offer_id=20, raw_terms=['old, "quote" \\ slash'], is_one_per_patient=False,
                     is_new_customer_required=False, is_membership_required=False,
                     created_at="2026-10-01T00:00:00+00:00", updated_at="2026-10-01T00:00:00+00:00")
        data["terms"] = [terms]
    if change_conditions:
        master["conditions"] = ["Cannot be combined"]
    offer = {k: deepcopy(master[k]) for k in (
        "offer_raw_text", "regular_price", "discount_price", "discount_percent", "discount_amount",
        "price_model", "is_package", "is_membership_required", "is_new_customer_required")}
    offer.update(conditions=["One per patient"], visibility="visible_match", quantity_kind="fixed",
                 items=[{"item_name": "Facial", "service_id": 40, "delivered_units": 1, "unit_price": 100}])
    evidence = {"url": SOURCE["url"], "accessible": True, "complete": True, "markdown": raw, "offers": [offer]}
    if new_offer:
        data["offers"], data["items"], data["terms"] = [], [], []
    graph = writer.source_graph(snapshot_business_graph(data, 7), SOURCE)
    plan = build_plan(dict(SOURCE), graph, evidence, {})
    assert plan["status"] == "ready", plan
    # monitor 在渲染页面后立即规划并写入 prepared_at
    return {**plan, "prepared_at": PREPARED_AT}


def sql_of(plan, protections=None):
    return render_apply(plan, protections or {})


def index(sql, fragment):
    assert fragment in sql, fragment
    return sql.index(fragment)


def insert_plan():
    plan = plan_for()
    plan["operations"] = [
        {"table": "clinic_promotions", "action": "insert", "id": -1,
         "values": {"business_id": 7, "source_url": SOURCE["url"], "is_active": True}},
        {"table": "promo_offer_master", "action": "insert", "id": -1,
         "values": {"business_id": 7, "promotion_id": -1, "membership_plan_id": None,
                    "discount_price": 50, "is_package": False, "is_active": True, "offer_raw_text": "Facial $50"}},
        {"table": "promo_offer_items", "action": "insert", "id": -1,
         "values": {"offer_id": -1, "service_id": 40, "item_name": "Facial", "delivered_units": 1, "unit_price": 50}},
    ]
    return plan
