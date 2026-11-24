import pytest

from utils.offer_stage_sql import _activatable
from utils.offer_price_normalize import discount_only_price_model
from utils.offer_stage_reconcile import reconcile_items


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


def test_all_deleted_real_items_do_not_allow_unit_offer_activation():
    item = {"offer_item_id": 1821, "item_name": "Botox", "service_id": 2257,
            "delivered_units": None, "unit_price": 12}
    actions = reconcile_items([item], [], blanket=False, valid_service_ids={2257})
    assert len(actions) == 1 and actions[0]["action"] == "delete"
    assert not _activatable({"master": {"id": 8270, "price_model": "per_unit", "discount_price": 12},
                            "items": actions})


@pytest.mark.parametrize("master", [
    {"offer_raw_text": "$100 Off Filler Book your filler qualifying appointment this month & get $100 Off!",
     "is_package": False, "price_model": "per_unit", "discount_price": None, "discount_amount": 100},
    {"offer_raw_text": "PRODUCT OF THE MONTH: 15% OFF ALL HYDRATING SKINCARE",
     "is_package": False, "price_model": "per_unit", "discount_price": None, "discount_percent": 15},
])
def test_real_discount_only_offers_keep_the_existing_total_price_representation(master):
    assert discount_only_price_model(master) == "total"


# 来自 skinstudiookc 促销 3502 的 offer 18773：套餐被标成单价，数据库激活守卫会把它停用
def test_unit_priced_package_is_rejected_before_write():
    from utils.offer_stage_extract import _finalize
    master = {"offer_raw_text": "January Specials PRX-C Radiance & Melasma Treatment PKG X4 $999",
              "price_model": "per_unit", "discount_price": 999.0, "discount_amount": None, "discount_percent": None}
    items = [{"item_name": "PRX-C Radiance & Melasma Treatment", "quantity": 4, "unit_price": None}]
    assert _finalize({"is_package": True}, master, items) == "per_unit_package"
