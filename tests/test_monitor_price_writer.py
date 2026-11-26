"""monitor 计划渲染的 pending SQL：对渲染出的 SQL 文本断言；不连接数据库。"""
import re

import pytest

from monitor_price_writer_support import PREPARED_AT, index, insert_plan, plan_for, sql_of, state, writer
from utils.monitor_price_writer import render_apply, render_with_digest
from utils.promo_offer_items_db import BLANKET_CHECK_SQL, is_blanket_offer_text


def test_single_atomic_do_block_with_plan_digest_header():
    sql = sql_of(plan_for())
    assert sql.count("do $pipeline$") == 1 and sql.rstrip().endswith("$pipeline$;")
    assert re.search(r"^-- plan sha256 [0-9a-f]{64}$", sql, re.M)
    assert not re.search(r"\b(commit|rollback|savepoint)\b", sql, re.I)
    assert "update public.promo_offer_master set discount_price = 80 where id = 20;" in sql
    assert "update public.promo_offer_items set unit_price = 80 where offer_item_id = 30;" in sql
    assert "set constraints all immediate;" in sql
    assert not re.search(r"\b(create|alter|drop)\b", sql, re.I)


def test_rendering_is_deterministic_and_ignores_protection_file_timestamp_only():
    plan = plan_for()
    assert sql_of(plan, {"updated_at": "one"}) == sql_of(plan, {"updated_at": "two"})


def test_precondition_checks_precede_writes_and_postconditions_follow_them():
    sql = sql_of(plan_for())
    first_write = index(sql, "update public.promo_offer_master set discount_price")
    assert index(sql, "stale_before: promotions membership") < first_write
    assert index(sql, "stale_before: promo_offer_master 20") < first_write
    assert index(sql, "requested_fields_changed: promo_offer_master 20") > index(sql, "set constraints all immediate;")


def test_rerun_after_success_fails_on_the_before_snapshot():
    sql = sql_of(plan_for())
    # 同一文件再次执行时，价格已为 80，前置核对里记录的是 100，核对不一致即 raise。
    stale = next(line for line in sql.splitlines() if "stale_before: promo_offer_master 20" in line)
    assert '"discount_price": 100' in stale and "'v1'" not in stale


def test_stale_membership_checks_cover_every_graph_level_by_normalized_source_key():
    sql = sql_of(plan_for())
    for label in ("promotions", "offers", "items", "services"):
        line = next(l for l in sql.splitlines() if f"stale_before: {label} membership" in l)
        assert "is distinct from" in line
    promotions = next(l for l in sql.splitlines() if "stale_before: promotions membership" in l)
    # 别名 URL（http、www、末尾斜杠）按规范化键匹配，不按字符串相等
    assert "regexp_match" in promotions and "'clinic.example/specials'" in promotions and "array[10]" in promotions
    assert "array[20]" in next(l for l in sql.splitlines() if "stale_before: offers membership" in l)
    assert "array[30]" in next(l for l in sql.splitlines() if "stale_before: items membership" in l)
    assert "array[40]" in next(l for l in sql.splitlines() if "stale_before: services membership" in l)


@pytest.mark.parametrize("table,row_id,column", [
    ("clinic_promotions", 10, "updated_at"), ("promo_offer_master", 20, "updated_at"),
    ("promo_offer_items", 30, "updated_at"), ("clinic_services", 40, "service_name")])
def test_every_before_row_is_compared_by_version_and_content(table, row_id, column):
    sql = sql_of(plan_for())
    line = next(l for l in sql.splitlines() if f"stale_before: {table} {row_id}" in l)
    assert column in line and "jsonb_object_agg" in line
    if column == "updated_at":
        assert "::timestamptz" in line


