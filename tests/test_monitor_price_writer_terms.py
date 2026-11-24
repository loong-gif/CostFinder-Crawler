"""monitor 计划渲染的 pending SQL：最终不变量与 Terms 写入；不连接数据库。"""
import pytest

from monitor_price_writer_support import TERMS, index, insert_plan, plan_for, sql_of, state, terms_plan, writer


def test_final_invariants_are_rejected_in_sql_for_active_offers():
    sql = sql_of(plan_for())
    lines = {c: next(l for l in sql.splitlines() if f"raise exception '{c}'" in l) for c in (
        "invalid_offer_source", "offer_without_items", "invalid_quantity", "package_unit_price", "missing_item_name",
        "blanket_service_mapping", "cross_business_mapping", "unit_total_mismatch", "duplicate_service",
        "inactive_promotion")}
    assert "m.membership_plan_id is not null" in lines["invalid_offer_source"] and "m.business_id is distinct from 7" in lines["invalid_offer_source"]
    # 历史 inactive Offer 的旧缺陷（无子项等）不阻断当前更新
    for category in ("offer_without_items", "invalid_quantity", "package_unit_price", "missing_item_name",
                     "unit_total_mismatch", "duplicate_service", "inactive_promotion"):
        assert "m.is_active" in lines[category], category
    assert "not exists (select 1 from public.promo_offer_items i where i.offer_id = m.id)" in lines["offer_without_items"]
    assert "i.delivered_units is not null and i.delivered_units <= 0" in lines["invalid_quantity"]
    assert "coalesce(m.is_package, false) and i.unit_price is not null" in lines["package_unit_price"]
    assert "i.service_id is null and btrim(coalesce(i.item_name, '')) = ''" in lines["missing_item_name"]
    assert "i.service_id is not null" in lines["blanket_service_mapping"] and "~*" in lines["blanket_service_mapping"]
    assert "s.business_id = 7" in lines["cross_business_mapping"]
    assert ("round(i.unit_price * coalesce(i.delivered_units, 1), 2) <> round(m.discount_price, 2)"
            in lines["unit_total_mismatch"])
    assert "not coalesce(m.is_package, false)" in lines["unit_total_mismatch"] and "not (coalesce(m.offer_raw_text" in lines["unit_total_mismatch"]
    assert "having count(*) > 1" in lines["duplicate_service"] and "lower(btrim(coalesce(i.item_name, '')))" in lines["duplicate_service"]
    assert "not coalesce(p.is_active, false)" in lines["inactive_promotion"] and "public.fn_campaign_today()" in lines["inactive_promotion"]


def test_blanket_offers_and_concrete_null_service_items_are_not_rejected_by_service_rules():
    sql = sql_of(plan_for())
    # 明示的 blanket 文案不参与单价合计与重复服务核对；blanket 链接具体服务才 raise
    mismatch = next(l for l in sql.splitlines() if "raise exception 'unit_total_mismatch'" in l)
    duplicate = next(l for l in sql.splitlines() if "raise exception 'duplicate_service'" in l)
    assert "not (coalesce(m.offer_raw_text" in mismatch and "not (coalesce(m.offer_raw_text" in duplicate
    missing = next(l for l in sql.splitlines() if "raise exception 'missing_item_name'" in l)
    assert "i.service_id is null and btrim" in missing


def test_derived_is_offer_extracted_plan_field_requires_regeneration():
    plan = plan_for()
    plan["operations"].append({"table": "clinic_promotions", "id": 10, "action": "update",
                               "values": {"is_offer_extracted": True}})
    with pytest.raises(writer.WriterError, match="derived_is_offer_extracted: regenerate plan"):
        sql_of(plan)


def test_promotion_content_is_written_and_checked_as_jsonb():
    plan = plan_for()
    quotes = [{"offer_raw_text": "Facial $80", "source_quote": "Facial $80"}]
    plan["operations"].append({"table": "clinic_promotions", "id": 10, "action": "update",
                               "values": {"promotion_content": quotes}})
    sql = sql_of(plan)
    literal = """'[{"offer_raw_text": "Facial $80", "source_quote": "Facial $80"}]'::jsonb"""
    assert f"update public.clinic_promotions set promotion_content = {literal} where promotion_id = 10;" in sql
    assert f"(to_jsonb(t) -> 'promotion_content') = {literal}" in sql


def test_live_derived_discounts_are_checked_against_the_formula():
    plan = plan_for()
    plan["operations"][0]["values"].update(regular_price=120, discount_amount=None, discount_percent=None)
    sql = sql_of(plan)
    line = next(l for l in sql.splitlines() if "requested_fields_changed: promo_offer_master 20" in l)
    assert "t.regular_price::numeric > 0 and t.discount_price::numeric >= 0" in line
    assert "t.discount_amount::numeric is not distinct from round(t.regular_price::numeric - t.discount_price::numeric, 2)" in line
    assert "(t.regular_price::numeric - t.discount_price::numeric) * 100 / t.regular_price::numeric, 2)" in line
    # 公式不适用时回到计划里请求的值
    assert "(to_jsonb(t) -> 'discount_amount') = 'null'::jsonb" in line


def test_new_rows_in_the_source_graph_after_the_writes_are_rejected():
    sql = sql_of(plan_for())
    for group in ("promotions", "offers", "items"):
        assert f"source_membership_changed: {group}" in sql


