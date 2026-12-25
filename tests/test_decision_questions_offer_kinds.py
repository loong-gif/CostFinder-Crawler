import pytest

from utils.decision_questions import PROMOTION, offer_kind, offer_kind_question, requires_new_customer


@pytest.mark.parametrize("text, shown", [
    ("15% off | additional aesthetic services | .", "15% off | additional aesthetic services"),
    ("20 | % | off Botox | . | !", "20 | % | off Botox"),
    ("Save | $ | 50", "Save | $ | 50"),
    ("Botox $14 | . | 99", "Botox $14 | . | 99"),
    ("Botox | 20 | %", "Botox | 20 | %"),
])
def test_only_trailing_sentence_punctuation_is_left_out_of_the_question(text, shown):
    assert offer_kind_question(text) == {**offer_kind_question(""), "instructions":
                                         f'What kind of offer is this?\nOffer text: "{shown}"'}


def test_new_service_patients_is_new_customer_restriction():
    assert requires_new_customer("$100 OFF for new injectable patients.") is True


def test_gift_card_bonus_is_gift_card_kind():
    assert offer_kind("National BOTOX® Cosmetic Day 2026 BOGO $50 Gift Card") == "gift_card_offer"


def test_loyalty_points_are_not_promotions():
    assert offer_kind("Earn 2x Allē points on every treatment this month") == "gift_card_offer"


def test_new_patient_unit_price_stays_promotion():
    assert offer_kind("Botox $10/unit for new patients") == PROMOTION
