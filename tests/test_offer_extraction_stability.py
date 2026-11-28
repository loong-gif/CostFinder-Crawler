"""误伤真实优惠的抽取/校验：同一服务买赠不得拆行、单价语境收窄、数量原文稳定。不放宽硬规则。"""
from __future__ import annotations

from pathlib import Path

from monitor_price_plan_support import SOURCE, _evidence, _graph, _offer
from utils.monitor_price_plan import build_plan
from utils.monitor_price_plan_common import _Review
from utils.monitor_price_plan_offer import _resolve_items
from utils.offer_evidence_validator import validate_offer_evidence
from utils.offer_price_context import narrow_offer_price_passage, unit_price_context_is_ambiguous
from utils.offer_quote_support import recover_contiguous_quote
from utils.related_product_sections import without_related_product_sections


XEOMIN = (
    "100 Unit Xeomin Special: Buy 100 units of Xeomin, get 100 units free. "
    "This promotion applies to Xeomin only."
)
PAGE = XEOMIN + "\n\n## Related products\nDermal filler $800\nLip booster $250\n"


def test_bogo_same_service_items_are_duplicate_offer_service():
    # 买赠同一服务拆成两行是抽错，不是合法的两条明细
    offer = {
        "offer_raw_text": XEOMIN,
        "discount_price": None,
        "regular_price": None,
        "discount_amount": None,
        "discount_percent": None,
        "price_model": "total",
        "quantity_kind": "fixed",
        "is_package": True,
        "items": [
            {"item_name": "Xeomin", "service_name": "Xeomin", "service_id": 21, "quantity": 100, "unit_type": "unit"},
            {"item_name": "Complimentary Xeomin", "service_name": "Xeomin", "service_id": 21, "quantity": 100,
             "unit_type": "unit", "is_free": True},
        ],
    }
    services = [{"service_id": 21, "business_id": 1, "service_name": "Xeomin", "service_area": None}]
    try:
        _resolve_items(offer, services, 1)
    except _Review as exc:
        assert str(exc) == "duplicate_offer_service"
    else:
        raise AssertionError("expected duplicate_offer_service")
    from utils.monitor_price_plan_offer import offer_rejection
    extracted = {
        **offer,
        "items": [{**item, "quantity": item["quantity"], "delivered_units": item["quantity"]} for item in offer["items"]],
    }
    assert offer_rejection(extracted, XEOMIN) == "duplicate_offer_service"


def test_two_paid_items_of_the_same_service_are_still_rejected():
    offer = {
        "offer_raw_text": "Xeomin 100 units $699 and another 100 units $699",
        "quantity_kind": "fixed",
        "items": [
            {"item_name": "Xeomin", "service_id": 21, "quantity": 100},
            {"item_name": "Xeomin", "service_id": 21, "quantity": 100},
        ],
    }
    services = [{"service_id": 21, "business_id": 1, "service_name": "Xeomin", "service_area": None}]
    try:
        _resolve_items(offer, services, 1)
    except _Review as exc:
        assert str(exc) == "duplicate_offer_service"
    else:
        raise AssertionError("expected duplicate_offer_service")


def test_dropped_service_hints_do_not_make_different_items_duplicates():
    # 原文不支持的 service_name 提示、没有对上目录的 service_id 在解析时被丢掉，重复判断也不能用它们
    text = "Botox 20 units and Dysport 50 units for $500"
    unsupported_name = {"offer_raw_text": text, "quantity_kind": "fixed", "items": [
        {"item_name": "Botox", "service_name": "Xeomin", "quantity": 20},
        {"item_name": "Dysport", "service_name": "Xeomin", "quantity": 50}]}
    assert [i["item_name"] for i in _resolve_items(unsupported_name, [], 1)] == ["Botox", "Dysport"]
    unresolved_id = {"offer_raw_text": text, "quantity_kind": "fixed", "items": [
        {"item_name": "Botox", "service_id": 99, "quantity": 20},
        {"item_name": "Dysport", "service_id": 99, "quantity": 50}]}
    assert [i["service_id"] for i in _resolve_items(unresolved_id, [], 1)] == [None, None]
    # 原文支持的提示照样判重
    accepted = {"offer_raw_text": "Buy 100 units of Xeomin, get 40 units free", "quantity_kind": "fixed", "items": [
        {"item_name": "Xeomin", "service_name": "Xeomin", "quantity": 100},
        {"item_name": "Bonus units", "service_name": "Xeomin", "quantity": 40}]}
    try:
        _resolve_items(accepted, [], 1)
    except _Review as exc:
        assert str(exc) == "duplicate_offer_service"
    else:
        raise AssertionError("expected duplicate_offer_service")