def test_unrelated_rows_are_version_checked_after_the_writes():
    data = state()
    data["offers"].append(dict(data["offers"][0], id=21))
    data["items"].append(dict(data["items"][0], offer_item_id=31, offer_id=21))
    sql = sql_of(plan_for(data))
    after = sql[index(sql, "set constraints all immediate;"):]
    offers_check = next(l for l in after.splitlines() if "unexpected_row_or_trigger_change: promo_offer_master" in l)
    # 被改的 Offer 20 及其子项不参与比较，兄弟 Offer 21 及其子项必须保持原版本
    assert "(21, '2026-10-01T00:00:00+00:00'::timestamptz)" in offers_check and "(20," not in offers_check
    assert "t.id <> all(array[20]::bigint[])" in offers_check
    items_check = next(l for l in after.splitlines() if "unexpected_row_or_trigger_change: promo_offer_items" in l)
    assert "(31, " in items_check and "(30," not in items_check


def test_terms_plan_from_the_planner_updates_only_terms_and_keeps_activation():
    plan = terms_plan(existing=True)
    assert [(op["table"], op["action"], op["id"]) for op in plan["operations"]] == [(TERMS, "update", 20)]
    sql = sql_of(plan)
    assert "update public.promo_offer_terms set" in sql and "where offer_id = 20;" in sql
    assert "update public.promo_offer_master" not in sql
    assert "stale_before: promo_offer_terms 20" in sql and "stale_before: terms membership" in sql
    assert "raw_terms = E'{" in sql or "raw_terms = '{" in sql


def test_missing_terms_are_inserted_with_conflict_update_for_the_master_trigger_row():
    plan = terms_plan(existing=False)
    op = plan["operations"][0]
    assert (op["table"], op["action"], op["id"]) == (TERMS, "insert", 20)
    sql = sql_of(plan)
    assert "insert into public.promo_offer_terms (raw_terms," in sql and "offer_id) values (" in sql
    assert "on conflict (offer_id) do update set raw_terms = excluded.raw_terms" in sql
    assert "offer_id = excluded.offer_id" not in sql


@pytest.mark.parametrize("existing,new_offer", [(True, False), (False, False), (False, True)])
def test_terms_with_master_trigger_are_written_by_upsert_after_the_offer(existing, new_offer):
    plan = terms_plan(existing=existing, change_conditions=True, new_offer=new_offer)
    sql = sql_of(plan)
    assert "on conflict (offer_id)" in sql or existing
    terms_write = index(sql, "public.promo_offer_terms set") if existing else index(sql, "insert into public.promo_offer_terms")
    assert terms_write > index(sql, "public.promo_offer_master")


@pytest.mark.parametrize("protected", [{"offer_ids": [20]}, {"item_ids": [30]}, {"promotion_ids": [10]}])
def test_terms_only_change_respects_parent_and_child_protection(protected):
    with pytest.raises(writer.WriterError, match="protected_row_or_cascade"):
        sql_of(terms_plan(), protected)


def test_terms_request_and_trigger_changes_are_verified_after_the_write():
    sql = sql_of(terms_plan())
    after = sql[index(sql, "set constraints all immediate;"):]
    assert "requested_fields_changed: promo_offer_terms 20" in after
    # 未请求的 Terms 列（如 promo_code）和未涉及的行不得变化
    assert "unexpected_terms_or_trigger_change: 20" in after


def test_master_change_allows_only_legacy_sync_columns_on_terms():
    data = state()
    terms = dict.fromkeys(writer.TABLES[TERMS][2])
    terms.update(offer_id=20, raw_terms=[], created_at="2026-10-01T00:00:00+00:00", updated_at="2026-10-01T00:00:00+00:00")
    data["terms"] = [terms]
    plan = plan_for(data, [{"table": "promo_offer_master", "action": "update", "id": 20,
                            "values": {"conditions": ["Returning CUSTOMER required"], "is_new_customer_required": None}}])
    sql = sql_of(plan)
    line = next(l for l in sql.splitlines() if "unexpected_terms_or_trigger_change: 20" in l)
    for column in ("min_quantity", "promo_code", "is_one_per_patient", "offer_id"):
        assert f"{column}" in line
    for column in ("raw_terms", "is_new_customer_required", "is_returning_customer_required", "is_membership_required"):
        assert f"{column}" not in line.split("= any(")[1].split("::text[]")[0]


@pytest.mark.parametrize("changes,category", [
    ({"id": 99}, "invalid_terms_reference"),
    ({"values": {"offer_id": 99, "raw_terms": []}}, "invalid_terms_operation"),
    ({"values": {"updated_at": "manual"}}, "invalid_terms_operation"),
    ({"values": {"membership_plan_id": 123}}, "ownership_changed"),
])
def test_invalid_terms_operation_fails_before_rendering(changes, category):
    plan = terms_plan()
    plan["operations"][0].update(changes)
    with pytest.raises(writer.WriterError, match=category):
        sql_of(plan)


def test_null_service_item_requires_an_evidenced_name_in_sql():
    sql = sql_of(plan_for())
    assert "raise exception 'missing_item_name'" in sql


def test_unresolved_foreign_key_is_rejected():
    plan = insert_plan()
    plan["operations"][2]["values"]["offer_id"] = -2
    with pytest.raises(writer.WriterError, match="unresolved_foreign_key"):
        sql_of(plan)
