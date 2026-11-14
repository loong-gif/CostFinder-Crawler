"""Tests for unified extraction quality audit."""
from __future__ import annotations

from utils.extraction_quality_audit import run_full_audit
from utils.extraction_repair import plan_membership_commitment_repairs


def test_commitment_months_backfill_from_benefits() -> None:
    actions = plan_membership_commitment_repairs([
        {"plan_id": 1, "benefits": ["Members agree to a one-year commitment"], "minimum_commitment_months": None},
        {"plan_id": 2, "benefits": "Cancel anytime. No contracts.", "minimum_commitment_months": None},
        {"plan_id": 3, "benefits": ["6-month minimum"], "minimum_commitment_months": 6},
    ])
    assert [(action["id"], action["fields"]) for action in actions] == [(1, {"minimum_commitment_months": 12})]


def _live_offer(offer_id: int, raw: str) -> dict:
    return {"id": offer_id, "business_id": 10, "promotion_id": 1, "regular_price": None, "discount_price": 99,
            "discount_percent": None, "discount_amount": None, "is_active": True, "offer_fingerprint": "",
            "offer_raw_text": raw, "promo_offer_items": [{"service_name": "Botox"}]}


def test_run_full_audit_flags_membership_fee_in_promo() -> None:
    report = run_full_audit(
        services=[], memberships=[], promotions=[], offer_items=[],
        offers=[_live_offer(1, "Glow Club membership: $99 per month"),
                _live_offer(2, "Botox special: 20 units for $99 this month")],
        businesses=[{"business_id": 10, "name": "Example Spa"}], scrape_urls=[], search_urls=[],
    )
    flagged = {issue.row_id for issue in report.issues if issue.issue_type == "membership_fee_in_promo"}
    assert flagged == {1}


def test_run_full_audit_flags_membership_commitment_gap() -> None:
    report = run_full_audit(
        services=[],
        memberships=[
            {
                "plan_id": 1,
                "business_id": 10,
                "membership_name": "The Basics",
                "membership_price": 60,
                "minimum_commitment_months": None,
                "benefits": ["**6-month minimum for The Basics.**"],
                "source_url": "https://example.com/membership",
            }
        ],
        promotions=[],
        offers=[],
        offer_items=[],
        businesses=[{"business_id": 10, "name": "Example Spa"}],
        scrape_urls=[],
        search_urls=[],
    )
    types = {issue.issue_type for issue in report.issues}
    assert "missing_commitment_months" in types


def test_run_full_audit_flags_non_promo_in_master() -> None:
    report = run_full_audit(
        services=[],
        memberships=[],
        promotions=[
            {
                "promotion_id": 1,
                "business_id": 10,
                "promotion_title": "Specials",
                "source_url": "https://example.com/specials",
                "promotion_content": ["Botox $10/unit"],
                "is_active": True,
            }
        ],
        offers=[
            {
                "id": 99,
                "business_id": 10,
                "promotion_id": 1,
                "regular_price": 13,
                "discount_price": None,
                "discount_percent": None,
                "discount_amount": None,
                "is_active": True,
                "offer_fingerprint": "abc",
                "offer_raw_text": "Botox $13/unit",
                "clinic_promotions": {
                    "source_url": "https://example.com/specials",
                    "promotion_title": "Specials",
                },
                "promo_offer_items": [{"service_name": "Botox"}],
            }
        ],
        offer_items=[],
        businesses=[{"business_id": 10, "name": "Example Spa"}],
        scrape_urls=["https://example.com/specials"],
        search_urls=[],
    )
    assert any(issue.issue_type == "non_promo_in_master" for issue in report.issues)