def test_package_total_next_to_a_unit_rate_narrows_to_the_total_passage():
    raw = ("New Patient Special 40 units for $499. New patients $12/unit; Spa members $11/unit.")
    page = "New Patient Specials\n" + raw + "\nBook now"
    offer = _offer(offer_raw_text=raw, discount_price=499, regular_price=None, price_model="total",
                   items=[{"item_name": "Botox", "quantity": 40, "unit_type": "unit", "unit_price": None}])
    assert unit_price_context_is_ambiguous(raw)
    narrowed = narrow_offer_price_passage(raw, page, 499)
    assert narrowed is not None and "$499" in narrowed and "$11/unit" not in narrowed
    decision = validate_offer_evidence(offer, page)
    assert decision.accepted, decision.reason
    assert "$11/unit" not in decision.offer["offer_raw_text"]
    plan = build_plan(SOURCE, _graph(), _evidence([offer], markdown=page), {})
    assert plan["status"] == "ready", plan["review"]


def test_unsplit_unit_price_tiers_are_not_narrowed_into_one_rate():
    raw = "Botox special: New patients $12/unit; Spa members $11/unit; regular $13/unit"
    assert narrow_offer_price_passage(raw, raw, 11) is None
    offer = _offer(offer_raw_text=raw, discount_price=11, regular_price=13, price_model="total",
                   items=[{"item_name": "Botox", "service_id": 12, "quantity": None, "unit_type": "unit"}])
    plan = build_plan(SOURCE, _graph(), _evidence([offer]), {})
    assert plan["operations"] == [] and plan["review"][-1]["reason"] == "ambiguous_unit_price_context"


def test_invented_quantity_is_cleared_but_an_evidenced_overflow_still_fails():
    ok = {
        "offer_raw_text": "Holiday facial special $89. Event 2024.",
        "quantity_kind": "fixed",
        "items": [{"item_name": "Facial", "quantity": 2024}],
    }
    items = _resolve_items(ok, [], 1)
    assert items[0]["delivered_units"] is None
    overflow = {
        "offer_raw_text": "Flash sale: 40000 units of saline $10",
        "quantity_kind": "fixed",
        "items": [{"item_name": "Saline", "quantity": 40000}],
    }
    try:
        _resolve_items(overflow, [], 1)
    except _Review as exc:
        assert str(exc) == "unrepresentable_delivered_quantity"
    else:
        raise AssertionError("expected unrepresentable_delivered_quantity")


def test_quantity_uses_the_shared_evidence_rule_before_the_storage_limit():
    # mL / mg 是核验器认可的数量单位：原文写明的数量保留，超出 smallint 的照样失败
    kept = {"offer_raw_text": "Sculptra 2 mL special $900", "quantity_kind": "fixed",
            "items": [{"item_name": "Sculptra", "quantity": 2}]}
    assert _resolve_items(kept, [], 1)[0]["delivered_units"] == 2
    overflow = {"offer_raw_text": "Bulk saline 40000 mL $10", "quantity_kind": "fixed",
                "items": [{"item_name": "Saline", "quantity": 40000}]}
    try:
        _resolve_items(overflow, [], 1)
    except _Review as exc:
        assert str(exc) == "unrepresentable_delivered_quantity"
    else:
        raise AssertionError("expected unrepresentable_delivered_quantity")
    # 买赠只认交付总数：付费数不是交付数量（与 offer 核验相同）
    bogo = {"offer_raw_text": "Buy 100 units of Xeomin, get 40 units free for $699", "quantity_kind": "fixed",
            "items": [{"item_name": "Xeomin", "quantity": 100}]}
    assert _resolve_items(bogo, [], 1)[0]["delivered_units"] is None
    delivered = {**bogo, "items": [{"item_name": "Xeomin", "quantity": 140}]}
    assert _resolve_items(delivered, [], 1)[0]["delivered_units"] == 140


def test_nearby_fragment_quote_is_recovered_as_the_page_passage():
    page = "Monthly specials\nBuy 3 HydraFacials for $599\nExpires May 31\n"
    raw = "Buy 3 HydraFacials for $599. Expires May 31!"
    recovered = recover_contiguous_quote(raw, page)
    assert recovered is not None
    decision = validate_offer_evidence(
        {"offer_raw_text": raw, "discount_price": 599, "conditions": [], "items": [{"item_name": "HydraFacial", "quantity": 3}]},
        page,
    )
    assert decision.accepted, decision.reason
    assert "HydraFacials" in decision.offer["offer_raw_text"]


def test_related_product_sections_are_stripped_from_the_primary_copy():
    assert "Dermal filler" not in without_related_product_sections(PAGE)
    assert "100 Unit Xeomin Special" in without_related_product_sections(PAGE)
    # 只出现在推荐区块里的文案不能当作本商品原文
    related_only = validate_offer_evidence(
        {"offer_raw_text": "Dermal filler $800", "discount_price": 800,
         "items": [{"item_name": "Dermal filler", "quantity": None}]},
        without_related_product_sections(PAGE),
    )
    assert related_only.accepted is False and related_only.reason == "offer_raw_text_not_supported"


def test_scroll_script_no_longer_fails_only_because_ready_state_is_not_complete():
    source = Path("utils/monitor_rendered_browser.py").read_text(encoding="utf-8")
    assert "if(document.readyState!=='complete') return false;" not in source
    assert "document.readyState==='loading'" in source
    assert "reachedBottom" in source