def test_source_key_sql_matches_normalize_source_url():
    pattern = re.compile(writer.URL_KEY_PATTERN)

    def sql_key(url):
        match = pattern.match(url.strip())
        if not match:
            return None
        host, port, path, query = match.groups()
        host = re.sub(r"^www\.", "", host.lower())
        return host + (":" + port if port and port not in ("80", "443") else "") + path.rstrip("/") + ("?" + query if query else "")

    for url in ("https://www.Clinic.example/specials/", "http://clinic.example:80/specials#banner",
                "https://clinic.example:8443/Specials?offer=1", "https://clinic.example", "HTTP://CLINIC.example/a/b/"):
        assert sql_key(url) == writer.normalize_source_url(url)
    for url in ("https://user:password@clinic.example/specials", "ftp://clinic.example/x", "clinic.example/x"):
        assert sql_key(url) is None


def test_blanket_regex_matches_python_blanket_rule():
    regex = re.compile(writer.BLANKET_REGEX_SQL.replace(r"\y", r"\b"), re.I)
    for text in ("20% off all services", "gift card $80", "20% off entire menu", "Facial $80", "ALL PRODUCTS 10% off",
                 "skincare products", "Selected treatments 20% off", "Referral programme", "Botox $10/unit", None, ""):
        assert bool(regex.search(str(text or ""))) == is_blanket_offer_text(text), text


@pytest.mark.parametrize("fragment", [
    "is distinct from v_protected",
    "unexpected_deactivation: promo_offer_master 20",
    "requested_fields_changed: promo_offer_items 30",
    "unexpected_row_or_trigger_change: promo_offer_items",
])
def test_trigger_side_effects_are_checked_after_all_writes(fragment):
    sql = sql_of(plan_for(), {"offer_ids": [999]})
    assert index(sql, fragment) > index(sql, "set constraints all immediate;")


def test_deactivation_check_uses_requested_active_state():
    plan = plan_for(operations=[{"table": "promo_offer_master", "action": "update", "id": 20,
                                 "values": {"is_active": False}}])
    sql = sql_of(plan)
    assert "(to_jsonb(t) -> 'is_active') = 'false'::jsonb)" in next(
        l for l in sql.splitlines() if "unexpected_deactivation: promo_offer_master 20" in l)
    assert "(to_jsonb(t) -> 'is_active') = 'true'::jsonb)" in next(
        l for l in sql.splitlines() if "unexpected_deactivation: clinic_promotions 10" in l)


def test_ownership_is_checked_for_every_before_row():
    sql = sql_of(plan_for())
    for table, row_id in (("clinic_promotions", 10), ("promo_offer_master", 20), ("promo_offer_items", 30)):
        assert f"ownership_changed: {table} {row_id}" in sql


def test_protection_snapshot_is_taken_before_and_compared_after_the_writes():
    sql = sql_of(plan_for(), {"promotion_ids": [99], "offer_ids": [98], "item_ids": [97]})
    assert index(sql, "v_protected := ") < index(sql, "update public.promo_offer_master")
    assert index(sql, "raise exception 'protected_row_changed'") > index(sql, "set constraints all immediate;")
    for table in ("clinic_promotions", "promo_offer_master", "promo_offer_items"):
        assert f"protected_row_missing: {table}" in sql
    # 受保护父行的子行（含触发器新插入的子行）也在快照内
    assert "promotion_id = any('{99}'::bigint[])" in sql and "offer_id in (select id from public.promo_offer_master" in sql


def test_protected_rows_are_checked_for_live_children_before_writing():
    sql = sql_of(plan_for(), {"promotion_ids": [99]})
    assert "raise exception 'protected_operation'" in sql
    assert index(sql, "raise exception 'protected_operation'") < index(sql, "update public.promo_offer_master")


@pytest.mark.parametrize("protections", [
    {"entries": [{"table": "promo_offer_items", "id": 30}]}, {"item_ids": [30]},
    {"promotion_ids": [10]}, {"offer_ids": [20]}])
def test_direct_and_parent_protection_blocks_child_operations(protections):
    with pytest.raises(writer.WriterError, match="protected_row_or_cascade"):
        sql_of(plan_for(), protections)


