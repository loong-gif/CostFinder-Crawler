import json

import pytest

from utils.clinic_service_taxonomy import SERVICE_NAME_ENUM_VALUES
from utils.pipeline_db import snapshot_query, validate_do_block
from utils.service_linking import SNAPSHOT_TABLES, build_plan, build_plan_from_rows, dump_plan
from utils.service_linking_sql import render_apply
from utils.service_recognition import LlmServiceResolver, item_unit_type, recognize_deterministic, scan_services

ENUMS = list(SERVICE_NAME_ENUM_VALUES)


def offer(offer_id=1, text="Botox special", promotion_id=10, membership_plan_id=None, **extra):
    return {"id": offer_id, "business_id": 7, "offer_raw_text": text, "promotion_id": promotion_id,
            "membership_plan_id": membership_plan_id, "is_package": False, "discount_price": None, **extra}


def item(item_id, offer_id=1, name="Botox", service_id=None, **extra):
    return {"offer_item_id": item_id, "offer_id": offer_id, "item_name": name, "service_id": service_id,
            "delivered_units": None, "unit_price": None, **extra}


def service(service_id, name, unit_type=None, area=None):
    return {"service_id": service_id, "business_id": 7, "service_name": name, "unit_type": unit_type,
            "service_area": area}


PROMOTION = {"promotion_id": 10, "source_url": "https://clinic.test/specials/"}


def plan(items, offers=None, services=None, promotions=None, memberships=None, resolver=None):
    return build_plan_from_rows(
        items=items, offers=offers or [offer()], services=services or [],
        promotions=[PROMOTION] if promotions is None else promotions, memberships=memberships or [],
        enum_values=ENUMS, resolver=resolver)


class FakeClient:
    def __init__(self, answers):
        self.answers = answers
        self.calls = 0

    def create_json_response(self, messages, *, json_schema=None):
        """按 item 名称回答，index 原样取自请求。"""
        self.calls += 1
        self.batches = getattr(self, "batches", []) + [json.loads(messages[-1]["content"])]
        return {str(e["index"]): self.answers[e["item_name"]] for e in self.batches[-1]}


def test_deterministic_recognition_from_item_name_and_alias():
    assert scan_services("20 units of Dysport") == {"Dysport"}
    assert scan_services("Juvederm lip filler") == {"Juvéderm"}
    assert scan_services("Semaglutide weekly") == {"Weight Loss"}
    # Facial Balancing 是填充剂注射（"Includes three 1mL syringes"），不是面部护理
    assert scan_services("Facial Balancing") == {"Dermal Filler"}
    result = recognize_deterministic(item_name="Hydrafacial", offer_raw_text="", quantity=None,
                                     sibling_count=1, is_package=False)
    assert result["service_name"] == "Hydrafacial" and result["basis"] == "deterministic"


def test_device_without_an_enum_value_is_not_mapped_to_a_similar_one():
    for name, text in (("EMSELLA", "Emsella is 50% off."), ("Leg Vein treatment", "Leg Vein treatment: $199 / area")):
        result = recognize_deterministic(item_name=name, offer_raw_text=text, quantity=None,
                                         sibling_count=1, is_package=False)
        assert (result["service_name"], result["basis"]) == (None, "unresolved"), name


def test_unbranded_unit_quantity_is_a_neurotoxin():
    result = recognize_deterministic(item_name="Units", offer_raw_text="Buy 40 units, get 10 free", quantity=40,
                                     sibling_count=1, is_package=False)
    assert (result["service_name"], result["reason"]) == ("Neurotoxin", "item_quantity")


def test_listed_service_in_other_words_goes_to_the_llm():
    # 措辞不同但属于枚举内服务（填充剂、肉毒素）的 item 交给 LLM 在枚举内选择，不判为枚举外服务
    for name, text in (("Lip enhancement", "Lip enhancement $499"), ("Wrinkle relaxer", "Wrinkle relaxer $10/unit")):
        result = recognize_deterministic(item_name=name, offer_raw_text=text, quantity=None,
                                         sibling_count=1, is_package=False)
        assert (result["basis"], result["reason"]) == ("needs_llm", "no_match"), name


def test_multiple_services_in_item_is_unresolved_without_llm():
    result = recognize_deterministic(item_name="Botox and Dermal Filler combo", offer_raw_text="", quantity=None,
                                     sibling_count=1, is_package=False)
    assert result["basis"] == "unresolved" and result["reason"] == "multiple_services_in_item"


def test_unit_type_only_when_confirmed():
    assert item_unit_type("Botox 20 units") == "unit"
    assert item_unit_type("Filler syringe") == "syringe"
    assert item_unit_type("Botox units or vial") is None
    assert item_unit_type("Botox") is None


