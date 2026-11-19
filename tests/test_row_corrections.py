import pytest

from utils.row_corrections import build_plan, render_apply

SNAPSHOT = {
    "clinic_promotions": [{"promotion_id": 3651, "is_active": True, "updated_at": "2026-11-19T11:10:00+00:00"},
                          {"promotion_id": 3596, "is_active": False, "updated_at": "2026-11-19T11:00:00+00:00"}],
    "promo_offer_master": [{"id": 18775, "promotion_id": 3651, "is_active": True, "updated_at": "2026-11-19T11:10:00+00:00"},
                           {"id": 10661, "promotion_id": 3596, "is_active": False, "updated_at": "2026-11-14T10:00:00+00:00"}],
}


def _correction(table, key, active):
    return {"table": table, "id": key, "is_active": active, "reason": "test"}


def test_offers_are_deactivated_before_promotions_and_promotions_enabled_before_offers():
    plan = build_plan([_correction("promo_offer_master", 10661, True), _correction("clinic_promotions", 3651, False),
                       _correction("clinic_promotions", 3596, True), _correction("promo_offer_master", 18775, False)],
                      SNAPSHOT)
    assert [(c["table"], c["id"]) for c in plan["corrections"]] == [
        ("promo_offer_master", 18775), ("clinic_promotions", 3651),
        ("clinic_promotions", 3596), ("promo_offer_master", 10661)]
    sql = render_apply(plan)
    # 每行先核对 updated_at，再更新并核对影响行数
    assert sql.index("18775") < sql.index("promotion_id = 3651") < sql.index("promotion_id = 3596") < sql.index("id = 10661")
    assert sql.count("get diagnostics v_count = row_count;") == 4


@pytest.mark.parametrize("correction, error", [
    (_correction("promo_offer_master", 18775, True), "already_in_target_state"),
    (_correction("promo_offer_master", 99999, False), "row_missing"),
    ({"table": "promo_offer_master", "id": 18775, "is_active": False}, "missing_reason"),
    (_correction("clinic_services", 1, False), "unsupported_table"),
    ({"table": "promo_offer_master", "id": 10661, "is_active": "false", "reason": "test"}, "is_active_not_boolean"),
])
def test_invalid_corrections_are_refused(correction, error):
    with pytest.raises(ValueError, match=error):
        build_plan([correction], SNAPSHOT)
