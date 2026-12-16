from utils.monitor_price_plan_identity import (
    match_existing_item, match_offer_items, membership_candidates, offer_candidates,
)
from utils.monitor_price_plan_offer import _term_values


def test_dr_bayati_trademark_does_not_create_a_second_bundle():
    # 记录 4361，商标符号只出现在已有项目名称中。
    offer = {"id": 22156, "promotion_id": 3405, "is_membership_required": False,
             "offer_raw_text": "Morpheus8™ RF Microneedling + HydraFacial® Deluxe Treatments"}
    items = [{"item_name": "Morpheus8™ RF Microneedling", "service_id": None, "delivered_units": 3},
             {"item_name": "HydraFacial® Deluxe Treatments", "service_id": 3470, "delivered_units": 3}]
    desired = [{**items[0], "item_name": "Morpheus8 RF Microneedling"},
               {**items[1], "item_name": "HydraFacial Deluxe Treatments"}]
    assert offer_candidates([offer], 3405, {22156: items}, [], offer, desired, {}, False) == [offer]


def test_lip_reset_items_keep_their_own_ids():
    # thecuremedspa.com/collections/packages 的 offer 22154，两项都归到 Dermal Filler。
    items = [
        {"offer_item_id": 17631, "item_name": "Filler Dissolving (Up to 2 sessions)", "service_id": None},
        {"offer_item_id": 17632, "item_name": "Lip Filler (1 full syringe)", "service_id": None},
    ]
    for name, expected in [("Lip filler", 17632), ("Filler dissolving", 17631)]:
        _, old = match_existing_item(items, {"item_name": name, "service_id": None}, False, [])
        assert old["offer_item_id"] == expected


def test_icon_insider_added_benefits_do_not_prove_public_eligibility():
    # 监控记录 4358、4362。促销 4012 的两条活跃优惠都减免 50 美元，项目名称不同。
    shared = {"business_id": 4677, "promotion_id": 4012, "membership_plan_id": None,
              "discount_amount": 50, "discount_price": None, "discount_percent": None,
              "regular_price": None, "price_model": "total", "is_package": False, "is_active": True,
              "is_new_customer_required": False, "conditions": []}
    original = "ICON Insider New Member Offer\nBecome an ICON Insider and receive $50 off when you join."
    offers = [
        {**shared, "id": 19340, "is_membership_required": True, "offer_raw_text": "$50 off when you join"},
        {**shared, "id": 19266, "is_membership_required": True, "offer_raw_text": original},
    ]
    item = {"service_id": None, "delivered_units": None, "unit_price": None}
    existing_items = {
        19266: [{**item, "offer_id": 19266, "offer_item_id": 14429, "item_name": "ICON Insider Membership"}],
        19340: [{**item, "offer_id": 19340, "offer_item_id": 14510, "item_name": "ICON Insider New Member Offer"}],
    }
    master = {**shared, "is_membership_required": False, "offer_raw_text": original + (
        " Members also enjoy exclusive savings on treatments, skincare products and aesthetician services.")}
    desired = [{**item, "item_name": "ICON Insider membership"}]
    assert not offer_candidates(offers, 4012, existing_items, [], master, desired, _term_values(master), False)
    assert membership_candidates(offers, 4012, existing_items, master, desired, set()) is None
    member = offers[1]
    candidates = offer_candidates(offers, 4012, existing_items, [], member, desired, _term_values(member), False)
    assert [row["id"] for row in candidates] == [19266]
    assert membership_candidates(offers, 4012, existing_items, master, desired, {19266}) is None
    pairs = match_offer_items(existing_items[candidates[0]["id"]], desired, False, [])
    assert [old["offer_item_id"] for _, old in pairs] == [14429]
