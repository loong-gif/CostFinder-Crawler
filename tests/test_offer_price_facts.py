from __future__ import annotations

from utils.extraction_persist_pricing import build_master_from_offer
from utils.offer_evidence_validator import validate_offer_evidence
from utils.offer_purchase_semantics import normalize_purchase_offers


def _offer(raw, *, price_model, regular=None, discount=None, percent=None, items):
    return {"purchase_type": "single", "is_package": False, "price_model": price_model, "regular_price": regular,
            "discount_price": discount, "discount_percent": percent, "discount_amount": None, "min_quantity": None,
            "is_membership_required": False, "is_new_customer_required": False, "conditions": [],
            "offer_raw_text": raw, "items": items}


def _stored(offer):
    """与 Offer 阶段相同的顺序：拆分、按原文核对、生成 master 与 item。"""
    raw = offer["offer_raw_text"]
    (normalized,), reviews = normalize_purchase_offers([offer], raw)
    assert reviews == []
    decision = validate_offer_evidence(normalized, raw, member_context=False, scope_text=raw, section_text=raw)
    assert decision.accepted, decision.reason
    master, items = build_master_from_offer(decision.offer, business_id=1, promotion_id=1,
                                            source_url="https://clinic.test/specials")
    fields = ("price_model", "regular_price", "discount_price", "discount_percent")
    return {key: master.get(key) for key in fields}, items


def test_a_normally_price_stays_the_regular_price():
    raw = ("EzGel Natural Filler 20% OFF second session (Recommend 2 sessions) normally $1200/session, "
           "Creates 8 Syringes for full face filler enhancement")
    master, _ = _stored(_offer(raw, price_model="per_unit", regular=1200, percent=20, items=[
        {"item_name": "EzGel Natural Filler", "service_name": "Dermal Filler", "quantity": None, "unit_price": 1200,
         "unit_type": "session", "service_area": "full face"}]))
    assert master == {"price_model": "per_unit", "regular_price": 1200.0, "discount_price": None,
                      "discount_percent": 20.0}


def test_a_list_of_unit_choices_is_not_a_delivered_quantity():
    raw = "Botox Buy More, Save More – 20, 40 or 60 Units | Black Friday Sale price from $230.00 Regular price $240.00"
    master, items = _stored(_offer(raw, price_model="from", regular=240, discount=230, items=[
        {"item_name": "Botox", "service_name": "Botox", "quantity": None, "unit_price": None, "unit_type": "unit",
         "service_area": None}]))
    assert master == {"price_model": "from", "regular_price": 240.0, "discount_price": 230.0, "discount_percent": None}
    assert "quantity" not in items[0] and "unit_price" not in items[0]


def test_ordinary_cards_keep_their_prices_and_quantities():
    master, _ = _stored(_offer("HydraFacial Special: $189 (Reg. $250)", price_model="total", regular=250, discount=189,
                               items=[{"item_name": "HydraFacial", "service_name": "HydraFacial", "quantity": None,
                                       "unit_price": None, "unit_type": None, "service_area": None}]))
    assert master == {"price_model": "total", "regular_price": 250.0, "discount_price": 189.0, "discount_percent": None}
    master, _ = _stored(_offer("TOX: regular $15/unit, new client special $12/unit", price_model="per_unit", regular=15,
                               discount=12, items=[{"item_name": "TOX", "service_name": "TOX", "quantity": None, "unit_price": 12,
                                       "unit_type": "unit", "service_area": None}]))
    assert master == {"price_model": "per_unit", "regular_price": 15.0, "discount_price": 12.0, "discount_percent": None}
    _, items = _stored(_offer("Botox Special (100 units $995)", price_model="total", discount=995, items=[
        {"item_name": "Botox", "service_name": "Botox", "quantity": None, "unit_price": None, "unit_type": "unit",
         "service_area": None}]))
    assert items[0]["quantity"] == 100 and items[0]["unit_price"] == 9.95