def test_parent_protection_blocks_new_child():
    plan = insert_plan()
    plan["operations"] = plan["operations"][1:]
    plan["operations"][0]["values"]["promotion_id"] = 10
    with pytest.raises(writer.WriterError, match="protected_row_or_cascade"):
        sql_of(plan, {"promotion_ids": [10]})


def test_protected_parent_reference_by_new_child_is_also_checked_in_sql():
    plan = insert_plan()
    plan["operations"] = plan["operations"][1:]
    plan["operations"][0]["values"]["promotion_id"] = 10
    plan["operations"][1]["values"]["offer_id"] = -1
    sql = sql_of(plan, {"promotion_ids": [77]})
    assert "10 = any('{77}'::bigint[])" in sql


def test_global_blanket_check_is_the_agents_sql():
    sql = sql_of(plan_for())
    assert f"exists ({BLANKET_CHECK_SQL})" in sql
    assert "raise exception 'blanket_service_mapping'" in sql
    assert "m.offer_raw_text ~* '(all services|any service|all products|all treatments|gift card|skin ?care products)'" in sql
    assert sql.rstrip().splitlines()[-3].endswith("raise exception 'blanket_service_mapping'; end if;")


def test_execution_rejects_evidence_older_than_a_day_from_prepared_at():
    sql = sql_of(plan_for())
    first = sql.split("\nbegin\n", 1)[1].splitlines()[0].strip()
    assert first == (f"if now() - '{PREPARED_AT}'::timestamptz > interval '24 hours' then "
                     f"raise exception 'evidence_expired: captured %', '{PREPARED_AT}'; end if;")
    assert f"-- evidence_at {PREPARED_AT}" in sql


def test_insert_plan_allocates_ids_with_declared_variables_and_activates_after_children():
    sql = sql_of(insert_plan())
    for name in ("v_promotion_1", "v_offer_1", "v_item_1"):
        assert f"  {name} bigint;" in sql
    assert "lock table public.clinic_promotions in share row exclusive mode;" in sql
    assert index(sql, "lock table public.clinic_promotions") < index(sql, "stale_before: promotions membership")
    assert "v_promotion_1 := (select coalesce(max(promotion_id), 0) + 1 from public.clinic_promotions);" in sql
    assert "pg_get_serial_sequence('public.promo_offer_master', 'id')" in sql
    assert "pg_get_serial_sequence('public.promo_offer_items', 'offer_item_id')" in sql
    assert "raise exception 'sequence_lag'" in sql and "raise exception 'missing_existing_sequence'" in sql
    assert "insert into public.promo_offer_master (id, business_id, promotion_id, membership_plan_id, discount_price, is_package, is_active, offer_raw_text)" in sql
    # 新 Offer 先以 inactive 插入，所有子行写完之后再按计划激活
    assert "values (v_offer_1, 7, v_promotion_1, NULL, 50, false, false, 'Facial $50')" in sql
    assert ("insert into public.promo_offer_items (offer_item_id, offer_id, service_id, item_name, delivered_units, unit_price) "
            "values (v_item_1, v_offer_1, 40, 'Facial', 1, 50);") in sql
    assert index(sql, "update public.promo_offer_master set is_active = true where id = v_offer_1;") > \
        index(sql, "insert into public.promo_offer_items")
    assert not re.search(r"\b(create|alter|drop)\b", sql, re.I)


def test_insert_membership_checks_include_new_rows():
    sql = sql_of(insert_plan())
    assert "array[10, v_promotion_1]" in next(l for l in sql.splitlines() if "source_membership_changed: promotions" in l)
    assert "array[20, v_offer_1]" in next(l for l in sql.splitlines() if "source_membership_changed: offers" in l)
    assert "array[30, v_item_1]" in next(l for l in sql.splitlines() if "source_membership_changed: items" in l)
    assert "cross_business_source" in sql


