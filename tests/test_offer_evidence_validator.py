"""Tests for the evidence gate used before promo offers are persisted."""
from __future__ import annotations

from utils.extraction_persist import route_and_persist_extraction
from utils.extraction_persist_offer import persist_promo_offer
from utils.offer_evidence_validator import validate_offer_evidence


def _offer(**overrides):
    offer = {
        "regular_price": None,
        "discount_price": 350,
        "discount_percent": None,
        "discount_amount": None,
        "conditions": [],
        "min_quantity": None,
        "is_membership_required": False,
        "is_new_customer_required": False,
        "offer_raw_text": "Xeomin 50 units Regular $450 Special $350",
        "items": [
            {
                "service_name": "Xeomin",
                "quantity": 50,
                "unit_price": 7,
                "unit_type": "unit",
                "service_area": None,
            }
        ],
    }
    return {**offer, **overrides}


def test_rejects_offer_when_raw_text_is_not_in_page_evidence() -> None:
    decision = validate_offer_evidence(
        _offer(),
        "This page only advertises a complimentary consultation.",
    )

    assert decision.accepted is False
    assert decision.reason == "offer_raw_text_not_supported"


def test_rejects_offer_when_page_evidence_is_blank() -> None:
    decision = validate_offer_evidence(_offer(), "")

    assert decision.accepted is False
    assert decision.reason == "missing_source_evidence"


def test_strikethrough_price_is_the_regular_price_and_the_other_is_the_sale_price() -> None:
    raw = "Forehead TOX\n$69.00\n-48%\n~~$135.00~~"
    decision = validate_offer_evidence(
        _offer(regular_price=135, discount_price=69, discount_percent=48, offer_raw_text=raw,
               items=[{"service_name": "Neurotoxin"}]),
        f"Special Offers\n{raw}",
    )

    assert decision.accepted is True
    assert decision.offer["regular_price"] == 135
    assert decision.offer["discount_price"] == 69
    # 单个波浪号的删除线（~$150~）同样是原价
    single = "A E Skin Signature Facial: $95\nOriginal price: ~$150~"
    decision = validate_offer_evidence(
        _offer(regular_price=150, discount_price=95, offer_raw_text=single, items=[{"service_name": "Facial"}]),
        f"Holiday Specials\n{single}\nSave $55",
    )
    assert decision.accepted is True
    assert (decision.offer["regular_price"], decision.offer["discount_price"]) == (150, 95)


def test_clears_discount_price_when_text_only_supports_discount_amount() -> None:
    raw = "Get $75 off your first JUVÉDERM treatment"
    decision = validate_offer_evidence(
        _offer(
            discount_price=75,
            discount_amount=75,
            offer_raw_text=raw,
            items=[{"service_name": "Juvéderm"}],
        ),
        f"September specials\n{raw}",
    )

    assert decision.accepted is True
    assert decision.offer["discount_price"] is None
    assert decision.offer["discount_amount"] == 75
    assert any(issue.field == "discount_price" for issue in decision.issues)


def test_price_labels_cannot_support_the_other_price_in_the_same_sentence() -> None:
    raw = "Package value $2,466, your price $1,799."
    valid = validate_offer_evidence(
        _offer(
            regular_price=2466,
            discount_price=1799,
            offer_raw_text=raw,
            items=[{"service_name": "Juvéderm"}],
        ),
        raw,
    )
    swapped = validate_offer_evidence(
        _offer(
            regular_price=1799,
            discount_price=2466,
            offer_raw_text=raw,
            items=[{"service_name": "Juvéderm"}],
        ),
        raw,
    )

    assert valid.accepted is True
    assert valid.offer["regular_price"] == 2466
    assert valid.offer["discount_price"] == 1799
    assert swapped.accepted is False
    assert swapped.reason == "no_supported_promo_fact"


def test_clears_conditions_not_stated_in_offer_evidence() -> None:
    raw = "Summer special: Botox $11 per unit"
    decision = validate_offer_evidence(
        _offer(
            discount_price=11,
            offer_raw_text=raw,
            is_membership_required=True,
            is_new_customer_required=True,
            items=[{"service_name": "Botox", "unit_type": "unit"}],
        ),
        raw,
    )

    assert decision.accepted is True
    assert decision.offer["is_membership_required"] is False
    assert decision.offer["is_new_customer_required"] is False


def test_plural_members_preserves_explicit_membership_requirement() -> None:
    raw = "Members receive 10% off all services"
    decision = validate_offer_evidence(
        _offer(discount_price=None, discount_percent=10, is_membership_required=True,
               offer_raw_text=raw, items=[{"service_name": "All services"}]),
        raw,
    )
    assert decision.accepted
    assert decision.offer["is_membership_required"] is True


