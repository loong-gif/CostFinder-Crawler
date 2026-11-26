from __future__ import annotations

from datetime import date

import pglast
import pytest

from utils.qa_dashboard_data import (attach_issues, facet_values, filter_offers, offer_detail_query,
                                     offer_list_query, parse_timestamp, qa_status)

OFFER_STAMP = "2026-11-20T18:04:11.52841+00:00"
ITEM_STAMP = "2026-11-20T18:04:11.528412+00:00"


def _item(offer_item_id, category="Injectables", updated_at=ITEM_STAMP):
    return {"offer_item_id": offer_item_id, "item_name": "Botox", "service_id": 71, "service_name": "Botox",
            "service_category": category, "delivered_units": 20.0, "unit_price": 12.0, "updated_at": updated_at}


def _offer(offer_id, **changes):
    offer = {"id": offer_id, "business_id": 415, "business_name": "Glow Med Spa", "city": "San Diego",
             "promotion_id": 900, "promotion_title": "Specials | Glow Med Spa", "membership_plan_id": None,
             "membership_name": None, "source_url": "https://glowmedspa.com/specials",
             "offer_raw_text": "20 units of Botox for $240", "regular_price": 280.0, "discount_price": 240.0,
             "discount_percent": 14.29, "discount_amount": 40.0, "price_model": "total", "is_active": True,
             "is_membership_required": False, "is_new_customer_required": False, "conditions": None,
             "created_at": "2026-11-01T09:00:00+00:00", "updated_at": OFFER_STAMP,
             "items": [_item(offer_id * 10)], "review": None, "qa_status": "unreviewed", "issues": []}
    return {**offer, **changes}


def _reviewed(status, offer_stamp=OFFER_STAMP, items=((10, ITEM_STAMP),)):
    snapshot = {"offer": {"id": 1, "updated_at": offer_stamp},
                "items": [{"offer_item_id": item_id, "updated_at": stamp} for item_id, stamp in items],
                "operator": "qa", "reviewed_at": "2026-11-21T08:00:00+00:00"}
    return _offer(1, review={"status": status, "resolution_note": None, "resolved_at": None,
                             "updated_at": "2026-11-21T08:00:00+00:00", "snapshot": snapshot})


def test_offer_without_review_is_unreviewed():
    assert qa_status(_offer(1)) == "unreviewed"


@pytest.mark.parametrize("status, expected", [("retained", "passed"), ("pending", "problem")])
def test_current_review_maps_its_status(status, expected):
    assert qa_status(_reviewed(status)) == expected


def test_dashboard_deactivation_is_current_until_the_offer_changes_again():
    # 停用与结论记录同一事务：offer 与 item 的 updated_at 不晚于记录时间即为已停用
    recorded = "2026-11-21T08:00:00+00:00"
    deactivated = _reviewed("inactive")
    deactivated = {**deactivated, "is_active": False, "updated_at": recorded,
                   "review": {**deactivated["review"], "resolved_at": recorded}}
    assert qa_status(deactivated) == "deactivated"
    assert qa_status({**deactivated, "is_active": True}) == "stale"
    assert qa_status({**deactivated, "updated_at": "2026-11-22T08:00:00+00:00"}) == "stale"
    changed_item = [{**deactivated["items"][0], "updated_at": "2026-11-22T08:00:00+00:00"}]
    assert qa_status({**deactivated, "items": changed_item}) == "stale"


def test_the_same_instant_written_in_another_zone_is_current():
    reviewed = _reviewed("retained", offer_stamp="2026-11-20T10:04:11.528410-08:00",
                         items=((10, "2026-11-20T18:04:11.528412Z"),))
    assert qa_status(reviewed) == "passed"


@pytest.mark.parametrize("changes", [
    {"offer_stamp": "2026-11-19T00:00:00+00:00"},
    {"items": ((10, "2026-11-19T00:00:00+00:00"),)},
    {"items": ((10, ITEM_STAMP), (11, ITEM_STAMP))},
    {"items": ()},
    {"items": ((11, ITEM_STAMP),)},
])
def test_review_of_an_older_version_is_stale(changes):
    assert qa_status(_reviewed("retained", **changes)) == "stale"


