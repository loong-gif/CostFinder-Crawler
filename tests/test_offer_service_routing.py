"""Route list-price offers to clinic_services; promos need any discount field."""
from utils.clinic_service_extraction import (
    is_promo_offer,
    offer_to_clinic_service_item,
)


def test_list_price_offer_not_promo():
    offer = {
        "regular_price": 13,
        "discount_price": None,
        "discount_percent": None,
        "discount_amount": None,
        "offer_raw_text": "0-49 units $13 per unit",
        "items": [{"service_name": "Dysport", "unit_type": "unit"}],
    }
    assert not is_promo_offer(offer)
    item = offer_to_clinic_service_item(offer)
    assert item is not None
    assert item["service_name"] == "Dysport"
    assert item["regular_price"] == 13


def test_promo_offer_with_discount_price():
    offer = {
        "regular_price": 13,
        "discount_price": 11,
        "discount_percent": None,
        "discount_amount": None,
        "conditions": [],
        "offer_raw_text": "First-time new patient special $11 per unit",
        "items": [{"service_name": "Jeuveau", "unit_type": "unit"}],
    }
    assert is_promo_offer(offer)


def test_promo_offer_with_discount_percent_only():
    offer = {
        "regular_price": 5000,
        "discount_price": None,
        "discount_percent": 20,
        "discount_amount": None,
        "conditions": [],
        "offer_raw_text": "Custom Full Facial Balancing 20% off $5,000+",
        "items": [{"service_name": "Others"}],
    }
    assert is_promo_offer(offer)