def test_preserves_explicit_package_quantity_and_exact_derived_unit_price() -> None:
    raw = "Xeomin 50 units Regular $450 Special $350"
    decision = validate_offer_evidence(_offer(regular_price=450), raw)

    assert decision.accepted is True
    assert decision.offer["regular_price"] == 450
    assert decision.offer["discount_price"] == 350
    assert decision.offer["items"][0]["quantity"] == 50
    assert decision.offer["items"][0]["unit_price"] == 7


def test_quantity_conditions_are_not_delivered_quantity() -> None:
    for wording in ("minimum 40 units", "up to 40 units", "40 units or more"):
        raw = f"Summer special: Botox $11 per unit, {wording}"
        decision = validate_offer_evidence(
            _offer(discount_price=11, offer_raw_text=raw,
                   items=[{"service_name": "Botox", "quantity": 40, "unit_price": 11}]),
            raw,
        )
        assert decision.accepted
        assert decision.offer["items"][0]["quantity"] is None


def test_percent_only_offer_cannot_borrow_catalogue_regular_price() -> None:
    raw = "20% off Botox"
    decision = validate_offer_evidence(
        _offer(regular_price=13, discount_price=10.4, discount_percent=20,
               offer_raw_text=raw, items=[{"service_name": "Botox", "quantity": 1}]),
        raw,
    )
    assert decision.accepted
    assert decision.offer["regular_price"] is None
    assert decision.offer["discount_price"] is None
    assert decision.offer["items"][0]["quantity"] is None


def test_false_conditions_do_not_require_positive_evidence() -> None:
    raw = "Summer special: Botox $11 per unit"
    decision = validate_offer_evidence(
        _offer(
            discount_price=11,
            offer_raw_text=raw,
            items=[{"service_name": "Botox", "unit_type": "unit"}],
        ),
        raw,
    )

    condition_fields = {"is_membership_required", "is_new_customer_required"}
    assert not any(issue.field in condition_fields for issue in decision.issues)


def test_accepts_conditions_with_source_evidence_and_deduplicates_requirements() -> None:
    raw = "Summer special: Botox $11 per unit. Treat 40 units or more."
    decision = validate_offer_evidence(
        _offer(
            discount_price=11,
            offer_raw_text=raw,
            items=[{"service_name": "Botox", "unit_type": "unit"}],
            conditions=[
                {"requirement": "Treat at least 40 units", "evidence": "Treat 40 units or more"},
                {"requirement": "Treat at least 40 units", "evidence": "40 units or more"},
            ],
        ),
        raw,
    )

    assert decision.accepted is True
    assert decision.offer["conditions"] == ["Treat at least 40 units"]


def test_rejects_conditions_without_source_evidence() -> None:
    decision = validate_offer_evidence(
        _offer(
            conditions=[
                {"requirement": "Treat at least 40 units", "evidence": "minimum 40 units"}
            ]
        ),
        "Xeomin 50 units Regular $450 Special $350",
    )

    assert decision.accepted is False
    assert decision.reason == "invalid_conditions_evidence"
    assert any(issue.field == "conditions[0].evidence" for issue in decision.issues)


def test_rejects_conditions_that_duplicate_boolean_fields() -> None:
    raw = "Member special: Xeomin 50 units Regular $450 Special $350"
    decision = validate_offer_evidence(
        _offer(
            is_membership_required=True,
            offer_raw_text=raw,
            conditions=[
                {"requirement": "Membership required", "evidence": "Member special"}
            ],
        ),
        raw,
    )

    assert decision.accepted is False
    assert decision.reason == "invalid_conditions_evidence"
    assert any(issue.reason == "duplicates_boolean_field" for issue in decision.issues)


def test_rejects_condition_objects_with_extra_fields() -> None:
    raw = "Summer special: Botox $11 per unit"
    decision = validate_offer_evidence(
        _offer(
            offer_raw_text=raw,
            conditions=[{"requirement": "Use within 30 days", "evidence": raw, "source": "page"}],
        ),
        raw,
    )

    assert decision.accepted is False
    assert any(issue.reason == "unexpected_fields" for issue in decision.issues)


def test_rejects_non_string_condition_values() -> None:
    raw = "Summer special: Botox $11 per unit"
    decision = validate_offer_evidence(
        _offer(
            offer_raw_text=raw,
            conditions=[{"requirement": 30, "evidence": raw}],
        ),
        raw,
    )

    assert decision.accepted is False
    assert any(issue.reason == "must_be_string" for issue in decision.issues)


def test_clears_item_values_without_evidence() -> None:
    raw = "Member special: Dysport $4 per unit"
    decision = validate_offer_evidence(
        _offer(
            discount_price=4,
            is_membership_required=True,
            offer_raw_text=raw,
            items=[
                {
                    "service_name": "Dysport",
                    "quantity": 100,
                    "unit_price": 4,
                    "unit_type": "unit",
                    "service_area": "forehead",
                }
            ],
        ),
        raw,
    )

    assert decision.accepted is True
    assert decision.offer["items"][0]["quantity"] is None
    assert decision.offer["items"][0]["unit_price"] == 4
    assert decision.offer["items"][0]["service_area"] is None