def test_a_timestamp_without_timezone_is_rejected():
    with pytest.raises(ValueError, match="timestamp_without_timezone"):
        parse_timestamp("2026-11-20T18:04:11")


def _catalogue():
    return [
        _offer(1, qa_status="passed", updated_at="2026-11-25T00:00:00+00:00"),
        _offer(2, qa_status="unreviewed", updated_at="2026-11-10T00:00:00+00:00",
               business_id=77, business_name="Coastal Aesthetics", city="Irvine", price_model="per_unit",
               items=[_item(20, "Laser"), _item(21, None)]),
        _offer(3, qa_status="stale", updated_at="2026-11-18T00:00:00+00:00", city=None, price_model=None, items=[],
               issues=[{"rule": "missing_items", "table": "promo_offer_master", "id": 3,
                        "reason": "active offer has no components", "status": "recheck"}]),
        _offer(4, qa_status="problem", updated_at="2026-11-26T00:00:00+00:00"),
        _offer(5, qa_status="unreviewed", updated_at="2026-11-18T00:00:00+00:00"),
    ]


def _ids(offers):
    return [offer["id"] for offer in offers]


def test_offers_needing_review_come_first_then_newest_then_highest_id():
    assert _ids(filter_offers(_catalogue())) == [5, 3, 2, 4, 1]


@pytest.mark.parametrize("filters, expected", [
    ({"business": "coastal"}, [2]),
    ({"business": "77"}, [2]),
    ({"business": "7"}, []),
    ({"city": "Irvine"}, [2]),
    ({"category": "Laser"}, [2]),
    ({"category": "Injectables"}, [5, 4, 1]),
    ({"price_model": "per_unit"}, [2]),
    ({"qa_status": "problem"}, [4]),
    ({"has_issue": True}, [3]),
    ({"has_issue": False}, [5, 2, 4, 1]),
    ({"updated_since": date(2026, 11, 25)}, [4, 1]),
    ({"business": "glow", "updated_since": date(2026, 11, 18), "has_issue": False}, [5, 4, 1]),
])
def test_filters_select_matching_offers(filters, expected):
    assert _ids(filter_offers(_catalogue(), **filters)) == expected


def test_facet_values_are_sorted_unique_and_skip_unknowns():
    assert facet_values(_catalogue()) == {"cities": ["Irvine", "San Diego"], "categories": ["Injectables", "Laser"],
                                          "price_models": ["per_unit", "total"]}


def _issue(rule, table, row_id):
    return {"rule": rule, "table": table, "id": row_id, "reason": f"{rule} reason",
            "source_url": "https://glowmedspa.com/specials", "business_id": 415, "status": "recheck"}


def test_issues_reach_offers_through_their_own_row_items_promotion_and_membership():
    offers = [_offer(1), _offer(2), _offer(3, promotion_id=None, membership_plan_id=900)]
    report = {"issues": [
        _issue("duplicate_offer", "promo_offer_master", 1),
        _issue("unsupported_quantity", "promo_offer_items", 20),
        _issue("stale_capture", "clinic_promotions", 900),
        _issue("missing_benefits", "clinic_memberships", 900),
        _issue("service_area_evidence", "clinic_services", 1),
    ]}
    attached = attach_issues(offers, report)
    assert [[issue["rule"] for issue in offer["issues"]] for offer in attached] == [
        ["duplicate_offer", "stale_capture"], ["unsupported_quantity", "stale_capture"], ["missing_benefits"]]
    assert attached[0]["issues"][0] == {"rule": "duplicate_offer", "table": "promo_offer_master", "id": 1,
                                        "reason": "duplicate_offer reason", "status": "recheck"}
    assert offers[0]["issues"] == []


def test_without_a_report_every_offer_has_no_issues():
    assert [offer["issues"] for offer in attach_issues([_offer(1), _offer(2)], None)] == [[], []]


@pytest.mark.parametrize("query", [offer_list_query(False), offer_list_query(True), offer_detail_query(4821)])
def test_queries_are_one_valid_select_statement(query):
    statements = pglast.parse_sql(query)
    assert len(statements) == 1
    assert type(statements[0].stmt).__name__ == "SelectStmt"


def test_only_the_active_list_filters_inactive_offers():
    assert "where o.is_active\n" in offer_list_query(False)
    assert "where true\n" in offer_list_query(True)