def test_updates_and_inserts_must_touch_exactly_one_row():
    sql = sql_of(insert_plan())
    # 三个插入加一次激活；每条 DML 之后都核对影响行数
    assert sql.count("raise exception 'write_not_one_row'") == 4
    assert sql_of(plan_for()).count("raise exception 'write_not_one_row'") == 2


def _priced_plan(values):
    data = state()
    data["offers"][0].update(regular_price=125, discount_price=100, discount_percent=20, discount_amount=25)
    return plan_for(data, [{"table": "promo_offer_master", "action": "update", "id": 20, "values": values}])


def test_breaking_a_price_pair_rewrites_the_stored_discounts_while_the_offer_is_inactive():
    sql = sql_of(_priced_plan({"regular_price": None, "discount_price": None, "discount_amount": None}))
    cleared = index(sql, "update public.promo_offer_master set regular_price = NULL, discount_price = NULL, "
                         "discount_amount = NULL, is_active = false where id = 20;")
    rewritten = index(sql, "update public.promo_offer_master set discount_percent = 20, discount_amount = NULL "
                           "where id = 20;")
    restored = index(sql, "update public.promo_offer_master set is_active = true where id = 20;")
    assert cleared < rewritten < restored < index(sql, "set constraints all immediate;")
    assert sql.count("raise exception 'write_not_one_row'") == 3


def test_a_complete_new_price_pair_is_written_by_one_update():
    sql = sql_of(_priced_plan({"discount_price": 80}))
    assert "update public.promo_offer_master set discount_price = 80 where id = 20;" in sql
    assert sql.count("raise exception 'write_not_one_row'") == 1


def test_header_digest_follows_the_statements_only():
    plan = plan_for()
    text, digest = render_with_digest(plan, {})
    assert f"-- plan sha256 {digest}" in text and text == render_apply(plan, {})
    later = {**plan, "prepared_at": "2026-11-13T08:00:00+00:00", "notes": [{"reason": "later"}]}
    assert render_with_digest(later, {})[1] == digest
    changed = plan_for(operations=[{"table": "promo_offer_master", "action": "update", "id": 20,
                                    "values": {"discount_price": 70}}])
    assert render_with_digest(changed, {})[1] != digest


@pytest.mark.parametrize("values", [{"unexpected": 1}, {"updated_at": "v3"}, {"id": 20}])
def test_allowlist_rejects_fields_before_rendering(values):
    plan = plan_for()
    plan["operations"][0]["values"] = values
    with pytest.raises(writer.WriterError, match="invalid_fields"):
        sql_of(plan)


def test_url_normalization_preserves_path_case_and_query():
    assert writer.normalize_source_url(" HTTP://www.CLINIC.example/Specials/?offer=1#banner ") == "clinic.example/Specials?offer=1"
    assert writer.normalize_source_url("https://clinic.example/specials?offer=1") != writer.normalize_source_url("https://clinic.example/Specials?offer=1")
    with pytest.raises(writer.WriterError):
        writer.normalize_source_url("https://user:password@clinic.example/specials")


def test_plan_shape_is_validated_before_rendering():
    plan = plan_for()
    plan["status"] = "review"
    with pytest.raises(writer.WriterError, match="plan_not_ready"):
        sql_of(plan)
    plan = plan_for()
    del plan["before"]["services"]
    with pytest.raises(writer.WriterError, match="incomplete_before"):
        sql_of(plan)
    plan = plan_for()
    plan["operations"][0]["table"] = "other_table"
    with pytest.raises(writer.WriterError, match="unknown_table"):
        sql_of(plan)
    plan = plan_for()
    plan["operations"][0]["id"] = 999
    with pytest.raises(writer.WriterError, match="operation_outside_source"):
        sql_of(plan)
    plan = plan_for()
    plan["source"]["promotion_id"] = 11
    with pytest.raises(writer.WriterError, match="source_id_mismatch"):
        sql_of(plan)
    plan = plan_for()
    plan["operations"][0]["values"]["business_id"] = 8
    with pytest.raises(writer.WriterError, match="ownership_changed"):
        sql_of(plan)
