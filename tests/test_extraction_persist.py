"""Tests for centralized extraction persistence routing."""
from utils.extraction_persist_pricing import build_master_from_offer, route_offer


def test_route_offer_list_price_to_service() -> None:
    offer = {
        "regular_price": 13,
        "discount_price": None,
        "discount_percent": None,
        "discount_amount": None,
        "conditions": [],
        "offer_raw_text": "Dysport $13/unit",
        "items": [{"service_name": "Dysport", "unit_type": "unit"}],
    }
    assert route_offer(offer) == "service"


def test_build_master_from_offer_sets_price_model() -> None:
    offer = {
        "regular_price": 13,
        "discount_price": 11,
        "conditions": [],
        "offer_raw_text": "First-time new patient special $11 per unit",
        "items": [{"service_name": "Jeuveau", "unit_type": "unit"}],
    }
    master, items = build_master_from_offer(
        offer,
        business_id=1,
        promotion_id=2,
        source_url="https://example.com/services",
    )
    assert master["discount_price"] == 11
    assert master["conditions"] == []
    assert master["price_model"] == "per_unit"
    assert items[0]["service_name"]


def test_bundle_total_with_its_derived_unit_price_stays_total() -> None:
    # slatemedspa.com/botox-special：成交价 $150 是 20 units 的总价，括号里的 $7.50/Unit 是换算单价
    master, _ = build_master_from_offer(
        {
            "discount_price": 150,
            "conditions": [],
            "offer_raw_text": "Limited number of 20 unit vouchers for only $150 ($7.50/Unit)",
            "items": [{"service_name": "Neurotoxin", "quantity": 20, "unit_price": 7.5, "unit_type": "unit"}],
        },
        business_id=1,
        promotion_id=2,
        source_url="https://example.com/botox-special",
    )
    assert master["price_model"] == "total"


def test_regular_per_unit_price_is_not_bundle_total_evidence() -> None:
    # 只有原价带 /unit：成交价 $10 仍是单价，不能被当成 40 units 的总价
    master, _ = build_master_from_offer(
        {
            "discount_price": 10,
            "regular_price": 14,
            "conditions": [],
            "offer_raw_text": "Botox per unit: special $10 (regular $14/unit) for 40 units",
            "items": [{"service_name": "Botox", "quantity": 40, "unit_type": "unit"}],
        },
        business_id=1,
        promotion_id=2,
        source_url="https://example.com/specials",
    )
    assert master["price_model"] == "per_unit"


def test_build_master_from_offer_preserves_source_item_name() -> None:
    _master, items = build_master_from_offer(
        {
            "discount_price": 120,
            "conditions": [],
            "offer_raw_text": "Glow Renewal $120",
            "items": [{"service_name": "Glow Renewal", "unit_type": "session"}],
        },
        business_id=1,
        promotion_id=2,
        source_url="https://example.com/services",
    )

    assert items[0]["item_name"] == "Glow Renewal"
    assert items[0]["service_name"] == "Others"


def test_build_master_from_offer_persists_only_requirement_strings() -> None:
    master, _ = build_master_from_offer(
        {
            "discount_price": 11,
            "conditions": ["Minimum 40 units required"],
            "offer_raw_text": "Botox $11 per unit, minimum 40 units",
            "items": [{"service_name": "Botox", "unit_type": "unit"}],
        },
        business_id=1,
        promotion_id=2,
        source_url="https://example.com/services",
    )

    assert master["conditions"] == ["Minimum 40 units required"]


def test_build_master_from_offer_strips_condition_evidence_before_storage() -> None:
    master, _ = build_master_from_offer(
        {
            "discount_price": 11,
            "conditions": [{"requirement": "Minimum 40 units required", "evidence": "40 units minimum"}],
            "offer_raw_text": "Botox $11 per unit, minimum 40 units",
            "items": [{"service_name": "Botox", "unit_type": "unit"}],
        },
        business_id=1,
        promotion_id=2,
        source_url="https://example.com/services",
    )

    assert master["conditions"] == ["Minimum 40 units required"]


def test_build_master_from_offer_recognizes_unit_variants_and_starting_price() -> None:
    per_syringe, _ = build_master_from_offer(
        {
            "regular_price": 800,
            "discount_price": 650,
            "conditions": [],
            "offer_raw_text": "$650 per syringe (regularly $800)",
            "items": [{"service_name": "Filler"}],
        },
        business_id=1,
        promotion_id=2,
        source_url="https://example.com/services",
    )
    starting, _ = build_master_from_offer(
        {
            "discount_price": 450,
            "conditions": [],
            "offer_raw_text": "Starting at $450",
            "items": [{"service_name": "Laser"}],
        },
        business_id=1,
        promotion_id=2,
        source_url="https://example.com/services",
    )
    package, _ = build_master_from_offer(
        {
            "discount_price": 900,
            "conditions": [],
            "offer_raw_text": "2 syringes for $900",
            "items": [{"service_name": "Filler", "quantity": 2}],
        },
        business_id=1,
        promotion_id=2,
        source_url="https://example.com/services",
    )
    assert per_syringe["price_model"] == "per_unit"
    assert starting["price_model"] == "from"
    assert package["price_model"] == "total"