def test_blanket_offer_keeps_null():
    result = plan([item(1, name="Botox")], offers=[offer(text="20% off all services")])
    assert result["items"][0]["action"] == "unresolved" and result["items"][0]["reason"] == "blanket_offer"


def test_existing_service_is_linked():
    result = plan([item(1)], services=[service(100, "Botox")])
    entry = result["items"][0]
    assert (entry["action"], entry["service_id"], entry["basis"]) == ("link", 100, "deterministic")
    assert result["services_to_create"] == []
    assert set(result) == {"generated_at", "counts", "services_to_create", "items", "confirmed_mappings"}


def test_missing_service_is_created_with_null_regular_price():
    result = plan([item(1)])
    entry = result["items"][0]
    assert entry["action"] == "create_and_link"
    (spec,) = result["services_to_create"]
    assert spec["regular_price"] is None and spec["service_name"] == "Botox" and spec["unit_type"] is None
    assert spec["source_url"] == "https://clinic.test/specials" and entry["create_key"] == spec["key"]


def test_multiple_service_rows_match_by_unit_type_else_unresolved():
    rows = [service(100, "Botox", "unit"), service(101, "Botox", "syringe")]
    ok = plan([item(1, name="Botox 20 units")], services=rows)
    assert ok["items"][0]["service_id"] == 100
    ambiguous = plan([item(1, name="Botox")], services=rows)
    assert ambiguous["items"][0]["action"] == "unresolved"
    assert ambiguous["items"][0]["reason"] == "multiple_service_rows"


def test_existing_valid_service_id_untouched_and_duplicate_in_offer_unresolved():
    items = [item(1, service_id=100), item(2, name="Botox 20 units")]
    result = plan(items, services=[service(100, "Botox")])
    assert [e["offer_item_id"] for e in result["items"]] == [2]
    assert result["items"][0]["reason"] == "duplicate_service_in_offer"


def test_membership_service_takes_the_membership_source_url():
    member = {"plan_id": 5, "source_url": "https://clinic.test/membership"}
    result = plan([item(1)], offers=[offer(promotion_id=None, membership_plan_id=5)], promotions=[],
                  memberships=[member])
    assert result["services_to_create"][0]["source_url"] == "https://clinic.test/membership"


def test_llm_resolves_only_when_deterministic_fails():
    client = FakeClient({"Mystery vial": "Weight Loss"})
    resolver = LlmServiceResolver(client, ENUMS)
    result = plan([item(1, name="Mystery vial")], offers=[offer(text="Spring offer")], resolver=resolver)
    assert result["items"][0]["basis"] == "llm" and result["items"][0]["recognized"] == "Weight Loss"
    assert client.calls == 1
    deterministic = plan([item(1)], resolver=resolver)
    assert deterministic["items"][0]["basis"] == "deterministic" and client.calls == 1


def test_llm_none_and_multiple_are_unresolved():
    client = FakeClient({"Mystery": "NONE", "Another mystery": "MULTIPLE"})
    offers = [offer(1, "Spring offer"), offer(2, "Summer offer")]
    result = plan([item(6020, 1, "Mystery"), item(6071, 2, "Another mystery")], offers=offers,
                  resolver=LlmServiceResolver(client, ENUMS))
    assert [e["reason"] for e in result["items"]] == ["llm_none", "llm_multiple_services"]
    # LLM 只看到批内序号，答案按序号映射回 item id
    assert [e["index"] for e in client.batches[0]] == [0, 1]


def test_llm_answer_outside_the_enum_leaves_the_item_unlinked_and_the_batch_running():
    client = FakeClient({"Mystery": "Skincare", "Another mystery": "NONE"})
    offers = [offer(1, "Spring offer"), offer(2, "Summer offer")]
    result = plan([item(6020, 1, "Mystery"), item(6071, 2, "Another mystery")], offers=offers,
                  resolver=LlmServiceResolver(client, ENUMS))
    assert [e["reason"] for e in result["items"]] == ["llm_outside_enum:Skincare", "llm_none"]
    assert all(e.get("service_name") is None and e.get("service_id") is None for e in result["items"])


def test_llm_needed_without_resolver_fails_fast():
    with pytest.raises(RuntimeError, match="llm_required"):
        plan([item(1, name="Mystery")], offers=[offer(text="Spring offer")])


def test_price_invariant_violation_is_unresolved():
    broken = offer(discount_price=99)
    result = plan([item(1)], offers=[broken])
    assert result["items"][0]["reason"] == "price_invariant_would_fail"


def sql_for(frozen):
    return render_apply(json.loads(dump_plan(frozen)))