def test_persistence_quarantines_before_any_database_access() -> None:
    class NoDatabaseAccess:
        def __getattr__(self, name):
            raise AssertionError(f"database method must not run: {name}")

    result = persist_promo_offer(
        NoDatabaseAccess(),
        business_id=1,
        promotion_id=2,
        source_url="https://example.com/specials",
        offer=_offer(),
        evidence="Unrelated page content",
    )

    assert result["accepted"] is False
    assert result["reason"] == "offer_raw_text_not_supported"
    assert result["action"] == "quarantined"


def test_persistence_quarantines_unmapped_service_items() -> None:
    class FakeClient:
        def fetch_rows(self, table, select, **kwargs):
            if table == "clinic_promotions":
                return [{"promotion_id": 2, "business_id": 1, "campaign_end_date": None}]
            if table == "clinic_services":
                return []
            raise AssertionError(f"unexpected database read: {table}")

    result = persist_promo_offer(
        FakeClient(),
        business_id=1,
        promotion_id=2,
        source_url="https://example.com/specials",
        offer=_offer(
            offer_raw_text="Botox 10% off",
            discount_percent=10,
            items=[{"service_name": "Botox"}],
        ),
        evidence="Botox 10% off",
    )

    assert result["accepted"] is False
    assert result["reason"] == "unmapped_service_item"
    assert result["action"] == "quarantined"


def test_route_stats_count_evidence_rejections_as_quarantined() -> None:
    class NoDatabaseAccess:
        def __getattr__(self, name):
            raise AssertionError(f"database method must not run: {name}")

    stats = route_and_persist_extraction(
        NoDatabaseAccess(),
        business_id=1,
        promotion_id=2,
        source_url="https://example.com/specials",
        offers=[_offer()],
        evidence="Unrelated page content",
    )

    assert stats["quarantined"] == 1
    assert stats["skipped"] == 0
    assert stats["promo_writes"][0]["reason"] == "offer_raw_text_not_supported"
    assert "quarantine" not in stats


from utils.offer_conditions import _normalize_text
from utils.offer_evidence_validator import (
    _discount_amount_supported,
    _discount_price_supported,
    _regular_price_supported,
    stated_paid_and_delivered,
)


def test_discount_amount_accepts_savings_saving_and_rebate_wording():
    assert _discount_amount_supported(350, "$1050 – cost of 100 units (1 bottle) of Botox. Savings of $350.")
    assert _discount_amount_supported(725, "The Package is only $950, which is a savings of $725:")
    assert _discount_amount_supported(100, "Hydrafacial treatment for just $168, a $100 saving.")
    assert _discount_amount_supported(50, "thrilled to offer a $50 rebate on Botox treatments")


def test_bare_amount_is_not_price_evidence():
    for text in ("$100", "Botox $100"):
        assert not _regular_price_supported(100, text)
        assert not _discount_amount_supported(100, text)
    assert not _discount_price_supported(150, "Save $150")


def test_regular_price_accepts_regular_price_of_and_valued_at():
    assert _regular_price_supported(2400, "only $1,920 which is 20% off our regular price of $2,400.")
    assert _regular_price_supported(2900, "Package includes products and treatments valued at $2,900 for just $2,150.")


def test_regular_price_accepts_value_followed_by_current_price():
    assert _regular_price_supported(4200, "$4,200 Value $2,700 SAVE $1,500!")
    assert _regular_price_supported(179, "Celluma Facial $179 Value - Yours for ONLY $99!")


def test_regular_price_accepts_struck_price_with_unit():
    assert _regular_price_supported(12, "$7.99/unit ~$12/unit~ Xeomin")


def test_discount_price_ignores_amount_after_save():
    assert _discount_price_supported(2700, "$4,200 Value $2,700 SAVE $1,500!")
    assert _discount_price_supported(1125, "$1,125 ~$1275~\nSave $150")


def test_discount_price_counts_repeated_regular_price_once():
    assert _discount_price_supported(65, "$65 ~$135~ Custom Facial + Dermaplane, normally $135")


def test_paid_and_delivered_accepts_your_ordinal_free():
    assert stated_paid_and_delivered("Buy two sessions, get your 3rd free!") == (2, 3)


def test_normalize_text_ignores_markdown_emphasis_dash_spacing_and_trademarks():
    page = "_Cannot be combined with other offers or discounts. Additional exclusions may apply__._"
    assert _normalize_text("Additional exclusions may apply.") in _normalize_text(page)
    assert _normalize_text("new injection clients-receive toxins") == _normalize_text("new injection clients- receive toxins")
    assert _normalize_text("SKINVIVE™ and receive") == _normalize_text("SKINVIVE and receive")
