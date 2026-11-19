from utils.decision_questions import PROMOTION, offer_kind, requires_new_customer


def test_new_service_patients_is_new_customer_restriction():
    assert requires_new_customer("$100 OFF for new injectable patients.") is True


def test_gift_card_bonus_is_gift_card_kind():
    assert offer_kind("National BOTOX® Cosmetic Day 2026 BOGO $50 Gift Card") == "gift_card_offer"


def test_loyalty_points_are_not_promotions():
    assert offer_kind("Earn 2x Allē points on every treatment this month") == "gift_card_offer"


def test_new_patient_unit_price_stays_promotion():
    assert offer_kind("Botox $10/unit for new patients") == PROMOTION