def test_apply_sql_creates_service_and_links_item():
    text = sql_for(plan([item(1)]))
    assert text.count("do $pipeline$") == 1 and text.rstrip().endswith("$pipeline$;")
    assert "cardinality(v_ids) > 1" in text and "stale_plan: business % now has several % rows" in text
    assert "returning service_id into v_service" in text and "v_map := v_map || jsonb_build_object(r.key, v_service)" in text
    assert '"Botox"' in text and "https://clinic.test/specials" in text
    link = next(line for line in text.splitlines() if "update public.promo_offer_items" in line)
    assert "set service_id = v_ref" in link and "i.service_id is not distinct from r.current_id" in link
    assert '[[1, "7:Botox:None", null]]' in text
    assert "get diagnostics v_count = row_count;" in text
    assert "if v_count <> 1 then raise exception 'stale_plan: item % cannot be linked" in text
    assert text.index("returning service_id into v_service") < text.index("update public.promo_offer_items")
    # is_offer_extracted 由数据库触发器派生，关联服务不写来源行
    assert "clinic_promotions" not in text and "is_offer_extracted" not in text


def test_apply_sql_with_links_and_unlinks_is_valid_plpgsql():
    # 关联与置空都先检查是否与另一条有效 offer 完全重复（保留最小 ID），整个 DO 块必须能被 PostgreSQL 解析
    frozen = {"services_to_create": [], "items": [
        {"offer_item_id": 1, "action": "link", "service_id": 100, "current_service_id": None},
        {"offer_item_id": 2, "action": "unlink", "service_id": None, "current_service_id": 200}]}
    text = sql_for(frozen)
    validate_do_block(text)
    assert text.count("v_deactivated := v_deactivated || greatest(v_offer, v_duplicate);") == 2
    # 全部修改之后，只因中途暂时相同而停用的 offer 重新激活
    restore = text.index("foreach v_id in array array(select distinct x from unnest(v_deactivated) x order by x)")
    assert restore > text.rindex("set service_id = null") and "set is_active = true" in text[restore:]


def test_apply_sql_links_existing_service_without_creating():
    text = sql_for(plan([item(1)], services=[service(100, "Botox")]))
    assert "insert into public.clinic_services" not in text and "jsonb_build_object" not in text
    assert '[[1, "100", null]]' in text and "set service_id = v_ref" in text


def test_apply_sql_reuses_one_service_per_create_key():
    offers = [offer(1, "Botox special"), offer(2, "More Botox")]
    frozen = plan([item(1, 1, "Botox"), item(2, 2, "Botox")], offers=offers)
    key = frozen["services_to_create"][0]["key"]
    text = sql_for(frozen)
    assert len(frozen["services_to_create"]) == 1 and text.count("insert into public.clinic_services") == 1
    assert text.count(f'"{key}"') == 3  # 一次出现在 service 规格，两次出现在 item 关联


def test_apply_sql_runs_blanket_check_on_batch_items_only():
    text = sql_for(plan([item(1)], services=[service(100, "Botox")]))
    assert "(all services|any service|all products|all treatments|gift card|skin ?care products)'" in text
    assert "and i.offer_item_id = any('{1}'::int2[]::bigint[])) blanket_rows;" in text
    assert "raise exception 'blanket_check_failed" in text
    assert text.index("update public.promo_offer_items") < text.index("blanket_rows")


def test_apply_sql_without_links_still_checks_batch():
    text = sql_for(plan([item(1, name="Botox")], offers=[offer(text="20% off all services")]))
    assert "update public.promo_offer_items" not in text and "update public.clinic_promotions" not in text
    assert "blanket_rows" in text


def test_build_plan_from_snapshot_orders_enum_values():
    snapshot = {"items": [item(1)], "offers": [offer()], "services": [service(100, "Botox")],
                "promotions": [PROMOTION], "memberships": [],
                "enums": [{"enumlabel": name, "enumsortorder": index} for index, name in reversed(list(enumerate(ENUMS)))]}
    result = build_plan(snapshot, None)
    assert result["items"][0]["service_id"] == 100
    snapshot["enums"] = snapshot["enums"][1:]
    with pytest.raises(RuntimeError, match="enum_mismatch"):
        build_plan(snapshot, None)


def test_snapshot_query_reads_all_tables_and_enum():
    text = snapshot_query(SNAPSHOT_TABLES)
    for name in ("items", "offers", "services", "promotions", "memberships", "enums"):
        assert f"'{name}'" in text
    assert "pg_catalog.pg_enum e join pg_catalog.pg_type t" in text and "clinic_service_name_enum" in text
    assert "public.promo_offer_items" in text and "public.clinic_memberships" in text
