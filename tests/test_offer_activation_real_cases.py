import pytest

from utils.offer_stage_sql import _activatable
from utils.offer_price_normalize import discount_only_price_model


# 来自生产快照中的 8270、12082，以及 Robinson 被拒计划中的护肤品优惠。
@pytest.mark.parametrize(("master", "items", "expected"), [
    ({"id": 8270, "price_model": "per_unit", "discount_price": 12},
     [{"item_name": "Botox", "service_id": 2257, "unit_price": 12}], True),
    ({"id": 12082, "price_model": "per_unit", "discount_price": 11},
     [{"item_name": "Botox", "service_id": None, "unit_price": 11}], False),
    ({"offer_raw_text": "PRODUCT OF THE MONTH: 15% OFF ALL HYDRATING SKINCARE",
      "price_model": "per_unit", "discount_price": None, "discount_percent": 15},
     [{"item_name": "HYDRATING SKINCARE", "service_id": None, "unit_price": None}], False),
])
def test_real_unit_offers_follow_publication_requirements(master, items, expected):
    assert _activatable({"master": master, "items": items}) is expected


@pytest.mark.parametrize("master", [
    {"offer_raw_text": "$100 Off Filler Book your filler qualifying appointment this month & get $100 Off!",
     "is_package": False, "price_model": "per_unit", "discount_price": None, "discount_amount": 100},
    {"offer_raw_text": "PRODUCT OF THE MONTH: 15% OFF ALL HYDRATING SKINCARE",
     "is_package": False, "price_model": "per_unit", "discount_price": None, "discount_percent": 15},
])
def test_real_discount_only_offers_keep_the_existing_total_price_representation(master):
    assert discount_only_price_model(master) == "total"
